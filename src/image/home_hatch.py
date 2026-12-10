"""Color checks for the egg grid and its detail panel."""

import numpy as np


def _channels(crop: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    if crop.ndim != 3 or crop.shape[2] != 3 or min(crop.shape[:2]) < 6 or crop.dtype != np.uint8:
        return None
    blue, green, red = crop.astype(np.int16).transpose(2, 0, 1)
    return blue, green, red


def _paper(blue: np.ndarray, green: np.ndarray, red: np.ndarray) -> np.ndarray:
    return (
        (blue >= 140)
        & (red <= 247)
        & (red - blue >= -7)
        & (red - blue <= 35)
        & (green - blue >= -7)
        & (green - blue <= 30)
    )


def _pastel_color(blue: np.ndarray, green: np.ndarray, red: np.ndarray) -> np.ndarray:
    return (blue - red > 9) | (blue - green > 12) | (green - red > 18)


def egg_corner_clear(crop: np.ndarray) -> bool:
    """Confirm the grid cell's upper-right corner shows its neutral paper backing."""
    channels = _channels(crop)
    return bool(channels is not None and _paper(*channels).mean() >= 0.78 and _pastel_color(*channels).mean() <= 0.01)


def egg_selection_visible(crop: np.ndarray) -> bool:
    """Check for the gold selection glow just above the egg's center."""
    channels = _channels(crop)
    if channels is None:
        return False
    blue, green, red = channels
    glow = (red >= 225) & (green >= 210) & (red - blue >= 35) & (green - blue >= 24)
    row_coverage = glow.mean(axis=1)
    return bool(glow.mean() >= 0.16 and row_coverage.max() >= 0.78 and (row_coverage >= 0.60).mean() >= 0.12)


def egg_trait_rows(crop: np.ndarray) -> list[tuple[int, int]] | None:
    """Return colored badge spans in the detail panel, or None for an ambiguous crop."""
    channels = _channels(crop)
    if channels is None:
        return None
    color = _pastel_color(*channels)
    if color.mean() <= 0.01:
        return [] if _paper(*channels).mean() >= 0.72 else None

    # Each rounded badge has a broad colored center. Leave room for its tapered ends.
    broad = color.mean(axis=1) >= 0.28
    edges = np.flatnonzero(np.diff(np.pad(broad, 1)))
    rows = [(int(top), int(bottom)) for top, bottom in edges.reshape(-1, 2)]
    height, width = color.shape
    extra = max(2, round(width * 0.07))
    uncovered = color.copy()
    for top, bottom in rows:
        if top == 0 or bottom == height or not width * 0.13 <= bottom - top <= width * 0.60:
            return None
        uncovered[max(0, top - extra) : min(height, bottom + extra)] = False
    return rows if rows and uncovered.mean() <= 0.015 else None
