"""Parallel PAPER-only experiment for ATLAS.

The production/baseline engine is reused unchanged, while every persistent file
and the dashboard payload are isolated from the baseline profile.
"""

from pathlib import Path

import atlas_runner as engine


engine.STATE_FILE = Path("state_test.json")
engine.STATUS_FILE = Path("STATUS_TEST.md")
engine.EVENTS_FILE = Path("events_test.jsonl")
engine.DASHBOARD_STATE_FILE = Path("dashboard/test_state.json")

# Faster experimental profile for the 72-hour PAPER A/B test.
engine.INTERVAL = 60
engine.BREAKOUT_LOOKBACK = 20
engine.ADX_MIN = 15.0
engine.ATR_PCT_MIN = 0.7


if __name__ == "__main__":
    engine.main()

