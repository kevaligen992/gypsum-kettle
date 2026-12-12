"""Multi-chamber raw gypsum probe intake, empty-slot padding mask, and window slicing."""

from gypsum_kettle.stucco_feeder.contracts import (
    ChamberShard,
    FeederWindowError,
    KettleProbeReading,
    WindowSliceResult,
)
from gypsum_kettle.stucco_feeder.service import StuccoFeederService

__all__ = [
    "ChamberShard",
    "FeederWindowError",
    "KettleProbeReading",
    "StuccoFeederService",
    "WindowSliceResult",
]
