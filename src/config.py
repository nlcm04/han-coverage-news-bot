"""Load and validate YAML config (coverage taxonomy + source registry)."""
from __future__ import annotations

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT / "config"


def _load(name: str) -> dict:
    path = CONFIG_DIR / name
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_coverage() -> dict:
    return _load("coverage.yaml")


def load_sources() -> dict:
    return _load("sources.yaml")


def env(key: str, default: str | None = None, required: bool = False) -> str | None:
    val = os.environ.get(key, default)
    if required and not val:
        raise SystemExit(f"[config] Missing required environment variable: {key}")
    return val
