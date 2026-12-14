"""Four registered mixer test types."""

from collections import OrderedDict

from .het_b2b import HetB2B
from .if_power_sweep import IFPowerSweep
from .lo_drive_sweep import LODriveSweep
from .zif_b2b import ZIFB2B

TEST_TYPES = OrderedDict(
    (test_type.key, test_type())
    for test_type in (ZIFB2B, HetB2B, IFPowerSweep, LODriveSweep)
)

__all__ = ["TEST_TYPES", "ZIFB2B", "HetB2B", "IFPowerSweep", "LODriveSweep"]
