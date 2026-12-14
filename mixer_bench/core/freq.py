"""Frequency-expression parsing and test-point planning."""

from __future__ import annotations

import math

from . import engine as legacy


PATHS = ("I-I", "I-Q", "Q-I", "Q-Q")


def parse_list(expression, dedup=True, sort=False):
    return legacy.parse_list(expression, dedup=dedup, sort=sort)


def parse_if_expression(expression):
    values = parse_list(str(expression), dedup=True)
    if not values or any(not math.isfinite(value) or value <= 0 for value in values):
        raise ValueError("中频频点必须是大于 0 的有限数值")
    return values


def tx_frequencies(params):
    if params.get("lo_tx_scan"):
        start = float(params.get("lo_tx_start", 200.0))
        stop = float(params.get("lo_tx_stop", 216.0))
        step = float(params.get("lo_tx_step", 1.0))
        if legacy.lo_scan_count(start, stop, step) > legacy.LO_MAX_PAIRS:
            raise ValueError(f"本振组合数超过 {legacy.LO_MAX_PAIRS}")
        return legacy.frange(start, stop, step)
    return [float(params.get("lo_tx_fixed", 200.0))]


def zif_pairs(params):
    offset_ghz = float(params.get("lo_offset_mhz", 160.0)) / 1000.0
    if offset_ghz == 0:
        raise ValueError("零中频背靠背的本振频差不能为 0")
    return [(tx, round(tx + offset_ghz, 9)) for tx in tx_frequencies(params)]


def heterodyne_pairs(params):
    delta = float(params.get("lo_delta_ghz", 15.0))
    minimum = float(params.get("min_delta_ghz", 0.1))
    if not math.isfinite(delta) or not math.isfinite(minimum) or minimum < 0 or delta == 0 or abs(delta) < minimum:
        raise ValueError(f"外差本振频差绝对值必须不小于 {minimum:g} GHz")
    return [(tx, round(tx + delta, 9)) for tx in tx_frequencies(params)]


def outputs_for(mode, f_tx, f_rx, f_if, sideband="AUTO", zif_measure_mode="HIGH"):
    if mode == "ZIF":
        offset = abs(float(f_rx) - float(f_tx))
        if offset < 1e-12:
            return [("ZIF", float(f_if))]
        if zif_measure_mode == "HIGH":
            label = "ZIF_LSB" if f_rx > f_tx else "ZIF_USB"
            return [(label, round(float(f_if) + offset, 9))]
        return [
            ("ZIF_USB", round(abs(float(f_if) - (f_rx - f_tx)), 9)),
            ("ZIF_LSB", round(abs(float(f_if) + (f_rx - f_tx)), 9)),
        ]
    if sideband == "BOTH":
        return [("USB", abs(float(f_tx) + float(f_if) - float(f_rx))),
                ("LSB", abs(float(f_tx) - float(f_if) - float(f_rx)))]
    selected = "USB" if sideband == "AUTO" and f_rx > f_tx else sideband
    if selected == "AUTO":
        selected = "LSB"
    sign = 1 if selected == "USB" else -1
    return [(selected, abs(float(f_tx) + sign * float(f_if) - float(f_rx)))]


def check_frequency_range(frequencies, minimum, maximum, label="频率"):
    for frequency in frequencies:
        if not math.isfinite(float(frequency)) or not minimum <= frequency <= maximum:
            raise ValueError(f"{label} {frequency:g} GHz 超出范围 [{minimum:g}, {maximum:g}] GHz")


def parse_power_points(start, stop, step):
    start, stop, step = float(start), float(stop), float(step)
    if not all(math.isfinite(value) for value in (start, stop, step)) or step <= 0:
        raise ValueError("功率扫描起点、终点、步进必须为有限值且步进大于 0")
    if start > stop:
        raise ValueError("功率扫描起点不能大于终点")
    points = legacy.frange(start, stop, step)
    if any(abs(point - round(point, 2)) > 1e-9 for point in points):
        raise ValueError("信号源功率指令精度为 0.01 dB，请调整扫描功率和步进")
    if len(points) != len(set(points)):
        raise ValueError("功率扫描步进过小，出现重复测点")
    return points
