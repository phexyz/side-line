import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

DATA = ROOT / "data"
GAME = "lal-sas-2026-11-27"


def has_game(name=GAME):
    d = DATA / name
    return (d / "kalshi_trades.json").exists() and (d / "espn.json").exists()


needs_data = pytest.mark.skipif(not has_game(), reason="recorded game data not present")
