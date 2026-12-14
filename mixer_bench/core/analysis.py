"""Result assessment, I/Q comparison, curve statistics and P1dB analysis."""

from __future__ import annotations

import math
from collections import defaultdict


P1DB_COLS = [
    "path", "mode", "f_tx_GHz", "f_rx_GHz", "f_if_GHz", "sideband",
    "small_signal_gain_dB", "device_input_p1db_dBm", "device_output_p1db_dBm",
    "source_setting_p1db_dBm", "g0_dB", "ip1db_dut_dBm", "op1db_dut_dBm",
    "ip1db_sg_display_dBm", "status",
]


def valid_row(row):
    try:
        return (
            not row.get("flags")
            and math.isfinite(float(row["gain_dB"]))
            and math.isfinite(float(row["conv_loss_dB"]))
        )
    except (KeyError, TypeError, ValueError):
        return False


def point_key(row):
    return (
        row["task"], row["path"], row["mode"], round(float(row["f_tx_GHz"]), 9),
        round(float(row["f_rx_GHz"]), 9), round(float(row["f_if_GHz"]), 9), row["sideband"],
    )


def loss_out_of_range_count(rows) -> int:
    """Count unique measurement points flagged for out-of-range cable loss."""
    points = set()
    for index, row in enumerate(rows or []):
        if not isinstance(row, dict):
            continue
        flags = str(row.get("flags") or "")
        if "LOSS_OUT_OF_RANGE" not in (flag.strip() for flag in flags.split("|")):
            continue
        if row.get("measurement_method") == "TWO_TONE_COMPONENT":
            continue

        try:
            if any(key in row for key in ("sweep_target", "sweep_role", "p_swept_dBm")):
                target = row.get("sweep_target") or row.get("sweep_role", "")
                identity = (
                    "power_sweep" if target == "IF" else "lo_drive_sweep",
                    row["path"], row["mode"],
                    round(float(row["f_tx_GHz"]), 9),
                    round(float(row["f_rx_GHz"]), 9),
                    round(float(row["f_if_GHz"]), 9),
                    row["sideband"], target,
                    round(float(row["p_swept_dBm"]), 2),
                )
            else:
                identity = ("results", *point_key(row))
        except (KeyError, TypeError, ValueError):
            # Incomplete rows remain countable, but cannot safely be deduplicated.
            identity = ("incomplete", index)
        points.add(identity)
    return len(points)


def assess_rows(rows, expected_keys, status="completed", simulate=False, limit=35.0, enable_limit=True):
    expected = set(expected_keys)
    by_key = defaultdict(list)
    for row in rows:
        by_key[point_key(row)].append(row)
    missing = len(expected - by_key.keys())
    extra = len(by_key.keys() - expected)
    duplicates = sum(len(values) - 1 for values in by_key.values() if len(values) > 1)
    good = [row for row in rows if valid_row(row)]
    losses = [float(row["conv_loss_dB"]) for row in good]
    over_limit = sum(loss > limit for loss in losses) if enable_limit else 0

    if status == "error":
        verdict = "失败"
    elif status in ("stopped", "cancelled"):
        verdict = "已中止"
    elif over_limit:
        verdict = "FAIL"
    elif not expected or missing or extra or duplicates or status != "completed":
        verdict = "不完整"
    elif len(good) != len(rows):
        verdict = "含异常点"
    elif enable_limit and good:
        verdict = "PASS" if max(float(row["conv_loss_dB"]) for row in good) <= limit else "FAIL"
    else:
        verdict = "完成"
    if simulate:
        verdict = {"PASS": "仿真通过", "FAIL": "仿真超限"}.get(verdict, "仿真-" + verdict)
    return {
        "verdict": verdict,
        "planned": len(expected),
        "valid": len(good),
        "missing": missing,
        "abnormal": len(rows) - len(good),
        "duplicate": duplicates,
        "extra": extra,
        "over_limit_points": over_limit,
        "min_loss_dB": min(losses, default=""),
        "avg_loss_dB": sum(losses) / len(losses) if losses else "",
        "max_loss_dB": max(losses, default=""),
    }


def iq_balance_rows(rows, paths):
    two_tone_keys = set()
    for row in rows:
        if row.get("sideband") == "ZIF_SUM" or row.get("measurement_method") == "TWO_TONE_SUM":
            two_tone_keys.add((
                row.get("task", ""), row.get("f_tx_GHz", ""), row.get("f_rx_GHz", ""),
                row.get("f_if_GHz", ""),
            ))

    grouped = defaultdict(dict)
    for row in rows:
        try:
            key = (
                row.get("task", ""),
                row.get("f_tx_GHz", ""),
                row.get("f_rx_GHz", ""),
                row.get("f_if_GHz", ""),
            )
            loss = float(row["conv_loss_dB"])
        except (KeyError, TypeError, ValueError):
            continue
        if row.get("flags") or not math.isfinite(loss):
            continue
        if key in two_tone_keys and row.get("sideband") != "ZIF_SUM":
            continue
        if row.get("sideband") == "ZIF_SUM" or row.get("measurement_method") == "TWO_TONE_SUM":
            grouped[key][row.get("path")] = loss
            continue
        grouped[key][row.get("path")] = loss

    result = []
    for key, values in grouped.items():
        record = {
            "task": key[0],
            "f_tx_GHz": key[1],
            "f_rx_GHz": key[2],
            "f_if_GHz": key[3],
            "II_loss_dB": values.get("I-I", ""),
            "QQ_loss_dB": values.get("Q-Q", ""),
            "signed_diff_dB": "",
            "abs_diff_dB": "",
        }
        if "I-I" in values and "Q-Q" in values:
            difference = values["I-I"] - values["Q-Q"]
            record["signed_diff_dB"] = round(difference, 3)
            record["abs_diff_dB"] = round(abs(difference), 3)
        if set(paths) == {"I-I", "I-Q", "Q-I", "Q-Q"} and all(
            path in values for path in paths
        ):
            record["four_path_mean_loss_dB"] = round(
                sum(values[path] for path in paths) / 4, 3
            )
            record["closure_error_dB"] = round(
                values["I-I"] + values["Q-Q"] - values["I-Q"] - values["Q-I"], 3
            )
            record["tx_iq_diff_dB"] = round(
                (values["I-I"] + values["I-Q"] - values["Q-I"] - values["Q-Q"]) / 2, 3
            )
            record["rx_iq_diff_dB"] = round(
                (values["I-I"] + values["Q-I"] - values["I-Q"] - values["Q-Q"]) / 2, 3
            )
        result.append(record)
    return result


def het_curve_stats(rows, f_if_varies):
    groups = defaultdict(list)
    for row in rows:
        if row.get("mode") != "HET":
            continue
        try:
            x = float(row["f_if_GHz"] if f_if_varies else row["f_tx_GHz"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            loss = float(row["conv_loss_dB"])
        except (KeyError, TypeError, ValueError):
            loss = math.nan
        if not math.isfinite(x):
            continue
        pair = (row.get("f_tx_GHz"), row.get("f_rx_GHz")) if f_if_varies else ()
        groups[(pair, row.get("path"), row.get("sideband"))].append(
            (x, loss, bool(row.get("flags")) or not math.isfinite(loss))
        )

    result = []
    for (pair, path, sideband), points in groups.items():
        points.sort(key=lambda point: point[0])
        valid = [point for point in points if not point[2] and math.isfinite(point[1])]
        if not valid:
            continue
        best = min(point[1] for point in valid)
        threshold = best + 3.0
        peak_indexes = [
            index for index, point in enumerate(points)
            if not point[2] and point[1] == best
        ]
        bands = []
        for peak_index in peak_indexes:
            left_x = right_x = points[peak_index][0]
            status = "完整"
            index = peak_index
            while index > 0:
                current = points[index]
                previous = points[index - 1]
                if previous[2]:
                    status = "含缺口"
                    break
                if previous[1] > threshold:
                    left_x = _crossing_frequency(previous, current, threshold)
                    break
                index -= 1
                left_x = previous[0]
            else:
                if points[index][1] < threshold:
                    status = "范围受限"

            index = peak_index
            while index + 1 < len(points):
                current = points[index]
                following = points[index + 1]
                if following[2]:
                    status = "含缺口"
                    break
                if following[1] > threshold:
                    right_x = _crossing_frequency(current, following, threshold)
                    break
                index += 1
                right_x = following[0]
            else:
                if points[index][1] < threshold and status == "完整":
                    status = "范围受限"

            bands.append((right_x - left_x, status))
        bandwidth, bandwidth_status = max(bands, key=lambda band: band[0])
        result.append(
            {
                "f_tx_GHz": pair[0] if pair else "",
                "f_rx_GHz": pair[1] if pair else "",
                "path": path,
                "sideband": sideband,
                "loss_min_dB": round(min(point[1] for point in valid), 3),
                "loss_mean_dB": round(sum(point[1] for point in valid) / len(valid), 3),
                "loss_max_dB": round(max(point[1] for point in valid), 3),
                "ripple_dB": round(max(point[1] for point in valid) - min(point[1] for point in valid), 3),
                "bw_3db_GHz": round(bandwidth, 6),
                "bw_3db_status": bandwidth_status,
            }
        )
    return result


def _crossing_frequency(left, right, threshold):
    if right[1] == left[1]:
        return (left[0] + right[0]) / 2
    fraction = (threshold - left[1]) / (right[1] - left[1])
    return left[0] + fraction * (right[0] - left[0])


def estimate_p1db(rows, expected_points=None):
    """Estimate link input/output P1dB using valid, adjacent device-plane points.

    expected_points: planned point count of this curve; a shorter curve (stopped run)
    cannot claim "no compression within range".
    """
    ordered = []
    for index, row in enumerate(rows):
        try:
            pin = float(row["device_input_dBm"])
            gain = float(row["gain_dB"])
        except (KeyError, TypeError, ValueError):
            ordered.append((index, None, None, False))
            continue
        good = not row.get("flags") and math.isfinite(pin) and math.isfinite(gain)
        ordered.append((index, pin, gain, good))

    valid = [point for point in ordered if point[3]]
    invalid = {
        "status": "小信号参考无效",
        "small_signal_gain_dB": "",
        "device_input_p1db_dBm": "",
        "device_output_p1db_dBm": "",
        "source_setting_p1db_dBm": "",
    }
    if len(valid) < 3:
        return invalid

    valid.sort(key=lambda point: point[1])
    reference = valid[:3]
    if (
        any(reference[index + 1][0] != reference[index][0] + 1 for index in range(2))
        or max(item[2] for item in reference) - min(item[2] for item in reference) > 0.2
    ):
        return invalid

    gain0 = sum(item[2] for item in reference) / 3
    target_gain = gain0 - 1.0
    for left, right in zip(ordered, ordered[1:]):
        if not left[3] or not right[3] or right[0] != left[0] + 1:
            continue
        if left[2] >= target_gain >= right[2]:
            fraction = (
                (target_gain - left[2]) / (right[2] - left[2])
                if right[2] != left[2]
                else 1.0
            )
            pin = left[1] + fraction * (right[1] - left[1])
            row = rows[right[0]]
            requested = float(row.get("p_swept_dBm", 0))
            actual = float(row.get("p_swept_actual_dBm", requested))
            return {
                "status": "已压缩",
                "small_signal_gain_dB": round(gain0, 3),
                "device_input_p1db_dBm": round(pin, 3),
                "device_output_p1db_dBm": round(pin + target_gain, 3),
                "source_setting_p1db_dBm": round(
                    pin + float(row.get("loss_in_dB", 0)) + requested - actual, 3
                ),
            }
    reference_end = reference[-1][0]
    crossed = any(
        point[3] and point[2] <= target_gain and point[0] > reference_end
        for point in ordered
    )
    # 参考点之后有无效点，或曲线没测满计划点数，都不能断言“范围内未压缩”
    incomplete = any(not point[3] for point in ordered if point[0] > reference_end) or (
        expected_points is not None and len(ordered) < int(expected_points)
    )
    return {
        "status": "数据不足" if crossed or incomplete else "范围内未压缩",
        "small_signal_gain_dB": round(gain0, 3),
        "device_input_p1db_dBm": "",
        "device_output_p1db_dBm": "",
        "source_setting_p1db_dBm": "",
    }


def power_curve_summaries(rows, expected_points=None):
    """Populate compression and summarize each acquired IF power curve."""
    groups = defaultdict(list)
    keys = ("path", "mode", "f_tx_GHz", "f_rx_GHz", "f_if_GHz", "sideband")
    for row in rows:
        row["compression_dB"] = ""
        groups[tuple(row.get(key, "") for key in keys)].append(row)
    summaries = []
    for values, curve in groups.items():
        estimate = estimate_p1db(curve, expected_points)
        gain0 = estimate["small_signal_gain_dB"]
        if gain0 != "":
            for row in curve:
                if valid_row(row):
                    row["compression_dB"] = round(float(gain0) - float(row["gain_dB"]), 3)
        summaries.append(dict(
            zip(keys, values), **estimate,
            g0_dB=gain0,
            ip1db_dut_dBm=estimate["device_input_p1db_dBm"],
            op1db_dut_dBm=estimate["device_output_p1db_dBm"],
            ip1db_sg_display_dBm=estimate["source_setting_p1db_dBm"],
        ))
    return summaries
