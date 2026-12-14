"""Shared type API and the bridge to verified instrument acquisition code."""

from __future__ import annotations

import math
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from ..core import analysis, engine as legacy, freq, results
from ..core.runner import RunCancelled, RunControl, callback
from ..core.tables import DriveTable, LossTable, load_loss_table


RESULT_COLS = list(legacy.TestEngine.COLS)
LEAKAGE_COLS = list(legacy.TestEngine.LEAK_COLS)
POWER_BASE_COLS = list(legacy.TestEngine.PWR_COLS)
LO_DRIVE_COLS = [
    "time", "sweep_target", "sweep_role", "path", "mode", "f_tx_GHz", "f_rx_GHz", "f_if_GHz",
    "sideband", "p_swept_dBm", "p_swept_actual_dBm", "p_tx_dBm", "p_tx_actual_dBm",
    "p_rx_dBm", "p_rx_actual_dBm", "p_if_dBm", "p_if_actual_dBm",
    "f_out_exp_GHz", "f_out_meas_GHz", "p_out_meas_dBm", "loss_in_dB",
    "loss_out_dB", "conv_loss_dB", "capture_attempts", "flags",
]
P1DB_COLS = analysis.P1DB_COLS

_SPECTRUM_REASONS = {
    "BELOW_SA_MIN": "低于频谱仪频率下限",
    "ABOVE_SA_MAX": "高于频谱仪频率上限",
    "LO_LEAK_OVERLAP": "本振泄漏重叠",
    "SIDEBAND_OVERLAP": "边带重叠",
    "IF_FEED_OVERLAP": "中频直通重叠",
}


def _ghz_range(values):
    low, high = round(min(values), 9), round(max(values), 9)
    return f"{low:.12g} GHz" if low == high else f"{low:.12g}～{high:.12g} GHz"


@dataclass
class CheckResult:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    n_points: int = 0
    est_seconds: float = 0.0
    preview_lines: list[str] = field(default_factory=list)


@dataclass
class RunResult:
    status: str
    out_dir: str = ""
    files: dict[str, str] = field(default_factory=dict)
    summary: dict = field(default_factory=dict)
    error: str = ""


def _loss_table(common, key):
    path = common.get(key, "")
    return LossTable([]) if not path else load_loss_table(path)


def engine_config(bench, params, common):
    merged = effective_common(params, common)
    drive_rows = merged.get("drive_rows") or []
    drive = DriveTable(drive_rows) if drive_rows else legacy.FixedDrive(3.0, 3.0)
    loss_in = _loss_table(merged, "loss_in_file")
    loss_out = _loss_table(merged, "loss_out_file")
    return {
        "lo_fmin": float(merged.get("lo_fmin", 195.0)),
        "lo_fmax": float(merged.get("lo_fmax", 225.0)),
        "sa_fmin": float(merged.get("sa_fmin", 0.01)),
        "sa_fmax": float(merged.get("sa_fmax", 50.0)),
        "sa_span_hz": float(merged.get("sa_span_mhz", 2.0)) * 1e6,
        "sa_rbw_hz": float(merged.get("sa_rbw_khz", 10.0)) * 1e3,
        "sa_vbw_hz": float(merged.get("sa_vbw_khz", 10.0)) * 1e3,
        "sa_ref": float(merged.get("sa_ref", 0.0)),
        "sa_atten": merged.get("sa_atten", 10.0),
        "sa_preamp": merged.get("sa_preamp", "OFF"),
        "sa_avg": float(merged.get("sa_avg", 1)),
        "sa_peak_mode": merged.get("sa_peak_mode", "PEAK"),
        "noise_thr": float(merged.get("noise_thr", -85.0)),
        "settle_lo": float(merged.get("settle_lo", 0.0)),
        "settle_if": float(merged.get("settle_if", 0.0)),
        "rf_off_end": True,
        "prompt_path": bool(merged.get("prompt_path", False)),
        "drive": drive,
        "loss_in": loss_in,
        "loss_out": loss_out,
        "p_if": float(params.get("p_if", params.get("p_start", -20.0))),
        "sideband": params.get("sideband", "AUTO"),
        "measure_image": False,
        "zif_measure_mode": params.get("zif_measure_mode", "HIGH"),
        "paths": list(params.get("paths", ["I-I", "Q-Q"])),
        "if_list": freq.parse_if_expression(params.get("if_expr", str(params.get("f_if", 2.0)))),
        "sa_span_ghz": float(merged.get("sa_span_mhz", 2.0)) / 1000.0,
        "simulate": bool(merged.get("simulate", False)),
        "dut_id": str(merged.get("dut_id", "DUT")),
        "out_root": str(merged.get("out_root", "Results")),
    }


# 开始测试时从频谱仪回读的设置：read_settings 键 → 公共设置键、名称
SA_READBACK = (
    ("span_mhz", "sa_span_mhz", "Span"), ("rbw_khz", "sa_rbw_khz", "RBW"), ("vbw_khz", "sa_vbw_khz", "VBW"),
    ("ref_dbm", "sa_ref", "参考电平"), ("atten_db", "sa_atten", "输入衰减"), ("avg", "sa_avg", "平均次数"),
)
SA_READBACK_PARAM_KEYS = {"span_mhz", "rbw_khz", "vbw_khz", "ref", "atten", "avg", "preamp"}


def read_back_sa(sa):
    """读频谱仪当前设置，返回可直接并入公共设置的字典；任一项读不到就报错，不沿用旧值。"""
    settings = sa.read_settings()
    values = {}
    for src, dst, label in SA_READBACK:
        try:
            value = float(settings.get(src))
        except (TypeError, ValueError):
            value = math.nan
        if not math.isfinite(value):
            raise RuntimeError(f"回读频谱仪设置失败：{label} 没有有效读数")
        values[dst] = value
    values["sa_avg"] = int(round(values["sa_avg"]))
    if settings.get("preamp") in ("ON", "OFF"):
        values["sa_preamp"] = settings["preamp"]
    return values


def effective_common(params, common):
    merged = dict(common)
    allowed = {
        "span_mhz", "rbw_khz", "vbw_khz", "ref", "atten", "preamp", "avg",
        "peak_mode", "noise_thr", "fmin", "fmax",
    }
    for key, value in params.get("sa", {}).items():
        if key not in allowed:
            raise ValueError(f"预设中的频谱仪参数不允许覆盖 {key}")
        if key == "fmin" and float(value) < float(common.get("sa_fmin", 0.01)):
            raise ValueError("预设频率下限超出公共频谱仪量程")
        if key == "fmax" and float(value) > float(common.get("sa_fmax", 50.0)):
            raise ValueError("预设频率上限超出公共频谱仪量程")
        merged["noise_thr" if key == "noise_thr" else f"sa_{key}"] = value
    return merged


def _snapshot(bench, params, common, plan, cfg, test_type=None):
    resolved_drive = []
    targets = ("TX_LO", "RX_LO") if params.get("sweep_target") == "TX_THEN_RX" else (
        params.get("sweep_target", "IF" if "p_start" in params else ""),
    )
    for step in plan:
        for target in targets:
            fixed_tx = cfg["drive"].tx_power(step["f_tx"])
            fixed_rx = cfg["drive"].rx_power(step["f_rx"])
            if "sweep_target" in params:
                fixed_tx = fixed_rx = float(params.get("p_other_dbm", 3.0))
            tx_powers = step["powers"] if target == "TX_LO" else [fixed_tx]
            rx_powers = step["powers"] if target == "RX_LO" else [fixed_rx]
            if_powers = step["powers"] if target == "IF" else [cfg["p_if"]]
            entry = {"f_tx_GHz": step["f_tx"], "f_rx_GHz": step["f_rx"], "sweep_target": target}
            for role, powers in (("tx", tx_powers), ("rx", rx_powers), ("if", if_powers)):
                entry[f"p_{role}_dBm"] = list(powers)
                entry[f"p_{role}_actual_dBm"] = [power - common.get(f"{role}_pow_offset", 0) for power in powers]
            resolved_drive.append(entry)
    return {
        "test_type": test_type,
        "parameters": params,
        "common": common,
        "plan": plan,
        "simulation": bool(common.get("simulate", False)),
        "instruments": bench.status(),
        "actual_loss_tables": {
            "input": cfg["loss_in"].points,
            "output": cfg["loss_out"].points,
        },
        "drive_rows": common.get("drive_rows", []),
        "resolved_drive": resolved_drive,
        "instrument_settings": {
            key: value for key, value in cfg.items()
            if key not in ("drive", "loss_in", "loss_out")
        },
    }


def _finalize(bench, params, common, test_type, out_dir, status, summary, error, log_lines):
    out_path = Path(out_dir)
    files = {}
    if out_path.exists():
        summary_payload = dict(summary, status=status, error=error)
        summary_path = out_path / "summary.json"
        results.write_json_exclusive(summary_path, summary_payload)
        files[summary_path.name] = str(summary_path)
        log_path = out_path / "run.log"
        with open(log_path, "x", encoding="utf-8", newline="\n") as stream:
            stream.write("\n".join(log_lines) + ("\n" if log_lines else ""))
        files[log_path.name] = str(log_path)
        for path in out_path.iterdir():
            if path.is_file():
                files.setdefault(path.name, str(path))
    ledger = results.append_ledger(
        common.get("out_root", "Results"),
        {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "dut_id": common.get("dut_id", "DUT"),
            "paths": ",".join(params.get("paths", [])),
            "min_loss_dB": summary.get("min_loss_dB", ""),
            "avg_loss_dB": summary.get("avg_loss_dB", ""),
            "max_loss_dB": summary.get("max_loss_dB", ""),
            "test_type": test_type.key,
            "status": status,
            "verdict": summary.get("verdict", ""),
            "acquisition_mode": "SIMULATION" if common.get("simulate") else "HARDWARE",
            "measurement_method": summary.get("measurement_method", test_type.key),
            "planned_points": summary.get("planned", ""),
            "valid_points": summary.get("valid", ""),
            "abnormal_points": summary.get("abnormal", ""),
            "leakage_points": summary.get("leakage_points", ""),
            "leakage_abnormal": summary.get("leakage_abnormal", ""),
            "drive_opt": "",
            "note": common.get("dut_note", ""),
            "out_dir": str(out_path),
        },
    )
    files[ledger.name] = str(ledger)
    return RunResult(status=status, out_dir=str(out_path), files=files, summary=summary, error=error)


class TestType:
    key = ""
    title = ""
    summary = ""
    result_kind = "results"

    def default_params(self):
        return {}

    def builtin_presets(self):
        return {}

    def plan(self, params, common):
        raise NotImplementedError

    def check(self, params, common):
        try:
            common = effective_common(params, common)
            runtime_cfg = engine_config(None, params, common)
            legacy.TestEngine._validate_measurement_settings(runtime_cfg)
            for role in ("tx", "rx", "if"):
                for suffix, default in (("pmax", 3.0), ("pow_offset", 0.0)):
                    if not math.isfinite(float(common.get(f"{role}_{suffix}", default))):
                        raise ValueError("信号源功率上限和偏置必须为有限数值")
            if runtime_cfg["sa_peak_mode"] not in ("PEAK", "FIXED"):
                raise ValueError("频谱仪测峰方式无效")
            if not math.isfinite(float(params.get("max_loss_limit", 35.0))):
                raise ValueError("损耗上限必须为有限数值")
            plan = self.plan(params, common)
            paths = params.get("paths", ["I-I", "Q-Q"])
            if not paths or any(path not in freq.PATHS for path in paths) or len(set(paths)) != len(paths):
                raise ValueError("至少选择一个有效的 I/Q 通道")
            total = sum(step.get("row_count", len(step["outputs"])) for step in plan) * len(paths)
            for step in plan:
                freq.check_frequency_range(
                    [step["f_tx"], step["f_rx"]],
                    float(common.get("lo_fmin", 195.0)),
                    float(common.get("lo_fmax", 225.0)),
                    "本振频率",
                )
                freq.check_frequency_range(
                    [point[1] for point in step["outputs"]],
                    float(common.get("sa_fmin", 0.01)),
                    float(common.get("sa_fmax", 50.0)),
                    "期望输出频率",
                )
            warnings = self._loss_warnings(plan, runtime_cfg)
            warnings.extend(self._spectrum_warnings(plan, runtime_cfg))
            drive = runtime_cfg["drive"]
            if isinstance(drive, DriveTable) and self.key != "lo_drive_sweep":
                for step in plan:
                    if not drive.covers(step["f_tx"], step["f_rx"]):
                        warnings.append("本振频率超出驱动表范围，使用端点功率")
                        break
            if common.get("sa_preset", "Keysight N90xx") != "Keysight N90xx":
                warnings.append("所选频谱仪型号尚未在实机核对读数指令，建议先单点试测确认")
            channels = "通道 " + "、".join(paths)
            readings = _ghz_range([f for step in plan for _, f in step["outputs"]])
            peak = "找峰值" if runtime_cfg["sa_peak_mode"] == "PEAK" else "固定频点"
            preview = self._preview(plan, params, channels, f"频谱仪预计读数 {readings}（{peak}）")
            seconds_per_point = float(common.get("settle_lo", 0.2)) + float(common.get("settle_if", 0.2)) + 0.1
            return CheckResult([], warnings, total, total * seconds_per_point, preview)
        except Exception as exc:
            return CheckResult([str(exc)], [], 0, 0.0, [])

    @staticmethod
    def _loss_warnings(plan, cfg):
        warnings = []
        if not cfg["loss_in"].points and not cfg["loss_out"].points:
            return ["未加载输入、输出线损表，当前按 0 dB 计算"]
        for side, table, frequencies in (
            ("输入", cfg["loss_in"], (f for step in plan for f in step["if_list"])),
            ("输出", cfg["loss_out"], (f for step in plan for _, f in step["outputs"])),
        ):
            if not table.points:
                warnings.append(f"未加载{side}线损表，该侧按 0 dB 计算")
                continue
            missing = {round(f, 9) for f in frequencies if not table.covers(f)}
            if not missing:
                continue
            if len(missing) <= 3:
                detail = "、".join(f"{f:.12g}" for f in sorted(missing)) + " GHz"
            else:
                detail = f"{len(missing)} 个频点（{_ghz_range(missing)}）"
            warnings.append(f"{side}线损表未覆盖 {detail}，可照常测试，超范围点损耗留空")
        return warnings

    @staticmethod
    def _spectrum_warnings(plan, cfg):
        affected = {}
        for step in plan:
            # 双音各读一次，合成行不另计。功率扫描每个功率和扫描方向都要读数。
            repeats = len(cfg["paths"]) * (step["row_count"] if "powers" in step else 1)
            tones = len(step["outputs"]) // len(step["if_list"])
            for i, f_if in enumerate(step["if_list"]):
                outputs = step["outputs"][i * tones:(i + 1) * tones]
                for label, frequency in outputs:
                    _, flags = legacy.check_flags(
                        label, frequency, step["mode"], step["f_tx"], step["f_rx"], f_if,
                        cfg["sa_span_ghz"], cfg["sa_fmin"], cfg["sa_fmax"], outputs,
                    )
                    if not flags:
                        continue
                    for flag in dict.fromkeys(flags.split("|")):
                        reason = _SPECTRUM_REASONS.get(flag, "其他频谱异常")
                        count, low, high = affected.get(reason, (0, frequency, frequency))
                        affected[reason] = count + repeats, min(low, frequency), max(high, frequency)
        return [
            f"{reason}，涉及 {count} 个读数点（{_ghz_range((low, high))}）"
            for reason, (count, low, high) in affected.items()
        ]

    @staticmethod
    def _lo_text(plan, *, show_offset=False):
        first = plan[0]
        if first["f_tx"] != plan[-1]["f_tx"]:
            tx = _ghz_range((first["f_tx"], plan[-1]["f_tx"]))
            text = f"发端 {tx}（{len(plan)} 点）"
        else:
            text = f"发端 {first['f_tx']:.12g} GHz，收端 {first['f_rx']:.12g} GHz"
            if not show_offset:
                return text
        delta = round(first["f_rx"] - first["f_tx"], 9)
        offset = f"{delta * 1000:+.12g} MHz" if first["mode"] == "ZIF" else f"{delta:+.12g} GHz"
        return f"{text}，频差 {offset}"

    @staticmethod
    def _frequency_text(values):
        return f"{_ghz_range(values)}（{len(values)} 点）"

    @staticmethod
    def _power_text(plan, params):
        powers = plan[0]["powers"]
        step = float(params.get("p_step", 1.0))
        return f"{powers[0]:g}～{powers[-1]:g} dBm，步进 {step:g} dB"

    def _preview(self, plan, params, channels, readings):
        raise NotImplementedError

    def run(self, bench, params, common, ctl, cb):
        return self._run(bench, params, common, ctl, cb)

    def _validate_connected(self, bench, cfg, params, plan):
        for step in plan:
            for source, power in (
                (bench.tx, cfg["drive"].tx_power(step["f_tx"])),
                (bench.rx, cfg["drive"].rx_power(step["f_rx"])),
                (bench.ifs, cfg["p_if"]),
            ):
                if not math.isfinite(power) or not math.isclose(source.clamp(power), power, abs_tol=1e-9):
                    raise ValueError("计划功率会触发已连接信号源的限幅")

    def _run(self, bench, params, common, ctl, cb):
        ctl = ctl or RunControl()
        common = dict(common)
        log_lines = []

        def log(text):
            log_lines.append(str(text))
            callback(cb, "log", str(text))

        result_dir = ""
        summary = {"planned": 0, "valid": 0, "abnormal": 0}
        status, error = "completed", ""
        try:
            if ctl.stopped:
                raise StopIteration
            if bench.tx is None:
                bench.connect()
            if any(device is None for device in (bench.tx, bench.rx, bench.ifs, bench.sa)):
                raise RuntimeError("需要连接三台信号源和一台频谱仪")
            for role, source in (("tx", bench.tx), ("rx", bench.rx), ("if", bench.ifs)):
                if source is not None:
                    common[f"{role}_pmax"] = float(getattr(source, "p_max", common.get(f"{role}_pmax", 3.0)))
                    common[f"{role}_pow_offset"] = float(
                        getattr(source, "pow_offset", common.get(f"{role}_pow_offset", 0.0))
                    )
            if not common.get("simulate"):
                sa_values = read_back_sa(bench.sa)
                common.update(sa_values)
                # 回读值优先，预设里同名的频谱仪参数不再覆盖
                params = dict(params)
                rest = {k: v for k, v in (params.get("sa") or {}).items() if k not in SA_READBACK_PARAM_KEYS}
                if rest:
                    params["sa"] = rest
                else:
                    params.pop("sa", None)
                log("已回读频谱仪当前设置：Span {sa_span_mhz:g} MHz，RBW {sa_rbw_khz:g} kHz，"
                    "VBW {sa_vbw_khz:g} kHz，参考电平 {sa_ref:g} dBm，衰减 {sa_atten:g} dB，"
                    "平均 {sa_avg} 次".format(**sa_values)
                    + (f"，前置放大 {sa_values['sa_preamp']}" if "sa_preamp" in sa_values else ""))
                callback(cb, "sa_settings", dict(sa_values))
            check = self.check(params, common)
            if check.errors:
                raise ValueError("; ".join(check.errors))
            effective = effective_common(params, common)
            plan = self.plan(params, effective)
            runtime_cfg = engine_config(bench, params, common)
            self._validate_connected(bench, runtime_cfg, params, plan)
            result_path = results.create_result_dir(
                common.get("out_root", "Results"),
                common.get("dut_id", "DUT"),
                self.key,
            )
            result_dir = str(result_path)
            snapshot = _snapshot(bench, params, common, plan, runtime_cfg, test_type=self.key)
            results.write_json_exclusive(result_path / "snapshot.json", snapshot)
            def ask(text):
                if not callable(getattr(cb, "ask", None)):
                    raise RuntimeError("启用换线提示时需要提供 ask 回调")
                if callback(cb, "ask", text):
                    return True
                if not ctl.stopped:
                    raise RunCancelled
                return False

            engine = legacy.TestEngine(
                bench.tx, bench.rx, bench.ifs, bench.sa, bench=bench.model, log=log,
                on_point=lambda row: callback(cb, "row", "results", dict(row)),
                on_leakage=lambda row: callback(cb, "row", "leakage", dict(row)),
                on_progress=lambda done, total, text: callback(cb, "progress", done, total, text),
                ask=ask,
                on_curve_done=lambda info: callback(cb, "curve_done", "results", info),
            )
            engine.stop_evt = ctl._stop_event
            engine.pause_evt = ctl._pause_event
            for source in (bench.tx, bench.rx, bench.ifs):
                source._rf_stop_evt = ctl._stop_event
            try:
                self._execute(engine, runtime_cfg, params, common, plan, result_path, cb, log)
            except RunCancelled:
                status = "cancelled"
            except StopIteration:
                status = "stopped"
            except Exception as exc:
                status, error = "error", str(exc)
                log(f"运行失败：{error}")
                log(traceback.format_exc())
            if ctl.stopped and status != "error":
                status = "stopped"
            self._postprocess(runtime_cfg, params, common, plan, result_path, cb, log)
            summary = self._summary(result_path, plan, params, common, status)
            self._write_plots(result_path, plan, params, common)
        except StopIteration:
            status = "stopped"
        except Exception as exc:
            status = "error"
            error = str(exc)
            log(f"运行失败：{error}")
            log(traceback.format_exc())
            if result_dir:
                try:
                    summary = self._summary(result_path, plan, params, common, status)
                except Exception as summary_error:
                    log(f"汇总失败：{summary_error}")
        finally:
            if any(source is not None for source in (bench.tx, bench.rx, bench.ifs)):
                try:
                    if not bench.all_rf_off():
                        raise RuntimeError("RF OFF 未能全部确认")
                except Exception as exc:
                    status = "error"
                    error = " | ".join(filter(None, (error, str(exc))))
                    log(str(exc))
                    summary.update(status=status, verdict="失败")
            for source in (bench.tx, bench.rx, bench.ifs):
                if source is not None and getattr(source, "_rf_stop_evt", None) is ctl._stop_event:
                    source._rf_stop_evt = None
            resume = getattr(bench.sa, "resume_continuous", None)
            if callable(resume):
                try:
                    resume()
                except Exception as exc:
                    log(f"频谱仪未能恢复连续扫描：{exc}")
        if result_dir:
            summary.update(status=status)
            if status == "error":
                summary["verdict"] = "失败"
            return _finalize(bench, params, common, self, result_dir, status, summary, error, log_lines)
        return RunResult(status=status, summary=summary, error=error)

    def _execute(self, engine, cfg, params, common, plan, result_path, cb, log):
        raise NotImplementedError

    def _read_rows(self, result_path, filename):
        path = Path(result_path) / filename
        return results.read_csv(path) if path.exists() else []

    def _postprocess(self, cfg, params, common, plan, result_path, cb, log):
        pass

    def _summary(self, result_path, plan, params, common, status):
        raise NotImplementedError

    def _write_plots(self, result_path, plan, params, common):
        pass
