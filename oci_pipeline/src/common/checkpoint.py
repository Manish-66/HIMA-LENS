from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterable, TypeVar

T = TypeVar("T")


def checkpoint_paths(checkpoints_dir: Path, task_id: str) -> tuple[Path, Path]:
    checkpoints_dir.mkdir(parents=True, exist_ok=True)
    return checkpoints_dir / f"{task_id}.done", checkpoints_dir / f"{task_id}_meta.json"


def is_task_done(checkpoints_dir: Path, task_id: str, required_outputs: Iterable[Path] = ()) -> bool:
    done_file, meta_file = checkpoint_paths(checkpoints_dir, task_id)
    if not (done_file.exists() and meta_file.exists()):
        return False
    for out_path in required_outputs:
        if not Path(out_path).exists() or Path(out_path).stat().st_size == 0:
            return False
    return True


def mark_task_done(
    checkpoints_dir: Path,
    task_id: str,
    mode: str,
    outputs: dict[str, str],
    metrics: dict[str, Any] | None = None,
) -> Path:
    done_file, meta_file = checkpoint_paths(checkpoints_dir, task_id)
    payload = {
        "task_id": task_id,
        "mode": mode,
        "completed_utc": datetime.now(timezone.utc).isoformat(),
        "outputs": outputs,
        "metrics": metrics or {},
    }
    tmp_meta = meta_file.with_suffix(".json.tmp")
    with open(tmp_meta, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, default=str)
    os.replace(tmp_meta, meta_file)

    tmp_done = done_file.with_suffix(".done.tmp")
    with open(tmp_done, "w", encoding="utf-8") as f:
        f.write(payload["completed_utc"] + "\n")
    os.replace(tmp_done, done_file)
    return meta_file


def retry_with_backoff(
    max_attempts: int = 4,
    base_delay_s: float = 2.0,
    max_delay_s: float = 60.0,
    exceptions: tuple[type[BaseException], ...] = (Exception,),
) -> Callable[[Callable[..., T]], Callable[..., T]]:
    """Exponential backoff decorator for S3/STAC/HTTP calls. Never suppresses final error silently."""
    def decorator(fn: Callable[..., T]) -> Callable[..., T]:
        @wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> T:
            delay = base_delay_s
            last_exc: BaseException | None = None
            for attempt in range(1, max_attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except exceptions as exc:
                    last_exc = exc
                    if attempt == max_attempts:
                        raise
                    sleep_s = min(delay, max_delay_s)
                    time.sleep(sleep_s)
                    delay *= 2.0
            assert last_exc is not None
            raise last_exc
        return wrapper
    return decorator
