"""Shared on-disk stop state for the dashboard, worker, and CLI."""

from pathlib import Path


def pause_path(kill_flag: Path) -> Path:
    return kill_flag.with_suffix(kill_flag.suffix + ".paused")


def stopped(kill_flag: Path) -> bool:
    return kill_flag.exists() or pause_path(kill_flag).exists()
