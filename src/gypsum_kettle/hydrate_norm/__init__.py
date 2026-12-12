"""Cross-batch feature calibration, choked sentinel isolation, and zero-contribution masking."""

from gypsum_kettle.hydrate_norm.contracts import (
    AlignedChamberSample,
    AlignedShardBatch,
    CalibrationScale,
    CalibrationVersionError,
)
from gypsum_kettle.hydrate_norm.service import HydrateNormService

__all__ = [
    "AlignedChamberSample",
    "AlignedShardBatch",
    "CalibrationScale",
    "CalibrationVersionError",
    "HydrateNormService",
]
