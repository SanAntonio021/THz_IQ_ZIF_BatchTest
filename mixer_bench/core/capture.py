"""Capture flags and output-frequency collision checks."""

import math

from .engine import check_flags


def capture_flags(expected_frequency, measured_frequency, power_dbm, noise_threshold, peak_mode="PEAK", span_hz=2e6):
    flags = []
    if not all(map(math.isfinite, (expected_frequency, measured_frequency, power_dbm))):
        return ["NON_FINITE"]
    if peak_mode == "PEAK" and abs(measured_frequency - expected_frequency) * 1e9 > span_hz * 0.4:
        flags.append("FREQ_OFF")
    if power_dbm < noise_threshold:
        flags.append("NEAR_FLOOR")
    return flags


__all__ = ["capture_flags", "check_flags"]
