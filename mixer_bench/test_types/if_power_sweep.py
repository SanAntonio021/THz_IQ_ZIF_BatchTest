"""Intermediate-frequency source power sweep and link P1dB estimate."""

from __future__ import annotations

import math
import csv
import time
from pathlib import Path

from ..core import analysis, engine as legacy, freq, results
from ..core.freq import outputs_for, parse_if_expression
from ..core.runner import callback
from .base import P1DB_COLS, POWER_BASE_COLS, TestType


_GAIN_INDEX = POWER_BASE_COLS.index("gain_dB")
POWER_COLS = [
    *POWER_BASE_COLS[:_GAIN_INDEX + 1],
    "loss_in_dB", "device_input_dBm", "loss_out_dB", "device_output_dBm",
    "p_in_dut_dBm", "p_out_dut_dBm", "compression_dB",
    *POWER_BASE_COLS[_GAIN_INDEX + 1:],
]


class IFPowerSweep(TestType):
    key = "if_power_sweep"
    title = "中频功率扫描"
    summary = "扫描中频源功率并估算背靠背链路输入、输出 P1dB"
    result_kind = "power_sweep"

    def default_params(self):
        return {
            "lo_mode": "ZIF", "f_tx": 200.0, "lo_offset_mhz": 160.0,
            "lo_delta_ghz": 15.0, "sideband": "AUTO", "if_expr": "2",
            "p_start": -30.0, "p_stop": -7.0, "p_step": 1.0,
            "paths": ["I-I", "Q-Q"],
        }

    def plan(self, params, common):
        mode = params.get("lo_mode", "ZIF")
        f_tx = float(params.get("f_tx", 200.0))
        if mode == "ZIF":
            f_rx = f_tx + float(params.get("lo_offset_mhz", 160.0)) / 1000.0
            offset = abs(f_rx - f_tx)
            if offset == 0 or offset * 1000 < float(common.get("sa_span_mhz", 2.0)):
                raise ValueError("零中频本振频差必须大于频谱仪 Span")
        elif mode == "HET":
            f_rx = f_tx + float(params.get("lo_delta_ghz", 15.0))
            if abs(f_rx - f_tx) < max(0.1, float(common.get("sa_span_mhz", 2.0)) / 1000):
                raise ValueError("外差本振频差小于最小频差或频谱仪 Span")
            sideband = params.get("sideband", "AUTO")
            if sideband not in ("AUTO", "USB", "LSB"):
                raise ValueError("外差功率扫描只读一个边带")
        else:
            raise ValueError("本振模式只能是 ZIF 或 HET")
        powers = freq.parse_power_points(
            params.get("p_start", -30.0), params.get("p_stop", 0.0), params.get("p_step", 1.0)
        )
        return [
            {
                "mode": mode, "f_tx": f_tx, "f_rx": f_rx, "if_list": [f_if],
                "outputs": outputs_for(mode, f_tx, f_rx, f_if, params.get("sideband", "AUTO"), "HIGH"),
                "powers": powers, "row_count": len(powers),
            }
            for f_if in parse_if_expression(params.get("if_expr", "2"))
        ]

    def _preview(self, plan, params, channels, readings):
        mode = "零中频" if plan[0]["mode"] == "ZIF" else "外差"
        points = sum(step["row_count"] for step in plan)
        intermediate = self._frequency_text([step["if_list"][0] for step in plan])
        return [
            f"{channels}，中频功率 {self._power_text(plan, params)}，每通道 {points} 点",
            f"{mode}，{self._lo_text(plan)}，中频 {intermediate}，{readings}",
        ]

    def check(self, params, common):
        checked = super().check(params, common)
        if checked.errors:
            return checked
        pmax = float(common.get("if_pmax", -7.0))
        offset = float(common.get("if_pow_offset", 0.0))
        limit = min(pmax, pmax + offset)
        points = freq.parse_power_points(
            params.get("p_start", -30.0), params.get("p_stop", 0.0), params.get("p_step", 1.0)
        )
        if any(point > limit + 1e-9 for point in points):
            checked.errors.append(
                f"中频扫描功率超过信号源实际钳位上限 {limit:g} dBm，已拒绝开跑"
            )
        return checked

    def _validate_connected(self, bench, cfg, params, plan):
        super()._validate_connected(bench, dict(cfg, p_if=plan[0]["powers"][0]), params, plan)
        for step in plan:
            for power in step["powers"]:
                if not math.isclose(bench.ifs.clamp(power), power, abs_tol=1e-9):
                    raise ValueError("中频扫描功率会触发已连接信号源限幅")

    def _execute(self, engine, cfg, params, common, plan, result_path, cb, log):
        engine.prepare(cfg)
        rows = []
        power_path = Path(result_path) / "power_sweep.csv"
        results.write_csv_exclusive(power_path, [], POWER_COLS)
        loss_in, loss_out = cfg["loss_in"], cfg["loss_out"]
        for path_index, path in enumerate(params.get("paths", ["I-I", "Q-Q"])):
            engine._check()
            if common.get("prompt_path", False):
                if not engine.all_rf_off():
                    raise RuntimeError("换线前 RF OFF 未能全部确认")
                accepted = engine.ask(
                    f"请连接 {path} 通道。中频源、发端本振和收端本振的 RF 已关闭。接好后继续。",
                )
                if not accepted:
                    engine.stop()
                    raise StopIteration
            if engine.bench is not None:
                engine.bench.path = path
            for step_index, step in enumerate(plan):
                f_if = step["if_list"][0]
                lab, f_out = step["outputs"][0]
                p_tx = cfg["drive"].tx_power(step["f_tx"])
                p_rx = cfg["drive"].rx_power(step["f_rx"])
                p_tx, p_rx = engine.set_los(step["f_tx"], step["f_rx"], p_tx, p_rx)
                p_if = engine.set_if(f_if, step["powers"][0])
                p_if_actual = engine._actual_power(engine.ifs, p_if)
                engine._wait(cfg["settle_lo"])
                for index, requested in enumerate(step["powers"], 1):
                    engine._check()
                    p_if = engine.ifs.set_power(requested)
                    engine.ifs.opc()
                    p_if_actual = engine._actual_power(engine.ifs, p_if)
                    engine._wait(cfg["settle_if"])
                    measured_f, measured_p, flags, attempts, used_span = engine._capture_peak(cfg, f_out)
                    _skip, collisions = legacy.check_flags(
                        lab, f_out, step["mode"], step["f_tx"], step["f_rx"], f_if,
                        used_span / 1e9, cfg["sa_fmin"], cfg["sa_fmax"], step["outputs"],
                    )
                    flags = list(dict.fromkeys(
                        list(filter(None, collisions.split("|"))) + flags
                    ))
                    li = loss_in(f_if)
                    lo = loss_out(measured_f if math.isfinite(measured_f) else f_out)
                    covered = math.isfinite(li) and math.isfinite(lo)
                    pin = p_if_actual - li if math.isfinite(li) else math.nan
                    pout = measured_p + lo if math.isfinite(lo) and math.isfinite(measured_p) else math.nan
                    gain = pout - pin if math.isfinite(pin) and math.isfinite(pout) else math.nan
                    if not (math.isfinite(li) and math.isfinite(lo)):
                        flags.append("LOSS_OUT_OF_RANGE")
                    if not math.isfinite(gain) and "LOSS_OUT_OF_RANGE" not in flags:
                        flags.append("NON_FINITE")
                    row = {
                        "time": time.strftime("%H:%M:%S"), "sweep_target": "IF", "path": path,
                        "mode": step["mode"], "f_tx_GHz": step["f_tx"], "f_rx_GHz": step["f_rx"],
                        "f_if_GHz": f_if, "sideband": lab,
                        "p_swept_dBm": round(p_if, 2), "p_tx_dBm": round(p_tx, 2),
                        "p_rx_dBm": round(p_rx, 2), "p_if_dBm": round(p_if, 2),
                        "p_swept_actual_dBm": round(p_if_actual, 2),
                        "p_tx_actual_dBm": round(engine._actual_power(engine.tx, p_tx), 2),
                        "p_rx_actual_dBm": round(engine._actual_power(engine.rx, p_rx), 2),
                        "p_if_actual_dBm": round(p_if_actual, 2),
                        "f_out_exp_GHz": round(f_out, 9),
                        "f_out_meas_GHz": round(measured_f, 9) if math.isfinite(measured_f) else "",
                        "p_out_meas_dBm": round(measured_p, 3) if math.isfinite(measured_p) else "",
                        "gain_dB": round(gain, 3) if math.isfinite(gain) else "",
                        "conv_loss_dB": round(-gain, 3) if math.isfinite(gain) else "",
                        "loss_in_dB": round(li, 3) if covered else "",
                        "device_input_dBm": round(pin, 3) if math.isfinite(pin) else "",
                        "p_in_dut_dBm": round(pin, 3) if math.isfinite(pin) else "",
                        "loss_out_dB": round(lo, 3) if covered else "",
                        "device_output_dBm": round(pout, 3) if math.isfinite(pout) else "",
                        "p_out_dut_dBm": round(pout, 3) if math.isfinite(pout) else "",
                        "compression_dB": "", "capture_attempts": attempts,
                        "flags": "|".join(dict.fromkeys(flags)),
                    }
                    rows.append(row)
                    with open(power_path, "a", newline="", encoding="utf-8") as stream:
                        writer = csv.DictWriter(stream, fieldnames=POWER_COLS, extrasaction="ignore", lineterminator="\n")
                        writer.writerow(row)
                        stream.flush()
                    callback(cb, "row", "power_sweep", row)
                    done = path_index * len(plan) * len(step["powers"]) + step_index * len(step["powers"]) + index
                    callback(cb, "progress", done,
                             len(params.get("paths", ["I-I", "Q-Q"])) * len(plan) * len(step["powers"]),
                             f"{path} IF={f_if:g} GHz 中频功率 {p_if:.2f} dBm")

    def _postprocess(self, cfg, params, common, plan, result_path, cb, log):
        power_path = Path(result_path) / "power_sweep.csv"
        if not power_path.exists():
            return
        rows = results.read_csv(power_path)
        grouped = {}
        for row in rows:
            key = tuple(row.get(name, "") for name in (
                "path", "mode", "f_tx_GHz", "f_rx_GHz", "f_if_GHz", "sideband",
            ))
            grouped.setdefault(key, []).append(row)
        expected = len(plan[0]["powers"]) if plan else None
        p1db_rows = analysis.power_curve_summaries(rows, expected)
        results.write_csv_exclusive(Path(result_path) / "power_sweep.rewrite", rows, POWER_COLS)
        (Path(result_path) / "power_sweep.rewrite").replace(power_path)
        results.write_csv_exclusive(Path(result_path) / "p1db_summary.csv", p1db_rows, P1DB_COLS)
        for row in p1db_rows:
            key = tuple(row[name] for name in (
                "path", "mode", "f_tx_GHz", "f_rx_GHz", "f_if_GHz", "sideband",
            ))
            callback(cb, "curve_done", "p1db", dict(row, rows=grouped[key]))

    def _summary(self, result_path, plan, params, common, status):
        rows = self._read_rows(result_path, "power_sweep.csv")
        valid = [row for row in rows if analysis.valid_row(row)]
        gains = [float(row["gain_dB"]) for row in valid]
        expected = sum(len(step["powers"]) for step in plan) * len(params.get("paths", ["I-I", "Q-Q"]))
        verdict = "仿真通过" if common.get("simulate") and status == "completed" and len(valid) == expected else (
            "PASS" if status == "completed" and len(valid) == expected else "含异常点"
        )
        if status == "error":
            verdict = "失败"
        elif status in ("stopped", "cancelled"):
            verdict = "已中止"
        return {
            "verdict": verdict, "planned": expected, "valid": len(valid),
            "abnormal": len(rows) - len(valid), "p1db_curves": len(self._read_rows(result_path, "p1db_summary.csv")),
            "min_loss_dB": min(-gain for gain in gains) if gains else "",
            "avg_loss_dB": -sum(gains) / len(gains) if gains else "",
            "max_loss_dB": max(-gain for gain in gains) if gains else "",
            "measurement_method": "中频功率扫描",
        }

    def _write_plots(self, result_path, plan, params, common):
        rows = self._read_rows(result_path, "power_sweep.csv")
        p1db = [row for row in self._read_rows(result_path, "p1db_summary.csv")
                if row["device_input_p1db_dBm"] != ""]
        results.write_curve_svg(
            Path(result_path) / "gain_vs_input_power.svg",
            rows,
            "device_input_dBm",
            "gain_dB",
            "Gain versus device input power",
            markers=[(float(row["device_input_p1db_dBm"]), float(row["small_signal_gain_dB"]) - 1)
                     for row in p1db],
        )
        results.write_curve_svg(
            Path(result_path) / "output_vs_input_power.svg",
            rows,
            "device_input_dBm",
            "device_output_dBm",
            "Device output power",
            markers=[(float(row["device_input_p1db_dBm"]), float(row["device_output_p1db_dBm"]))
                     for row in p1db],
        )
