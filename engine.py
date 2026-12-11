"""测试引擎：灵活频率规划、驱动功率表、多模式背靠背 IQ 扫描、功率/P1dB 扫描、LO 驱动自动标定与统计。"""
import csv
from bisect import bisect_left, bisect_right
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


# --------------------------------------------------------------------------- 表格/插值
class InterpTable:
    """频率(GHz) → 值 的线性插值表，超出范围取端点值。"""

    def __init__(self, f=None, v=None):
        self.f = np.asarray(f if f is not None else [], float)
        self.v = np.asarray(v if v is not None else [], float)

    def __call__(self, f):
        if self.f.size == 0:
            return 0.0
        order = np.argsort(self.f)
        return float(np.interp(f, self.f[order], self.v[order]))

    @staticmethod
    def load_csv(path):
        f, v = [], []
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.reader(fh):
                try:
                    frequency, loss = float(row[0]), float(row[1])
                except (ValueError, IndexError):
                    continue
                if not (math.isfinite(frequency) and math.isfinite(loss)):
                    continue
                f.append(frequency)
                v.append(loss)
        return InterpTable(f, v)


class DriveTable:
    """LO 驱动功率表：每个 THz 本振频点对应 TX/RX 信号源功率(dBm)。"""

    def __init__(self, rows):
        points = []
        for row in rows:
            if len(row) >= 4:
                points.append((float(row[0]), float(row[1]), float(row[2]), float(row[3])))
            else:
                points.append((float(row[0]), float(row[1]), float(row[0]), float(row[2])))
        points.sort(key=lambda row: row[0])
        self.f_tx = np.array([row[0] for row in points], float)
        self.tx = np.array([row[1] for row in points], float)
        rx_points = sorted(points, key=lambda row: row[2])
        self.f_rx = np.array([row[2] for row in rx_points], float)
        self.rx = np.array([row[3] for row in rx_points], float)
        # Compatibility for callers that inspect the historic shared frequency axis.
        self.f = self.f_tx

    def tx_power(self, f):
        return float(np.interp(f, self.f, self.tx)) if self.f.size else -20.0

    def rx_power(self, f):
        return float(np.interp(f, self.f_rx, self.rx)) if self.f_rx.size else -20.0


class FixedDrive:
    """固定功率驱动（快速调试无需标定表）。"""

    def __init__(self, p_tx, p_rx):
        self.p_tx = float(p_tx)
        self.p_rx = float(p_rx)

    def tx_power(self, _f):
        return self.p_tx

    def rx_power(self, _f):
        return self.p_rx


def merge_drive_rows(old_rows, new_rows, target) -> list[tuple[float, float, float, float]]:
    """分别合并收发频率轴，优化端的新采样在 1e-6 GHz 容差内替换旧采样。"""
    if target not in ("BOTH", "TX_ONLY", "RX_ONLY"):
        raise ValueError("驱动优化对象无效")
    try:
        old_rows = [tuple(float(value) for value in row) for row in old_rows]
        new_rows = [tuple(float(value) for value in row) for row in new_rows]
    except (TypeError, ValueError, OverflowError):
        raise ValueError("驱动表频率和功率必须为有限数值") from None
    if any(len(row) != 4 or not all(math.isfinite(value) for value in row)
           for row in old_rows + new_rows):
        raise ValueError("驱动表每行须包含发端频率、发端功率、收端频率、收端功率四个有限数值")

    def merge_axis(column, optimized):
        points = {row[column]: row[column + 1] for row in old_rows}
        updates = {row[column]: row[column + 1] for row in new_rows} if optimized or not old_rows else {}
        frequencies = sorted(updates)
        for frequency in list(points):
            left = bisect_left(frequencies, frequency - 1e-6)
            right = bisect_right(frequencies, frequency + 1e-6)
            if left < right:
                del points[frequency]
        points.update(updates)
        return sorted(points.items())

    tx_points = merge_axis(0, target in ("BOTH", "TX_ONLY"))
    rx_points = merge_axis(2, target in ("BOTH", "RX_ONLY"))
    # 两轴分别插值，行内配对不参与计算。重复较短轴末点以保留全部原始采样。
    return [(*tx_points[min(index, len(tx_points) - 1)],
             *rx_points[min(index, len(rx_points) - 1)])
            for index in range(max(len(tx_points), len(rx_points)))]


# --------------------------------------------------------------------------- 频率规划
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


def build_lo_pairs(spec) -> list[tuple[float, float]]:
    """生成固定频差的本振计划，并校验组数、频差及工作频率范围。"""
    def number(key, label, default):
        try:
            value = float(spec.get(key, default))
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"{label}必须为有限数值") from None
        if not math.isfinite(value):
            raise ValueError(f"{label}必须为有限数值")
        return value

    offset = number("lo_offset_mhz", "本振频差", 160.0)
    offset_max = number("lo_offset_max_mhz", "最大频差", 500.0)
    span = number("sa_span_mhz", "频谱仪 Span", 2.0)
    fmin = number("lo_fmin", "工作频率下限", 195.0)
    fmax = number("lo_fmax", "工作频率上限", 225.0)
    if fmin > fmax:
        raise ValueError("工作频率下限不能大于上限")
    if offset_max <= 0 or span <= 0:
        raise ValueError("最大频差和频谱仪 Span 必须大于 0")
    if offset == 0:
        raise ValueError("本振频差不能为 0")
    if abs(offset) < span:
        raise ValueError(f"本振频差绝对值不能小于频谱仪 Span（{span:g} MHz）")
    if abs(offset) > offset_max:
        raise ValueError(f"本振频差绝对值不能大于最大频差（{offset_max:g} MHz）")

    if spec.get("lo_tx_scan", False):
        start = number("lo_tx_start", "本振扫描起点", 200.0)
        stop = number("lo_tx_stop", "本振扫描终点", 216.0)
        step = number("lo_tx_step", "本振扫描步进", 1.0)
        count = lo_scan_count(start, stop, step)
        if count > LO_MAX_PAIRS:
            raise ValueError(f"本振计划共 {count} 组，不能超过 {LO_MAX_PAIRS} 组")
        tx_points = frange(start, stop, step)
        if len(tx_points) != count:
            raise ValueError(f"本振扫描预计 {count} 组，实际生成 {len(tx_points)} 组，请检查扫描设置")
    else:
        tx_points = [number("lo_tx_fixed", "发端本振频率", 200.0)]

    pairs = []
    for index, f_tx in enumerate(tx_points, 1):
        f_rx = f_tx + offset / 1000.0
        for label, frequency in (("发端", f_tx), ("收端", f_rx)):
            if not fmin <= frequency <= fmax:
                raise ValueError(f"第 {index} 组{label}本振 {frequency:.12g} GHz 超出工作频率范围"
                                 f"（{fmin:g}～{fmax:g} GHz）")
        pairs.append((f_tx, f_rx))
    return pairs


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


def load_freq_file(path):
    """从 CSV 或 TXT 文件加载频点列表(GHz)，自动忽略表头和非数字行。"""
    vals = []
    with open(path, encoding="utf-8-sig") as fh:
        for line in fh:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            first = re.split(r"[,;\s\t]+", s)[0]
            try:
                vals.append(round(float(first), 9))
            except ValueError:
                continue
    if not vals:
        raise ValueError(f"频点文件未读取到有效数值：{path}")
    return vals


def parse_pairs(text):
    """'198/218, 218/198' → [(198,218),(218,198)] (TX/RX)。支持全角标点/空格/换行分隔。"""
    out = []
    for tok in _tokens(text, ("/",)):
        parts = tok.split("/")
        try:
            if len(parts) != 2:
                raise ValueError
            out.append((float(parts[0]), float(parts[1])))
        except ValueError:
            raise ValueError(f"无法解析外差组合 “{tok}”，格式：TX/RX，多组用逗号分隔，如 198/218, 218/198") from None
    return out


def auto_pairs(f_lo, f_hi, step, min_delta):
    pts = frange(f_lo, f_hi, step)
    return [(a, b) for a in pts for b in pts if abs(a - b) >= min_delta - 1e-9]


def fixed_tx_pairs(f_tx, rx_list, min_delta=0.0):
    return [(round(float(f_tx), 9), round(float(r), 9))
            for r in rx_list if abs(float(f_tx) - float(r)) >= min_delta - 1e-9]


def fixed_rx_pairs(tx_list, f_rx, min_delta=0.0):
    return [(round(float(t), 9), round(float(f_rx), 9))
            for t in tx_list if abs(float(t) - float(f_rx)) >= min_delta - 1e-9]


def const_delta_pairs(tx_list, delta_ghz, lo_fmin=0.0, lo_fmax=1e9):
    """生成固定本振差频 ΔLO = f_RX - f_TX 的外差组合（过滤超出范围的点）。"""
    out = []
    for t in tx_list:
        r = round(float(t) + float(delta_ghz), 9)
        if lo_fmin - 1e-9 <= r <= lo_fmax + 1e-9:
            out.append((round(float(t), 9), r))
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


def estimate_p1db(p_in_list, gain_list):
    """根据输入功率(dBm)与增益(dB)估算 P1dB 压缩点。

    取最低功率前 2~3 点的均值作为小信号线性增益 G0，找到增益下降 ≥ 1.0 dB 的首个插值点。
    返回 (p1db_in, g0, p1db_out) 或 None（未达到 1 dB 压缩）。
    """
    if len(p_in_list) < 3:
        return None
    pairs = sorted(zip(p_in_list, gain_list), key=lambda t: t[0])
    ps = np.array([t[0] for t in pairs], float)
    gs = np.array([t[1] for t in pairs], float)
    n_ref = min(3, max(1, len(gs) // 4))
    g0 = float(np.mean(gs[:n_ref]))
    target = g0 - 1.0
    for i in range(n_ref, len(gs)):
        if gs[i] <= target:
            p0, g_prev = ps[i - 1], gs[i - 1]
            p1, g_curr = ps[i], gs[i]
            if abs(g_curr - g_prev) < 1e-9:
                p1db = float(p1)
            else:
                frac = (target - g_prev) / (g_curr - g_prev)
                p1db = float(p0 + frac * (p1 - p0))
            return round(p1db, 2), round(g0, 2), round(p1db + target, 2)
    return None


def summarize_rows(rows, x_key="f_if_GHz"):
    """对结果行按曲线分组并计算统计指标（最大/最小增益、峰峰平坦度、3dB 带宽）。"""
    groups = {}
    for r in rows:
        g = r.get("gain_dB", "")
        try:
            xv = float(r.get(x_key, 0.0))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(xv):
            continue
        try:
            gv = float(g)
        except (TypeError, ValueError):
            gv = float("nan")
        key = (r.get("task", ""), r.get("path", ""), r.get("mode", ""),
               r.get("f_tx_GHz", ""), r.get("f_rx_GHz", ""), r.get("sideband", ""))
        groups.setdefault(key, []).append((xv, gv, bool(r.get("flags", "")) or not math.isfinite(gv)))

    summary = []
    for key, pts in groups.items():
        pts.sort(key=lambda t: t[0])
        xs = np.array([p[0] for p in pts], float)
        gs = np.array([p[1] for p in pts], float)
        n_flag = sum(1 for p in pts if p[2])
        good = np.array([not p[2] for p in pts])
        if not good.any():
            continue
        gmax = float(gs[good].max())
        gmin = float(gs[good].min())
        ripple = gmax - gmin
        # 取包含主峰的最大连续区间，避免跨越中间深凹坑。
        threshold = gmax - 3.0
        bw_3db = 0.0
        for peak_idx in np.flatnonzero(good & (gs == gmax)):
            left = right = int(peak_idx)
            while left > 0 and good[left - 1] and gs[left - 1] >= threshold:
                left -= 1
            while right + 1 < len(gs) and good[right + 1] and gs[right + 1] >= threshold:
                right += 1
            bw_3db = max(bw_3db, float(xs[right] - xs[left]))
        summary.append(dict(
            key=key, count=len(pts), flagged=n_flag,
            gmax=round(gmax, 2), gmin=round(gmin, 2),
            ripple=round(ripple, 2), bw_3db=round(bw_3db, 3),
        ))
    return summary


def point_key(row):
    return (str(row.get("task", "")), str(row.get("path", "")), str(row.get("mode", "")),
            round(float(row["f_tx_GHz"]), 9), round(float(row["f_rx_GHz"]), 9),
            round(float(row["f_if_GHz"]), 9), str(row.get("sideband", "")))


def valid_row(row):
    try:
        return not row.get("flags") and math.isfinite(float(row["gain_dB"])) and math.isfinite(float(row["conv_loss_dB"]))
    except (TypeError, ValueError, KeyError):
        return False


def assess_rows(rows, expected_keys, status="completed", simulate=False, limit=35.0, enable_limit=True):
    expected = set(expected_keys)
    by_key = {}
    for row in rows:
        by_key.setdefault(point_key(row), []).append(row)
    missing = len(expected - by_key.keys())
    extra = len(by_key.keys() - expected)
    duplicate = sum(max(0, len(values) - 1) for values in by_key.values())
    valid = sum(len(values) == 1 and valid_row(values[0]) for key, values in by_key.items() if key in expected)
    abnormal = sum(not valid_row(row) for row in rows)
    primary = [row for row in rows if row.get("mode") != "ZIF" or row.get("sideband") in ("ZIF", "ZIF_SUM") or
               row.get("measurement_method") == "HIGH_SINGLE_TONE"]
    losses = [float(row["conv_loss_dB"]) for row in primary if valid_row(row)]
    if status == "error":
        verdict = "失败"
    elif status in ("cancelled", "stopped"):
        verdict = "已中止"
    elif not expected or missing or extra or duplicate or status != "completed":
        verdict = "不完整"
    elif abnormal or valid != len(expected) or not losses:
        verdict = "含异常点"
    elif enable_limit:
        verdict = "PASS" if max(losses) <= limit else "FAIL"
    else:
        verdict = "完成"
    if simulate:
        verdict = {"PASS": "仿真通过", "FAIL": "仿真超限"}.get(verdict, "仿真-" + verdict)
    return dict(verdict=verdict, planned=len(expected), valid=valid, missing=missing,
                abnormal=abnormal, duplicate=duplicate, extra=extra, losses=losses)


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


# --------------------------------------------------------------------------- 引擎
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
                 on_progress=None, ask=None, on_cal_point=None, on_cal_result=None,
                 on_pwr_point=None):
        self.tx, self.rx, self.ifs, self.sa = tx, rx, ifs, sa
        self.bench = bench
        self.log = log
        self.on_point = on_point or (lambda r: None)
        self.on_progress = on_progress or (lambda i, n, msg: None)
        self.on_cal_point = on_cal_point or (lambda lab, p, v: None)
        self.on_cal_result = on_cal_result or (lambda f, ptx, frx, prx: None)
        self.on_pwr_point = on_pwr_point or (lambda r: None)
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

    # ---- 扫描步骤构建（兼容原有模式 + LO 扫描 + 自定义任务队列）
    def build_steps(self, cfg):
        """将配置展开为统一的 SweepStep 列表。"""
        steps = []
        dz = cfg.get("zif_offset_ghz", 0.0)
        lo_fmin = cfg.get("lo_fmin", 0.0)
        lo_fmax = cfg.get("lo_fmax", 1e9)
        min_delta = cfg.get("min_delta", 0.0)

        # 若启用了自定义任务队列（且非空），按队列执行；否则按勾选的常规模式执行
        if cfg.get("use_queue") and cfg.get("queue_tasks"):
            for idx, item in enumerate(cfg["queue_tasks"], 1):
                if not item.get("enabled", True):
                    continue
                tname = item.get("name") or f"T{idx}"
                mode = item.get("mode", "ZIF").upper()
                if_pts = parse_list(str(item.get("if_expr", "10")), dedup=True)
                p_if = float(item.get("p_if", cfg["p_if"]))
                sb = item.get("sideband", cfg["sideband"])
                mimg = bool(item.get("measure_image", cfg["measure_image"]))
                if mode == "ZIF":
                    for f in parse_list(str(item.get("lo_expr", "208")), dedup=True):
                        steps.append(SweepStep(tname, "ZIF", f, zif_rx(f, dz, cfg), if_pts, p_if, sb, mimg))
                elif mode == "HET":
                    for a, b in parse_pairs(str(item.get("lo_expr", "198/218"))):
                        if abs(a - b) < min_delta - 1e-9:
                            self.log(f"[{tname}] 跳过 TX {a}/RX {b}：差频 {abs(a-b):g} < {min_delta:g} GHz")
                            continue
                        steps.append(SweepStep(tname, "HET", a, b, if_pts, p_if, sb, mimg))
                elif mode == "CONST_DELTA":
                    delta = float(item.get("delta_ghz", 15.0))
                    for a, b in const_delta_pairs(parse_list(str(item.get("lo_expr", "198:2:203"))),
                                                  delta, lo_fmin, lo_fmax):
                        steps.append(SweepStep(tname, "HET", a, b, if_pts, p_if, sb, mimg))
                elif mode == "FIXED_TX":
                    ftx = float(item.get("fixed_lo", 198.0))
                    for a, b in fixed_tx_pairs(ftx, parse_list(str(item.get("lo_expr", "213:1:218"))), min_delta):
                        steps.append(SweepStep(tname, "HET", a, b, if_pts, p_if, sb, mimg))
                elif mode == "FIXED_RX":
                    frx = float(item.get("fixed_lo", 218.0))
                    for a, b in fixed_rx_pairs(parse_list(str(item.get("lo_expr", "198:1:203"))), frx, min_delta):
                        steps.append(SweepStep(tname, "HET", a, b, if_pts, p_if, sb, mimg))
        else:
            if_list = cfg["if_list"]
            if cfg.get("do_zif"):
                pairs = cfg.get("zif_pairs")
                if pairs is None:
                    pairs = [(f, zif_rx(f, dz, cfg)) for f in cfg["zif_list"]]
                for f_tx, f_rx in pairs:
                    steps.append(SweepStep("ZIF", "ZIF", f_tx, f_rx,
                                           if_list, cfg["p_if"], cfg["sideband"], cfg["measure_image"]))
            if cfg.get("do_het"):
                for a, b in cfg["het_pairs"]:
                    if abs(a - b) < min_delta - 1e-9:
                        self.log(f"跳过外差组合 TX {a}/RX {b}：收发本振差 {abs(a - b):g} GHz < {min_delta:g} GHz")
                        continue
                    steps.append(SweepStep("HET", "HET", a, b,
                                           if_list, cfg["p_if"], cfg["sideband"], cfg["measure_image"]))
            if cfg.get("do_lo_sweep"):
                lo_mode = cfg.get("lo_sweep_mode", "ZIF")
                lo_pts = cfg.get("lo_sweep_list", [])
                lo_ifs = cfg.get("lo_sweep_if_list", [2.0])
                if lo_mode == "ZIF":
                    for f in lo_pts:
                        steps.append(SweepStep("LO_ZIF", "ZIF", f, zif_rx(f, dz, cfg),
                                               lo_ifs, cfg["p_if"], cfg["sideband"], cfg["measure_image"]))
                elif lo_mode == "CONST_DELTA":
                    delta = cfg.get("lo_sweep_delta", 15.0)
                    for a, b in const_delta_pairs(lo_pts, delta, lo_fmin, lo_fmax):
                        steps.append(SweepStep("LO_DELTA", "HET", a, b,
                                               lo_ifs, cfg["p_if"], cfg["sideband"], cfg["measure_image"]))
                elif lo_mode == "FIXED_TX":
                    ftx = cfg.get("lo_sweep_fixed", 198.0)
                    for a, b in fixed_tx_pairs(ftx, lo_pts, min_delta):
                        steps.append(SweepStep("LO_RX", "HET", a, b,
                                               lo_ifs, cfg["p_if"], cfg["sideband"], cfg["measure_image"]))
                elif lo_mode == "FIXED_RX":
                    frx = cfg.get("lo_sweep_fixed", 218.0)
                    for a, b in fixed_rx_pairs(lo_pts, frx, min_delta):
                        steps.append(SweepStep("LO_TX", "HET", a, b,
                                               lo_ifs, cfg["p_if"], cfg["sideband"], cfg["measure_image"]))

        for st in steps:
            for f in (st.f_tx, st.f_rx):
                if not (lo_fmin - 1e-9 <= f <= lo_fmax + 1e-9):
                    self.log(f"警告：[{st.task}] 本振 {f:g} GHz 超出 IQ 工作范围 {lo_fmin:g}-{lo_fmax:g} GHz")
        return steps

    def build_configs(self, cfg):
        """向后兼容接口：返回 [(mode, f_tx, f_rx), ...]。"""
        return [(s.mode, s.f_tx, s.f_rx) for s in self.build_steps(cfg)]

    def count_points(self, cfg):
        steps = self.build_steps(cfg)
        n_path = len(cfg["paths"])
        pts = 0
        for st in steps:
            if not st.if_list:
                continue
            n_out = len(outputs_for(st.mode, st.f_tx, st.f_rx, st.if_list[0], st.sideband,
                                    st.measure_image, cfg.get("zif_measure_mode", "SUM")))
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

    def validate_calibration(self, cfg, f_list, f_if, cc):
        self._validate_measurement_settings(cfg)
        if not f_list or not math.isfinite(float(f_if)) or f_if <= 0:
            raise ValueError("优化频点不能为空，优化中频必须大于 0")
        if not math.isfinite(float(cfg["p_if"])) or (self.ifs is not None and
                cfg["p_if"] > self.ifs.clamp(cfg["p_if"]) + 1e-9):
            raise ValueError("优化中频功率无效或超过实际钳位上限")
        for key in ("p_lo", "p_hi", "floor", "coarse", "fine", "knee", "margin", "iters"):
            if not math.isfinite(float(cc[key])):
                raise ValueError(f"优化参数 {key} 必须为有限数值")
        if cc["floor"] > cc["p_lo"] or cc["p_lo"] > cc["p_hi"]:
            raise ValueError("优化功率须满足最低功率 ≤ 起始功率 ≤ 结束功率")
        if cc["coarse"] <= 0 or cc["fine"] <= 0 or cc["iters"] < 1 or cc["knee"] < 0 or cc["margin"] < 0:
            raise ValueError("优化步进、轮数、拐点或余量无效")
        target = cc.get("target", "BOTH")
        if target not in ("BOTH", "TX_ONLY", "RX_ONLY"):
            raise ValueError("驱动优化对象无效")
        for source, role in ((self.tx, "TX_ONLY"), (self.rx, "RX_ONLY")):
            if source is not None and target in ("BOTH", role) and cc["p_hi"] > source.clamp(cc["p_hi"]) + 1e-9:
                raise ValueError("优化结束功率超过信号源实际钳位上限")
        for frequency, rx_frequency in cal_pairs(f_list, cfg):
            for f in (frequency, rx_frequency):
                if not math.isfinite(f) or not cfg["lo_fmin"] <= f <= cfg["lo_fmax"]:
                    raise ValueError("优化本振超出工作频率范围")
            _label, f_out = outputs_for("ZIF", frequency, rx_frequency, f_if, "AUTO", False, "HIGH")[0]
            if not cfg["sa_fmin"] <= f_out <= cfg["sa_fmax"]:
                raise ValueError("优化期望输出超出频谱仪配置范围")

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
            wr = csv.DictWriter(fh, fieldnames=self.COLS)
            wr.writeheader()
            leak_wr = None
            if cfg.get("measure_2xlo_leakage"):
                leak_fh = stack.enter_context(open(leakage_path, "x", newline="", encoding="utf-8-sig"))
                leak_wr = csv.DictWriter(leak_fh, fieldnames=self.LEAK_COLS)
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
                                idx += 1
                                skip, flags = check_flags(lab, f_out, st.mode, st.f_tx, st.f_rx, f_if, span_ghz,
                                                          cfg["sa_fmin"], cfg["sa_fmax"], outs)
                                li, lo = loss_in(f_if), loss_out(f_out)
                                attempts = 1
                                if skip:
                                    xm = ym = g = float("nan")
                                else:
                                    xm, ym, capture_flags, attempts, used_span = self._capture_peak(cfg, f_out)
                                    _skip, collision_flags = check_flags(lab, f_out, st.mode, st.f_tx, st.f_rx, f_if,
                                                                         used_span / 1e9, cfg["sa_fmin"], cfg["sa_fmax"], outs)
                                    flag_list = list(filter(None, collision_flags.split("|"))) + capture_flags
                                    if not (math.isfinite(li) and math.isfinite(lo)):
                                        flag_list.append("NON_FINITE")
                                    flags = "|".join(dict.fromkeys(flag_list))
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
                                    loss_in_dB=round(li, 2), loss_out_dB=round(lo, 2),
                                    gain_dB=round(g, 2) if math.isfinite(g) else "",
                                    conv_loss_dB=round(-g, 2) if math.isfinite(g) else "",
                                    measurement_method=("HETERODYNE_SINGLE_TONE" if st.mode != "ZIF" else
                                                        "COINCIDENT_TONE" if len(outs) == 1 and abs(st.f_rx - st.f_tx) < 1e-12 else
                                                        "HIGH_SINGLE_TONE" if cfg.get("zif_measure_mode") == "HIGH" else "TWO_TONE_COMPONENT"),
                                    capture_attempts=attempts, flags=flags,
                                )
                                wr.writerow(row)
                                self.rows.append(dict(row))
                                self.on_point(row)
                                self.run_stats["reported"] += 1
                                tone_out.append((ym + lo, flags, math.isfinite(g)))
                                self.on_progress(idx, total,
                                                 f"{path} {st.task} {st.f_tx:g}/{st.f_rx:g} IF {f_if:g} GHz")
                            if st.mode == "ZIF" and len(outs) == 2 and row is not None:
                                tone_flags = []
                                for _power, tone_flag, is_finite in tone_out:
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
                                if all(is_valid for _value, _flags, is_valid in tone_out):
                                    p_sum = 10 * math.log10(sum(10 ** (v / 10) for v, _flags, _valid in tone_out))
                                    g_sum = p_sum - (p_if_actual - li)
                                    sum_row["gain_dB"] = round(g_sum, 2)
                                    sum_row["conv_loss_dB"] = round(-g_sum, 2)
                                else:
                                    sum_row["gain_dB"], sum_row["conv_loss_dB"] = "", ""
                                    if "TONE_MISSING" not in sum_row["flags"]:
                                        sum_row["flags"] = (sum_row["flags"] + "|" if sum_row["flags"] else "") + "TONE_MISSING"
                                wr.writerow(sum_row)
                                self.rows.append(dict(sum_row))
                                self.on_point(sum_row)
                            fh.flush()
                self.log(f"扫描完成，共 {idx} 点 → {csv_path}")
            except StopIteration:
                self.log(f"测试被停止（已完成 {idx}/{total} 点），数据已保存 → {csv_path}")
        return csv_path

    # ---- 功率扫描（中频 P1dB / TX-LO 功率扫描 / RX-LO 功率扫描）
    @_rf_safe_run
    def run_power_sweep(self, cfg, pcfg, out_dir):
        """pcfg: dict(target='IF'|'TX_LO'|'RX_LO', mode='ZIF'|'HET', f_tx, f_rx, f_if, p_start, p_stop, p_step, path)。"""
        drive = cfg["drive"]
        loss_in, loss_out = cfg["loss_in"], cfg["loss_out"]
        target = pcfg["target"]
        if target not in ("IF", "TX_LO", "RX_LO"):
            raise ValueError("功率扫描对象无效")
        mode = pcfg["mode"]
        f_tx, f_rx, f_if = float(pcfg["f_tx"]), float(pcfg["f_rx"]), float(pcfg["f_if"])
        self.validate_plan(dict(cfg, paths=[pcfg.get("path", "I-I")]),
                           [SweepStep("POWER", mode, f_tx, f_rx, [f_if], cfg["p_if"], cfg["sideband"])])
        if any(not math.isfinite(float(pcfg[key])) for key in ("p_start", "p_stop", "p_step")) or pcfg["p_step"] <= 0:
            raise ValueError("功率扫描范围必须有限，步进必须大于 0")
        self.prepare(cfg)
        path = pcfg.get("path", "I-I")
        if self.bench is not None:
            self.bench.path = path
        p_list = frange(float(pcfg["p_start"]), float(pcfg["p_stop"]), float(pcfg["p_step"]))
        if not p_list:
            self.log("功率扫描列表为空")
            return None

        os.makedirs(out_dir, exist_ok=True)
        csv_path = os.path.join(out_dir, "power_sweep.csv")
        outs = outputs_for(mode, f_tx, f_rx, f_if, cfg["sideband"], False, cfg.get("zif_measure_mode", "SUM"))
        lab, f_out = outs[0]
        if not (cfg["sa_fmin"] <= f_out <= cfg["sa_fmax"]):
            raise ValueError(f"期望输出频率 {f_out:.4f} GHz 超出频谱仪范围 [{cfg['sa_fmin']}, {cfg['sa_fmax']}] GHz")

        p_tx_base = drive.tx_power(f_tx)
        p_rx_base = drive.rx_power(f_rx)
        p_if_base = cfg["p_if"]
        p_tx, p_rx = self.set_los(f_tx, f_rx, p_tx_base, p_rx_base)
        p_if = self.set_if(f_if, p_if_base)
        p_if_actual = self._actual_power(self.ifs, p_if)
        self._wait(cfg["settle_lo"])
        li, lo = loss_in(f_if), loss_out(f_out)

        p_vals, g_vals = [], []
        curve_label = f"PWR-{target} {mode} {f_tx:g}/{f_rx:g} IF={f_if:g}"
        self.log(f"===== 开始功率扫描 [{target}]：{mode} TX={f_tx:g} RX={f_rx:g} IF={f_if:g} GHz，"
                 f"功率 {p_list[0]:g} → {p_list[-1]:g} dBm ({len(p_list)} 点) =====")
        with open(csv_path, "x", newline="", encoding="utf-8-sig") as fh:
            wr = csv.DictWriter(fh, fieldnames=self.PWR_COLS)
            wr.writeheader()
            try:
                for i, p_req in enumerate(p_list, 1):
                    self._check()
                    if target == "IF":
                        p_if = self.ifs.set_power(p_req)
                        p_if_actual = self._actual_power(self.ifs, p_if)
                        self.ifs.opc()
                        p_act = p_if
                    elif target == "TX_LO":
                        p_tx = self.tx.set_power(p_req)
                        self.tx.opc()
                        p_act = p_tx
                    else:
                        p_rx = self.rx.set_power(p_req)
                        self.rx.opc()
                        p_act = p_rx
                    swept_source = {"IF": self.ifs, "TX_LO": self.tx, "RX_LO": self.rx}[target]
                    p_actual = self._actual_power(swept_source, p_act)
                    self._wait(cfg["settle_if"] + 0.03)
                    xm, ym, capture_flags, attempts, span = self._capture_peak(cfg, f_out)
                    g = (ym + lo) - (p_if_actual - li)
                    _skip, collision_flags = check_flags(lab, f_out, mode, f_tx, f_rx, f_if, span / 1e9,
                                                        cfg["sa_fmin"], cfg["sa_fmax"], outs)
                    flags = "|".join(dict.fromkeys(list(filter(None, collision_flags.split("|"))) + capture_flags))
                    if not math.isfinite(g):
                        flags = "|".join(filter(None, (flags, "NON_FINITE")))
                    row = dict(
                        time=time.strftime("%H:%M:%S"), sweep_target=target, path=path, mode=mode,
                        f_tx_GHz=f_tx, f_rx_GHz=f_rx, f_if_GHz=f_if, sideband=lab,
                        p_swept_dBm=round(p_act, 2), p_tx_dBm=round(p_tx, 2),
                        p_swept_actual_dBm=round(p_actual, 2),
                        p_rx_dBm=round(p_rx, 2), p_if_dBm=round(p_if, 2),
                        p_tx_actual_dBm=round(self._actual_power(self.tx, p_tx), 2),
                        p_rx_actual_dBm=round(self._actual_power(self.rx, p_rx), 2), p_if_actual_dBm=round(p_if_actual, 2),
                        f_out_exp_GHz=round(f_out, 9), f_out_meas_GHz=round(xm, 9),
                        p_out_meas_dBm=round(ym, 2), gain_dB=round(g, 2) if math.isfinite(g) else "",
                        conv_loss_dB=round(-g, 2) if math.isfinite(g) else "", capture_attempts=attempts, flags=flags,
                    )
                    wr.writerow(row)
                    fh.flush()
                    if not flags:
                        p_vals.append(p_actual)
                        g_vals.append(g)
                    self.on_cal_point(curve_label, p_act, g if not flags else float("nan"))
                    self.on_pwr_point(row)
                    self.on_progress(i, len(p_list), f"功率扫描 {target} {p_act:.2f} dBm → 增益 {g:.2f} dB")
                if target == "IF" and len(p_vals) == len(p_list):
                    p1db = estimate_p1db(p_vals, g_vals)
                    if p1db is not None:
                        self.log(f"[P1dB 估算] 线性增益 {p1db[1]:.2f} dB，输入 P1dB = {p1db[0]:.2f} dBm，"
                                 f"输出 P1dB = {p1db[2]:.2f} dBm")
                    else:
                        self.log("[P1dB 估算] 在当前功率范围内未进入 1 dB 压缩区")
                self.log(f"功率扫描完成 → {csv_path}")
            except StopIteration:
                self.log(f"功率扫描被停止，已保存 → {csv_path}")
        return csv_path

    # ---- 单点测量
    @_rf_safe_run
    def single_point(self, cfg, mode, f_tx, f_rx, f_if):
        self.validate_plan(cfg, [SweepStep("POINT", mode, f_tx, f_rx, [f_if], cfg["p_if"], cfg["sideband"], True)])
        self.prepare(cfg)
        drive = cfg["drive"]
        p_tx, p_rx = self.set_los(f_tx, f_rx, drive.tx_power(f_tx), drive.rx_power(f_rx))
        p_if = self.set_if(f_if, cfg["p_if"])
        p_if_actual = self._actual_power(self.ifs, p_if)
        self._wait(max(cfg["settle_lo"], cfg["settle_if"]))
        res = []
        outs = outputs_for(mode, f_tx, f_rx, f_if, cfg["sideband"], True, cfg.get("zif_measure_mode", "SUM"))
        for lab, f_out in outs:
            if not (cfg["sa_fmin"] <= f_out <= cfg["sa_fmax"]):
                res.append((lab, f_out, float("nan"), float("nan"), float("nan")))
                continue
            xm, ym, capture_flags, _attempts, span = self._capture_peak(cfg, f_out)
            _skip, collision_flags = check_flags(lab, f_out, mode, f_tx, f_rx, f_if, span / 1e9,
                                                cfg["sa_fmin"], cfg["sa_fmax"], outs)
            g = (ym + cfg["loss_out"](f_out)) - (p_if_actual - cfg["loss_in"](f_if))
            if capture_flags or collision_flags or not math.isfinite(g):
                self.log(f"单点 {lab} 异常：{'|'.join(capture_flags + list(filter(None, collision_flags.split('|'))))}")
                g = float("nan")
            res.append((lab, f_out, xm, ym, g))
        self.log(f"单点 {mode} TX {f_tx:g} GHz@{p_tx:.2f} dBm / RX {f_rx:g} GHz@{p_rx:.2f} dBm / "
                 f"IF {f_if:g} GHz@{p_if:.2f} dBm:")
        for lab, fo, xm, ym, g in res:
            if ym == ym:
                self.log(f"   {lab}: 期望 {fo:.6f} GHz, 实测 {xm:.6f} GHz, {ym:.2f} dBm, 变频增益 {g:.2f} dB")
            else:
                self.log(f"   {lab}: 期望 {fo:.6f} GHz 超出频谱仪范围，未测")
        if mode == "ZIF" and len(res) == 2 and all(math.isfinite(r[4]) for r in res):
            g_sum = 10 * math.log10(sum(10 ** (r[4] / 10) for r in res))
            self.log(f"   ZIF_SUM（两单音功率和）变频增益 {g_sum:.2f} dB")
        return res

    # ---- LO 驱动自动标定
    def _measure_gain(self, cfg, f_out, f_if, p_if):
        _xm, ym, flags, _attempts, _span = self._capture_peak(cfg, f_out)
        if flags:
            raise RuntimeError("驱动优化捕峰异常：" + "|".join(flags))
        gain = (ym + cfg["loss_out"](f_out)) - (p_if - cfg["loss_in"](f_if))
        if not math.isfinite(gain):
            raise RuntimeError("驱动优化增益无效")
        return gain, ym

    def _sweep_power(self, cfg, sg, p_list, f_out, f_if, p_if, label, store):
        for p in p_list:
            self._check()
            p_act = sg.set_power(p)
            sg.opc()
            self._wait(cfg["settle_if"] + 0.05)
            g, ym = self._measure_gain(cfg, f_out, f_if, p_if)
            self._check()
            store[round(p_act, 3)] = (g, ym)
            self.on_cal_point(label, p_act, g)

    @staticmethod
    def _knee(store, knee_db):
        ps = sorted(store)
        g = np.array([store[p][0] for p in ps])
        if len(g) >= 3:
            gs = np.convolve(np.pad(g, 1, mode="edge"), np.ones(3) / 3, mode="valid")
        else:
            gs = g
        gmax = float(gs.max())
        rec = min(p for p, v in zip(ps, gs) if v >= gmax - knee_db)
        return rec, gmax, ps

    def _find_drive(self, cfg, sg, p_lo, p_hi, cc, f_out, f_if, p_if, label):
        coarse, fine, knee_db, p_floor = cc["coarse"], cc["fine"], cc["knee"], cc["floor"]
        p_hi = sg.clamp(p_hi)
        store = {}
        self._sweep_power(cfg, sg, E_desc(p_lo, p_hi, coarse), f_out, f_if, p_if, label, store)
        rec, gmax, ps = self._knee(store, knee_db)
        while rec <= min(ps) + 1e-6 and min(ps) > p_floor + 1e-6:
            new_lo = max(p_floor, min(ps) - 6)
            self.log(f"   {label}: 拐点在扫描下沿 {min(ps):.1f} dBm，向下扩展到 {new_lo:.1f} dBm")
            self._sweep_power(cfg, sg, E_desc(new_lo, min(ps) - coarse, coarse), f_out, f_if, p_if, label, store)
            rec, gmax, ps = self._knee(store, knee_db)
        lo_f, hi_f = max(min(ps), rec - coarse), min(p_hi, rec + coarse)
        self._sweep_power(cfg, sg, [p for p in E_desc(lo_f, hi_f, fine) if round(p, 3) not in store],
                          f_out, f_if, p_if, label, store)
        rec, gmax, ps = self._knee(store, knee_db)
        unsat = rec >= p_hi - coarse / 2
        p_set = min(p_hi, rec + cc["margin"])
        if unsat:
            self.log(f"   {label}: 到功率上限 {p_hi:.1f} dBm 仍未饱和（驱动不足），取上限")
            p_set = p_hi
        if rec <= p_floor + 1e-6:
            self.log(f"   {label}: 到下限 {p_floor:.1f} dBm 仍在平台区，请确认该 LO 是否起作用")
        self._check()
        sg.set_power(p_set)
        sg.opc()
        return p_set, rec, gmax, unsat

    @_rf_safe_run
    def auto_drive_cal(self, cfg, f_list, f_if, cc):
        """cc: dict(p_lo, p_hi, floor, coarse, fine, knee, margin, iters, target='BOTH'|'TX_ONLY'|'RX_ONLY')。"""
        self.validate_calibration(cfg, f_list, f_if, cc)
        self.prepare(cfg)
        target = cc.get("target", "BOTH")
        drive = cfg["drive"]
        results = {}
        pairs = cal_pairs(f_list, cfg)
        n = len(pairs)
        try:
            for k, (f, fr) in enumerate(pairs):
                self._check()
                p_tx = self.tx.clamp(cc["p_hi"] if target in ("BOTH", "TX_ONLY") else drive.tx_power(f))
                p_rx = self.rx.clamp(cc["p_hi"] if target in ("BOTH", "RX_ONLY") else drive.rx_power(fr))
                self.set_los(f, fr, p_tx, p_rx)
                p_if = self.set_if(f_if, cfg["p_if"])
                p_if_actual = self._actual_power(self.ifs, p_if)
                self._wait(cfg["settle_lo"])
                lab, f_out = outputs_for("ZIF", f, fr, f_if, "AUTO", False, "HIGH")[0]
                self.on_progress(k, n, f"标定 {f:g} GHz ({target})")
                g_full, y_full = self._measure_gain(cfg, f_out, f_if, p_if_actual)
                self.log(f"[标定 {f:g} GHz][{target}] RX LO {fr:g} GHz，观测 {lab} @ {f_out * 1e3:.3f} MHz；"
                         f"初始(TX {p_tx:.1f}/RX {p_rx:.1f} dBm) 输出 {y_full:.2f} dBm，增益 {g_full:.2f} dB")
                if y_full < cfg["noise_thr"] + 10:
                    self.log(f"[标定 {f:g} GHz] 信号过弱（< 底噪判据 + 10 dB），跳过此频点；请检查连线/路径")
                    continue
                lo_tx = lo_rx = cc["p_lo"]
                iters = cc["iters"] if target == "BOTH" else 1
                for it in range(iters):
                    msg_parts = []
                    if target in ("BOTH", "TX_ONLY"):
                        p_tx, r_tx, _, _ = self._find_drive(cfg, self.tx, lo_tx, cc["p_hi"], cc,
                                                            f_out, f_if, p_if_actual, f"{f:g} TX#{it + 1}")
                        lo_tx = max(cc["floor"], r_tx - 3)
                        msg_parts.append(f"TX 拐点 {r_tx:.2f} → 设 {p_tx:.2f} dBm")
                    if target in ("BOTH", "RX_ONLY"):
                        p_rx, r_rx, _, _ = self._find_drive(cfg, self.rx, lo_rx, cc["p_hi"], cc,
                                                            f_out, f_if, p_if_actual, f"{f:g} RX#{it + 1}")
                        lo_rx = max(cc["floor"], r_rx - 3)
                        msg_parts.append(f"RX 拐点 {r_rx:.2f} → 设 {p_rx:.2f} dBm")
                    self.log(f"[标定 {f:g} GHz] 第 {it + 1} 轮：" + "；".join(msg_parts))
                self._wait(cfg["settle_if"] + 0.05)
                g_fin, _ = self._measure_gain(cfg, f_out, f_if, p_if_actual)
                self.log(f"[标定 {f:g} GHz] 结果 TX {p_tx:.2f} dBm / RX {p_rx:.2f} dBm，增益 {g_fin:.2f} dB"
                         f"（相对初始 {g_fin - g_full:+.2f} dB）")
                results[f] = (p_tx, p_rx, fr)
                self.on_cal_result(f, p_tx, fr, p_rx)
            self.on_progress(n, n, "标定完成")
            self.log(f"自动标定完成：{len(results)}/{n} 个频点")
        except StopIteration:
            self.log(f"标定被停止：已完成 {len(results)}/{n} 个频点（已完成的已写入表）")
        if not self.stop_evt.is_set() and len(results) != n:
            raise RuntimeError(f"驱动优化不完整：成功 {len(results)}/{n} 个频点，旧表保留")
        return results


def E_desc(lo, hi, step):
    """lo→hi 等步进功率列表（含两端）。"""
    if hi < lo:
        return []
    return frange(round(lo, 3), round(hi, 3), step)


def zif_rx(f, dz, cfg):
    """零中频收端本振：f+δ。不自动改用 f−δ，越界由计划校验拦截。"""
    return f + dz


def cal_pairs(f_list, cfg) -> list[tuple[float, float]]:
    """驱动优化频点：频率对原样使用，单个发端频率按 f+δ 推算收端。"""
    out = []
    for item in f_list:
        if isinstance(item, (tuple, list)):
            out.append((float(item[0]), float(item[1])))
            continue
        f = float(item)
        out.append((f, f + cfg.get("zif_offset_ghz", 0.0)))
    return out
