"""Thin import of the calibrated fair-value model (model/fair_value.py, stdlib only).

Single source of truth: the app does not copy the model; the Docker image ships model/ alongside app/.
"""
from __future__ import annotations

import sys

from .config import REPO_DIR

if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from model.fair_value import (  # noqa: E402
    PARAMS as FV_PARAMS,
    expected_price_after,
    parse_clock,
    seconds_left_total,
)

__all__ = ["FV_PARAMS", "expected_price_after", "parse_clock", "seconds_left_total"]
