"""Exclusive result files, snapshots, summaries, ledger and loss recalculation."""

from __future__ import annotations

import csv
from collections import defaultdict
from contextlib import ExitStack
from html import escape
import json
import math
import os
import re
import threading
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from .analysis import P1DB_COLS, power_curve_summaries
from .tables import LossTable, load_loss_table


PRIMARY_RESULT_FILES = ("results.csv", "power_sweep.csv", "lo_drive_sweep.csv")

_LEDGER_LOCK = threading.RLock()
_LEDGER_NAME = "mixer_bench_ledger.csv"
_LEDGER_FIELDS = [
    "time", "dut_id", "paths", "min_loss_dB", "avg_loss_dB", "max_loss_dB",
    "verdict", "acquisition_mode", "test_type", "measurement_method",
    "planned_points", "valid_points", "abnormal_points", "leakage_points",
    "leakage_abnormal", "drive_opt", "note", "out_dir", "status",
]


def create_result_dir(root, dut_id, test_type, when=None):
    root_path = Path(root)
    root_path.mkdir(parents=True, exist_ok=True)
    stamp = (when or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")[:-3]
    safe_dut = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(dut_id or "DUT")).strip("._") or "DUT"
    safe_type = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(test_type or "test")).strip("._") or "test"
    base = f"{stamp}_{safe_dut}_{safe_type}"
    suffix = 0
    while True:
        path = root_path / (base if suffix == 0 else f"{base}_{suffix}")
        try:
            path.mkdir()
            return path
        except FileExistsError:
            suffix += 1


def _json_safe(value):
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "points"):
        return _json_safe(value.points)
    if hasattr(value, "rows"):
        return _json_safe(value.rows)
    if hasattr(value, "__dict__") and not isinstance(value, type):
        return _json_safe(vars(value))
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


def write_json_exclusive(path, value):
    with open(path, "x", encoding="utf-8", newline="\n") as stream:
        json.dump(_json_safe(value), stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def write_csv_exclusive(path, rows, fieldnames):
    with open(path, "x", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def append_ledger(out_root, row):
    root = Path(out_root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / _LEDGER_NAME
    with _LEDGER_LOCK:
        exists = path.exists()
        if exists:
            with open(path, newline="", encoding="utf-8-sig") as stream:
                reader = csv.DictReader(stream)
                columns = reader.fieldnames or []
                old_rows = list(reader) if columns != _LEDGER_FIELDS else None
            if old_rows is not None:
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8-sig", newline="", dir=root,
                    prefix=_LEDGER_NAME + ".", suffix=".tmp", delete=False,
                ) as stream:
                    temporary = Path(stream.name)
                    writer = csv.DictWriter(stream, fieldnames=_LEDGER_FIELDS, extrasaction="ignore", lineterminator="\n")
                    writer.writeheader()
                    writer.writerows(old_rows)
                try:
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
        with open(path, "a", newline="", encoding="utf-8-sig") as stream:
            writer = csv.DictWriter(stream, fieldnames=_LEDGER_FIELDS, extrasaction="ignore", lineterminator="\n")
            if not exists:
                writer.writeheader()
            writer.writerow({key: row.get(key, "") for key in _LEDGER_FIELDS})
            stream.flush()
            os.fsync(stream.fileno())
    return path


def read_ledger(out_root):
    path = Path(out_root) / _LEDGER_NAME
    return read_csv(path) if path.exists() else []


def _number(row, key):
    value = row.get(key, "")
    if value in ("", None):
        return math.nan
    try:
        number = float(value)
    except (TypeError, ValueError):
        return math.nan
    return number if math.isfinite(number) else math.nan


def _sum_key(row):
    return (
        row.get("task", ""), row.get("path", ""),
        *(_number(row, key) for key in ("f_tx_GHz", "f_rx_GHz", "f_if_GHz")),
    )


def find_primary_csv(run_dir) -> Path:
    directory = Path(run_dir)
    matches = [directory / name for name in PRIMARY_RESULT_FILES if (directory / name).is_file()]
    if not matches:
        raise FileNotFoundError(f"目录中未找到主结果文件：{directory}")
    if len(matches) > 1:
        names = "、".join(path.name for path in matches)
        raise ValueError(f"目录同时包含多种结果文件（{names}），请改选单次测试目录")
    return matches[0]


def recalc_losses(run_dir, loss_in_file, loss_out_file):
    directory = Path(run_dir)
    source = find_primary_csv(directory)
    # 未加载的线损文件按 0 dB 处理，与测试时空线损表的口径一致
    loss_in, loss_out = (
        load_loss_table(path) if path else LossTable([]) for path in (loss_in_file, loss_out_file)
    )
    output = source.with_name(source.stem + "_recalc.csv")
    p1db_output = directory / "p1db_summary_recalc.csv"
    is_power = source.name == "power_sweep.csv"
    for path in ([output, p1db_output] if is_power else [output]):
        if path.exists():
            raise FileExistsError(path)
    rows = read_csv(source)
    if not rows:
        raise ValueError("结果文件没有数据行")
    updated, components = [], {}
    for original in rows:
        row = dict(original)
        updated.append(row)
        if row.get("sideband") == "ZIF_SUM":
            continue
        output_frequency = _number(row, "f_out_meas_GHz")
        if not math.isfinite(output_frequency):
            output_frequency = _number(row, "f_out_exp_GHz")
        li, lo = loss_in(_number(row, "f_if_GHz")), loss_out(output_frequency)
        covered = math.isfinite(li) and math.isfinite(lo)
        row["loss_in_dB"] = round(li, 3) if covered else ""
        row["loss_out_dB"] = round(lo, 3) if covered else ""
        input_power = _number(row, "p_if_actual_dBm")
        if not math.isfinite(input_power):
            input_power = _number(row, "p_if_dBm")
        if is_power:
            input_power = _number(row, "p_swept_actual_dBm")
            if not math.isfinite(input_power):
                input_power = _number(row, "p_swept_dBm")
        measured = _number(row, "p_out_meas_dBm")
        pin, pout = input_power - li, measured + lo
        gain = pout - pin if covered else math.nan
        row["gain_dB"] = round(gain, 3) if math.isfinite(gain) else ""
        row["conv_loss_dB"] = round(-gain, 3) if math.isfinite(gain) else ""
        if is_power:
            row["device_input_dBm"] = round(pin, 3) if math.isfinite(pin) else ""
            row["device_output_dBm"] = round(pout, 3) if math.isfinite(pout) else ""
            row["p_in_dut_dBm"] = row["device_input_dBm"]
            row["p_out_dut_dBm"] = row["device_output_dBm"]
        flags = [flag for flag in str(row.get("flags", "")).split("|") if flag != "LOSS_OUT_OF_RANGE" and flag]
        if not covered:
            flags.append("LOSS_OUT_OF_RANGE")
        row["flags"] = "|".join(dict.fromkeys(flags))
        if row.get("measurement_method") == "TWO_TONE_COMPONENT":
            components.setdefault(_sum_key(row), []).append(row)
    for row in updated:
        if row.get("sideband") != "ZIF_SUM":
            continue
        tones = components.get(_sum_key(row), [])
        li = loss_in(_number(row, "f_if_GHz"))
        input_power = _number(row, "p_if_actual_dBm")
        if not math.isfinite(input_power):
            input_power = _number(row, "p_if_dBm")
        powers, flags = [], []
        covered = math.isfinite(li)
        for tone in tones:
            flags.extend(filter(None, tone.get("flags", "").split("|")))
            measured = _number(tone, "p_out_meas_dBm")
            output_loss = _number(tone, "loss_out_dB")
            if "LOSS_OUT_OF_RANGE" in tone.get("flags", ""):
                covered = False
            if math.isfinite(measured) and math.isfinite(output_loss):
                powers.append(measured + output_loss)
            elif not math.isfinite(measured):
                flags.append("TONE_MISSING")
        if len(tones) != 2:
            flags.append("TONE_MISSING")
        if not covered:
            flags.append("LOSS_OUT_OF_RANGE")
        if len(powers) == 2 and len(tones) == 2 and covered and math.isfinite(input_power):
            peak = max(powers)
            summed = peak + 10 * math.log10(sum(10 ** ((power - peak) / 10) for power in powers))
            gain = summed - (input_power - li)
            row["gain_dB"], row["conv_loss_dB"] = round(gain, 3), round(-gain, 3)
        else:
            row["gain_dB"] = row["conv_loss_dB"] = ""
        row["loss_in_dB"] = round(li, 3) if covered else ""
        row["loss_out_dB"] = ""
        row["flags"] = "|".join(dict.fromkeys(flags))
    expected = None
    snapshot = directory / "snapshot.json"
    if is_power and snapshot.exists():
        try:
            plan = json.loads(snapshot.read_text(encoding="utf-8")).get("plan") or []
            expected = len(plan[0]["powers"]) if plan else None
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            expected = None
    p1db_rows = power_curve_summaries(updated, expected) if is_power else []
    columns = list(rows[0])
    for row in updated:
        for key in row:
            if key not in columns:
                columns.append(key)
    outputs = [(output, updated, columns)]
    if is_power:
        outputs.append((p1db_output, p1db_rows, P1DB_COLS))
    created = []
    try:
        with ExitStack() as stack:
            for path, data, fields in outputs:
                stream = stack.enter_context(open(path, "x", newline="", encoding="utf-8-sig"))
                created.append(path)
                writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
                writer.writeheader()
                writer.writerows(data)
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return output


def write_curve_svg(path, rows, x_key, y_key, title, reference_x=None, markers=()):
    groups = defaultdict(list)
    group_keys = ["path", "mode", "sideband", "sweep_target", "f_tx_GHz", "f_rx_GHz", "f_if_GHz"]
    if x_key == "f_tx_GHz":
        group_keys.remove("f_tx_GHz")
        group_keys.remove("f_rx_GHz")
    elif x_key == "f_if_GHz":
        group_keys.remove("f_if_GHz")
    for row in rows:
        key = tuple(row.get(name, "") for name in group_keys)
        groups[key].append((_number(row, x_key), _number(row, y_key), bool(row.get("flags"))))
    points = [point for curve in groups.values() for point in curve
              if math.isfinite(point[0]) and math.isfinite(point[1])]
    width, height, margin = 960, 560, 65
    xmin = min((point[0] for point in points), default=0)
    xmax = max((point[0] for point in points), default=1)
    ymin = min((point[1] for point in points), default=0)
    ymax = max((point[1] for point in points), default=1)
    if reference_x is not None:
        xmin, xmax = min(xmin, reference_x), max(xmax, reference_x)
    if xmin == xmax:
        xmin, xmax = xmin - 0.5, xmax + 0.5
    if ymin == ymax:
        ymin, ymax = ymin - 1, ymax + 1

    def position(x, y):
        return (margin + (x - xmin) / (xmax - xmin) * (width - 2 * margin),
                height - margin - (y - ymin) / (ymax - ymin) * (height - 2 * margin))

    elements = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}">',
        '<rect width="100%" height="100%" fill="white"/>',
        f'<text x="{margin}" y="27" font-size="18">{escape(title)}</text>',
        f'<path d="M {margin} {margin} V {height-margin} H {width-margin}" fill="none" stroke="#555"/>',
        f'<text x="{margin}" y="{height-15}">{escape(x_key)} ({xmin:g} to {xmax:g})</text>',
        f'<text x="{margin}" y="49">{escape(y_key)} ({ymin:g} to {ymax:g})</text>',
    ]
    colors = ("#1769aa", "#ce6512", "#2f855a", "#8052ab")
    for index, (key, curve) in enumerate(groups.items()):
        color = colors[index % len(colors)]
        coordinates = []
        for x, y, flagged in sorted(curve, key=lambda point: point[0]):
            if not math.isfinite(x) or not math.isfinite(y) or flagged:
                if coordinates:
                    elements.append(f'<polyline points="{" ".join(coordinates)}" fill="none" stroke="{color}" stroke-width="2"/>')
                    coordinates = []
                if math.isfinite(x) and math.isfinite(y):
                    px, py = position(x, y)
                    elements.append(f'<path d="M {px-4},{py-4} l 8,8 m -8,0 l 8,-8" stroke="red"/>')
                continue
            px, py = position(x, y)
            coordinates.append(f"{px:.1f},{py:.1f}")
            elements.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="2.5" fill="{color}"/>')
        if coordinates:
            elements.append(f'<polyline points="{" ".join(coordinates)}" fill="none" stroke="{color}" stroke-width="2"/>')
        label = " / ".join(str(value) for value in key if value != "")
        elements.append(f'<text x="{width-margin-280}" y="{46 + index * 15}" fill="{color}" font-size="11">{escape(label)}</text>')
    if reference_x is not None:
        px, _ = position(reference_x, ymin)
        elements.append(f'<path d="M {px},{margin} V {height-margin}" stroke="#777" stroke-dasharray="6,4"/>')
        elements.append(f'<text x="{px+4}" y="{height-margin-8}">{reference_x:+g} dBm</text>')
    for x, y in markers:
        if math.isfinite(x) and math.isfinite(y):
            px, py = position(x, y)
            elements.append(f'<circle cx="{px}" cy="{py}" r="6" stroke="red" fill="none"/>')
            elements.append(f'<text x="{px+8}" y="{py-5}" font-size="12">P1dB</text>')
    elements.append("</svg>\n")
    with open(path, "x", encoding="utf-8", newline="\n") as stream:
        stream.write("".join(elements))
