"""LO source drive-power sweep. This type never modifies the drive table."""

from __future__ import annotations

import math
import csv
import time
from collections import defaultdict
from pathlib import Path

from ..core import analysis, engine as legacy, freq, results
from ..core.freq import outputs_for, parse_if_expression
from ..core.runner import callback
from .base import LO_DRIVE_COLS, TestType


class LODriveSweep(TestType):
    key = "lo_drive_sweep"
    title = "本振驱动功率扫描"
    summary = "记录本振驱动功率与背靠背链路损耗曲线"
    result_kind = "lo_drive_sweep"

    def default_params(self):
        return {
            "lo_mode": "ZIF", "tx_expr": "200", "lo_offset_mhz": 160.0,
            "lo_delta_ghz": 15.0, "sideband": "AUTO", "sweep_target": "TX_LO",
            "p_start": -10.0, "p_stop": 3.0, "p_step": 1.0, "p_other_dbm": 3.0,
            "f_if": 2.0, "p_if": -20.0, "paths": ["I-I", "Q-Q"],
        }

    def plan(self, params, common):
        tx_points = freq.parse_list(str(params.get("tx_expr", "200")), dedup=True)
        if not tx_points:
            raise ValueError("本振发端频点不能为空")
        mode = params.get("lo_mode", "ZIF")
        delta = (
            float(params.get("lo_offset_mhz", 160.0)) / 1000.0
            if mode == "ZIF"
            else float(params.get("lo_delta_ghz", 15.0))
        )
        if mode not in ("ZIF", "HET") or not math.isfinite(delta) or delta == 0:
            raise ValueError("本振组合模式或频差无效")
        minimum = float(common.get("sa_span_mhz", 2.0)) / 1000
        if abs(delta) < (max(0.1, minimum) if mode == "HET" else minimum):
            raise ValueError("本振频差小于最小频差或频谱仪 Span")
        sideband = params.get("sideband", "AUTO")
        if mode == "HET" and sideband not in ("AUTO", "USB", "LSB"):
            raise ValueError("外差本振驱动扫描只读一个边带")
        targets = params.get("sweep_target", "TX_LO")
        if targets not in ("TX_LO", "RX_LO", "TX_THEN_RX"):
            raise ValueError("本振扫描对象无效")
        if not math.isfinite(float(params.get("p_other_dbm", 3.0))):
            raise ValueError("另一侧固定功率必须为有限数值")
        powers = freq.parse_power_points(
            params.get("p_start", -10.0), params.get("p_stop", 3.0), params.get("p_step", 1.0)
        )
        f_if = float(params.get("f_if", 2.0))
        if not math.isfinite(f_if) or f_if <= 0:
            raise ValueError("中频频点必须为大于 0 的有限数值")
        plan = []
        for f_tx in tx_points:
            f_rx = f_tx + delta
            outputs = outputs_for(
                mode, f_tx, f_rx, f_if, sideband,
                zif_measure_mode="HIGH",
            )
            plan.append({
                "mode": mode, "f_tx": f_tx, "f_rx": f_rx, "if_list": [f_if],
                "outputs": outputs, "powers": powers,
                "row_count": len(powers) * (2 if targets == "TX_THEN_RX" else 1),
            })
        return plan

    def _preview(self, plan, params, channels, readings):
        target = {"TX_LO": "发端本振", "RX_LO": "收端本振", "TX_THEN_RX": "先发端再收端"}[
            params.get("sweep_target", "TX_LO")
        ]
        fixed = float(params.get("p_other_dbm", 3.0))
        tx = self._frequency_text([step["f_tx"] for step in plan])
        return [
            f"{target}，功率 {self._power_text(plan, params)}，另一端固定 {fixed:g} dBm",
            f"{channels}，发端 {tx}，中频 {plan[0]['if_list'][0]:.12g} GHz，{readings}",
        ]

    def check(self, params, common):
        checked = super().check(params, common)
        if checked.errors:
            return checked
        sweep_targets = (
            ("TX_LO", "RX_LO") if params.get("sweep_target") == "TX_THEN_RX"
            else (params.get("sweep_target", "TX_LO"),)
        )
        powers = freq.parse_power_points(
            params.get("p_start", -10.0), params.get("p_stop", 3.0), params.get("p_step", 1.0)
        )
        for target in sweep_targets:
            role = "tx" if target == "TX_LO" else "rx"
            pmax = float(common.get(f"{role}_pmax", 3.0))
            offset = float(common.get(f"{role}_pow_offset", 0.0))
            limit = min(pmax, pmax + offset)
            if any(power > limit + 1e-9 for power in powers):
                checked.errors.append(
                    f"{role.upper()} 本振扫描功率超过信号源实际钳位上限 {limit:g} dBm"
                )
        fixed_power = float(params.get("p_other_dbm", 3.0))
        fixed_roles = {"rx" if target == "TX_LO" else "tx" for target in sweep_targets}
        for role in fixed_roles:
            pmax = float(common.get(f"{role}_pmax", 3.0))
            offset = float(common.get(f"{role}_pow_offset", 0.0))
            if fixed_power > min(pmax, pmax + offset) + 1e-9:
                checked.errors.append(f"固定本振功率超过 {role.upper()} 信号源钳位上限")
        return checked

    def _validate_connected(self, bench, cfg, params, plan):
        targets = ("TX_LO", "RX_LO") if params.get("sweep_target") == "TX_THEN_RX" else (
            params.get("sweep_target", "TX_LO"),
        )
        for target in targets:
            source = bench.tx if target == "TX_LO" else bench.rx
            other = bench.rx if target == "TX_LO" else bench.tx
            for power in plan[0]["powers"]:
                if not math.isclose(source.clamp(power), power, abs_tol=1e-9):
                    raise ValueError("本振扫描功率会触发已连接信号源限幅")
            for fixed, power in ((other, float(params.get("p_other_dbm", 3.0))), (bench.ifs, cfg["p_if"])):
                if not math.isfinite(power) or not math.isclose(fixed.clamp(power), power, abs_tol=1e-9):
                    raise ValueError("固定功率会触发已连接信号源限幅")

    def _execute(self, engine, cfg, params, common, plan, result_path, cb, log):
        check = self.check(params, common)
        if check.errors:
            raise ValueError("; ".join(check.errors))
        engine.prepare(cfg)
        rows = []
        f_if = float(params.get("f_if", 2.0))
        p_if_request = float(params.get("p_if", -20.0))
        p_other = float(params.get("p_other_dbm", 3.0))
        sweep_targets = (
            ("TX_LO", "RX_LO") if params.get("sweep_target") == "TX_THEN_RX"
            else (params.get("sweep_target", "TX_LO"),)
        )
        curve_rows = defaultdict(list)
        total = len(plan) * len(sweep_targets) * len(params.get("paths", ["I-I", "Q-Q"])) * len(plan[0]["powers"])
        done = 0
        drive_path = Path(result_path) / "lo_drive_sweep.csv"
        results.write_csv_exclusive(drive_path, [], LO_DRIVE_COLS)

        try:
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

                for step in plan:
                    f_tx, f_rx = step["f_tx"], step["f_rx"]
                    label, f_out = step["outputs"][0]
                    for target in sweep_targets:
                        engine._check()
                        p_tx_request = p_other
                        p_rx_request = p_other
                        if target == "TX_LO":
                            p_tx_request = step["powers"][0]
                        else:
                            p_rx_request = step["powers"][0]
                        p_tx, p_rx = engine.set_los(f_tx, f_rx, p_tx_request, p_rx_request)
                        p_if = engine.set_if(f_if, p_if_request)
                        p_if_actual = engine._actual_power(engine.ifs, p_if)
                        engine._wait(cfg["settle_lo"])
                        curve_id = (target, f_tx, f_rx, path)
                        for index, requested in enumerate(step["powers"], 1):
                            engine._check()
                            if target == "TX_LO":
                                p_tx = engine.tx.set_power(requested)
                                engine.tx.opc()
                            else:
                                p_rx = engine.rx.set_power(requested)
                                engine.rx.opc()
                            source = engine.tx if target == "TX_LO" else engine.rx
                            p_swept_actual = engine._actual_power(
                                source, p_tx if target == "TX_LO" else p_rx
                            )
                            engine._wait(cfg["settle_if"])
                            measured_f, measured_p, flags, attempts, used_span = engine._capture_peak(cfg, f_out)
                            _skip, collision_flags = legacy.check_flags(
                                label, f_out, step["mode"], f_tx, f_rx, f_if,
                                used_span / 1e9, cfg["sa_fmin"], cfg["sa_fmax"], step["outputs"],
                            )
                            flags = list(dict.fromkeys(
                                list(filter(None, collision_flags.split("|"))) + flags
                            ))
                            li = cfg["loss_in"](f_if)
                            lo = cfg["loss_out"](measured_f if math.isfinite(measured_f) else f_out)
                            covered = math.isfinite(li) and math.isfinite(lo)
                            if math.isfinite(li) and math.isfinite(lo) and math.isfinite(measured_p):
                                conversion_gain = measured_p + lo - (p_if_actual - li)
                                conversion_loss = -conversion_gain
                            else:
                                conversion_loss = math.nan
                                if not (math.isfinite(li) and math.isfinite(lo)):
                                    flags.append("LOSS_OUT_OF_RANGE")
                            row = {
                                "time": time.strftime("%H:%M:%S"), "sweep_target": target,
                                "sweep_role": target,
                                "path": path, "mode": step["mode"], "f_tx_GHz": f_tx,
                                "f_rx_GHz": f_rx, "f_if_GHz": f_if, "sideband": label,
                                "p_swept_dBm": round(requested, 2),
                                "p_swept_actual_dBm": round(p_swept_actual, 2),
                                "p_tx_dBm": round(p_tx, 2),
                                "p_tx_actual_dBm": round(engine._actual_power(engine.tx, p_tx), 2),
                                "p_rx_dBm": round(p_rx, 2),
                                "p_rx_actual_dBm": round(engine._actual_power(engine.rx, p_rx), 2),
                                "p_if_dBm": round(p_if, 2), "p_if_actual_dBm": round(p_if_actual, 2),
                                "f_out_exp_GHz": round(f_out, 9),
                                "f_out_meas_GHz": round(measured_f, 9) if math.isfinite(measured_f) else "",
                                "p_out_meas_dBm": round(measured_p, 3) if math.isfinite(measured_p) else "",
                                "loss_in_dB": round(li, 3) if covered else "",
                                "loss_out_dB": round(lo, 3) if covered else "",
                                "conv_loss_dB": round(conversion_loss, 3) if math.isfinite(conversion_loss) else "",
                                "capture_attempts": attempts,
                                "flags": "|".join(dict.fromkeys(flags)),
                            }
                            rows.append(row)
                            curve_rows[curve_id].append(row)
                            with open(drive_path, "a", newline="", encoding="utf-8") as stream:
                                csv.DictWriter(stream, fieldnames=LO_DRIVE_COLS, extrasaction="ignore", lineterminator="\n").writerow(row)
                                stream.flush()
                            callback(cb, "row", "lo_drive_sweep", row)
                            done += 1
                            callback(cb, "progress", done, total, f"{target} {path} {requested:g} dBm")
        except StopIteration:
            log(f"本振驱动扫描停止，已采集 {len(rows)} 点")

        for (target, f_tx, f_rx, path), points in curve_rows.items():
            info = {
                "sweep_target": target,
                "f_tx_GHz": f_tx,
                "f_rx_GHz": f_rx,
                "path": path,
                "points": len(points),
                "valid_points": sum(
                    not row.get("flags") and row.get("conv_loss_dB") != "" for row in points
                ),
            }
            callback(cb, "curve_done", "lo_drive_sweep", info)

    def _summary(self, result_path, plan, params, common, status):
        rows = self._read_rows(result_path, "lo_drive_sweep.csv")
        valid = [
            row for row in rows
            if not row.get("flags") and row.get("conv_loss_dB") not in ("", None)
        ]
        losses = [float(row["conv_loss_dB"]) for row in valid]
        expected = (
            len(plan) * len(plan[0]["powers"]) * len(params.get("paths", ["I-I", "Q-Q"]))
            * (2 if params.get("sweep_target") == "TX_THEN_RX" else 1)
        )
        if status == "error":
            verdict = "失败"
        elif status in ("stopped", "cancelled"):
            verdict = "已中止"
        elif len(valid) != expected:
            verdict = "含异常点"
        else:
            verdict = "仿真通过" if common.get("simulate") else "完成"
        return {
            "verdict": verdict,
            "planned": expected,
            "valid": len(valid),
            "abnormal": len(rows) - len(valid),
            "min_loss_dB": min(losses) if losses else "",
            "avg_loss_dB": sum(losses) / len(losses) if losses else "",
            "max_loss_dB": max(losses) if losses else "",
            "measurement_method": "本振驱动功率扫描",
        }

    def _write_plots(self, result_path, plan, params, common):
        rows = self._read_rows(result_path, "lo_drive_sweep.csv")
        results.write_curve_svg(
            Path(result_path) / "lo_drive_loss.svg",
            rows,
            "p_swept_dBm",
            "conv_loss_dB",
            "LO drive conversion loss",
            reference_x=3.0,
        )
