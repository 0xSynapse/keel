"""Keel v3.2.0 offline and online evaluation datasets and package markers."""

from __future__ import annotations

import pathlib

EVALS_DIR = pathlib.Path(__file__).resolve().parent
DATASETS_DIR = EVALS_DIR / "datasets"
GOLDEN_V1_PATH = DATASETS_DIR / "golden_v1.json"

__all__ = [
    "DATASETS_DIR",
    "EVALS_DIR",
    "GOLDEN_V1_PATH",
]
