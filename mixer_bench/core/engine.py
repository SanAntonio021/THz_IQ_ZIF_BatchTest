"""RF-safe acquisition shared by the registered back-to-back test types."""
import csv
from dataclasses import dataclass
from functools import wraps
from contextlib import ExitStack
import math
import os
import re
import threading
import time

import numpy as np

PATHS = ["I-I", "I-Q", "Q-I", "Q-Q"]
LO_MAX_PAIRS = 2000


class FixedDrive:
    """固定功率驱动（快速调试无需标定表）。"""

    def __init__(self, p_tx, p_rx):
        self.p_tx = float(p_tx)
        self.p_rx = float(p_rx)

    def tx_power(self, _f):
        return self.p_tx

    def rx_power(self, _f):
        return self.p_rx


def frange(start, stop, step):
    if step <= 0:
        return [round(float(start), 9)]
    if stop < start:
        n = int(math.floor((start - stop) / step + 1e-9)) + 1
        vals = [round(start - i * step, 9) for i in range(max(n, 1))]
        if vals[-1] > stop + 1e-9:
            vals.append(round(float(stop), 9))
        return vals
    n = int(math.floor((stop - start) / step + 1e-9)) + 1
    vals = [round(start + i * step, 9) for i in range(max(n, 1))]
    if vals[-1] < stop - 1e-9:
        vals.append(round(float(stop), 9))
    return vals


def lo_scan_count(start, stop, step) -> int:
    """按 frange 的舍入及 1e-9 容差计算升序扫描点数，不展开频点。"""
    try:
        start, stop, step = float(start), float(stop), float(step)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("本振扫描起点、终点和步进必须为有限数值") from None
    if not all(math.isfinite(value) for value in (start, stop, step)):
        raise ValueError("本振扫描起点、终点和步进必须为有限数值")
    if start > stop:
        raise ValueError("本振扫描起点不能大于终点")
    if step <= 0:
        raise ValueError("本振扫描步进必须大于 0")
    intervals = (stop - start) / step
    if not math.isfinite(intervals):
        raise ValueError("本振扫描范围或步进超出可计算范围")
    count = int(math.floor(intervals + 1e-9)) + 1
    last = round(start + (count - 1) * step, 9)
    return count + int(last < stop - 1e-9)


_FULLWIDTH = str.maketrans({
    "，": ",", "；": ",", "、": ",", ";": ",", "／": "/", "：": ":",
    "　": " ", "．": ".", "－": "-", "＋": "+", "～": "~",
})


def _tokens(text, joiners):
    """统一全角标点；去掉 joiners 两侧空格；按逗号/空白/换行切分。"""
    t = (text or "").translate(_FULLWIDTH)
    for j in joiners:
        t = re.sub(r"\s*" + re.escape(j) + r"\s*", j, t)
    return [x for x in re.split(r"[,\s]+", t) if x]


def parse_list(text, dedup=True, sort=False):
    """灵活频点解析器 → 列表(GHz)。

    支持混合格式（逗号/分号/空白/换行分隔，兼容全角标点）：
      - 离散点：198, 203, 208
      - 等步进范围（起:步进:止）：198:5:218
      - 多段不等步进：0.02:0.05:0.5, 1:0.5:6, 7:1:18
      - 按点数均匀分布（起~止/点数）：0.02~18/37
    """
    out = []
    for tok in _tokens(text, (":", "~", "/")):
        try:
            if "~" in tok and "/" in tok:
                span_part, n_part = tok.split("/", 1)
                a_s, b_s = span_part.split("~", 1)
                a, b, n = float(a_s), float(b_s), int(n_part)
                if n < 1:
                    raise ValueError
                vals = [round(float(x), 9) for x in np.linspace(a, b, n)]
                out.extend(vals)
            elif ":" in tok:
                parts = tok.split(":")
                if len(parts) != 3:
                    raise ValueError
                a, b, c = (float(x) for x in parts)
                out.extend(frange(a, c, b))
            else:
                out.append(round(float(tok), 9))
        except ValueError:
            raise ValueError(
                f"无法解析频点 “{tok}”，支持格式：198, 208 或 198:5:218（起:步进:止）或 0.02~18/50（起~止/点数）"
            ) from None
    if dedup:
        seen = set()
        uniq = []
        for x in out:
            k = round(x, 9)
            if k not in seen:
                seen.add(k)
                uniq.append(x)
        out = uniq
    if sort:
        out = sorted(out)
    return out


def outputs_for(mode, f_tx, f_rx, f_if, sideband, measure_image, zif_measure_mode="SUM"):
    """返回 [(标签, 期望收端中频输出频率 GHz)]。

    外差：TX 输出 f_tx ± f_if（单路驱动为双边带），RX 输出 |f_tx ± f_if − f_rx|。
    sideband='AUTO' 时取靠近收端本振的边带：f_rx > f_tx → USB，f_rx < f_tx → LSB。
    sideband='BOTH' 时同时测量 USB 与 LSB。

    零中频：f_rx = f_tx + δ（δ 为小偏移，收发不共参考时使用）。δ=0 时输出单音 f_IF；
    δ≠0 时发端两边带分别落在 |f_IF − δ|（ZIF_USB）和 |f_IF + δ|（ZIF_LSB），两者都测，
    功率和（ZIF_SUM）即为对 LO 相位平均后的零中频响应。
    """
    if mode == "ZIF":
        if abs(f_rx - f_tx) < 1e-12:
            return [("ZIF", f_if)]
        if zif_measure_mode == "HIGH":
            label = "ZIF_LSB" if f_rx > f_tx else "ZIF_USB"
            return [(label, f_if + abs(f_rx - f_tx))]
        return [("ZIF_USB", abs(f_tx + f_if - f_rx)), ("ZIF_LSB", abs(f_tx - f_if - f_rx))]
    if sideband == "BOTH":
        return [("USB", abs(f_tx + f_if - f_rx)), ("LSB", abs(f_tx - f_if - f_rx))]
    if sideband == "AUTO":
        s = +1 if f_rx > f_tx else -1
    else:
        s = +1 if sideband == "USB" else -1
    lab = {+1: "USB", -1: "LSB"}
    res = [(lab[s], abs(f_tx + s * f_if - f_rx))]
    if measure_image:
        res.append((lab[-s], abs(f_tx - s * f_if - f_rx)))
    return res


def rf_freq_for(label, f_tx, f_if):
    """计算对应边带的发端射频频率 f_RF (GHz)。"""
    if label in ("USB", "ZIF_USB"):
        return round(f_tx + f_if, 9)
    if label in ("LSB", "ZIF_LSB"):
        return round(f_tx - f_if, 9)
    return round(f_tx, 9)


def check_flags(label, f_out, mode, f_tx, f_rx, f_if, span_ghz, sa_fmin, sa_fmax, other_outs):
    """返回 (是否跳过, 标志字符串)。"""
    flags = []
    skip = False
    if f_out < sa_fmin:
        flags.append("BELOW_SA_MIN")
        skip = True
    if f_out > sa_fmax:
        flags.append("ABOVE_SA_MAX")
        skip = True
    d = abs(f_tx - f_rx)
    if d > 0:  # 外差，或带偏移的零中频
        if abs(f_out - d) < span_ghz:
            flags.append("LO_LEAK_OVERLAP")
        for lab2, f2 in other_outs:
            if lab2 != label and abs(f_out - f2) < span_ghz:
                flags.append("SIDEBAND_OVERLAP")
        if abs(f_out - f_if) < span_ghz:
            flags.append("IF_FEED_OVERLAP")
    return skip, "|".join(flags)


@dataclass
class SweepStep:
    """单个本振配置及其对应的中频扫描列表。"""
    task: str
    mode: str             # "ZIF" | "HET"
    f_tx: float
    f_rx: float
    if_list: list
    p_if: float
    sideband: str = "AUTO"
    measure_image: bool = False


def _rf_safe_run(method):
    """公共执行入口在异常及停止时始终关断，正常结束沿用配置。"""
    @wraps(method)
    def guarded(self, cfg, *args, **kwargs):
        failed = False
        try:
            return method(self, cfg, *args, **kwargs)
        except BaseException:
            failed = True
            raise
        finally:
            if failed or self.stop_evt.is_set() or cfg.get("rf_off_end", True):
                if not self.all_rf_off():
                    raise RuntimeError("RF OFF 未能全部确认，请检查仪器状态")
    return guarded


class TestEngine:
    """在后台线程中运行；通过回调与 GUI 交互（回调需线程安全，GUI 侧用 Qt 信号转发）。"""

    COLS = ["time", "task", "mode", "path", "f_tx_GHz", "f_rx_GHz", "p_tx_dBm", "p_tx_actual_dBm",
            "p_rx_dBm", "p_rx_actual_dBm", "f_if_GHz", "p_if_dBm", "p_if_actual_dBm", "sideband",
            "f_rf_GHz", "f_out_exp_GHz", "f_out_meas_GHz", "p_out_meas_dBm", "loss_in_dB",
            "loss_out_dB", "gain_dB", "conv_loss_dB", "measurement_method", "capture_attempts", "flags"]

    LEAK_COLS = ["time", "task", "path", "f_tx_GHz", "f_rx_GHz", "f_leak_exp_GHz",
                 "f_leak_meas_GHz", "p_leak_meas_dBm", "flags"]

    PWR_COLS = ["time", "sweep_target", "path", "mode", "f_tx_GHz", "f_rx_GHz", "f_if_GHz",
                "sideband", "p_swept_dBm", "p_tx_dBm", "p_rx_dBm", "p_if_dBm",
                "p_swept_actual_dBm", "p_tx_actual_dBm", "p_rx_actual_dBm", "p_if_actual_dBm",
                "f_out_exp_GHz", "f_out_meas_GHz", "p_out_meas_dBm", "gain_dB", "conv_loss_dB",
                "capture_attempts", "flags"]

    def __init__(self, tx, rx, ifs, sa, bench=None, log=print, on_point=None,
                 on_progress=None, ask=None, on_leakage=None, on_curve_done=None):
        self.tx, self.rx, self.ifs, self.sa = tx, rx, ifs, sa
        self.on_leakage = on_leakage or (lambda row: None)
        self.bench = bench
        self.log = log
        self.on_point = on_point or (lambda r: None)
        self.on_progress = on_progress or (lambda i, n, msg: None)
        self.on_curve_done = on_curve_done or (lambda info: None)
        self.ask = ask or (lambda msg: True)
        self.stop_evt = threading.Event()
        for source in (tx, rx, ifs):
            if source is not None:
                source._rf_stop_evt = self.stop_evt
        self.pause_evt = threading.Event()
        self.rf_lock = threading.RLock()
        self.run_stats = {"planned": 0, "reported": 0}
        self.rows = []
        self.leakage_rows = []

    # ---- 控制
    def stop(self):
        self.stop_evt.set()
        self.pause_evt.clear()

    def _wait(self, seconds):
        t_end = time.time() + seconds
        while time.time() < t_end:
            if self.stop_evt.is_set():
                return
            time.sleep(min(0.02, max(0.0, t_end - time.time())))

    def _check(self):
        while self.pause_evt.is_set() and not self.stop_evt.is_set():
            time.sleep(0.05)
        if self.stop_evt.is_set():
            raise StopIteration

    def _all_rf_off_locked(self):
        failures = []
        for sg in (self.ifs, self.tx, self.rx):
            if sg is None:
                continue
            try:
                sg.rf(False)
                verify = getattr(sg, "verify_rf_state", None)
                if verify is not None:
                    verify(False)
                else:
                    status = sg.read_status()
                    if status.get("rf_on") is not False:
                        raise RuntimeError("RF OFF 状态读回仍为 ON")
            except Exception as e:  # noqa: BLE001
                self.log(f"[{getattr(sg, 'name', '?')}] RF OFF 失败: {e}")
                failures.append(str(e))
        if failures:
            self.log("RF OFF 未能全部确认")
            return False
        self.log("三台信号源 RF OFF 已读回确认")
        return True

    def all_rf_off(self):
        with self.rf_lock:
            return self._all_rf_off_locked()

    # ---- 基本动作
    def set_los(self, f_tx, f_rx, p_tx, p_rx):
        self._check()
        with self.rf_lock:
            try:
                if self.stop_evt.is_set():
                    raise StopIteration
                p_tx = self.tx.set_power(p_tx)
                if self.stop_evt.is_set():
                    raise StopIteration
                p_rx = self.rx.set_power(p_rx)
                if self.stop_evt.is_set():
                    raise StopIteration
                self.tx.set_freq_ghz(f_tx)
                if self.stop_evt.is_set():
                    raise StopIteration
                self.rx.set_freq_ghz(f_rx)
                if self.stop_evt.is_set():
                    raise StopIteration
                self.tx.rf(True)
                if self.stop_evt.is_set():
                    raise StopIteration
                self.rx.rf(True)
                if self.stop_evt.is_set():
                    raise StopIteration
                self.tx.opc()
                self.rx.opc()
                if self.stop_evt.is_set():
                    raise StopIteration
                return p_tx, p_rx
            except StopIteration:
                self._all_rf_off_locked()
                raise

    def set_if(self, f_if, p_if):
        self._check()
        with self.rf_lock:
            try:
                if self.stop_evt.is_set():
                    raise StopIteration
                p_if = self.ifs.set_power(p_if)
                if self.stop_evt.is_set():
                    raise StopIteration
                self.ifs.set_freq_ghz(f_if)
                if self.stop_evt.is_set():
                    raise StopIteration
                self.ifs.rf(True)
                if self.stop_evt.is_set():
                    raise StopIteration
                self.ifs.opc()
                if self.stop_evt.is_set():
                    raise StopIteration
                return p_if
            except StopIteration:
                self._all_rf_off_locked()
                raise

    @staticmethod
    def _actual_power(source, displayed_power):
        actual = getattr(source, "actual_power", None)
        return float(actual(displayed_power) if actual is not None else displayed_power)

    def prepare(self, cfg):
        self._check()
        for sg in (self.tx, self.rx, self.ifs):
            if sg is not None:
                sg.mod_off()
        self.sa.configure(
            cfg["sa_ref"], cfg["sa_atten"], cfg["sa_avg"],
            vbw_hz=cfg.get("sa_vbw_hz"), preamp=cfg.get("sa_preamp"),
        )

    def _sa_measure(self, cfg, f_out, span_hz=None):
        self._check()
        result = self.sa.measure(
            f_out, cfg["sa_span_hz"] if span_hz is None else span_hz, cfg["sa_rbw_hz"],
            peak_mode=cfg.get("sa_peak_mode", "PEAK"), vbw_hz=cfg.get("sa_vbw_hz"))
        self._check()
        return result

    def _capture_peak(self, cfg, f_out):
        span = cfg["sa_span_hz"]
        attempts = 1
        xm, ym = self._sa_measure(cfg, f_out, span)
        finite = math.isfinite(xm) and math.isfinite(ym)
        off = finite and cfg.get("sa_peak_mode", "PEAK") == "PEAK" and abs(xm - f_out) * 1e9 > span * 0.4
        if finite and (off or ym < cfg["noise_thr"]):
            attempts = 2
            span = max(span * 4.0, cfg["sa_rbw_hz"] * 20.0)
            self.log(f"{f_out:g} GHz 捕峰异常，扩展 Span 至 {span / 1e6:g} MHz 后重测")
            xm, ym = self._sa_measure(cfg, f_out, span)
        flags = []
        if not (math.isfinite(xm) and math.isfinite(ym)):
            flags.append("NON_FINITE")
        else:
            if cfg.get("sa_peak_mode", "PEAK") == "PEAK" and abs(xm - f_out) * 1e9 > span * 0.4:
                flags.append("FREQ_OFF")
            if ym < cfg["noise_thr"]:
                flags.append("NEAR_FLOOR")
        return xm, ym, flags, attempts, span

    def build_steps(self, cfg):
        """Use the fully expanded steps supplied by a registered test type."""
        return cfg["steps"]

    def count_points(self, cfg):
        steps = self.build_steps(cfg)
        n_path = len(cfg["paths"])
        pts = 0
        for st in steps:
            if not st.if_list:
                continue
            n_out = len(outputs_for(st.mode, st.f_tx, st.f_rx, st.if_list[0], st.sideband,
                                    st.measure_image, cfg.get("zif_measure_mode", "SUM")))
            if st.mode == "ZIF":
                n_out = 1
            pts += n_out * len(st.if_list)
        return steps, pts * n_path

    def expected_keys(self, cfg):
        keys = []
        for path in cfg["paths"]:
            for step in self.build_steps(cfg):
                for f_if in step.if_list:
                    outs = outputs_for(step.mode, step.f_tx, step.f_rx, f_if, step.sideband,
                                       step.measure_image, cfg.get("zif_measure_mode", "SUM"))
                    labels = [label for label, _frequency in outs]
                    if step.mode == "ZIF" and len(outs) == 2:
                        labels.append("ZIF_SUM")
                    for label in labels:
                        keys.append((step.task, path, step.mode, round(step.f_tx, 9), round(step.f_rx, 9),
                                     round(f_if, 9), label))
        return keys

    @staticmethod
    def _validate_measurement_settings(cfg):
        for key in ("p_if", "sa_span_hz", "sa_rbw_hz", "sa_fmin", "sa_fmax", "noise_thr", "lo_fmin", "lo_fmax",
                    "sa_ref", "sa_avg", "settle_lo", "settle_if"):
            if not math.isfinite(float(cfg[key])):
                raise ValueError(f"参数 {key} 必须为有限数值")
        for key in ("sa_atten", "sa_vbw_hz"):
            if cfg.get(key) is not None and not math.isfinite(float(cfg[key])):
                raise ValueError(f"参数 {key} 必须为有限数值")
        if cfg["sa_span_hz"] <= 0 or cfg["sa_rbw_hz"] <= 0 or not 0 <= cfg["sa_fmin"] <= cfg["sa_fmax"]:
            raise ValueError("频谱仪范围或分辨率无效")
        if cfg["lo_fmin"] <= 0 or cfg["lo_fmax"] < cfg["lo_fmin"]:
            raise ValueError("本振工作范围无效")
        if cfg["sa_avg"] < 1 or int(cfg["sa_avg"]) != cfg["sa_avg"] or min(cfg["settle_lo"], cfg["settle_if"]) < 0:
            raise ValueError("平均次数或等待时间无效")
        if cfg.get("sa_vbw_hz") is not None and cfg["sa_vbw_hz"] <= 0:
            raise ValueError("视频带宽必须大于 0")
        if cfg.get("sa_atten") is not None and float(cfg["sa_atten"]) < 0:
            raise ValueError("频谱仪衰减不能为负")
        if str(cfg.get("sa_preamp", "OFF")).upper() not in ("ON", "OFF"):
            raise ValueError("频谱仪前置放大设置无效")

    def validate_plan(self, cfg, steps=None):
        self._validate_measurement_settings(cfg)
        steps = self.build_steps(cfg) if steps is None else steps
        if not steps or not cfg.get("paths"):
            raise ValueError("测试计划为空")
        if cfg.get("zif_measure_mode", "SUM") not in ("SUM", "HIGH"):
            raise ValueError("零中频测量方式无效")
        for step in steps:
            if not step.if_list or not math.isfinite(step.p_if):
                raise ValueError("中频频率及功率不能为空或非有限值")
            for frequency in (step.f_tx, step.f_rx):
                if not math.isfinite(frequency) or not cfg["lo_fmin"] <= frequency <= cfg["lo_fmax"]:
                    raise ValueError(f"本振频率 {frequency:g} GHz 超出配置范围")
            for f_if in step.if_list:
                if not math.isfinite(f_if) or f_if <= 0:
                    raise ValueError("中频频率必须为大于 0 的有限数值")
                for _label, frequency in outputs_for(step.mode, step.f_tx, step.f_rx, f_if, step.sideband,
                                                     step.measure_image, cfg.get("zif_measure_mode", "SUM")):
                    if not math.isfinite(frequency) or not cfg["sa_fmin"] <= frequency <= cfg["sa_fmax"]:
                        raise ValueError(f"期望输出 {frequency:g} GHz 超出频谱仪配置范围")
            for source, power in ((self.tx, cfg["drive"].tx_power(step.f_tx)),
                                  (self.rx, cfg["drive"].rx_power(step.f_rx)), (self.ifs, step.p_if)):
                if not math.isfinite(power):
                    raise ValueError("驱动或中频功率必须为有限数值")
                if source is not None and power > source.clamp(power) + 1e-9:
                    raise ValueError("驱动或中频功率超过已连接信号源上限")
        keys = self.expected_keys(cfg)
        if len(set(keys)) != len(keys):
            raise ValueError("测试计划包含重复测点")


    # ---- 主扫描
    @_rf_safe_run
    def run_sweep(self, cfg, out_dir):
        drive = cfg["drive"]
        loss_in, loss_out = cfg["loss_in"], cfg["loss_out"]
        steps, total = self.count_points(cfg)
        paths = cfg["paths"]
        self.rows = []
        self.leakage_rows = []
        self.validate_plan(cfg, steps)
        os.makedirs(out_dir, exist_ok=True)
        csv_path = os.path.join(out_dir, "results.csv")
        leakage_path = os.path.join(out_dir, "leakage.csv")
        span_ghz = cfg["sa_span_hz"] / 1e9
        idx = 0
        if_ip = getattr(self.ifs, "ip", "中频源")
        sa_ip = getattr(self.sa, "ip", "频谱仪")
        self.prepare(cfg)
        self.run_stats = {"planned": total, "reported": 0}
        with ExitStack() as stack:
            fh = stack.enter_context(open(csv_path, "x", newline="", encoding="utf-8-sig"))
            wr = csv.DictWriter(fh, fieldnames=self.COLS, lineterminator="\n")
            wr.writeheader()
            leak_wr = None
            if cfg.get("measure_2xlo_leakage"):
                leak_fh = stack.enter_context(open(leakage_path, "x", newline="", encoding="utf-8-sig"))
                leak_wr = csv.DictWriter(leak_fh, fieldnames=self.LEAK_COLS, lineterminator="\n")
                leak_wr.writeheader()
            measured_leaks = set()
            try:
                for path in paths:
                    self._check()
                    if cfg["prompt_path"] and path != cfg.get("preconnected_path"):
                        if not self.all_rf_off():
                            raise RuntimeError("换线前 RF OFF 未能全部确认")
                        self._check()
                        tx_p, rx_p = path.split("-")
                        ok = self.ask(
                            f"请连接 {path} 路：\n\n"
                            f"  中频源 ({if_ip}) → 发端 {tx_p} 中频输入（发端另一路接 50Ω 负载）\n"
                            f"  收端 {rx_p} 中频输出 → 频谱仪 ({sa_ip})（收端另一路接 50Ω 负载）\n\n"
                            f"已关闭中频源、发端 LO 和收端 LO 的 RF。接好后点 OK 继续，Cancel 结束测试。")
                        if not ok:
                            self.stop()
                            raise StopIteration
                    if self.bench is not None:
                        self.bench.path = path
                    last_lo = None
                    for st in steps:
                        self._check()
                        curve_start = len(self.rows)
                        p_tx_req = drive.tx_power(st.f_tx)
                        p_rx_req = drive.rx_power(st.f_rx)
                        lo_key = (st.f_tx, st.f_rx, round(p_tx_req, 3), round(p_rx_req, 3))
                        if lo_key != last_lo:
                            p_tx, p_rx = self.set_los(st.f_tx, st.f_rx, p_tx_req, p_rx_req)
                            last_lo = lo_key
                            self.log(f"[{path}][{st.task}] {st.mode} TX LO {st.f_tx:g} GHz @ {p_tx:.2f} dBm, "
                                     f"RX LO {st.f_rx:g} GHz @ {p_rx:.2f} dBm")
                            self._wait(cfg["settle_lo"])
                        leak_key = (path, st.f_tx, st.f_rx)
                        if leak_wr is not None and leak_key not in measured_leaks:
                            self._check()
                            with self.rf_lock:
                                self._check()
                                self.ifs.rf(False)
                                self.ifs.verify_rf_state(False)
                            self._wait(cfg["settle_if"])
                            self._check()
                            f_leak = abs(st.f_tx - st.f_rx)
                            flags = ""
                            if f_leak < cfg["sa_fmin"]:
                                flags = "BELOW_SA_MIN"
                                xm = ym = float("nan")
                            elif f_leak > cfg["sa_fmax"]:
                                flags = "ABOVE_SA_MAX"
                                xm = ym = float("nan")
                            else:
                                xm, ym, leak_flags, _attempts, _span = self._capture_peak(cfg, f_leak)
                                flags = "|".join(leak_flags)
                            leak_row = dict(
                                time=time.strftime("%H:%M:%S"), task=st.task, path=path,
                                f_tx_GHz=st.f_tx, f_rx_GHz=st.f_rx,
                                f_leak_exp_GHz=round(f_leak, 9),
                                f_leak_meas_GHz=round(xm, 9) if math.isfinite(xm) else "",
                                p_leak_meas_dBm=round(ym, 2) if math.isfinite(ym) else "",
                                flags=flags,
                            )
                            leak_wr.writerow(leak_row)
                            self.leakage_rows.append(leak_row)
                            leak_fh.flush()
                            self.on_leakage(leak_row)
                            measured_leaks.add(leak_key)
                            self._check()
                        for f_if in st.if_list:
                            self._check()
                            p_if = self.set_if(f_if, st.p_if)
                            p_if_actual = self._actual_power(self.ifs, p_if)
                            self._wait(cfg["settle_if"])
                            outs = outputs_for(st.mode, st.f_tx, st.f_rx, f_if, st.sideband,
                                               st.measure_image, cfg.get("zif_measure_mode", "SUM"))
                            tone_out = []
                            row = None
                            for lab, f_out in outs:
                                self._check()
                                skip, flags = check_flags(lab, f_out, st.mode, st.f_tx, st.f_rx, f_if, span_ghz,
                                                          cfg["sa_fmin"], cfg["sa_fmax"], outs)
                                li = loss_in(f_if)
                                attempts = 1
                                if skip:
                                    xm = ym = float("nan")
                                else:
                                    xm, ym, capture_flags, attempts, used_span = self._capture_peak(cfg, f_out)
                                    _skip, collision_flags = check_flags(lab, f_out, st.mode, st.f_tx, st.f_rx, f_if,
                                                                         used_span / 1e9, cfg["sa_fmin"], cfg["sa_fmax"], outs)
                                    flag_list = list(filter(None, collision_flags.split("|"))) + capture_flags
                                    flags = "|".join(dict.fromkeys(flag_list))
                                lo = loss_out(xm if math.isfinite(xm) else f_out)
                                covered = math.isfinite(li) and math.isfinite(lo)
                                if not covered:
                                    flags = "|".join(filter(None, (flags, "LOSS_OUT_OF_RANGE")))
                                g = (ym + lo) - (p_if_actual - li)
                                row = dict(
                                    time=time.strftime("%H:%M:%S"), task=st.task, mode=st.mode, path=path,
                                    f_tx_GHz=st.f_tx, f_rx_GHz=st.f_rx, p_tx_dBm=round(p_tx, 2),
                                    p_tx_actual_dBm=round(self._actual_power(self.tx, p_tx), 2),
                                    p_rx_dBm=round(p_rx, 2), p_rx_actual_dBm=round(self._actual_power(self.rx, p_rx), 2),
                                    f_if_GHz=f_if, p_if_dBm=round(p_if, 2), p_if_actual_dBm=round(p_if_actual, 2),
                                    sideband=lab, f_rf_GHz=rf_freq_for(lab, st.f_tx, f_if),
                                    f_out_exp_GHz=round(f_out, 9),
                                    f_out_meas_GHz=round(xm, 9) if xm == xm else "",
                                    p_out_meas_dBm=round(ym, 2) if ym == ym else "",
                                    loss_in_dB=round(li, 2) if covered else "",
                                    loss_out_dB=round(lo, 2) if covered else "",
                                    gain_dB=round(g, 2) if math.isfinite(g) else "",
                                    conv_loss_dB=round(-g, 2) if math.isfinite(g) else "",
                                    measurement_method=("HETERODYNE_SINGLE_TONE" if st.mode != "ZIF" else
                                                        "COINCIDENT_TONE" if len(outs) == 1 and abs(st.f_rx - st.f_tx) < 1e-12 else
                                                        "HIGH_SINGLE_TONE" if cfg.get("zif_measure_mode") == "HIGH" else "TWO_TONE_COMPONENT"),
                                    capture_attempts=attempts, flags=flags,
                                )
                                wr.writerow(row)
                                self.rows.append(dict(row))
                                fh.flush()
                                self.on_point(row)
                                tone_out.append((ym + lo, flags, math.isfinite(ym), covered))
                                if st.mode != "ZIF" or len(outs) == 1:
                                    idx += 1
                                    self.run_stats["reported"] += 1
                                    self.on_progress(idx, total,
                                                     f"{path} {st.task} {st.f_tx:g}/{st.f_rx:g} IF {f_if:g} GHz")
                            if st.mode == "ZIF" and len(outs) == 2 and row is not None:
                                tone_flags = []
                                for _power, tone_flag, is_finite, _covered in tone_out:
                                    if tone_flag:
                                        tone_flags.extend(tone_flag.split("|"))
                                    if not is_finite:
                                        tone_flags.append("TONE_MISSING")
                                tone_flags = list(dict.fromkeys(tone_flags))
                                sum_row = dict(
                                    row, sideband="ZIF_SUM", f_rf_GHz=st.f_tx, f_out_exp_GHz=f_if,
                                    f_out_meas_GHz="", p_out_meas_dBm="", loss_out_dB="",
                                    measurement_method="TWO_TONE_SUM",
                                    flags="|".join(tone_flags),
                                )
                                if all(is_valid and covered for _value, _flags, is_valid, covered in tone_out):
                                    p_sum = 10 * math.log10(sum(10 ** (item[0] / 10) for item in tone_out))
                                    g_sum = p_sum - (p_if_actual - li)
                                    sum_row["gain_dB"] = round(g_sum, 2)
                                    sum_row["conv_loss_dB"] = round(-g_sum, 2)
                                else:
                                    sum_row["gain_dB"], sum_row["conv_loss_dB"] = "", ""
                                    if "LOSS_OUT_OF_RANGE" in tone_flags:
                                        sum_row["loss_in_dB"] = ""
                                wr.writerow(sum_row)
                                self.rows.append(dict(sum_row))
                                fh.flush()
                                self.on_point(sum_row)
                                idx += 1
                                self.run_stats["reported"] += 1
                                self.on_progress(idx, total,
                                                 f"{path} {st.task} {st.f_tx:g}/{st.f_rx:g} IF {f_if:g} GHz")
                            fh.flush()
                        if st.mode == "ZIF":
                            primary = [row for row in self.rows[curve_start:]
                                       if row["measurement_method"] != "TWO_TONE_COMPONENT"]
                            self.on_curve_done({
                                "task": st.task, "path": path, "mode": st.mode,
                                "f_tx_GHz": st.f_tx, "f_rx_GHz": st.f_rx,
                                "points": len(primary),
                                "valid_points": sum(not row["flags"] and row["conv_loss_dB"] != ""
                                                    for row in primary),
                            })
                self.log(f"扫描完成，共 {idx} 点 → {csv_path}")
            except StopIteration:
                self.log(f"测试被停止（已完成 {idx}/{total} 点），数据已保存 → {csv_path}")
        return csv_path




