from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


def _expand_env_vars(value: Any) -> Any:
    if isinstance(value, str):
        # Support ${VAR:-default} syntax
        pattern = re.compile(r"\$\{([A-Za-z0-9_]+)(?::-(.*?))?\}")
        def repl(match: re.Match[str]) -> str:
            var, default = match.group(1), match.group(2) or ""
            return os.environ.get(var, default)
        return pattern.sub(repl, value)
    if isinstance(value, dict):
        return {k: _expand_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env_vars(v) for v in value]
    return value


def get_system_ram_gb() -> float:
    """Return total system physical RAM in GiB without requiring psutil."""
    try:
        if hasattr(os, "sysconf") and "SC_PAGE_SIZE" in os.sysconf_names and "SC_PHYS_PAGES" in os.sysconf_names:
            pages = os.sysconf("SC_PHYS_PAGES")
            page_size = os.sysconf("SC_PAGE_SIZE")
            return (pages * page_size) / (1024 ** 3)
    except Exception:
        pass
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    kb = int(line.split()[1])
                    return kb / (1024 ** 2)
    except Exception:
        pass
    return 16.0


def resolve_max_workers(cfg_val: Any) -> int:
    nproc = os.cpu_count() or 4
    if str(cfg_val).upper() == "AUTO":
        return max(1, min(nproc - 2, 48))
    return max(1, min(int(cfg_val), 48))


def resolve_gdal_cachemax_mb(cfg_val: Any, max_ram_fraction: float) -> int:
    if str(cfg_val).upper() == "AUTO":
        ram_mb = get_system_ram_gb() * 1024.0
        # Cap GDAL block cache at ~12% of safe RAM budget (min 512MB, max 16384MB)
        safe_mb = int(max(512, min(ram_mb * max_ram_fraction * 0.16, 16384)))
        return safe_mb
    return int(cfg_val)


@dataclass
class PipelineContext:
    mode: str
    repo_root: Path
    parent_repo_root: Path
    data_root: Path
    export_dir: Path
    inputs_dir: Path
    raw: dict[str, Any]
    max_workers: int
    gdal_cachemax_mb: int

    @property
    def bbox(self) -> dict[str, Any]:
        return self.raw["bboxes"][self.mode]

    @property
    def clean_dir(self) -> Path:
        return self.data_root / "clean"

    @property
    def raw_dir(self) -> Path:
        return self.data_root / "raw"

    def stage_dir(self, stage_name: str) -> Path:
        p = self.data_root / stage_name / self.mode
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def checkpoints_dir(self) -> Path:
        p = self.data_root / "checkpoints" / self.mode
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def logs_dir(self) -> Path:
        p = self.data_root / "logs"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def mode_export_dir(self) -> Path:
        if self.mode == "full":
            p = self.export_dir
        else:
            p = self.export_dir / "test_mandi"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def resolve_local_asset(self, rel_path: str) -> Path | None:
        candidate = (self.parent_repo_root / rel_path).resolve()
        if candidate.exists():
            return candidate
        alt = (self.repo_root / rel_path).resolve()
        if alt.exists():
            return alt
        return None


def load_context(mode: str = "test", config_path: str | Path | None = None, data_root_override: str | None = None) -> PipelineContext:
    if mode not in ("test", "full"):
        raise ValueError(f"Unsupported mode '{mode}'. Expected 'test' or 'full'.")

    repo_root = Path(__file__).resolve().parents[2]
    cfg_file = Path(config_path) if config_path else (repo_root / "config" / "settings.yaml")
    with open(cfg_file, "r", encoding="utf-8") as f:
        raw = _expand_env_vars(yaml.safe_load(f))

    parent_repo_root = (cfg_file.parent / raw["paths"].get("repo_assets_root", "../")).resolve()
    if not (parent_repo_root / "data").exists():
        # Fall back to repo_root parent
        parent_repo_root = repo_root.parent

    data_root = Path(data_root_override or os.environ.get("DATA_ROOT") or raw["paths"]["data_root"])
    export_dir = Path(os.environ.get("EXPORT_DIR") or raw["paths"]["export_dir"])
    inputs_dir = Path(os.environ.get("INPUTS_DIR") or raw["paths"]["inputs_dir"])

    for d in (data_root, data_root / "clean", data_root / "raw", data_root / "logs", export_dir):
        d.mkdir(parents=True, exist_ok=True)

    max_workers = resolve_max_workers(raw["compute"]["max_workers"])
    gdal_cache_mb = resolve_gdal_cachemax_mb(
        raw["compute"]["gdal_cachemax_mb"],
        float(raw["compute"].get("max_ram_fraction", 0.72)),
    )

    os.environ["GDAL_CACHEMAX"] = str(gdal_cache_mb)
    os.environ["GDAL_NUM_THREADS"] = "ALL_CPUS"
    os.environ["OMP_NUM_THREADS"] = str(max_workers)

    return PipelineContext(
        mode=mode,
        repo_root=repo_root,
        parent_repo_root=parent_repo_root,
        data_root=data_root,
        export_dir=export_dir,
        inputs_dir=inputs_dir,
        raw=raw,
        max_workers=max_workers,
        gdal_cachemax_mb=gdal_cache_mb,
    )


def setup_logger(name: str, logs_dir: Path | None = None) -> logging.Logger:
    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    # Ensure all child loggers under "himalens.*" emit cleanly to console and log file
    root_hl = logging.getLogger("himalens")
    if not root_hl.handlers:
        root_hl.setLevel(logging.INFO)
        sh_hl = logging.StreamHandler()
        sh_hl.setFormatter(fmt)
        root_hl.addHandler(sh_hl)
        if logs_dir is not None:
            logs_dir.mkdir(parents=True, exist_ok=True)
            fh_hl = logging.FileHandler(logs_dir / f"{name}.log", encoding="utf-8")
            fh_hl.setFormatter(fmt)
            root_hl.addHandler(fh_hl)

    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    if logs_dir is not None:
        logs_dir.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(logs_dir / f"{name}.log", encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    return logger
