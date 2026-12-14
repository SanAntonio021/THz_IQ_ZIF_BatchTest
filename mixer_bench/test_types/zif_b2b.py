"""Zero-IF back-to-back test type."""

import math
from pathlib import Path

from ..core import analysis, results
from ..core.engine import SweepStep
from ..core.freq import outputs_for, parse_if_expression, zif_pairs
from ..core.results import write_curve_svg
from .base import TestType
from ..core.runner import callback


IQ_BASE_COLS = [
    "task", "f_tx_GHz", "f_rx_GHz", "f_if_GHz", "II_loss_dB", "QQ_loss_dB",
    "signed_diff_dB", "abs_diff_dB",
]
IQ_FOUR_PATH_COLS = [
    "four_path_mean_loss_dB", "closure_error_dB", "tx_iq_diff_dB", "rx_iq_diff_dB",
]


class ZIFB2B(TestType):
    key = "zif_b2b"
    title = "零中频背靠背"
    summary = "测量零中频背靠背链路损耗、I/Q 差值和本振差频泄漏"
    result_kind = "results"

    def default_params(self):
        return {
            "lo_tx_scan": False, "lo_tx_fixed": 200.0, "lo_tx_start": 200.0,
            "lo_tx_stop": 216.0, "lo_tx_step": 1.0, "lo_offset_mhz": 160.0,
            "lo_offset_max_mhz": 500.0, "paths": ["I-I", "Q-Q"],
            "if_expr": "0.16,2", "p_if": -20.0, "zif_measure_mode": "HIGH",
            "measure_2xlo_leakage": False, "enable_limit": True, "max_loss_limit": 35.0,
        }

    def builtin_presets(self):
        return {
            "220G IQ 混频器 200 段": dict(self.default_params(), lo_tx_fixed=200.0),
            "216 段": dict(self.default_params(), lo_tx_fixed=216.0),
        }

    def plan(self, params, common):
        mode = params.get("zif_measure_mode", "HIGH")
        if mode not in ("HIGH", "SUM"):
            raise ValueError("零中频测量方式只能是 HIGH 或 SUM")
        offset = abs(float(params.get("lo_offset_mhz", 160.0)))
        span = float(common.get("sa_span_mhz", 2.0))
        max_offset = float(params.get("lo_offset_max_mhz", 500.0))
        if not math.isfinite(max_offset) or not span <= offset <= max_offset:
            raise ValueError("本振频差绝对值必须不小于频谱仪扫宽且不大于最大频差")
        if_list = parse_if_expression(params.get("if_expr", "2"))
        if mode == "SUM" and any(abs(f_if - offset / 1000) < 1e-9 for f_if in if_list):
            raise ValueError("双音功率和模式下，中频等于本振频差时有一路输出落在直流")
        return [
            {
                "mode": "ZIF", "f_tx": f_tx, "f_rx": f_rx, "if_list": if_list,
                "outputs": [
                    point for f_if in if_list
                    for point in outputs_for("ZIF", f_tx, f_rx, f_if, zif_measure_mode=mode)
                ],
                "row_count": len(if_list),
            }
            for f_tx, f_rx in zif_pairs(params)
        ]

    def _preview(self, plan, params, channels, readings):
        leakage = "，同时测 2×LO 泄漏" if params.get("measure_2xlo_leakage") else ""
        return [
            f"{channels}，{self._lo_text(plan)}",
            f"中频 {self._frequency_text(plan[0]['if_list'])}，{readings}{leakage}",
        ]

    def _execute(self, engine, cfg, params, common, plan, result_path, cb, log):
        pairs = [(step["f_tx"], step["f_rx"]) for step in plan]
        cfg.update(
            steps=[SweepStep("ZIF", "ZIF", step["f_tx"], step["f_rx"], step["if_list"], cfg["p_if"])
                   for step in plan],
            do_zif=True, do_het=False, do_lo_sweep=False, use_queue=False,
            zif_pairs=pairs, zif_list=[pair[0] for pair in pairs],
            if_list=parse_if_expression(params.get("if_expr", "2")),
            zif_measure_mode=params.get("zif_measure_mode", "HIGH"),
            measure_2xlo_leakage=bool(params.get("measure_2xlo_leakage", False)),
            enable_limit=bool(params.get("enable_limit", True)),
            max_loss_limit=float(params.get("max_loss_limit", 35.0)),
            sa_span_ghz=cfg["sa_span_ghz"],
        )
        engine.run_sweep(cfg, str(result_path))
        if engine.run_stats.get("reported", 0) < engine.run_stats.get("planned", 0):
            log(f"已保存 {engine.run_stats.get('reported', 0)} / {engine.run_stats.get('planned', 0)} 个计划测点")

    def _postprocess(self, cfg, params, common, plan, result_path, cb, log):
        rows = self._read_rows(result_path, "results.csv")
        paths = list(params.get("paths", ["I-I", "Q-Q"]))
        if "I-I" in paths and "Q-Q" in paths:
            output = Path(result_path) / "iq_balance.csv"
            balance_rows = [row for row in rows if row.get("measurement_method") != "TWO_TONE_COMPONENT"]
            iq_rows = analysis.iq_balance_rows(balance_rows, paths)
            columns = IQ_BASE_COLS + (IQ_FOUR_PATH_COLS if set(paths) == {"I-I", "I-Q", "Q-I", "Q-Q"} else [])
            normalized = [{key: row.get(key, "") for key in columns} for row in iq_rows]
            results.write_csv_exclusive(output, normalized, columns)
            for row in normalized:
                callback(cb, "row", "iq_balance", row)

    def _summary(self, result_path, plan, params, common, status):
        rows = self._read_rows(result_path, "results.csv")
        primary = [row for row in rows if row["measurement_method"] != "TWO_TONE_COMPONENT"]
        paths = params.get("paths", ["I-I", "Q-Q"])
        mode = params.get("zif_measure_mode", "HIGH")
        expected = [
            analysis.point_key({
                "task": "ZIF", "mode": "ZIF", "path": path,
                "f_tx_GHz": step["f_tx"], "f_rx_GHz": step["f_rx"], "f_if_GHz": f_if,
                "sideband": "ZIF_SUM" if mode == "SUM" else outputs_for(
                    "ZIF", step["f_tx"], step["f_rx"], f_if,
                )[0][0],
            })
            for step in plan for path in paths for f_if in step["if_list"]
        ]
        summary = analysis.assess_rows(
            primary, expected, status, bool(common.get("simulate")),
            float(params.get("max_loss_limit", 35.0)), params.get("enable_limit", True),
        )
        leakage = self._read_rows(result_path, "leakage.csv")
        return dict(
            summary, status=status,
            measurement_method="高输出单音背靠背" if mode == "HIGH" else "双音功率和背靠背",
            leakage_points=len(leakage),
            leakage_abnormal=sum(bool(row.get("flags")) for row in leakage),
        )

    def _write_plots(self, result_path, plan, params, common):
        rows = self._read_rows(result_path, "results.csv")
        write_curve_svg(
            Path(result_path) / "conversion_loss.svg",
            [row for row in rows if row["measurement_method"] != "TWO_TONE_COMPONENT"], "f_if_GHz", "conv_loss_dB",
            "Zero-IF conversion loss",
        )
        balance_path = Path(result_path) / "iq_balance.csv"
        if balance_path.exists():
            balance = results.read_csv(balance_path)
            write_curve_svg(
                Path(result_path) / "iq_difference.svg", balance, "f_if_GHz", "signed_diff_dB",
                "I-I minus Q-Q",
            )
