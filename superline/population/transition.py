"""S2 fallback for the S3 weekly continence model."""
import numpy as np

BASE = np.array([
    [.95, .05, 0, 0, 0],
    [.18, .77, .05, 0, 0],
    [0, .21, .74, .05, 0],
    [0, 0, .21, .74, .05],
    [0, 0, 0, .19, .81],
])


def weekly_transition(level, k_recovery, adherence, rng):
    """Apply the five-level matrix to a scalar or broadcast-aligned arrays."""
    level, k_recovery, adherence = np.broadcast_arrays(np.asarray(level, dtype=np.int8), k_recovery, adherence)
    row = np.maximum(level, 0)
    lower = np.maximum(level - 1, 0)
    p_better = np.where(level > 0, BASE[row, lower], 0)
    p_better = np.minimum(.55, p_better * (0.55 + k_recovery * 3 + adherence * .5))
    upper = np.minimum(level + 1, 4)
    p_worse = np.where((level >= 0) & (level < 4), BASE[row, upper], 0)
    roll = rng.random(level.shape)
    result = np.where(roll < p_better, level - 1, np.where(roll > 1 - p_worse, level + 1, level))
    return int(result) if result.ndim == 0 else result.astype(np.int8)
