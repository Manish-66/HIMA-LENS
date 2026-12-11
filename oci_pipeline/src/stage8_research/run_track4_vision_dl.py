#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import torch
import torch.nn as nn
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score, roc_curve
from sklearn.model_selection import GroupKFold
from torch.utils.data import DataLoader, TensorDataset

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from src.common.checkpoint import is_task_done, mark_task_done
from src.common.config import load_context, setup_logger


class ResidualBlock(nn.Module):
    def __init__(self, in_ch: int, out_ch: int, stride: int = 1) -> None:
        super().__init__()
        self.conv1 = nn.Conv2d(in_ch, out_ch, kernel_size=3, stride=stride, padding=1, bias=False)
        self.bn1 = nn.BatchNorm2d(out_ch)
        self.conv2 = nn.Conv2d(out_ch, out_ch, kernel_size=3, stride=1, padding=1, bias=False)
        self.bn2 = nn.BatchNorm2d(out_ch)
        self.relu = nn.ReLU(inplace=True)
        self.skip = (
            nn.Sequential(nn.Conv2d(in_ch, out_ch, kernel_size=1, stride=stride, bias=False), nn.BatchNorm2d(out_ch))
            if stride != 1 or in_ch != out_ch
            else nn.Identity()
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        out = self.relu(self.bn1(self.conv1(x)))
        out = self.bn2(self.conv2(out))
        return self.relu(out + self.skip(x))


class EOCompactResNet(nn.Module):
    """14-channel Multimodal Sentinel-2 + DEM + SHALSTAB Patch Classifier."""

    def __init__(self, in_ch: int = 14) -> None:
        super().__init__()
        self.stem = nn.Sequential(
            nn.Conv2d(in_ch, 32, kernel_size=3, stride=1, padding=1, bias=False),
            nn.BatchNorm2d(32),
            nn.ReLU(inplace=True),
        )
        self.layer1 = ResidualBlock(32, 32, stride=1)
        self.layer2 = ResidualBlock(32, 64, stride=2)
        self.layer3 = ResidualBlock(64, 128, stride=2)
        self.layer4 = ResidualBlock(128, 192, stride=2)
        self.pool = nn.AdaptiveAvgPool2d((1, 1))
        self.head = nn.Sequential(
            nn.Flatten(),
            nn.Dropout(0.25),
            nn.Linear(192, 64),
            nn.ReLU(inplace=True),
            nn.Linear(64, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        x = self.stem(x)
        x = self.layer1(x)
        x = self.layer2(x)
        x = self.layer3(x)
        x = self.layer4(x)
        x = self.pool(x)
        return self.head(x).squeeze(-1)


def run_track4(epochs: int = 14, batch_size: int = 128, force: bool = False) -> dict:
    ctx = load_context(mode="full")
    logger = setup_logger("stage8_track4_vision", ctx.logs_dir)
    res_dir = ctx.mode_export_dir / "research"
    npz_path = res_dir / "hp_eo_patches_64x64_14ch.npz"
    idx_path = res_dir / "hp_eo_patches_index.parquet"
    out_json = res_dir / "vision_cnn_results.json"
    out_pt = res_dir / "hp_eo_resnet_14ch.pt"
    out_fig = res_dir / "fig5_vision_vs_tabular.png"

    if not force and is_task_done(ctx.checkpoints_dir, "stage8_track4_vision", [out_json, out_pt, out_fig]):
        logger.info("Skipping stage8_track4_vision (checkpoint valid).")
        return {"status": "cached"}

    if not npz_path.exists() or not idx_path.exists():
        raise FileNotFoundError("Track 1 EO patch dataset missing; run Track 1 first.")

    torch.set_num_threads(min(14, max(4, os.cpu_count() or 8)))
    t0 = time.time()
    data = np.load(npz_path)
    X_raw = data["X"].astype("float32")
    y = data["y"].astype("float32")
    meta = pd.read_parquet(idx_path)
    groups = meta["basin_id"].astype(str).to_numpy()

    # Channel-wise robust standardization (computed safely per fold during CV)
    gkf = GroupKFold(n_splits=5)
    oof_probs = np.zeros(len(y), dtype="float64")
    fold_aucs: list[float] = []

    for fold_idx, (tr, va) in enumerate(gkf.split(X_raw, y, groups), start=1):
        X_tr, X_va = X_raw[tr].copy(), X_raw[va].copy()
        mean = X_tr.mean(axis=(0, 2, 3), keepdims=True)
        std = np.maximum(X_tr.std(axis=(0, 2, 3), keepdims=True), 1e-4)
        X_tr = np.clip((X_tr - mean) / std, -8.0, 8.0)
        X_va = np.clip((X_va - mean) / std, -8.0, 8.0)

        tr_ds = TensorDataset(torch.from_numpy(X_tr), torch.from_numpy(y[tr]))
        va_ds = TensorDataset(torch.from_numpy(X_va), torch.from_numpy(y[va]))
        tr_dl = DataLoader(tr_ds, batch_size=batch_size, shuffle=True, num_workers=0)
        va_dl = DataLoader(va_ds, batch_size=batch_size * 2, shuffle=False, num_workers=0)

        model = EOCompactResNet(in_ch=X_raw.shape[1])
        opt = torch.optim.AdamW(model.parameters(), lr=1.2e-3, weight_decay=1e-4)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
        loss_fn = nn.BCEWithLogitsLoss()

        best_auc = 0.0
        best_va_probs = np.zeros(len(va), dtype="float64")
        for ep in range(1, epochs + 1):
            model.train()
            for xb, yb in tr_dl:
                opt.zero_grad()
                loss = loss_fn(model(xb), yb)
                loss.backward()
                opt.step()
            sched.step()

            model.eval()
            preds = []
            with torch.no_grad():
                for xb, _ in va_dl:
                    preds.append(torch.sigmoid(model(xb)).numpy())
            p_ep = np.concatenate(preds)
            auc_ep = float(roc_auc_score(y[va], p_ep))
            if auc_ep >= best_auc:
                best_auc = auc_ep
                best_va_probs = p_ep
            if ep in (1, epochs // 2, epochs):
                logger.info("Fold %d/5 | Epoch %d/%d | Val ROC-AUC=%.4f", fold_idx, ep, epochs, auc_ep)

        oof_probs[va] = best_va_probs
        fold_aucs.append(round(best_auc, 4))

    cnn_auc = float(roc_auc_score(y, oof_probs))
    cnn_ap = float(average_precision_score(y, oof_probs))
    cnn_brier = float(brier_score_loss(y, oof_probs))

    # Train final deployment EO-ResNet checkpoint on all patches
    mean_all = X_raw.mean(axis=(0, 2, 3), keepdims=True)
    std_all = np.maximum(X_raw.std(axis=(0, 2, 3), keepdims=True), 1e-4)
    X_norm = np.clip((X_raw - mean_all) / std_all, -8.0, 8.0)
    full_dl = DataLoader(TensorDataset(torch.from_numpy(X_norm), torch.from_numpy(y)), batch_size=batch_size, shuffle=True)
    final_model = EOCompactResNet(in_ch=X_raw.shape[1])
    opt = torch.optim.AdamW(final_model.parameters(), lr=1.2e-3, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
    loss_fn = nn.BCEWithLogitsLoss()
    for _ in range(epochs):
        final_model.train()
        for xb, yb in full_dl:
            opt.zero_grad()
            loss_fn(final_model(xb), yb).backward()
            opt.step()
        sched.step()

    torch.save(
        {
            "model_state": final_model.state_dict(),
            "channel_mean": mean_all.squeeze(0),
            "channel_std": std_all.squeeze(0),
            "channels": list(data["channels"]),
            "oof_roc_auc": round(cnn_auc, 4),
        },
        out_pt,
    )

    # Save OOF vision probabilities + comparison figure
    meta["vision_cnn_oof_prob"] = np.round(oof_probs, 4)
    meta.to_parquet(res_dir / "hp_vision_cnn_oof.parquet", index=False)

    fig, ax = plt.subplots(figsize=(7.2, 5.0), dpi=300)
    fpr, tpr, _ = roc_curve(y, oof_probs)
    ax.plot(fpr, tpr, lw=2.3, color="#7c3aed", label=f"14-Ch EO-ResNet CNN (5-Fold Spatial AUC={cnn_auc:.4f})")
    ax.plot([0, 1], [0, 1], "k--", lw=1.0, alpha=0.5)
    ax.set_title("Deep Learning Multimodal Patch Classifier (64x64 Sentinel-2 + DEM + SHALSTAB)")
    ax.set_xlabel("False Positive Rate")
    ax.set_ylabel("True Positive Rate")
    ax.grid(True, alpha=0.25)
    ax.legend(loc="lower right")
    fig.tight_layout()
    fig.savefig(out_fig, dpi=300)
    plt.close(fig)

    metrics = {
        "patches": int(len(y)),
        "epochs": epochs,
        "fold_roc_aucs": fold_aucs,
        "oof_roc_auc": round(cnn_auc, 4),
        "oof_pr_auc": round(cnn_ap, 4),
        "oof_brier": round(cnn_brier, 4),
        "runtime_s": round(time.time() - t0, 1),
    }
    out_json.write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    mark_task_done(ctx.checkpoints_dir, "stage8_track4_vision", "full", {"model": str(out_pt), "json": str(out_json)}, metrics)
    logger.info("Track 4 PyTorch EO-ResNet COMPLETE: %s", json.dumps(metrics))
    return metrics


def main() -> None:
    import os as _os
    globals()["os"] = _os
    ap = argparse.ArgumentParser(description="Track 4: PyTorch 14-Ch EO+Terrain ResNet Benchmark")
    ap.add_argument("--epochs", type=int, default=14)
    ap.add_argument("--batch-size", type=int, default=128)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    print(json.dumps(run_track4(epochs=args.epochs, batch_size=args.batch_size, force=args.force), indent=2))


if __name__ == "__main__":
    main()
