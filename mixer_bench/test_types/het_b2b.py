"""Heterodyne back-to-back test type."""

from pathlib import Path
import math

from ..core import analysis, results
from ..core.engine import SweepStep
from ..core.freq import heterodyne_pairs, outputs_for, parse_if_expression
from ..core.runner import callback
from .base import TestType


CURVE_STATS_COLS = [
    "f_tx_GHz", "f_rx_GHz", "path", "sideband", "loss_min_dB",
    "loss_mean_dB", "loss_max_dB", "ripple_dB", "bw_3db_GHz", "bw_3db_status",
]


class HetB2B(TestType):
    key = "het_b2b"
    title = "外差背靠背"
    summary = "测量固定收发本振频差下的外差链路损耗和曲线统计"
    result_kind = "results"

    def default_params(self):
        return {
            "lo_tx_scan": False, "lo_tx_fixed": 200.0, "lo_tx_start": 200.0,
            "lo_tx_stop": 216.0, "lo_tx_step": 1.0, "lo_delta_ghz": 15.0,
            "min_delta_ghz": 0.1, "paths": ["I-I", "Q-Q"], "if_expr": "2",
            "p_if": -20.0, "sideband": "AUTO", "judge_sideband": "BOTH",
            "measure_lo_leakage": False, "enable_limit": True, "max_loss_limit": 35.0,
        }

    def builtin_presets(self):
        return {}

    def plan(self, params, common):
        pairs = heterodyne_pairs(params)
        if abs(float(params.get("lo_delta_ghz", 15.0))) < float(common.get("sa_span_mhz", 2.0)) / 1000:
            raise ValueError("外差本振频差不能小于频谱仪 Span")
        if_list = parse_if_expression(params.get("if_expr", "2"))
        sideband = params.get("sideband", "AUTO")
        if sideband not in ("AUTO", "USB", "LSB", "BOTH"):
            raise ValueError("外差读数边带无效")
        plan = []
        for f_tx, f_rx in pairs:
            outputs = [
                point
                for f_if in if_list
                for point in outputs_for("HET", f_tx, f_rx, f_if, sideband)
            ]
            plan.append({
                "mode": "HET", "f_tx": f_tx, "f_rx": f_rx, "if_list": if_list,
                "outputs": outputs, "row_count": len(outputs),
            })
        return plan

    def _preview(self, plan, params, channels, readings):
        sideband = params.get("sideband", "AUTO")
        if sideband == "BOTH":
            judge = {"USB": "上边带", "LSB": "下边带"}.get(params.get("judge_sideband"), "两边带")
            selection = f"两边带都测，按{judge}判定"
        else:
            selection = {"AUTO": "自动选边带", "USB": "只读上边带", "LSB": "只读下边带"}[sideband]
        return [
            f"{channels}，{self._lo_text(plan, show_offset=True)}",
            f"{selection}，中频 {self._frequency_text(plan[0]['if_list'])}，{readings}",
        ]

    def check(self, params, common):
        result = super().check(params, common)
        if not result.errors and params.get("judge_sideband", "BOTH") not in ("BOTH", "USB", "LSB"):
            result.errors.append("外差判定边带无效")
        if not result.errors and params.get("judge_sideband", "BOTH") != "BOTH":
            labels = {label for step in self.plan(params, common) for label, _frequency in step["outputs"]}
            if params["judge_sideband"] not in labels:
                result.errors.append("判定边带没有包含在当前读取边带中")
        if not result.errors:
            try:
                p_if = float(params.get("p_if", -20.0))
                if not math.isfinite(p_if):
                    raise ValueError
            except (TypeError, ValueError):
                result.errors.append("中频功率必须为有限数值")
        return result

    def _execute(self, engine, cfg, params, common, plan, result_path, cb, log):
        pairs = [(step["f_tx"], step["f_rx"]) for step in plan]
        cfg.update(
            steps=[SweepStep("HET", "HET", step["f_tx"], step["f_rx"], step["if_list"], cfg["p_if"],
                             params.get("sideband", "AUTO")) for step in plan],
            do_zif=False, do_het=True, do_lo_sweep=False, use_queue=False,
            het_pairs=pairs, if_list=parse_if_expression(params.get("if_expr", "2")),
            sideband=params.get("sideband", "AUTO"),
            measure_2xlo_leakage=bool(params.get("measure_lo_leakage", False)),
            min_delta=min(float(params.get("min_delta_ghz", 0.1)), 1e9),
            sa_span_ghz=cfg["sa_span_ghz"],
        )
        engine.run_sweep(cfg, str(result_path))
        if engine.run_stats.get("reported", 0) < engine.run_stats.get("planned", 0):
            log(f"已保存 {engine.run_stats.get('reported', 0)} / {engine.run_stats.get('planned', 0)} 个计划测点")

    def _postprocess(self, cfg, params, common, plan, result_path, cb, log):
        rows = self._read_rows(result_path, "results.csv")
        f_if_varies = len(plan[0]["if_list"]) > 1 or not params.get("lo_tx_scan")
        stats = analysis.het_curve_stats(rows, f_if_varies)
        results.write_csv_exclusive(
            Path(result_path) / "curve_stats.csv",
            stats,
            CURVE_STATS_COLS,
        )
        for row in stats:
            callback(cb, "curve_done", "curve_stats", row)

    def _summary(self, result_path, plan, params, common, status):
        rows = self._read_rows(result_path, "results.csv")
        judge = params.get("judge_sideband", "BOTH")
        selected = [row for row in rows if judge == "BOTH" or row["sideband"] == judge]
        paths = params.get("paths", ["I-I", "Q-Q"])
        expected = [
            analysis.point_key({
                "task": "HET", "mode": "HET", "path": path,
                "f_tx_GHz": step["f_tx"], "f_rx_GHz": step["f_rx"], "f_if_GHz": f_if,
                "sideband": label,
            })
            for step in plan for path in paths for f_if in step["if_list"]
            for label, _ in outputs_for("HET", step["f_tx"], step["f_rx"], f_if,
                                       params.get("sideband", "AUTO"))
        ]
        summary = analysis.assess_rows(
            rows, expected, status, bool(common.get("simulate")),
            float(params.get("max_loss_limit", 35.0)), params.get("enable_limit", True),
        )
        judged = analysis.assess_rows(
            selected, [key for key in expected if judge == "BOTH" or key[-1] == judge],
            status, bool(common.get("simulate")), float(params.get("max_loss_limit", 35.0)),
            params.get("enable_limit", True),
        )
        summary.update(verdict=judged["verdict"], judge_sideband=judge,
                       over_limit_points=judged["over_limit_points"])
        summary.update({f"judged_{key}": judged[key]
                        for key in ("planned", "valid", "abnormal", "missing", "duplicate", "extra")})
        leakage = self._read_rows(result_path, "leakage.csv")
        return dict(
            summary, status=status, measurement_method="外差背靠背",
            curves=len(self._read_rows(result_path, "curve_stats.csv")),
            leakage_points=len(leakage),
            leakage_abnormal=sum(bool(row.get("flags")) for row in leakage),
        )

    def _write_plots(self, result_path, plan, params, common):
        rows = self._read_rows(result_path, "results.csv")
        x_key = "f_if_GHz" if len(plan[0]["if_list"]) > 1 or not params.get("lo_tx_scan") else "f_tx_GHz"
        results.write_curve_svg(
            Path(result_path) / "heterodyne_loss.svg",
            rows,
            x_key,
            "conv_loss_dB",
            "Heterodyne conversion loss",
        )
