"""The two moves we measure. Both start from the close before the report."""


def _move(start: float | None, end: float | None) -> float | None:
    if start is None or end is None or start <= 0 or end <= 0:
        return None
    return end / start - 1


def opening_gap(entry_close: float | None, reaction_open: float | None) -> float | None:
    return _move(entry_close, reaction_open)


def close_to_close(entry_close: float | None, reaction_close: float | None) -> float | None:
    return _move(entry_close, reaction_close)


def is_up(gap: float | None) -> bool | None:
    """A gap of exactly zero is not up."""
    return None if gap is None else gap > 0
