from __future__ import annotations
import hashlib
import logging
import pandas as pd
import numpy as np
from .config import SYMBOLS


def validate(frame):
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
        raise ValueError("UTC-aware timestamps required")
    if not frame.index.is_unique or not frame.index.is_monotonic_increasing:
        raise ValueError("Duplicate/unsorted bars")
    if (frame.index.minute != 0).any() or (frame.index.second != 0).any() or (frame.index.microsecond != 0).any() or (frame.index.nanosecond != 0).any():
        raise ValueError("Expected clock-hour bar timestamps")
    if not set(("Open", "High", "Low", "Close", "Volume")) <= set(frame.columns):
        raise ValueError("Missing OHLCV")
    a = frame[["Open", "High", "Low", "Close", "Volume"]].to_numpy(float)
    if not len(a) or not np.isfinite(a).all() or (a[:, :4] <= 0).any() or (a[:, 4] <= 0).any():
        raise ValueError("Nonfinite/nonpositive OHLCV")
    if ((frame.High < frame[["Open", "Close", "Low"]].max(axis=1)) |
        (frame.Low > frame[["Open", "Close", "High"]].min(axis=1))).any():
        raise ValueError("Inconsistent OHLC")
    return frame


def frames_from_bars(bars):
    result = {}
    for s in SYMBOLS:
        df = pd.DataFrame(bars[s]).rename(columns={"t": "timestamp", "o": "Open",
            "h": "High", "l": "Low", "c": "Close", "v": "Volume"})
        if df.empty:
            raise ValueError("Missing symbol bars: " + s)
        df.index = pd.to_datetime(df.pop("timestamp"), utc=True)
        # Only full clock-hour bars 10:00..15:00 New York, weekdays.
        # Discard opening partial/extended-hours bars; no synthetic forward fill.
        ny = df.index.tz_convert("America/New_York")
        df = df[(ny.hour >= 10) & (ny.hour <= 15) & (ny.dayofweek < 5)]
        result[s] = validate(df[["Open", "High", "Low", "Close", "Volume"]])
    return result


def align(frames):
    if set(frames) != set(SYMBOLS):
        raise ValueError("Fixed universe required")
    index = frames[SYMBOLS[0]].index
    for s in SYMBOLS:
        validate(frames[s])
        if not index.equals(frames[s].index):
            raise ValueError("Missing or misaligned cross-symbol bars")
    return frames




def align_completed(frames, cutoff, max_missing_fraction=0.02):
    """Align only completed observed bars, with a bounded historical gap budget.

    The newest two observed timestamps must be present in every symbol.
    Historical gaps are not forward-filled. The live caller must still check
    signal age; this helper does not attest that an entirely absent bar exists.
    Strict align() remains unchanged for already-aligned/replayed inputs.
    """
    if set(frames) != set(SYMBOLS):
        raise ValueError("Fixed universe required")
    cutoff = pd.Timestamp(cutoff)
    if cutoff.tzinfo is None:
        raise ValueError("UTC-aware timestamps required")
    completed = {}
    for symbol in SYMBOLS:
        frame = validate(frames[symbol])
        completed[symbol] = validate(
            frame.loc[frame.index + pd.Timedelta(hours=1) <= cutoff].copy())
    union = completed[SYMBOLS[0]].index
    common = union
    for symbol in SYMBOLS[1:]:
        union = union.union(completed[symbol].index)
        common = common.intersection(completed[symbol].index)
    if not len(common):
        raise ValueError("No common completed timestamps")
    missing = {s: len(union.difference(completed[s].index)) for s in SYMBOLS}
    dropped = len(union.difference(common))
    if dropped:
        logging.getLogger(__name__).warning(
            "Completed bar alignment: observed=%d common=%d missing=%s latest=%s",
            len(union), len(common), missing, union[-1].isoformat())
    if dropped / len(union) > max_missing_fraction:
        raise ValueError("Completed cross-symbol missing-bar threshold exceeded")
    if not union[-2:].isin(common).all():
        raise ValueError("Missing recent completed cross-symbol bars")
    return align({s: completed[s].loc[common].copy() for s in SYMBOLS})


def align_research(frames, max_missing_fraction=0.05):
    """Use only observed simultaneous bars; never synthesize missing prices.

    Reject histories with material cross-symbol holes instead of silently
    making the backtest conditional on a thin or distorted IEX sample.
    """
    if set(frames) != set(SYMBOLS):
        raise ValueError("Fixed universe required")
    for symbol in SYMBOLS:
        validate(frames[symbol])
    common = frames[SYMBOLS[0]].index
    for symbol in SYMBOLS[1:]:
        common = common.intersection(frames[symbol].index, sort=False)
    if not len(common):
        raise ValueError("No common research timestamps")
    counts = {s: len(frames[s]) for s in SYMBOLS}
    if any((counts[s] - len(common)) / counts[s] > max_missing_fraction for s in SYMBOLS):
        raise ValueError("Research cross-symbol missing-bar threshold exceeded")
    # Retain original chronology. All rows are observed on the source feed.
    return align({s: frames[s].loc[common].copy() for s in SYMBOLS})

def fingerprint(frames):
    digest = hashlib.sha256()
    for s in SYMBOLS:
        digest.update(s.encode())
        digest.update(frames[s].rename_axis("timestamp").to_csv(float_format="%.10f").encode())
    return digest.hexdigest()
