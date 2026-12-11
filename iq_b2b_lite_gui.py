"""太赫兹 IQ 混频器背靠背零中频批量测试上位机（精简操作版 v2.1）。

定位：
  - 专注 195–225 GHz 背靠背零中频 (ZIF)、30 MHz–10 GHz 变频损耗测试 + 自动 LO 驱动功率优化
  - 面向非专业测试人员的 3 步防呆批量测试流程（自动编号、自动汇总台账、合格判定、换线引导）
  - 工程师设置弹窗内集成局域网仪器自动扫描、发端/收端/中频源/频谱仪角色设置与参数配置

运行：  py -3.12 iq_b2b_lite_gui.py
依赖：  PySide6, pyqtgraph, numpy（SCPI TCP 直连，无需 VISA）
"""
import csv
import json
import shutil
import os
import re
import subprocess
import sys
import threading
import time
import traceback

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets

import engine as E
import instruments as I

APP_VERSION = "2.1 Lite"

if getattr(sys, "frozen", False):
    APP_DIR = os.path.dirname(os.path.abspath(sys.executable))
    RES_DIR = getattr(sys, "_MEIPASS", APP_DIR)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
    RES_DIR = APP_DIR

CFG_FILE = os.path.join(APP_DIR, "iq_b2b_lite_config.json")
LEGACY_CFG = os.path.join(APP_DIR, "iq_b2b_config.json")
DRIVER_KEYS = ("tx_ip", "tx_port", "tx_mult", "tx_pmax", "rx_ip", "rx_port", "rx_mult", "rx_pmax",
               "if_ip", "if_port", "if_mult", "if_pmax", "check_mult", "sa_ip", "sa_port", "sa_preset", "simulate")

BATCH_COLS = ["time", "dut_id", "paths", "min_loss_dB", "avg_loss_dB", "max_loss_dB",
              "verdict", "acquisition_mode", "measurement_method", "planned_points", "valid_points", "abnormal_points",
              "leakage_points", "leakage_abnormal", "drive_opt", "note", "result_dir"]
BATCH_HEADERS = ["测试时间", "器件编号", "测试通道", "最小损耗(dB)", "平均损耗(dB)",
                 "最大损耗(dB)", "判定", "采集模式", "测量方式", "计划点数", "有效点数", "异常/缺测点数",
                 "泄漏点数", "泄漏异常数", "驱动优化", "备注", "结果目录"]

DEFAULTS = {
    "scan_subnet": "192.168.1.0/24", "scan_port": 5025,
    "tx_ip": "192.168.1.4", "tx_port": 5025, "tx_mult": 16, "tx_pmax": 3.0,
    "rx_ip": "192.168.1.3", "rx_port": 5025, "rx_mult": 16, "rx_pmax": 3.0,
    "if_ip": "192.168.1.30", "if_port": 5025, "if_mult": 1, "if_pmax": -7.0,
    "check_mult": True, "unlock_pmax": False,
    "sa_ip": "192.168.1.20", "sa_port": 5025, "sa_preset": "Keysight N90xx",
    "sa_fmin": 0.01, "sa_fmax": 50.0,
    "sa_span_mhz": 2.0, "sa_rbw_khz": 10.0, "sa_vbw_khz": 0.0,
    "sa_ref": 0.0, "sa_atten": 10, "sa_preamp": "默认", "sa_avg": 1,
    "sa_peak_mode": "PEAK", "noise_thr": -85.0, "simulate": False,

    "lo_fmin": 195.0, "lo_fmax": 225.0,
    "plot_zif_tones": False,
    "lo_tx_scan": False, "lo_tx_fixed": 200.0,
    "lo_tx_start": 200.0, "lo_tx_stop": 216.0, "lo_tx_step": 1.0,
    "lo_offset_mhz": 160.0, "lo_offset_max_mhz": 500.0, "lo_cfg_invalid": "",
    "zif_measure_mode": "SUM", "measure_2xlo_leakage": False,
    "if_expr": "0.03:0.5:10", "p_if": -10.0,
    "paths": ["I-I"], "prompt_path": True,
    "settle_lo": 0.2, "settle_if": 0.05, "rf_off_end": True,
    "out_root": os.path.join(APP_DIR, "Results"),

    "dut_id": "IQ_001", "auto_inc_dut": True, "dut_note": "",
    "opt_before_test": True,
    "enable_limit": True, "max_loss_limit": 35.0,

    "drive_rows": [
        [195.0, -5.0, -5.0], [200.0, -5.0, -5.0], [205.0, -5.0, -5.0],
        [210.0, -5.0, -5.0], [215.0, -3.0, -4.0], [220.0, 0.0, 0.0], [225.0, 1.0, 1.0],
    ],
    "loss_in_file": "", "loss_out_file": "",

    "acal_target": "BOTH", "acal_flist": "", "acal_fif": 2.0,
    "acal_plo": -10.0, "acal_phi": 3.0, "acal_floor": -16.0,
    "acal_coarse": 1.0, "acal_fine": 0.2, "acal_knee": 0.5, "acal_margin": 0.5, "acal_iters": 2,
}


def increment_dut_id(dut_id):
    """智能递增器件编号：IQ_001 → IQ_002；无数字后缀则加 _2。"""
    s = (dut_id or "IQ_001").strip()
    m = re.search(r"(\d+)$", s)
    if m:
        num = m.group(1)
        nxt = str(int(num) + 1).zfill(len(num))
        return s[:m.start()] + nxt
    return s + "_2"


def sanitize_filename(name):
    return re.sub(r'[\\/:*?"<>|\s]+', "_", (name or "DUT").strip()) or "DUT"


def _fmt_ghz(x):
    return f"{round(float(x), 9):.9f}".rstrip("0").rstrip(".") or "0"


def _fmt_offset_mhz(x):
    v = round(float(x), 6)
    s = f"{abs(v):.6f}".rstrip("0").rstrip(".") or "0"
    return f"+{s}" if v > 0 else (f"-{s}" if v < 0 else "0")


def cal_tx_freqs(c, pairs=None):
    """驱动优化发端频率列表 (GHz)；留空时沿用本次测试的全部发端点。"""
    text = str(c.get("acal_flist", "")).strip()
    if not text:
        lo_pts = pairs if pairs is not None else E.build_lo_pairs(c)
        return [f_tx for f_tx, _f_rx in lo_pts]
    pts = E.parse_list(text, dedup=True)
    if not pts:
        raise ValueError("驱动优化频点为空")
    if any(not np.isfinite(f) for f in pts):
        raise ValueError("驱动优化频点必须为有限数值")
    return pts


def _parse_legacy_zif_list(raw):
    """将原发布版 zif_list 解析为固定单点或升序等步进扫描。"""
    text = str(raw).strip()
    if not text:
        raise ValueError("zif_list 为空")
    tokens = E._tokens(text, (":", "~", "/"))
    if not tokens:
        raise ValueError("zif_list 为空")
    if len(tokens) > 1 and any(ch in tok for tok in tokens for ch in (":", "~", "/")):
        raise ValueError("多段表达式不能自动转换为单一等步进扫描")
    if len(tokens) == 1 and ":" in tokens[0]:
        parts = tokens[0].split(":")
        if len(parts) != 3:
            raise ValueError(f"无法解析 “{text}”")
        try:
            start, step, stop = (float(x) for x in parts)
        except ValueError:
            raise ValueError(f"无法解析 “{text}”") from None
        count = E.lo_scan_count(start, stop, step)
        if count > E.LO_MAX_PAIRS:
            raise ValueError(f"共 {count} 组，超过上限 {E.LO_MAX_PAIRS}")
        if count == 1:
            return False, round(start, 9), None, None, None
        return True, None, round(start, 9), round(stop, 9), round(step, 9)
    if len(tokens) == 1 and "~" in tokens[0] and "/" in tokens[0]:
        span_part, n_part = tokens[0].split("/", 1)
        a_s, b_s = span_part.split("~", 1)
        try:
            start, stop, n = float(a_s), float(b_s), int(n_part)
        except ValueError:
            raise ValueError(f"无法解析 “{text}”") from None
        if not (np.isfinite(start) and np.isfinite(stop)) or n < 1 or start > stop:
            raise ValueError(f"范围或点数无效 “{text}”")
        if n > E.LO_MAX_PAIRS:
            raise ValueError(f"共 {n} 组，超过上限 {E.LO_MAX_PAIRS}")
        if n == 1 or start == stop:
            return False, round(start, 9), None, None, None
        step = round((stop - start) / (n - 1), 9)
        if E.lo_scan_count(start, stop, step) != n:
            raise ValueError(f"无法精确转换为等步进扫描 “{text}”")
        return True, None, round(start, 9), round(stop, 9), step
    pts = E.parse_list(text, dedup=True)
    if not pts:
        raise ValueError("zif_list 为空")
    if any(not np.isfinite(f) for f in pts):
        raise ValueError("含非有限数值")
    if len(pts) > E.LO_MAX_PAIRS:
        raise ValueError(f"共 {len(pts)} 组，超过上限 {E.LO_MAX_PAIRS}")
    if len(pts) == 1:
        return False, pts[0], None, None, None
    diffs = [pts[i + 1] - pts[i] for i in range(len(pts) - 1)]
    if any(d <= 0 for d in diffs):
        raise ValueError("非升序列表，无法转换为扫描")
    step = round(diffs[0], 9)
    if any(abs(d - step) > 1e-6 for d in diffs):
        raise ValueError("非等步进列表，无法转换为等步进扫描")
    if E.lo_scan_count(pts[0], pts[-1], step) != len(pts):
        raise ValueError("无法精确转换为等步进扫描")
    gen = E.frange(pts[0], pts[-1], step)
    if any(abs(a - b) > 1e-6 for a, b in zip(gen, pts)):
        raise ValueError("无法精确转换为等步进扫描")
    return True, None, pts[0], pts[-1], step


def migrate_lo_cfg(c, loaded):
    """载入时将旧配置迁移为发端固定/扫描 + 固定频差；失败时保留旧字段并记录 lo_cfg_invalid。"""
    existing_invalid = str(loaded.get("lo_cfg_invalid", "")).strip()
    if existing_invalid:
        c["lo_cfg_invalid"] = existing_invalid
        return c

    has_pairs = "zif_pairs" in loaded
    has_legacy = "zif_list" in loaded or "zif_offset_mhz" in loaded
    if not has_pairs and not has_legacy:
        c["lo_cfg_invalid"] = ""
        return c

    if has_pairs:
        c["lo_cfg_invalid"] = (
            f"旧配置含未发布的本振频率对（zif_pairs: {loaded.get('zif_pairs', '')}），请在本振区域重新设置"
        )
        return c

    raw_list = loaded.get("zif_list", "")
    raw_off = loaded.get("zif_offset_mhz", None)
    try:
        if "zif_list" not in loaded:
            raise ValueError("缺少 zif_list")
        if raw_off is None:
            raise ValueError("缺少 zif_offset_mhz")
        try:
            offset_mhz = float(raw_off)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(f"原频差 {raw_off!r} 无效") from None
        if not np.isfinite(offset_mhz):
            raise ValueError(f"原频差 {raw_off!r} 非有限数值")
        try:
            span_mhz = float(c.get("sa_span_mhz", DEFAULTS["sa_span_mhz"]))
            offset_max_mhz = float(c.get("lo_offset_max_mhz", DEFAULTS["lo_offset_max_mhz"]))
        except (TypeError, ValueError, OverflowError):
            raise ValueError("频谱仪 Span 或最大频差配置无效") from None
        if not (np.isfinite(span_mhz) and span_mhz > 0 and np.isfinite(offset_max_mhz) and offset_max_mhz > 0):
            raise ValueError("频谱仪 Span 或最大频差配置无效")
        if offset_mhz == 0:
            raise ValueError("原频差为 0，不能迁移")
        if abs(offset_mhz) < span_mhz:
            raise ValueError(f"原频差绝对值 {abs(offset_mhz):g} MHz 小于频谱仪 Span（{span_mhz:g} MHz）")
        if abs(offset_mhz) > offset_max_mhz:
            raise ValueError(f"原频差绝对值 {abs(offset_mhz):g} MHz 大于最大频差（{offset_max_mhz:g} MHz）")

        is_scan, fixed, start, stop, step = _parse_legacy_zif_list(raw_list)
    except ValueError as exc:
        c["lo_cfg_invalid"] = f"旧配置迁移失败（zif_list: {raw_list}）：{exc}，请在本振区域重新设置"
        return c

    c["lo_tx_scan"] = is_scan
    if is_scan:
        c["lo_tx_start"] = start
        c["lo_tx_stop"] = stop
        c["lo_tx_step"] = step
    else:
        c["lo_tx_fixed"] = fixed
    c["lo_offset_mhz"] = offset_mhz
    c["lo_cfg_invalid"] = ""
    c.pop("zif_list", None)
    c.pop("zif_offset_mhz", None)
    c.pop("zif_pairs", None)
    return c


def create_result_dir(root, prefix):
    os.makedirs(root, exist_ok=True)
    stamp = f"{time.strftime('%Y%m%d_%H%M%S')}_{time.time_ns() % 1_000_000_000 // 1_000_000:03d}"
    base = os.path.join(root, f"{stamp}_{prefix}")
    suffix = 0
    while True:
        path = base if suffix == 0 else f"{base}_{suffix:02d}"
        try:
            os.mkdir(path)
            return path
        except FileExistsError:
            suffix += 1


def dspin(lo, hi, val, dec=2, step=0.1, suffix=""):
    w = QtWidgets.QDoubleSpinBox()
    w.setRange(lo, hi)
    w.setDecimals(dec)
    w.setSingleStep(step)
    w.setValue(val)
    if suffix:
        w.setSuffix(" " + suffix)
    return w


def make_app_icon():
    ico_path = os.path.join(RES_DIR, "app_icon.ico")
    if os.path.exists(ico_path):
        return QtGui.QIcon(ico_path)
    pm = QtGui.QPixmap(64, 64)
    pm.fill(QtCore.Qt.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.Antialiasing)
    grad = QtGui.QLinearGradient(0, 0, 64, 64)
    grad.setColorAt(0, QtGui.QColor("#1565c0"))
    grad.setColorAt(1, QtGui.QColor("#00838f"))
    p.setBrush(grad)
    p.setPen(QtCore.Qt.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 12, 12)
    p.setPen(QtGui.QPen(QtGui.QColor("#ffffff"), 3))
    p.drawText(QtCore.QRect(0, 14, 64, 36), QtCore.Qt.AlignCenter, "IQ")
    p.end()
    return QtGui.QIcon(pm)


class Bridge(QtCore.QObject):
    log = QtCore.Signal(str)
    point = QtCore.Signal(dict)
    progress = QtCore.Signal(int, int, str)
    cal_point = QtCore.Signal(str, float, float)
    cal_result = QtCore.Signal(float, float, float, float)
    phase = QtCore.Signal(str)
    done = QtCore.Signal(str, object)
    ask = QtCore.Signal(str)
    scan_found = QtCore.Signal(object)
    scan_prog = QtCore.Signal(int, int)
    scan_done = QtCore.Signal(int, str)


# =================================================================== 工程师设置弹窗（仪器自动扫描 + 角色 + 参数）
class SettingsDialog(QtWidgets.QDialog):
    def __init__(self, parent, cfg, log_fn):
        super().__init__(parent)
        self.setWindowTitle("仪器自动扫描与测试参数设置（工程师配置）")
        self.resize(760, 740)
        self.cfg = dict(cfg)
        self.log_fn = log_fn
        self.discovered = []
        self._scan_stop = threading.Event()
        self._scan_thread = None

        self._br = Bridge()
        self._br.scan_found.connect(self._on_scan_found)
        self._br.scan_prog.connect(self._on_scan_prog)
        self._br.scan_done.connect(self._on_scan_done)

        v = QtWidgets.QVBoxLayout(self)
        tabs = QtWidgets.QTabWidget()
        tabs.addTab(self._build_inst_tab(), "1. 仪器自动扫描与角色 / 频谱仪")
        tabs.addTab(self._build_spec_tab(), "2. 频点 / 驱动优化 / 线损 / 合格标准")
        v.addWidget(tabs, 1)

        btns = QtWidgets.QHBoxLayout()
        btn_ok = QtWidgets.QPushButton("保存并应用设置")
        btn_ok.setStyleSheet("font-weight:bold; background:#1565c0; color:white; padding:7px 20px")
        btn_ok.clicked.connect(self._save_and_accept)
        btn_cancel = QtWidgets.QPushButton("取消")
        btn_cancel.setStyleSheet("padding:7px 16px")
        btn_cancel.clicked.connect(self.reject)
        btns.addStretch()
        btns.addWidget(btn_ok)
        btns.addWidget(btn_cancel)
        v.addLayout(btns)

    def _build_inst_tab(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        c = self.cfg

        # 自动扫描
        gs = QtWidgets.QGroupBox("局域网仪器自动扫描")
        gv = QtWidgets.QVBoxLayout(gs)
        top = QtWidgets.QHBoxLayout()
        self.scan_subnet = QtWidgets.QComboBox()
        self.scan_subnet.setEditable(True)
        subnets = I.get_local_subnets()
        if c["scan_subnet"] and c["scan_subnet"] not in subnets:
            subnets.insert(0, c["scan_subnet"])
        self.scan_subnet.addItems(subnets)
        self.scan_subnet.setCurrentText(c["scan_subnet"])
        self.scan_port = QtWidgets.QSpinBox()
        self.scan_port.setRange(1, 65535)
        self.scan_port.setValue(int(c["scan_port"]))
        self.scan_port.setPrefix("端口:")
        self.scan_port.setFixedWidth(96)
        self.btn_scan = QtWidgets.QPushButton("🔍 自动扫描仪器")
        self.btn_scan.setStyleSheet("font-weight:bold; background:#1565c0; color:white; padding:5px 12px")
        self.btn_scan.clicked.connect(self._start_scan)
        self.btn_scan_stop = QtWidgets.QPushButton("停扫")
        self.btn_scan_stop.setEnabled(False)
        self.btn_scan_stop.clicked.connect(lambda: self._scan_stop.set())
        top.addWidget(QtWidgets.QLabel("网段:"))
        top.addWidget(self.scan_subnet, 1)
        top.addWidget(self.scan_port)
        top.addWidget(self.btn_scan)
        top.addWidget(self.btn_scan_stop)
        gv.addLayout(top)

        self.scan_prog = QtWidgets.QProgressBar()
        self.scan_prog.setFixedHeight(15)
        self.scan_prog.setFormat("点击“自动扫描仪器”搜索局域网中的信号源与频谱仪")
        gv.addWidget(self.scan_prog)

        self.scan_tbl = QtWidgets.QTableWidget(0, 5)
        self.scan_tbl.setHorizontalHeaderLabels(["IP 地址", "端口", "类型", "型号 / 序列号", "当前状态"])
        self.scan_tbl.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.scan_tbl.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.scan_tbl.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.scan_tbl.horizontalHeader().setSectionResizeMode(4, QtWidgets.QHeaderView.Stretch)
        self.scan_tbl.setMinimumHeight(135)
        gv.addWidget(self.scan_tbl)

        ar = QtWidgets.QHBoxLayout()
        for txt, fn in [
            ("设为发端LO (TX)", lambda: self._assign("tx")),
            ("设为收端LO (RX)", lambda: self._assign("rx")),
            ("设为中频源 (IF)", lambda: self._assign("if")),
            ("设为频谱仪 (SA)", lambda: self._assign("sa")),
            ("🔊 蜂鸣定位", self._beep_selected),
        ]:
            b = QtWidgets.QPushButton(txt)
            b.clicked.connect(fn)
            ar.addWidget(b)
        gv.addLayout(ar)
        v.addWidget(gs)

        # 信号源角色
        g = QtWidgets.QGroupBox("信号源角色分配")
        gl = QtWidgets.QGridLayout(g)
        for col, h in enumerate(["角色", "IP 地址", "端口", "倍频", "功率上限"]):
            gl.addWidget(QtWidgets.QLabel(f"<b>{h}</b>"), 0, col)
        self.ip, self.sg_port, self.mult, self.pmax = {}, {}, {}, {}
        unlocked = bool(c.get("unlock_pmax", False))
        for r, (k, name, hard) in enumerate([
            ("tx", "发端 LO 信号源", 3.0),
            ("rx", "收端 LO 信号源", 3.0),
            ("if", "中频信号源 (IF)", -7.0),
        ], 1):
            gl.addWidget(QtWidgets.QLabel(name), r, 0)
            self.ip[k] = QtWidgets.QLineEdit(c[f"{k}_ip"])
            self.sg_port[k] = QtWidgets.QSpinBox()
            self.sg_port[k].setRange(1, 65535)
            self.sg_port[k].setValue(int(c.get(f"{k}_port", 5025)))
            self.sg_port[k].setFixedWidth(72)
            self.mult[k] = QtWidgets.QSpinBox()
            self.mult[k].setRange(1, 64)
            self.mult[k].setValue(int(c[f"{k}_mult"]))
            self.mult[k].setFixedWidth(60)
            hi = 20.0 if unlocked else hard
            self.pmax[k] = dspin(-30, hi, min(c[f"{k}_pmax"], hi), 1, 0.5, "dBm")
            gl.addWidget(self.ip[k], r, 1)
            gl.addWidget(self.sg_port[k], r, 2)
            gl.addWidget(self.mult[k], r, 3)
            gl.addWidget(self.pmax[k], r, 4)

        sg_bar = QtWidgets.QHBoxLayout()
        btn_swap = QtWidgets.QPushButton("⇄ 互换发端/收端 LO")
        btn_swap.clicked.connect(self._swap_tx_rx)
        btn_sync = QtWidgets.QPushButton("↻ 读取同步倍频")
        btn_sync.clicked.connect(self._sync_mult)
        self.check_mult = QtWidgets.QCheckBox("连接时校验倍频")
        self.check_mult.setChecked(bool(c.get("check_mult", True)))
        self.unlock_pmax = QtWidgets.QCheckBox("放宽功率上限")
        self.unlock_pmax.setChecked(unlocked)
        self.unlock_pmax.toggled.connect(self._on_unlock)
        sg_bar.addWidget(btn_swap)
        sg_bar.addWidget(btn_sync)
        sg_bar.addWidget(self.check_mult)
        sg_bar.addWidget(self.unlock_pmax)
        gl.addLayout(sg_bar, 4, 0, 1, 5)
        v.addWidget(g)

        # 频谱仪设置
        g2 = QtWidgets.QGroupBox("测试频谱仪设置")
        f2 = QtWidgets.QGridLayout(g2)
        self.sa_ip = QtWidgets.QLineEdit(c["sa_ip"])
        self.sa_port = QtWidgets.QSpinBox()
        self.sa_port.setRange(1, 65535)
        self.sa_port.setValue(int(c.get("sa_port", 5025)))
        self.sa_port.setFixedWidth(72)
        self.sa_preset = QtWidgets.QComboBox()
        self.sa_preset.addItems(I.SA_PRESETS)
        self.sa_preset.setCurrentText(c.get("sa_preset", "Keysight N90xx"))
        self.sa_fmin = dspin(0.0, 50, c["sa_fmin"], 3, 0.01, "GHz")
        self.sa_fmax = dspin(1, 110, c["sa_fmax"], 2, 0.5, "GHz")
        self.sa_span = dspin(0.001, 500, c["sa_span_mhz"], 3, 0.5, "MHz")
        self.sa_rbw = dspin(0.01, 10000, c["sa_rbw_khz"], 2, 1, "kHz")
        self.sa_vbw = dspin(0.0, 10000, c.get("sa_vbw_khz", 0.0), 2, 1, "kHz")
        self.sa_vbw.setSpecialValueText("自动")
        self.sa_ref = dspin(-80, 30, c["sa_ref"], 1, 5, "dBm")
        self.sa_att = QtWidgets.QSpinBox()
        self.sa_att.setRange(-1, 70)
        self.sa_att.setSpecialValueText("自动")
        self.sa_att.setValue(int(c["sa_atten"]))
        self.sa_preamp = QtWidgets.QComboBox()
        self.sa_preamp.addItems(["默认", "ON", "OFF"])
        self.sa_preamp.setCurrentText(c.get("sa_preamp", "默认"))
        self.sa_avg = QtWidgets.QSpinBox()
        self.sa_avg.setRange(1, 1000)
        self.sa_avg.setValue(int(c["sa_avg"]))
        self.sa_peak_mode = QtWidgets.QComboBox()
        self.sa_peak_mode.addItems(["PEAK (Span内找峰)", "FIXED (中心定点读)"])
        self.sa_peak_mode.setCurrentIndex(1 if c.get("sa_peak_mode") == "FIXED" else 0)
        self.noise_thr = dspin(-160, 0, c["noise_thr"], 1, 1, "dBm")

        f2.addWidget(QtWidgets.QLabel("IP / 端口"), 0, 0)
        r0 = QtWidgets.QHBoxLayout()
        r0.addWidget(self.sa_ip, 1)
        r0.addWidget(self.sa_port)
        f2.addLayout(r0, 0, 1, 1, 3)
        f2.addWidget(QtWidgets.QLabel("型号预设"), 1, 0); f2.addWidget(self.sa_preset, 1, 1)
        f2.addWidget(QtWidgets.QLabel("测峰方式"), 1, 2); f2.addWidget(self.sa_peak_mode, 1, 3)
        f2.addWidget(QtWidgets.QLabel("频率下限"), 2, 0); f2.addWidget(self.sa_fmin, 2, 1)
        f2.addWidget(QtWidgets.QLabel("频率上限"), 2, 2); f2.addWidget(self.sa_fmax, 2, 3)
        f2.addWidget(QtWidgets.QLabel("Span"), 3, 0); f2.addWidget(self.sa_span, 3, 1)
        f2.addWidget(QtWidgets.QLabel("RBW"), 3, 2); f2.addWidget(self.sa_rbw, 3, 3)
        f2.addWidget(QtWidgets.QLabel("VBW"), 4, 0); f2.addWidget(self.sa_vbw, 4, 1)
        f2.addWidget(QtWidgets.QLabel("参考电平"), 4, 2); f2.addWidget(self.sa_ref, 4, 3)
        f2.addWidget(QtWidgets.QLabel("衰减(dB)"), 5, 0); f2.addWidget(self.sa_att, 5, 1)
        f2.addWidget(QtWidgets.QLabel("前置放大"), 5, 2); f2.addWidget(self.sa_preamp, 5, 3)
        f2.addWidget(QtWidgets.QLabel("平均次数"), 6, 0); f2.addWidget(self.sa_avg, 6, 1)
        f2.addWidget(QtWidgets.QLabel("底噪判据"), 6, 2); f2.addWidget(self.noise_thr, 6, 3)
        v.addWidget(g2)

        self.sim = QtWidgets.QCheckBox("仿真模式（离线演示/培训用，无需连接真实仪器）")
        self.sim.setChecked(bool(c["simulate"]))
        v.addWidget(self.sim)
        return w

    def _build_spec_tab(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        c = self.cfg

        # 频点设置
        g1 = QtWidgets.QGroupBox("背靠背零中频测试频点（默认 195–225 GHz / 中频 30 MHz–10 GHz）")
        f1 = QtWidgets.QFormLayout(g1)
        self.lo_fmin = dspin(50, 500, c["lo_fmin"], 2, 1, "GHz")
        self.lo_fmax = dspin(50, 500, c["lo_fmax"], 2, 1, "GHz")
        hr = QtWidgets.QHBoxLayout()
        hr.addWidget(self.lo_fmin); hr.addWidget(QtWidgets.QLabel("–")); hr.addWidget(self.lo_fmax)
        self.lo_offset_max = dspin(0.001, 100000, c["lo_offset_max_mhz"], 3, 10, "MHz")
        self.lo_offset_max.setToolTip("主界面“频差（收端 − 发端）”绝对值的上限，防止误填成外差。")
        self.zif_measure_mode = QtWidgets.QComboBox()
        self.zif_measure_mode.addItem("双音功率和（ZIF_SUM）", "SUM")
        self.zif_measure_mode.addItem("仅测高输出频点 f_IF + |δ|", "HIGH")
        self.zif_measure_mode.setCurrentIndex(0 if c.get("zif_measure_mode", "SUM") == "SUM" else 1)
        self.zif_measure_mode.setToolTip("记录两台混频器背靠背单音损耗。δ=0 时记录同频单音，SUM 在 δ≠0 时合成两音功率。")
        self.if_expr = QtWidgets.QLineEdit(c["if_expr"])
        self.if_expr.setToolTip("支持 起:步进:止 或多段混合，例如 0.03:0.5:10 或 0.03, 0.1, 0.5:0.5:10")
        self.if_info = QtWidgets.QLabel("")
        self.if_info.setStyleSheet("color:#1565c0")
        self.if_expr.textChanged.connect(self._update_if_info)
        hi_if = 20.0 if c.get("unlock_pmax") else -7.0
        self.p_if = dspin(-40, hi_if, min(c["p_if"], hi_if), 1, 0.5, "dBm")
        self.settle_lo = dspin(0, 10, c["settle_lo"], 2, 0.1, "s")
        self.settle_if = dspin(0, 5, c["settle_if"], 3, 0.01, "s")
        st_r = QtWidgets.QHBoxLayout()
        st_r.addWidget(QtWidgets.QLabel("LO稳定")); st_r.addWidget(self.settle_lo)
        st_r.addWidget(QtWidgets.QLabel("IF稳定")); st_r.addWidget(self.settle_if)
        self.prompt_path = QtWidgets.QCheckBox("切换通道前弹窗提示换线（弹窗前关闭 IF、TX、RX 全部 RF）")
        self.prompt_path.setChecked(c["prompt_path"])
        self.measure_2xlo_leakage = QtWidgets.QCheckBox("同时采集 LO 差频泄漏 |f_TX − f_RX|，单独保存")
        self.measure_2xlo_leakage.setChecked(bool(c.get("measure_2xlo_leakage", False)))
        self.rf_off_end = QtWidgets.QCheckBox("正常完成后关闭全部 RF")
        self.rf_off_end.setToolTip("停止或异常时始终关闭全部 RF。")
        self.rf_off_end.setChecked(c["rf_off_end"])

        f1.addRow("工作频率范围", hr)
        f1.addRow("最大频差", self.lo_offset_max)
        f1.addRow("零中频测量方式", self.zif_measure_mode)
        f1.addRow(self.measure_2xlo_leakage)
        f1.addRow("中频扫描频点 (GHz)", self.if_expr)
        f1.addRow("中频预览", self.if_info)
        f1.addRow("中频输入功率", self.p_if)
        f1.addRow("切换稳定时间", st_r)
        f1.addRow(self.prompt_path)
        f1.addRow(self.rf_off_end)
        v.addWidget(g1)
        self._update_if_info()

        # 驱动优化参数
        g2 = QtWidgets.QGroupBox("自动 LO 驱动功率优化参数")
        f2 = QtWidgets.QFormLayout(g2)
        self.acal_target = QtWidgets.QComboBox()
        self.acal_target.addItems(["BOTH (TX+RX 交替优化)", "TX_ONLY (仅优化发端)", "RX_ONLY (仅优化收端)"])
        self.acal_target.setCurrentIndex({"BOTH": 0, "TX_ONLY": 1, "RX_ONLY": 2}.get(c.get("acal_target", "BOTH"), 0))
        self.acal_flist = QtWidgets.QLineEdit(c["acal_flist"])
        self.acal_flist.setPlaceholderText("留空 = 沿用本次测试的发端频率")
        self.acal_flist.setToolTip("填发端本振频率 (GHz)，收端按主界面频差自动推算。支持逗号分隔、"
                                   "起:步进:止、起~止/点数，例如 200, 208, 216 或 200:4:216；留空则沿用本次测试的全部发端点。")
        self.acal_fif = dspin(0.03, 18, c["acal_fif"], 3, 0.5, "GHz")
        self.acal_plo = dspin(-30, 20, c["acal_plo"], 1, 1, "dBm")
        self.acal_phi = dspin(-30, 20, c["acal_phi"], 1, 0.5, "dBm")
        self.acal_floor = dspin(-40, 0, c["acal_floor"], 1, 1, "dBm")
        self.acal_coarse = dspin(0.2, 5, c["acal_coarse"], 1, 0.5, "dB")
        self.acal_fine = dspin(0.05, 2, c["acal_fine"], 2, 0.05, "dB")
        self.acal_knee = dspin(0.05, 3, c["acal_knee"], 2, 0.1, "dB")
        self.acal_margin = dspin(0, 6, c["acal_margin"], 2, 0.1, "dB")
        self.acal_iters = QtWidgets.QSpinBox()
        self.acal_iters.setRange(1, 5)
        self.acal_iters.setValue(int(c["acal_iters"]))
        f2.addRow("优化对象", self.acal_target)
        f2.addRow("优化发端频率 (GHz)", self.acal_flist)
        f2.addRow("优化中频", self.acal_fif)
        for title, items in (
            ("功率范围", (("起", self.acal_plo), ("止", self.acal_phi), ("最低", self.acal_floor))),
            ("步进", (("粗", self.acal_coarse), ("细", self.acal_fine))),
            ("拐点与轮数", (("拐点", self.acal_knee), ("余量+", self.acal_margin), ("轮数", self.acal_iters))),
        ):
            hb = QtWidgets.QHBoxLayout()
            for lb, wd in items:
                hb.addWidget(QtWidgets.QLabel(lb)); hb.addWidget(wd)
            f2.addRow(title, hb)
        v.addWidget(g2)

        # 线损与合格判定与结果目录
        g3 = QtWidgets.QGroupBox("线损补偿 / 合格判定 / 结果目录")
        f3 = QtWidgets.QFormLayout(g3)
        self.loss_in_file = QtWidgets.QLineEdit(c["loss_in_file"])
        self.loss_out_file = QtWidgets.QLineEdit(c["loss_out_file"])
        for lab, le in (("输入线损 CSV (中频源→发端)", self.loss_in_file),
                        ("输出线损 CSV (收端→频谱仪)", self.loss_out_file)):
            r = QtWidgets.QHBoxLayout()
            r.addWidget(le)
            b = QtWidgets.QPushButton("…"); b.setFixedWidth(32)
            b.clicked.connect(lambda _=False, x=le: self._pick_csv(x))
            r.addWidget(b)
            f3.addRow(lab, r)

        lim_r = QtWidgets.QHBoxLayout()
        self.enable_limit = QtWidgets.QCheckBox("启用 PASS/FAIL 自动判定，最大允许变频损耗 ≤")
        self.enable_limit.setChecked(bool(c.get("enable_limit", True)))
        self.max_loss_limit = dspin(5.0, 80.0, float(c.get("max_loss_limit", 35.0)), 1, 1.0, "dB")
        lim_r.addWidget(self.enable_limit)
        lim_r.addWidget(self.max_loss_limit)
        f3.addRow("合格标准", lim_r)

        dr = QtWidgets.QHBoxLayout()
        self.out_root = QtWidgets.QLineEdit(c["out_root"])
        bd = QtWidgets.QPushButton("…"); bd.setFixedWidth(32)
        bd.clicked.connect(self._pick_dir)
        dr.addWidget(self.out_root); dr.addWidget(bd)
        f3.addRow("结果根目录", dr)
        v.addWidget(g3)
        v.addStretch()

        sc = QtWidgets.QScrollArea()
        sc.setWidgetResizable(True)
        sc.setWidget(w)
        return sc

    # ---- 弹窗内动作
    def _update_if_info(self):
        try:
            pts = E.parse_list(self.if_expr.text(), dedup=True)
            if not pts:
                raise ValueError("为空")
            self.if_info.setText(f"共 {len(pts)} 点：{pts[0]*1e3:g} MHz → {pts[-1]:g} GHz")
            self.if_info.setStyleSheet("color:#1565c0")
        except Exception as e:
            self.if_info.setText(f"格式有误：{e}")
            self.if_info.setStyleSheet("color:#c62828")

    def _pick_csv(self, le):
        fn, _ = QtWidgets.QFileDialog.getOpenFileName(self, "选择线损 CSV", APP_DIR, "CSV (*.csv)")
        if fn:
            le.setText(fn)

    def _pick_dir(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "选择结果目录", self.out_root.text() or APP_DIR)
        if d:
            self.out_root.setText(d)

    def _start_scan(self):
        if self._scan_thread and self._scan_thread.is_alive():
            return
        spec = self.scan_subnet.currentText().strip()
        port = self.scan_port.value()
        sim = self.sim.isChecked()
        if not sim:
            try:
                I.expand_scan_targets(spec, default_port=port)
            except Exception as e:
                QtWidgets.QMessageBox.warning(self, "网段格式错误", str(e))
                return
        self.discovered.clear()
        self.scan_tbl.setRowCount(0)
        self._scan_stop.clear()
        self.btn_scan.setEnabled(False)
        self.btn_scan_stop.setEnabled(True)
        self.scan_prog.setValue(0)
        self.scan_prog.setFormat(f"正在扫描 {spec} (端口 {port})...")

        def worker():
            try:
                devs = I.discover_instruments(
                    spec, default_port=port, simulate=sim,
                    on_found=lambda d: self._br.scan_found.emit(d),
                    on_progress=lambda i, n: self._br.scan_prog.emit(i, n),
                    stop_evt=self._scan_stop,
                )
                self._br.scan_done.emit(len(devs), "")
            except Exception as e:
                self._br.scan_done.emit(0, str(e))

        self._scan_thread = threading.Thread(target=worker, daemon=True)
        self._scan_thread.start()

    @QtCore.Slot(object)
    def _on_scan_found(self, dev):
        self.discovered.append(dev)
        r = self.scan_tbl.rowCount()
        self.scan_tbl.insertRow(r)
        kind_cn = {"SG": "信号源", "SA": "频谱仪", "OTHER": "其他"}.get(dev.kind, dev.kind)
        model_txt = f"{dev.model} ({dev.serial})" if dev.model else dev.idn[:34]
        for col, txt in enumerate([dev.ip, str(dev.port), kind_cn, model_txt, dev.summary]):
            it = QtWidgets.QTableWidgetItem(txt)
            if col == 2:
                it.setForeground(QtGui.QBrush(QtGui.QColor("#1565c0" if dev.kind == "SG" else "#2e7d32")))
            self.scan_tbl.setItem(r, col, it)

    @QtCore.Slot(int, int)
    def _on_scan_prog(self, done, total):
        self.scan_prog.setMaximum(max(total, 1))
        self.scan_prog.setValue(done)
        self.scan_prog.setFormat(f"扫描进度：{done}/{total}（已发现 {len(self.discovered)} 台）")

    @QtCore.Slot(int, str)
    def _on_scan_done(self, _count, err):
        self.btn_scan.setEnabled(True)
        self.btn_scan_stop.setEnabled(False)
        self.scan_prog.setFormat(f"扫描出错：{err}" if err else f"扫描完成：共发现 {len(self.discovered)} 台（选中行后点下方按钮分配角色）")

    def _selected_dev(self):
        r = self.scan_tbl.currentRow()
        if r < 0 or r >= len(self.discovered):
            QtWidgets.QMessageBox.information(self, "提示", "请先在扫描列表中选中一台仪器")
            return None
        return self.discovered[r]

    def _assign(self, role):
        dev = self._selected_dev()
        if not dev:
            return
        if role in ("tx", "rx", "if"):
            if dev.kind == "SA":
                if QtWidgets.QMessageBox.question(self, "确认", f"{dev.ip} 被识别为频谱仪，仍设为信号源？") != QtWidgets.QMessageBox.Yes:
                    return
            self.ip[role].setText(dev.ip)
            self.sg_port[role].setValue(dev.port)
            if dev.mult >= 1:
                self.mult[role].setValue(int(round(dev.mult)))
            self.log_fn(f"已分配 {dev.ip} → {role.upper()} (×{self.mult[role].value()})")
        else:
            if dev.kind == "SG":
                if QtWidgets.QMessageBox.question(self, "确认", f"{dev.ip} 被识别为信号源，仍设为频谱仪？") != QtWidgets.QMessageBox.Yes:
                    return
            self.sa_ip.setText(dev.ip)
            self.sa_port.setValue(dev.port)
            if dev.sa_preset in I.SA_PRESETS:
                self.sa_preset.setCurrentText(dev.sa_preset)
            self.log_fn(f"已分配 {dev.ip} → 测试频谱仪 ({dev.sa_preset})")

    def _beep_selected(self):
        dev = self._selected_dev()
        if not dev:
            return
        try:
            msg = I.identify_instrument(dev.ip, dev.port, simulate=self.sim.isChecked())
            self.log_fn(msg)
            QtWidgets.QMessageBox.information(self, "仪器定位", msg)
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "定位失败", str(e))

    def _swap_tx_rx(self):
        a, b = self.ip["tx"].text(), self.ip["rx"].text()
        pa, pb = self.sg_port["tx"].value(), self.sg_port["rx"].value()
        ma, mb = self.mult["tx"].value(), self.mult["rx"].value()
        xa, xb = self.pmax["tx"].value(), self.pmax["rx"].value()
        self.ip["tx"].setText(b); self.ip["rx"].setText(a)
        self.sg_port["tx"].setValue(pb); self.sg_port["rx"].setValue(pa)
        self.mult["tx"].setValue(mb); self.mult["rx"].setValue(ma)
        self.pmax["tx"].setValue(xb); self.pmax["rx"].setValue(xa)
        self.log_fn(f"已互换发端/收端 LO：TX={b}, RX={a}")

    def _sync_mult(self):
        sim = self.sim.isChecked()
        res = []
        for k, nm in (("tx", "TX"), ("rx", "RX"), ("if", "IF")):
            try:
                m = I.query_sg_multiplier(self.ip[k].text().strip(), self.sg_port[k].value(), simulate=sim)
                if m >= 1:
                    self.mult[k].setValue(int(round(m)))
                res.append(f"{nm}=×{m:g}")
            except Exception as e:
                res.append(f"{nm}失败:{e}")
        msg = "同步倍频：" + "；".join(res)
        self.log_fn(msg)
        QtWidgets.QMessageBox.information(self, "同步倍频", msg)

    def _on_unlock(self, checked):
        if checked:
            r = QtWidgets.QMessageBox.warning(
                self, "安全提示", "默认硬限（LO ≤ 3 dBm，IF ≤ -7 dBm）用于保护硬件，确定放宽至 20 dBm？",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No,
            )
            if r != QtWidgets.QMessageBox.Yes:
                self.unlock_pmax.blockSignals(True)
                self.unlock_pmax.setChecked(False)
                self.unlock_pmax.blockSignals(False)
                return
            for k in ("tx", "rx", "if"):
                self.pmax[k].setMaximum(20.0)
            self.p_if.setMaximum(20.0)
        else:
            for k, h in (("tx", 3.0), ("rx", 3.0), ("if", -7.0)):
                self.pmax[k].setMaximum(h)
                if self.pmax[k].value() > h:
                    self.pmax[k].setValue(h)
            self.p_if.setMaximum(-7.0)
            if self.p_if.value() > -7.0:
                self.p_if.setValue(-7.0)

    def _save_and_accept(self):
        try:
            if self.lo_fmin.value() > self.lo_fmax.value():
                raise ValueError("工作频率下限不能大于上限")
            if self.acal_flist.text().strip():
                cal_pts = E.parse_list(self.acal_flist.text(), dedup=True)
                if not cal_pts:
                    raise ValueError("优化发端频率不能为空")
                if any(not np.isfinite(f) for f in cal_pts):
                    raise ValueError("优化发端频率必须为有限数值")
            if_pts = E.parse_list(self.if_expr.text(), dedup=True)
            if not if_pts:
                raise ValueError("中频频点不能为空")
            if self.p_if.value() > self.pmax["if"].value():
                raise ValueError("中频输入功率超过了中频源功率上限")
            endpoints = [(self.ip[k].text().strip(), self.sg_port[k].value()) for k in ("tx", "rx", "if")]
            endpoints.append((self.sa_ip.text().strip(), self.sa_port.value()))
            if any(not ip for ip, _port in endpoints):
                raise ValueError("仪器 IP 地址不能为空")
            if len(set(endpoints)) != len(endpoints):
                raise ValueError("TX、RX、IF 和频谱仪不能使用重复的 IP:端口")
            if self.acal_plo.value() > self.acal_phi.value():
                raise ValueError("驱动优化起始功率不能高于结束功率")
            target = ["BOTH", "TX_ONLY", "RX_ONLY"][self.acal_target.currentIndex()]
            target_limits = [self.pmax[k].value() for k in ("tx", "rx") if target == "BOTH" or target == k.upper() + "_ONLY"]
            if target_limits and self.acal_phi.value() > min(target_limits):
                raise ValueError("驱动优化结束功率超过所选信号源的功率上限")
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "参数有误", str(e))
            return

        c = self.cfg
        c["scan_subnet"] = self.scan_subnet.currentText().strip()
        c["scan_port"] = self.scan_port.value()
        for k in ("tx", "rx", "if"):
            c[f"{k}_ip"] = self.ip[k].text().strip()
            c[f"{k}_port"] = self.sg_port[k].value()
            c[f"{k}_mult"] = self.mult[k].value()
            c[f"{k}_pmax"] = self.pmax[k].value()
        c.update(
            check_mult=self.check_mult.isChecked(), unlock_pmax=self.unlock_pmax.isChecked(),
            sa_ip=self.sa_ip.text().strip(), sa_port=self.sa_port.value(),
            sa_preset=self.sa_preset.currentText(),
            sa_fmin=self.sa_fmin.value(), sa_fmax=self.sa_fmax.value(),
            sa_span_mhz=self.sa_span.value(), sa_rbw_khz=self.sa_rbw.value(),
            sa_vbw_khz=self.sa_vbw.value(), sa_ref=self.sa_ref.value(),
            sa_atten=self.sa_att.value(), sa_preamp=self.sa_preamp.currentText(),
            sa_avg=self.sa_avg.value(),
            sa_peak_mode="FIXED" if self.sa_peak_mode.currentIndex() == 1 else "PEAK",
            noise_thr=self.noise_thr.value(), simulate=self.sim.isChecked(),
            lo_fmin=self.lo_fmin.value(), lo_fmax=self.lo_fmax.value(),
            lo_offset_max_mhz=self.lo_offset_max.value(),
            zif_measure_mode=self.zif_measure_mode.currentData(),
            measure_2xlo_leakage=self.measure_2xlo_leakage.isChecked(),
            if_expr=self.if_expr.text().strip(), p_if=self.p_if.value(),
            settle_lo=self.settle_lo.value(), settle_if=self.settle_if.value(),
            prompt_path=self.prompt_path.isChecked(), rf_off_end=self.rf_off_end.isChecked(),
            acal_target=["BOTH", "TX_ONLY", "RX_ONLY"][self.acal_target.currentIndex()],
            acal_flist=self.acal_flist.text().strip(), acal_fif=self.acal_fif.value(),
            acal_plo=self.acal_plo.value(), acal_phi=self.acal_phi.value(), acal_floor=self.acal_floor.value(),
            acal_coarse=self.acal_coarse.value(), acal_fine=self.acal_fine.value(),
            acal_knee=self.acal_knee.value(), acal_margin=self.acal_margin.value(),
            acal_iters=self.acal_iters.value(),
            loss_in_file=self.loss_in_file.text().strip(), loss_out_file=self.loss_out_file.text().strip(),
            enable_limit=self.enable_limit.isChecked(), max_loss_limit=self.max_loss_limit.value(),
            out_root=self.out_root.text().strip() or os.path.join(APP_DIR, "Results"),
        )
        self._scan_stop.set()
        self.accept()

    def closeEvent(self, ev):
        self._scan_stop.set()
        super().closeEvent(ev)


# =================================================================== 主窗口（精简 3 步式批量测试界面）
class LiteMainWindow(QtWidgets.QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"太赫兹 IQ 混频背靠背零中频测试  195–225 GHz / 30 MHz–10 GHz  (v{APP_VERSION})")
        self.setWindowIcon(make_app_icon())
        self.resize(1440, 880)

        self.cfg = self._load_initial_cfg()
        self.br = Bridge()
        self.br.log.connect(self._append_log)
        self.br.point.connect(self._on_point)
        self.br.progress.connect(self._on_progress)
        self.br.cal_point.connect(self._on_cal_point)
        self.br.cal_result.connect(self._on_cal_result)
        self.br.phase.connect(self._on_phase)
        self.br.done.connect(self._on_done)
        self.br.ask.connect(self._on_ask)

        self._ask_evt = threading.Event()
        self._ask_ok = False
        self.inst = None
        self.engine = None
        self.worker = None

        self.all_rows = []
        self.current_run_rows = []
        self.capture_active = False
        self.expected_points = 0
        self.loss_vals = []
        self.curves = {}
        self.curve_data = {}
        self.limit_lines = {}
        self.cal_curves = {}
        self.cal_log = []
        self.loss_in = E.InterpTable()
        self.loss_out = E.InterpTable()
        self.out_dir = None
        self._current_dut_meta = {}
        self._lo_edited = False

        self._build_ui()
        self._load_losses()
        self._refresh_lo_status()
        self._refresh_inst_summary()
        self._refresh_drive_summary()
        self._load_batch_history()
        self._update_estimate()

    def _load_initial_cfg(self):
        c = dict(DEFAULTS)
        if os.path.exists(CFG_FILE):
            try:
                with open(CFG_FILE, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                c.update(loaded)
                migrate_lo_cfg(c, loaded)
            except Exception:
                pass
        elif os.path.exists(LEGACY_CFG):
            # 首次运行精简版：继承旧配置的仪器 IP/倍频/功率上限/线损，但保持 195-225G & 30M-10G 默认频段
            try:
                with open(LEGACY_CFG, encoding="utf-8") as fh:
                    old = json.load(fh)
                for k in ("tx_ip", "tx_mult", "tx_pmax", "rx_ip", "rx_mult", "rx_pmax",
                          "if_ip", "if_mult", "if_pmax", "sa_ip", "sa_ref", "sa_atten",
                          "sa_span_mhz", "sa_rbw_khz", "loss_in_file", "loss_out_file", "drive_rows"):
                    if k in old:
                        c[k] = old[k]
            except Exception:
                pass
        out_r = c.get("out_root", "")
        if not out_r or (getattr(sys, "frozen", False) and not os.path.isdir(os.path.dirname(out_r) or APP_DIR)):
            c["out_root"] = os.path.join(APP_DIR, "Results")
        return c

    # =================================================================== UI 构建
    def _build_ui(self):
        root = QtWidgets.QWidget()
        self.setCentralWidget(root)
        main_v = QtWidgets.QVBoxLayout(root)
        main_v.setContentsMargins(8, 6, 8, 8)
        main_v.setSpacing(6)

        # 顶部工具栏
        top_bar = QtWidgets.QFrame()
        top_bar.setFrameShape(QtWidgets.QFrame.StyledPanel)
        top_bar.setStyleSheet("QFrame { background:#f4f7fb; border:1px solid #d0dbe8; border-radius:6px; }")
        tb = QtWidgets.QHBoxLayout(top_bar)
        tb.setContentsMargins(10, 6, 10, 6)

        self.top_conn_lbl = QtWidgets.QLabel("● 仪器未连接")
        self.top_conn_lbl.setStyleSheet("font-size:11pt; font-weight:bold; color:#757575; border:none;")
        self.top_spec_lbl = QtWidgets.QLabel("")
        self.top_spec_lbl.setStyleSheet("color:#37474f; border:none;")

        self.btn_settings = QtWidgets.QPushButton("⚙ 仪器扫描与参数设置")
        self.btn_settings.setStyleSheet("padding:5px 12px; font-weight:bold;")
        self.btn_settings.clicked.connect(self.open_settings)

        btn_open_dir = QtWidgets.QPushButton("📂 打开结果目录")
        btn_open_dir.setStyleSheet("padding:5px 10px;")
        btn_open_dir.clicked.connect(self._open_results_dir)

        tb.addWidget(self.top_conn_lbl)
        tb.addSpacing(12)
        tb.addWidget(self.top_spec_lbl, 1)
        tb.addWidget(self.btn_settings)
        tb.addWidget(btn_open_dir)
        main_v.addWidget(top_bar)

        # 主体左右分栏
        body = QtWidgets.QHBoxLayout()
        body.setSpacing(8)
        body.addWidget(self._build_left_panel(), 0)
        body.addWidget(self._build_right_panel(), 1)
        main_v.addLayout(body, 1)

    def _build_left_panel(self):
        panel = QtWidgets.QWidget()
        panel.setFixedWidth(385)
        v = QtWidgets.QVBoxLayout(panel)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)
        c = self.cfg

        # ---- 步骤 1：仪器连接
        g1 = QtWidgets.QGroupBox("第 1 步：连接测试仪器")
        g1.setStyleSheet("QGroupBox { font-weight:bold; font-size:10pt; }")
        v1 = QtWidgets.QVBoxLayout(g1)
        self.inst_brief = QtWidgets.QLabel("")
        self.inst_brief.setWordWrap(True)
        self.inst_brief.setStyleSheet("font-weight:normal; color:#455a64; font-size:8.5pt;")
        v1.addWidget(self.inst_brief)
        r1 = QtWidgets.QHBoxLayout()
        self.btn_conn = QtWidgets.QPushButton("🔗 连接 / 检查仪器")
        self.btn_conn.setMinimumHeight(38)
        self.btn_conn.setStyleSheet("font-size:10.5pt; font-weight:bold; background:#1565c0; color:white; border-radius:4px;")
        self.btn_conn.clicked.connect(self.connect_instruments)
        self.btn_disc = QtWidgets.QPushButton("断开")
        self.btn_disc.setMinimumHeight(38)
        self.btn_disc.setFixedWidth(72)
        self.btn_disc.clicked.connect(self.disconnect_instruments)
        r1.addWidget(self.btn_conn, 1)
        r1.addWidget(self.btn_disc)
        v1.addLayout(r1)
        v.addWidget(g1)

        # ---- 步骤 2：被测器件信息 & 通道 & 驱动优化
        g2 = QtWidgets.QGroupBox("第 2 步：填写被测器件信息与测试项")
        g2.setStyleSheet("QGroupBox { font-weight:bold; font-size:10pt; }")
        v2 = QtWidgets.QVBoxLayout(g2)

        f2 = QtWidgets.QFormLayout()
        dut_row = QtWidgets.QHBoxLayout()
        self.dut_id = QtWidgets.QLineEdit(c["dut_id"])
        self.dut_id.setStyleSheet("font-size:11pt; font-weight:bold; padding:4px;")
        self.auto_inc = QtWidgets.QCheckBox("测完+1")
        self.auto_inc.setChecked(bool(c.get("auto_inc_dut", True)))
        self.auto_inc.setStyleSheet("font-weight:normal;")
        dut_row.addWidget(self.dut_id, 1)
        dut_row.addWidget(self.auto_inc)
        f2.addRow("器件编号:", dut_row)

        self.dut_note = QtWidgets.QLineEdit(c.get("dut_note", ""))
        self.dut_note.setPlaceholderText("选填：批次 / 模块序号 / 备注")
        self.dut_note.setStyleSheet("font-weight:normal; padding:3px;")
        f2.addRow("备注说明:", self.dut_note)
        v2.addLayout(f2)

        lbl_ch = QtWidgets.QLabel("测试通道（多选时每路自动弹窗提示换线）：")
        lbl_ch.setStyleSheet("font-weight:normal; margin-top:4px;")
        v2.addWidget(lbl_ch)
        ch_row = QtWidgets.QHBoxLayout()
        self.path_cb = {}
        for p in E.PATHS:
            cb = QtWidgets.QCheckBox(p)
            cb.setChecked(p in c["paths"])
            cb.setStyleSheet("font-size:10pt; font-weight:bold;")
            cb.toggled.connect(self._update_estimate)
            self.path_cb[p] = cb
            ch_row.addWidget(cb)
        v2.addLayout(ch_row)
        v2.addWidget(self._build_lo_box())

        line = QtWidgets.QFrame()
        line.setFrameShape(QtWidgets.QFrame.HLine)
        line.setStyleSheet("color:#cfd8dc;")
        v2.addWidget(line)

        self.opt_before = QtWidgets.QCheckBox("测试前先自动优化 LO 驱动功率（换新器件建议勾选）")
        self.opt_before.setChecked(bool(c.get("opt_before_test", True)))
        self.opt_before.setStyleSheet("font-weight:bold; color:#00695c;")
        self.opt_before.toggled.connect(self._update_estimate)
        v2.addWidget(self.opt_before)

        self.drive_brief = QtWidgets.QLabel("")
        self.drive_brief.setStyleSheet("font-weight:normal; color:#546e7a; font-size:8.5pt;")
        v2.addWidget(self.drive_brief)

        drv_row = QtWidgets.QHBoxLayout()
        self.btn_cal_only = QtWidgets.QPushButton("仅优化驱动功率")
        self.btn_cal_only.setStyleSheet("font-weight:normal; padding:4px;")
        self.btn_cal_only.clicked.connect(self.run_cal_only)
        btn_view_drv = QtWidgets.QPushButton("查看/导入驱动表")
        btn_view_drv.setStyleSheet("font-weight:normal; padding:4px;")
        btn_view_drv.clicked.connect(lambda: self.right.setCurrentIndex(1))
        drv_row.addWidget(self.btn_cal_only)
        drv_row.addWidget(btn_view_drv)
        v2.addLayout(drv_row)
        v.addWidget(g2)

        # ---- 步骤 3：一键开始测试
        g3 = QtWidgets.QGroupBox("第 3 步：执行测试")
        g3.setStyleSheet("QGroupBox { font-weight:bold; font-size:10pt; }")
        v3 = QtWidgets.QVBoxLayout(g3)

        self.btn_start = QtWidgets.QPushButton("▶  一键开始测试")
        self.btn_start.setMinimumHeight(52)
        self.btn_start.setStyleSheet(
            "QPushButton { font-size:13pt; font-weight:bold; background:#2e7d32; color:white; border-radius:6px; }"
            "QPushButton:hover { background:#1b5e20; }"
            "QPushButton:disabled { background:#a5d6a7; }"
        )
        self.btn_start.clicked.connect(self.run_one_click_test)
        v3.addWidget(self.btn_start)

        ctrl_row = QtWidgets.QHBoxLayout()
        self.btn_pause = QtWidgets.QPushButton("暂停")
        self.btn_pause.setCheckable(True)
        self.btn_pause.setMinimumHeight(34)
        self.btn_pause.toggled.connect(self._toggle_pause)
        self.btn_stop = QtWidgets.QPushButton("■ 停止测试")
        self.btn_stop.setMinimumHeight(34)
        self.btn_stop.clicked.connect(self.stop)
        ctrl_row.addWidget(self.btn_pause)
        ctrl_row.addWidget(self.btn_stop)
        v3.addLayout(ctrl_row)

        self.btn_rfoff = QtWidgets.QPushButton("⛔  紧急关闭全部 RF")
        self.btn_rfoff.setMinimumHeight(40)
        self.btn_rfoff.setStyleSheet(
            "QPushButton { font-size:10.5pt; font-weight:bold; background:#c62828; color:white; border-radius:5px; }"
            "QPushButton:hover { background:#8e0000; }"
        )
        self.btn_rfoff.clicked.connect(self.rf_off_all)
        v3.addWidget(self.btn_rfoff)

        self.prog = QtWidgets.QProgressBar()
        self.prog.setMinimumHeight(20)
        v3.addWidget(self.prog)

        self.status = QtWidgets.QLabel("就绪")
        self.status.setWordWrap(True)
        self.status.setStyleSheet("font-weight:normal; color:#37474f; font-size:9pt;")
        v3.addWidget(self.status)
        v.addWidget(g3)

        # 操作小提示
        tip = QtWidgets.QLabel(
            "操作提示：\n"
            "• 更换新 IQ 混频器后，输入器件编号直接点【一键开始测试】。\n"
            "• 换线前 IF、TX、RX 三台源 RF 全部关闭，结果保存到批量台账。"
        )
        tip.setWordWrap(True)
        tip.setStyleSheet("color:#607d8b; font-size:8.5pt; padding:4px;")
        v.addWidget(tip)
        v.addStretch()

        self._set_running(False)
        return panel

    def _build_lo_box(self):
        """本振设置：左栏发端（固定 / 扫描），右栏收端（相对发端的频差）。"""
        c = self.cfg
        box = QtWidgets.QFrame()
        box.setObjectName("loBox")
        box.setStyleSheet("#loBox { border:1px solid #cfd8dc; border-radius:4px; }"
                          " QLabel, QCheckBox, QDoubleSpinBox { font-weight:normal; }")
        outer = QtWidgets.QVBoxLayout(box)
        outer.setContentsMargins(6, 4, 6, 4)
        outer.setSpacing(3)
        cols = QtWidgets.QHBoxLayout()
        cols.setSpacing(6)

        def ghz_spin(val, dec=4, step=1.0, lo=50.0, hi=500.0):
            w = dspin(lo, hi, float(val), dec, step)
            w.setMinimumWidth(78)
            return w

        # 左栏：发端
        left = QtWidgets.QVBoxLayout()
        left.setSpacing(2)
        head = QtWidgets.QHBoxLayout()
        lbl_tx = QtWidgets.QLabel("发端本振 (GHz)")
        lbl_tx.setStyleSheet("font-weight:bold;")
        self.lo_tx_scan = QtWidgets.QCheckBox("扫描")
        self.lo_tx_scan.setChecked(bool(c.get("lo_tx_scan", False)))
        self.lo_tx_scan.setToolTip("不勾选：只测一个发端频率；勾选：按起点、终点、步进扫描发端，收端始终 = 发端 + 频差。")
        head.addWidget(lbl_tx)
        head.addStretch()
        head.addWidget(self.lo_tx_scan)
        left.addLayout(head)

        self.lo_tx_stack = QtWidgets.QStackedWidget()
        fixed_page = QtWidgets.QWidget()
        fl = QtWidgets.QFormLayout(fixed_page)
        fl.setContentsMargins(0, 0, 0, 0)
        self.lo_tx_fixed = ghz_spin(c.get("lo_tx_fixed", 200.0))
        self.lo_tx_fixed.setToolTip("信号源面板倍频后显示值")
        fl.addRow("频率", self.lo_tx_fixed)
        scan_page = QtWidgets.QWidget()
        sl = QtWidgets.QFormLayout(scan_page)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setVerticalSpacing(2)
        self.lo_tx_start = ghz_spin(c.get("lo_tx_start", 200.0))
        self.lo_tx_stop = ghz_spin(c.get("lo_tx_stop", 216.0))
        self.lo_tx_step = ghz_spin(c.get("lo_tx_step", 1.0), step=0.1, lo=0.0001, hi=100.0)
        self.lo_tx_step.setToolTip("终点不在步进格点上时，终点也会测")
        sl.addRow("起点", self.lo_tx_start)
        sl.addRow("终点", self.lo_tx_stop)
        sl.addRow("步进", self.lo_tx_step)
        self.lo_tx_stack.addWidget(fixed_page)
        self.lo_tx_stack.addWidget(scan_page)
        self.lo_tx_stack.setCurrentIndex(1 if self.lo_tx_scan.isChecked() else 0)
        left.addWidget(self.lo_tx_stack, 0, QtCore.Qt.AlignTop)
        left.addStretch()

        sep = QtWidgets.QFrame()
        sep.setFrameShape(QtWidgets.QFrame.VLine)
        sep.setStyleSheet("color:#cfd8dc;")

        # 右栏：收端
        right = QtWidgets.QVBoxLayout()
        right.setSpacing(2)
        lbl_rx = QtWidgets.QLabel("收端本振")
        lbl_rx.setStyleSheet("font-weight:bold;")
        right.addWidget(lbl_rx)
        right.addWidget(QtWidgets.QLabel("频差 收端−发端 (MHz)"))
        self.lo_offset = dspin(-100000.0, 100000.0, float(c.get("lo_offset_mhz", 160.0)), 3, 10.0)
        self.lo_offset.setToolTip("可填负数：正值收端高于发端，负值收端低于发端。不能为 0，绝对值不小于频谱仪 Span、不大于设置页“最大频差”。")
        right.addWidget(self.lo_offset)
        self.lo_rx_lbl = QtWidgets.QLabel("")
        self.lo_rx_lbl.setWordWrap(True)
        self.lo_rx_lbl.setStyleSheet("color:#1565c0;")
        right.addWidget(self.lo_rx_lbl)
        self.lo_side_lbl = QtWidgets.QLabel("")
        self.lo_side_lbl.setWordWrap(True)
        self.lo_side_lbl.setStyleSheet("color:#546e7a; font-size:8.5pt;")
        right.addWidget(self.lo_side_lbl)
        right.addStretch()

        cols.addLayout(left, 1)
        cols.addWidget(sep)
        cols.addLayout(right, 1)
        outer.addLayout(cols)

        self.lo_count_lbl = QtWidgets.QLabel("")
        self.lo_count_lbl.setWordWrap(True)
        outer.addWidget(self.lo_count_lbl)

        self.lo_tx_scan.toggled.connect(self._on_lo_scan_toggled)
        for w in (self.lo_tx_fixed, self.lo_tx_start, self.lo_tx_stop, self.lo_tx_step, self.lo_offset):
            w.valueChanged.connect(self._on_lo_changed)
        return box

    def _make_kpi_card(self, title, init_val="--", bg="#ffffff", fg="#1565c0"):
        box = QtWidgets.QFrame()
        box.setFrameShape(QtWidgets.QFrame.StyledPanel)
        box.setStyleSheet(f"QFrame {{ background:{bg}; border:1px solid #cfd8dc; border-radius:6px; }}")
        lv = QtWidgets.QVBoxLayout(box)
        lv.setContentsMargins(10, 6, 10, 6)
        lv.setSpacing(2)
        t = QtWidgets.QLabel(title)
        t.setStyleSheet("color:#607d8b; font-size:8.5pt; border:none;")
        val = QtWidgets.QLabel(init_val)
        val.setStyleSheet(f"color:{fg}; font-size:15pt; font-weight:bold; border:none;")
        lv.addWidget(t)
        lv.addWidget(val)
        return box, val

    def _build_right_panel(self):
        panel = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(panel)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(6)

        # 顶部 4 张关键结果卡片
        kpi_row = QtWidgets.QHBoxLayout()
        kpi_row.setSpacing(8)
        box_dut, self.kpi_dut = self._make_kpi_card("当前器件编号", self.cfg["dut_id"], "#f8fbff", "#1565c0")
        box_min, self.kpi_min = self._make_kpi_card("本次有效点最小损耗", "-- dB", "#f8fff8", "#2e7d32")
        box_avg, self.kpi_avg = self._make_kpi_card("本次有效点平均损耗", "-- dB", "#f8fbff", "#00695c")
        self.kpi_max_box, self.kpi_max = self._make_kpi_card("本次最大损耗 / 完整性判定", "--", "#fafafa", "#37474f")
        for box in (box_dut, box_min, box_avg, self.kpi_max_box):
            kpi_row.addWidget(box, 1)
        v.addLayout(kpi_row)

        # 3 个清晰标签页
        self.right = QtWidgets.QTabWidget()
        self.right.addTab(self._tab_loss_plot(), "1. 变频损耗曲线 (30M–10GHz)")
        self.right.addTab(self._tab_drive_view(), "2. LO 驱动功率优化")
        self.right.addTab(self._tab_batch_log(), "3. 批量测试台账 & 日志")
        v.addWidget(self.right, 1)
        return panel

    def _tab_loss_plot(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(4, 4, 4, 4)

        bar = QtWidgets.QHBoxLayout()
        self.cb_show_tones = QtWidgets.QCheckBox("显示双音合成中的单音分量（ZIF_USB/LSB）")
        self.cb_show_tones.setChecked(bool(self.cfg.get("plot_zif_tones", False)))
        self.cb_show_tones.toggled.connect(self._replot_loss)
        btn_load = QtWidgets.QPushButton("载入历史 CSV")
        btn_load.clicked.connect(self._load_results_csv)
        self.btn_load_results = btn_load
        btn_png = QtWidgets.QPushButton("导出曲线 PNG")
        btn_png.clicked.connect(self._export_png)
        btn_clr = QtWidgets.QPushButton("清空视图")
        btn_clr.clicked.connect(self._clear_plots)
        self.btn_clear_plots = btn_clr
        bar.addWidget(self.cb_show_tones)
        bar.addStretch()
        bar.addWidget(btn_load)
        bar.addWidget(btn_png)
        bar.addWidget(btn_clr)
        v.addLayout(bar)

        gw = pg.GraphicsLayoutWidget()
        gw.setBackground("w")
        self.plots = {}
        self.limit_lines = {}
        for i, p in enumerate(E.PATHS):
            pl = gw.addPlot(row=i // 2, col=i % 2, title=f"<b>{p} 通道</b>  (发端 {p[0]} → 收端 {p[2]})")
            pl.showGrid(x=True, y=True, alpha=0.3)
            pl.setLabel("bottom", "中频频率 (GHz)")
            pl.setLabel("left", "变频损耗 (dB)")
            pl.addLegend(offset=(5, 5), labelTextSize="8.5pt")
            lim = pg.InfiniteLine(angle=0, movable=False,
                                  pen=pg.mkPen("#d32f2f", width=1.4, style=QtCore.Qt.DashLine))
            pl.addItem(lim)
            self.plots[p] = pl
            self.limit_lines[p] = lim
        self.plot_widget = gw
        self._update_limit_lines()
        v.addWidget(gw, 1)
        return w

    def _tab_drive_view(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(4, 4, 4, 4)

        split = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        self.cal_plot = pg.PlotWidget(background="w")
        self.cal_plot.showGrid(x=True, y=True, alpha=0.3)
        self.cal_plot.setLabel("bottom", "LO 源功率 (dBm)")
        self.cal_plot.setLabel("left", "变频损耗 (dB，越低越好)")
        self.cal_plot.addLegend(offset=(5, 5), labelTextSize="8.5pt")
        split.addWidget(self.cal_plot)

        tbl_box = QtWidgets.QGroupBox("当前生效的 LO 驱动功率表（自动优化结果会实时写入此处）")
        tv = QtWidgets.QVBoxLayout(tbl_box)
        self.drive_tbl = QtWidgets.QTableWidget(0, 4)
        self.drive_tbl.setHorizontalHeaderLabels(["TX 本振频率 (GHz)", "TX 面板功率 (dBm)",
                                                  "RX 本振频率 (GHz)", "RX 面板功率 (dBm)"])
        self.drive_tbl.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        for r in self.cfg["drive_rows"]:
            self._add_drive_row(*r)
        tv.addWidget(self.drive_tbl)
        hb = QtWidgets.QHBoxLayout()
        self.drive_edit_buttons = []
        for txt, fn in [("添加行", lambda: self._add_drive_row(210, -5, -5)),
                        ("删除选中行", self._del_drive_row),
                        ("导入驱动表 CSV", self._load_drive_csv),
                        ("导出驱动表 CSV", self._save_drive_csv)]:
            b = QtWidgets.QPushButton(txt)
            b.clicked.connect(fn)
            if txt != "导出驱动表 CSV":
                self.drive_edit_buttons.append(b)
            hb.addWidget(b)
        hb.addStretch()
        tv.addLayout(hb)
        split.addWidget(tbl_box)
        split.setSizes([420, 260])
        v.addWidget(split)
        return w

    def _tab_batch_log(self):
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        v.setContentsMargins(4, 4, 4, 4)

        split = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        top_w = QtWidgets.QWidget()
        tv = QtWidgets.QVBoxLayout(top_w)
        tv.setContentsMargins(0, 0, 0, 0)
        hb = QtWidgets.QHBoxLayout()
        hb.addWidget(QtWidgets.QLabel("<b>批量测试台账</b>（双击某行直接打开该器件结果文件夹）"))
        hb.addStretch()
        btn_xlsx = QtWidgets.QPushButton("导出台账 Excel (.xlsx)")
        btn_xlsx.clicked.connect(self._export_batch_xlsx)
        btn_csv = QtWidgets.QPushButton("打开台账 CSV")
        btn_csv.clicked.connect(self._open_batch_csv)
        hb.addWidget(btn_xlsx)
        hb.addWidget(btn_csv)
        tv.addLayout(hb)

        self.batch_tbl = QtWidgets.QTableWidget(0, len(BATCH_COLS))
        self.batch_tbl.setHorizontalHeaderLabels(BATCH_HEADERS)
        self.batch_tbl.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.batch_tbl.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.batch_tbl.horizontalHeader().setSectionResizeMode(len(BATCH_COLS) - 1, QtWidgets.QHeaderView.Stretch)
        self.batch_tbl.cellDoubleClicked.connect(self._open_batch_row_dir)
        tv.addWidget(self.batch_tbl)
        split.addWidget(top_w)

        log_w = QtWidgets.QWidget()
        lv = QtWidgets.QVBoxLayout(log_w)
        lv.setContentsMargins(0, 0, 0, 0)
        lh = QtWidgets.QHBoxLayout()
        lh.addWidget(QtWidgets.QLabel("<b>运行日志</b>"))
        lh.addStretch()
        bclr = QtWidgets.QPushButton("清空日志")
        bclr.clicked.connect(lambda: self.logw.clear())
        lh.addWidget(bclr)
        lv.addLayout(lh)
        self.logw = QtWidgets.QPlainTextEdit(readOnly=True)
        self.logw.setMaximumBlockCount(20000)
        lv.addWidget(self.logw)
        split.addWidget(log_w)
        split.setSizes([380, 260])
        v.addWidget(split)
        return w

    # =================================================================== 设置与配置同步
    def open_settings(self):
        if self.worker and self.worker.is_alive():
            QtWidgets.QMessageBox.warning(self, "测试进行中", "请先停止当前测试再修改仪器或测试参数")
            return
        self._sync_main_to_cfg()
        dlg = SettingsDialog(self, self.cfg, self._append_log)
        if dlg.exec() == QtWidgets.QDialog.Accepted:
            old_driver_cfg = tuple(self.cfg.get(key) for key in DRIVER_KEYS)
            self.cfg.update(dlg.cfg)
            self.save_cfg()
            self._load_losses()
            self._refresh_lo_status()
            self._refresh_inst_summary()
            self._update_limit_lines()
            self._update_estimate()
            new_driver_cfg = tuple(self.cfg.get(key) for key in DRIVER_KEYS)
            if self.inst and old_driver_cfg != new_driver_cfg:
                self.disconnect_instruments()
                self._append_log("连接参数已变更，请确认 RF OFF 并重新连接" if self.inst else
                                 "连接参数已变更，旧驱动已断开，请重新连接")

    def _lo_blocked_reason(self):
        if self._lo_edited:
            return ""
        return str(self.cfg.get("lo_cfg_invalid", "")).strip()

    def _current_lo_spec(self):
        c = self.cfg
        return dict(
            lo_tx_scan=self.lo_tx_scan.isChecked(),
            lo_tx_fixed=self.lo_tx_fixed.value(),
            lo_tx_start=self.lo_tx_start.value(),
            lo_tx_stop=self.lo_tx_stop.value(),
            lo_tx_step=self.lo_tx_step.value(),
            lo_offset_mhz=self.lo_offset.value(),
            lo_offset_max_mhz=float(c.get("lo_offset_max_mhz", DEFAULTS["lo_offset_max_mhz"])),
            lo_fmin=float(c.get("lo_fmin", DEFAULTS["lo_fmin"])),
            lo_fmax=float(c.get("lo_fmax", DEFAULTS["lo_fmax"])),
            sa_span_mhz=float(c.get("sa_span_mhz", DEFAULTS["sa_span_mhz"])),
        )

    def _sync_lo_to_cfg(self):
        self.cfg["lo_tx_scan"] = self.lo_tx_scan.isChecked()
        self.cfg["lo_tx_fixed"] = self.lo_tx_fixed.value()
        self.cfg["lo_tx_start"] = self.lo_tx_start.value()
        self.cfg["lo_tx_stop"] = self.lo_tx_stop.value()
        self.cfg["lo_tx_step"] = self.lo_tx_step.value()
        self.cfg["lo_offset_mhz"] = self.lo_offset.value()

    def _on_lo_scan_toggled(self, checked):
        self.lo_tx_stack.setCurrentIndex(1 if checked else 0)
        self._on_lo_changed()

    def _on_lo_changed(self, *_args):
        self._lo_edited = True
        self._sync_lo_to_cfg()
        self._refresh_lo_status()
        self._refresh_inst_summary()
        self._update_estimate()

    def _refresh_lo_status(self):
        spec = self._current_lo_spec()
        offset_mhz = spec["lo_offset_mhz"]
        dz = offset_mhz / 1000.0
        if spec["lo_tx_scan"]:
            start, stop = spec["lo_tx_start"], spec["lo_tx_stop"]
            if start > stop:
                self.lo_rx_lbl.setText("收端 --")
            elif abs(start - stop) < 1e-12:
                self.lo_rx_lbl.setText(f"收端 {_fmt_ghz(start + dz)} GHz")
            else:
                self.lo_rx_lbl.setText(f"收端 {_fmt_ghz(start + dz)}～{_fmt_ghz(stop + dz)} GHz")
        else:
            self.lo_rx_lbl.setText(f"收端 {_fmt_ghz(spec['lo_tx_fixed'] + dz)} GHz")

        mode = self.cfg.get("zif_measure_mode", "SUM")
        if mode == "SUM":
            self.lo_side_lbl.setText("两边带功率求和（f_IF ± |Δ|）")
        elif offset_mhz > 0:
            self.lo_side_lbl.setText("读发端下边带（f_IF + |Δ|）")
        elif offset_mhz < 0:
            self.lo_side_lbl.setText("读发端上边带（f_IF + |Δ|）")
        else:
            self.lo_side_lbl.setText("")

        blocked = self._lo_blocked_reason()
        if blocked:
            self.lo_count_lbl.setText(blocked)
            self.lo_count_lbl.setStyleSheet("color:#c62828;")
            return
        try:
            pairs = E.build_lo_pairs(spec)
        except ValueError as exc:
            self.lo_count_lbl.setText(str(exc))
            self.lo_count_lbl.setStyleSheet("color:#c62828;")
        else:
            self.lo_count_lbl.setText(f"本振 {len(pairs)} 组，频差 {_fmt_offset_mhz(offset_mhz)} MHz")
            self.lo_count_lbl.setStyleSheet("")

    def _sync_main_to_cfg(self):
        self.cfg["dut_id"] = self.dut_id.text().strip() or "IQ_001"
        self.cfg["auto_inc_dut"] = self.auto_inc.isChecked()
        self.cfg["dut_note"] = self.dut_note.text().strip()
        self.cfg["paths"] = [p for p, cb in self.path_cb.items() if cb.isChecked()]
        self._sync_lo_to_cfg()
        self.cfg["opt_before_test"] = self.opt_before.isChecked()
        self.cfg["plot_zif_tones"] = self.cb_show_tones.isChecked()
        try:
            self.cfg["drive_rows"] = self._drive_rows(check_limits=False)
        except ValueError:
            pass

    def save_cfg(self):
        self._sync_main_to_cfg()
        if self._lo_edited:
            try:
                E.build_lo_pairs(self.cfg)
            except ValueError:
                pass
            else:
                self.cfg["lo_cfg_invalid"] = ""
                for legacy_key in ("zif_pairs", "zif_list", "zif_offset_mhz"):
                    self.cfg.pop(legacy_key, None)
                self._lo_edited = False
        with open(CFG_FILE, "w", encoding="utf-8") as fh:
            json.dump(self.cfg, fh, ensure_ascii=False, indent=2)

    def _refresh_inst_summary(self):
        c = self.cfg
        mode_tag = "【仿真模式】" if c["simulate"] else "【实机模式】"
        self.inst_brief.setText(
            f"{mode_tag} 发端TX: {c['tx_ip']}(×{c['tx_mult']}) | 收端RX: {c['rx_ip']}(×{c['rx_mult']})\n"
            f"中频IF: {c['if_ip']}(×{c['if_mult']}) | 频谱仪SA: {c['sa_ip']} ({c['sa_preset']})"
        )
        lim_txt = f"合格≤{c['max_loss_limit']:g} dB" if c["enable_limit"] else "仅记录"
        spec = self._current_lo_spec()
        if self._lo_blocked_reason():
            lo_txt = "本振: 待重新设置"
        elif spec["lo_tx_scan"]:
            lo_txt = (f"发端 {_fmt_ghz(spec['lo_tx_start'])}～{_fmt_ghz(spec['lo_tx_stop'])}"
                      f"/{_fmt_ghz(spec['lo_tx_step'])} GHz，频差 {_fmt_offset_mhz(spec['lo_offset_mhz'])} MHz")
        else:
            lo_txt = f"发端 {_fmt_ghz(spec['lo_tx_fixed'])} GHz，频差 {_fmt_offset_mhz(spec['lo_offset_mhz'])} MHz"
        self.top_spec_lbl.setText(
            f"{lo_txt}，"
            f"{'双音功率和' if c.get('zif_measure_mode', 'SUM') == 'SUM' else '高输出单音'}  |  "
            f"IF: {c['if_expr']} GHz  |  {lim_txt}"
        )

    def _refresh_drive_summary(self):
        n = self.drive_tbl.rowCount()
        if n == 0:
            self.drive_brief.setText("当前驱动表：空（请勾选上方自动优化或导入 CSV）")
            return
        try:
            rows = self._drive_rows(check_limits=False)
            fs = [r[0] for r in rows]
            self.drive_brief.setText(f"当前驱动表：{min(fs):g}–{max(fs):g} GHz，共 {len(rows)} 个频点")
        except ValueError:
            self.drive_brief.setText(f"当前驱动表：共 {n} 行（存在无效数据）")

    def _update_limit_lines(self):
        show = bool(self.cfg.get("enable_limit", True))
        val = float(self.cfg.get("max_loss_limit", 35.0))
        for lim in self.limit_lines.values():
            lim.setValue(val)
            lim.setVisible(show)

    def _load_losses(self):
        self.loss_load_warnings = []
        for attr, key in (("loss_in", "loss_in_file"), ("loss_out", "loss_out_file")):
            p = self.cfg.get(key, "").strip()
            if not p:
                setattr(self, attr, E.InterpTable())
                continue
            try:
                t = E.InterpTable.load_csv(p)
                if not t.f.size:
                    raise ValueError("没有可用的有限数值行")
                setattr(self, attr, t)
                self._append_log(f"已载入线损 {p}（{t.f.size} 点）")
            except (OSError, ValueError, IndexError) as exc:
                setattr(self, attr, E.InterpTable())
                warning = f"线损文件 {p} 读取失败：{exc}，当前未补偿"
                self.loss_load_warnings.append(warning)
                self._append_log("警告：" + warning)

    def _update_estimate(self):
        try:
            blocked = self._lo_blocked_reason()
            if blocked:
                raise ValueError(blocked)
            c = self.cfg
            spec = self._current_lo_spec()
            lo_pts = E.build_lo_pairs(spec)
            if_pts = E.parse_list(c["if_expr"], dedup=True)
            paths = [p for p, cb in self.path_cb.items() if cb.isChecked()]
            tones = 2 if c.get("zif_measure_mode", "SUM") == "SUM" and spec["lo_offset_mhz"] != 0 else 1
            n_swp = len(paths) * len(lo_pts) * len(if_pts) * tones
            t_swp = n_swp * (c["settle_if"] + 0.12 * max(1, c["sa_avg"])) + len(paths) * len(lo_pts) * c["settle_lo"]
            extra = ""
            if self.opt_before.isChecked():
                cal_pts = cal_tx_freqs(c, lo_pts)
                extra = f"先优化 {len(cal_pts)} 个驱动频点 + "
            self.status.setText(
                f"计划：{extra}{len(paths)} 通道 × {len(lo_pts)} 本振 × {len(if_pts)} 中频 = {n_swp} 测点"
                f"（扫频约 {t_swp / 60:.1f} 分钟）"
            )
        except Exception as e:
            self.status.setText(f"参数提示：{e}")

    # =================================================================== 驱动表管理
    def _add_drive_row(self, f, ptx, rx_value, prx=None):
        frx = float(f) if prx is None else float(rx_value)
        prx = float(rx_value) if prx is None else float(prx)
        r = self.drive_tbl.rowCount()
        self.drive_tbl.insertRow(r)
        for col, val in enumerate((f, ptx, frx, prx)):
            text = f"{float(val):.9g}" if col in (0, 2) else f"{float(val):g}"
            self.drive_tbl.setItem(r, col, QtWidgets.QTableWidgetItem(text))

    def _del_drive_row(self):
        if self.capture_active:
            return
        rows = sorted({i.row() for i in self.drive_tbl.selectedIndexes()}, reverse=True)
        for r in rows:
            self.drive_tbl.removeRow(r)
        self._refresh_drive_summary()

    def _drive_rows(self, check_limits=True):
        rows = []
        for r in range(self.drive_tbl.rowCount()):
            try:
                drive_row = [float(self.drive_tbl.item(r, col).text()) for col in range(4)]
                rows.append(drive_row)
            except (AttributeError, ValueError):
                raise ValueError(f"驱动功率表第 {r + 1} 行数据无效")
        if check_limits:
            tx_max, rx_max = float(self.cfg["tx_pmax"]), float(self.cfg["rx_pmax"])
            for f, ptx, frx, prx in rows:
                if ptx > tx_max or prx > rx_max:
                    raise ValueError(f"驱动表 TX {f:g}/RX {frx:g} GHz 行超过功率上限（TX≤{tx_max:g}, RX≤{rx_max:g} dBm）")
        if any(not all(np.isfinite(value) for value in row) for row in rows):
            raise ValueError("驱动表频率与功率必须为有限数值")
        return rows

    def _load_drive_csv(self):
        if self.capture_active:
            return
        fn, _ = QtWidgets.QFileDialog.getOpenFileName(self, "导入驱动功率表", APP_DIR, "CSV (*.csv)")
        if not fn:
            return
        rows = []
        with open(fn, encoding="utf-8-sig") as fh:
            for line in fh:
                parts = line.strip().split(",")
                if len(parts) < 3:
                    continue
                try:
                    values = [float(x) for x in parts[:4]]
                    if all(np.isfinite(value) for value in values):
                        rows.append(values)
                except ValueError:
                    continue
        if not rows:
            QtWidgets.QMessageBox.warning(self, "驱动表无效", "文件中没有有效的三列或四列驱动数据")
            return
        self.drive_tbl.setRowCount(0)
        for row in rows:
            self._add_drive_row(*row)
        self._refresh_drive_summary()
        self.save_cfg()
        self._append_log(f"已导入驱动表：{fn}")

    def _save_drive_csv(self):
        fn, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出驱动功率表", os.path.join(APP_DIR, "drive_table.csv"),
                                                      "CSV (*.csv)")
        if not fn:
            return
        with open(fn, "w", encoding="utf-8-sig") as fh:
            fh.write("f_TX_GHz,P_TX_display_dBm,f_RX_GHz,P_RX_display_dBm\n")
            for r in self._drive_rows(check_limits=False):
                fh.write(",".join(f"{x:.9g}" if i in (0, 2) else f"{x:g}" for i, x in enumerate(r)) + "\n")
        self._append_log(f"已导出驱动表：{fn}")

    # =================================================================== 仪器连接
    def connect_instruments(self):
        if self.capture_active:
            return
        self._sync_main_to_cfg()
        self.disconnect_instruments()
        if self.inst:
            return
        c = self.cfg
        log = self.br.log.emit
        try:
            endpoints = [(c[f"{role}_ip"].strip().lower(), int(c[f"{role}_port"])) for role in ("tx", "rx", "if", "sa")]
            if any(not ip for ip, _port in endpoints) or len(set(endpoints)) != 4:
                raise ValueError("TX、RX、IF 和频谱仪须分别指定不同的 IP:端口")
            if c["simulate"]:
                bench = I.SimBench()
                tx = I.SimSG(bench, "tx", "TX-LO", c["tx_ip"], c["tx_mult"], c["tx_pmax"], log, port=c["tx_port"])
                rx = I.SimSG(bench, "rx", "RX-LO", c["rx_ip"], c["rx_mult"], c["rx_pmax"], log, port=c["rx_port"])
                ifs = I.SimSG(bench, "if", "IF", c["if_ip"], c["if_mult"], c["if_pmax"], log, port=c["if_port"])
                sa = I.SimSA(bench, c["sa_ip"], log, port=c["sa_port"], preset=c["sa_preset"])
            else:
                bench = None
                cm = c["check_mult"]
                tx = I.E8257D("TX-LO", c["tx_ip"], c["tx_mult"], c["tx_pmax"], log, port=c["tx_port"], check_mult=cm)
                rx = I.E8257D("RX-LO", c["rx_ip"], c["rx_mult"], c["rx_pmax"], log, port=c["rx_port"], check_mult=cm)
                ifs = I.E8257D("IF", c["if_ip"], c["if_mult"], c["if_pmax"], log, port=c["if_port"], check_mult=cm)
                sa = I.N9030B(c["sa_ip"], log, port=c["sa_port"], preset=c["sa_preset"])
            for d in (tx, rx, ifs, sa):
                d.connect()
            self.inst = (tx, rx, ifs, sa, bench)
            self.connected_driver_cfg = tuple(c.get(key) for key in DRIVER_KEYS)
            self.engine = None
            tag = "仿真模式" if c["simulate"] else "实机"
            self.top_conn_lbl.setText(f"● 4台仪器已就绪 ({tag})")
            self.top_conn_lbl.setStyleSheet("font-size:11pt; font-weight:bold; color:#2e7d32; border:none;")
            self.btn_conn.setText("✔ 仪器已就绪 (重连)")
            self.btn_conn.setStyleSheet("font-size:10.5pt; font-weight:bold; background:#2e7d32; color:white; border-radius:4px;")
        except Exception as e:  # noqa: BLE001
            self._append_log(f"连接失败：{e}")
            QtWidgets.QMessageBox.critical(self, "仪器连接失败", f"{e}\n\n可点击右上角【⚙ 仪器扫描与参数设置】重新扫描仪器或核对 IP。")
            for d in locals().get("tx"), locals().get("rx"), locals().get("ifs"), locals().get("sa"):
                try:
                    d and d.close()
                except Exception:
                    pass
            self.inst = None
            self.top_conn_lbl.setText("● 连接失败")
            self.top_conn_lbl.setStyleSheet("font-size:11pt; font-weight:bold; color:#c62828; border:none;")

    def disconnect_instruments(self):
        if self.worker and self.worker.is_alive():
            QtWidgets.QMessageBox.warning(self, "运行中", "请先停止测试再断开仪器")
            return
        if self.inst:
            shutdown = E.TestEngine(*self.inst[:4], log=self._append_log)
            shutdown.stop()
            if not shutdown.all_rf_off():
                self._append_log("保留连接，等待重新确认 RF OFF")
                return
            for d in self.inst[:4]:
                try:
                    d.close()
                except Exception:
                    pass
            self.inst = None
            self.engine = None
            self._append_log("仪器已断开")
        self.top_conn_lbl.setText("● 仪器未连接")
        self.top_conn_lbl.setStyleSheet("font-size:11pt; font-weight:bold; color:#757575; border:none;")
        self.btn_conn.setText("🔗 连接 / 检查仪器")
        self.btn_conn.setStyleSheet("font-size:10.5pt; font-weight:bold; background:#1565c0; color:white; border-radius:4px;")

    # =================================================================== 核心测试执行（一键优化 + 扫频）
    def _build_engine_cfg(self, drive_rows, optimize=False):
        c = self.cfg
        blocked = self._lo_blocked_reason()
        if blocked:
            raise ValueError(blocked)
        paths = [p for p, cb in self.path_cb.items() if cb.isChecked()]
        if not paths:
            raise ValueError("请至少勾选一个测试通道（如 I-I）")
        pairs = E.build_lo_pairs(c)
        if_pts = E.parse_list(c["if_expr"], dedup=True)
        if not if_pts:
            raise ValueError("中频频点列表为空，请检查参数设置")
        if any(not np.isfinite(f) or f <= 0 for f in if_pts):
            raise ValueError("中频扫描频率必须为大于 0 的有限数值")
        endpoints = [(c[f"{role}_ip"].strip(), int(c[f"{role}_port"])) for role in ("tx", "rx", "if", "sa")]
        if len(set(endpoints)) != len(endpoints):
            raise ValueError("TX、RX、IF 和频谱仪不能使用重复的 IP:端口")
        if c["p_if"] > c["if_pmax"]:
            raise ValueError("中频输入功率超过中频源功率上限")
        vbw_hz = c["sa_vbw_khz"] * 1e3 if c["sa_vbw_khz"] > 0 else None
        preamp = None if c["sa_preamp"] == "默认" else c["sa_preamp"]
        ecfg = dict(
            use_queue=False, queue_tasks=[],
            do_zif=True, do_het=False, do_lo_sweep=False,
            zif_pairs=pairs, zif_list=[a for a, _b in pairs], zif_offset_ghz=float(c["lo_offset_mhz"]) / 1e3,
            zif_measure_mode=c.get("zif_measure_mode", "SUM"),
            measure_2xlo_leakage=bool(c.get("measure_2xlo_leakage", False)),
            het_pairs=[], min_delta=0.0,
            lo_fmin=c["lo_fmin"], lo_fmax=c["lo_fmax"],
            sideband="AUTO", measure_image=False,
            if_list=if_pts, p_if=c["p_if"], paths=paths,
            prompt_path=c["prompt_path"] and not c["simulate"],
            settle_lo=c["settle_lo"], settle_if=c["settle_if"], rf_off_end=c["rf_off_end"],
            sa_span_hz=c["sa_span_mhz"] * 1e6, sa_rbw_hz=c["sa_rbw_khz"] * 1e3,
            sa_vbw_hz=vbw_hz, sa_preamp=preamp, sa_peak_mode=c["sa_peak_mode"],
            sa_ref=c["sa_ref"], sa_atten=c["sa_atten"], sa_avg=c["sa_avg"],
            sa_fmin=c["sa_fmin"], sa_fmax=c["sa_fmax"], noise_thr=c["noise_thr"],
            drive=E.DriveTable(drive_rows) if drive_rows else E.FixedDrive(-5.0, -5.0),
            loss_in=self.loss_in, loss_out=self.loss_out,
        )
        planner = E.TestEngine(None, None, None, None, log=lambda _text: None)
        planner.validate_plan(ecfg)
        if optimize:
            planner.validate_calibration(ecfg, cal_tx_freqs(c, pairs), c["acal_fif"], self._cal_cc())
            target = c["acal_target"]
            limits = [c[f"{role}_pmax"] for role in ("tx", "rx") if target in ("BOTH", role.upper() + "_ONLY")]
            if c["acal_phi"] > min(limits):
                raise ValueError("驱动优化结束功率超过所选信号源功率上限")
        return ecfg

    def _make_engine(self):
        if self.inst and getattr(self, "connected_driver_cfg", None) != tuple(self.cfg.get(key) for key in DRIVER_KEYS):
            self.disconnect_instruments()
            if self.inst:
                return None
        if not self.inst:
            self.connect_instruments()
            if not self.inst:
                return None
        tx, rx, ifs, sa, bench = self.inst
        return E.TestEngine(
            tx, rx, ifs, sa, bench=bench,
            log=self.br.log.emit, on_point=self.br.point.emit,
            on_progress=self.br.progress.emit, ask=self._ask_blocking,
            on_cal_point=self.br.cal_point.emit, on_cal_result=self.br.cal_result.emit,
        )

    def _start_worker(self, fn, kind):
        engine = self.engine
        def target():
            outcome = dict(status="completed", result=None, error="")
            try:
                outcome["result"] = fn()
                if engine and engine.stop_evt.is_set():
                    outcome["status"] = "stopped"
                elif outcome["result"] == "CANCELLED":
                    outcome["status"] = "cancelled"
                elif outcome["result"] is None:
                    outcome["status"] = "incomplete"
            except StopIteration:
                outcome["status"] = "stopped"
            except Exception as exc:
                outcome.update(status="error", error=str(exc))
                self.br.log.emit(f"测试异常：{exc}\n{traceback.format_exc()}")
            finally:
                if engine and (outcome["status"] != "completed" or self.cfg.get("rf_off_end", True)):
                    if not engine.all_rf_off():
                        outcome.update(status="error", error=outcome["error"] + " RF OFF 未能全部确认")
                outcome["rows"] = [dict(row) for row in engine.rows] if engine else []
                outcome["leakage_rows"] = [dict(row) for row in engine.leakage_rows] if engine else []
                self.br.done.emit(kind, outcome)

        self._set_running(True)
        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()

    def _cfg_snapshot(self, pairs=None):
        snap = dict(self.cfg)
        if pairs is not None:
            snap["zif_pairs"] = [[round(float(a), 9), round(float(b), 9)] for a, b in pairs]
        return snap

    def _save_run_snapshot(self, pairs=None):
        instruments = []
        for device in self.inst[:4]:
            instruments.append(dict(role=getattr(device, "name", "SA"), idn=device.idn,
                                    ip=device.ip, port=device.port,
                                    multiplier=getattr(device, "mult_expected", None),
                                    p_max=getattr(device, "p_max", None),
                                    power_offset=getattr(device, "pow_offset", None)))
        snapshot = dict(configuration=self._cfg_snapshot(pairs), instruments=instruments,
                        acquisition_mode="SIMULATION" if self.cfg["simulate"] else "HARDWARE",
                        loss_in=dict(f_GHz=self.loss_in.f.tolist(), loss_dB=self.loss_in.v.tolist()),
                        loss_out=dict(f_GHz=self.loss_out.f.tolist(), loss_dB=self.loss_out.v.tolist()))
        with open(os.path.join(self.out_dir, "run_snapshot.json"), "w", encoding="utf-8") as fh:
            json.dump(snapshot, fh, ensure_ascii=False, indent=2)

    def _prepare_cal_ui(self, cal_f_list, out_dir):
        old = self._drive_rows(check_limits=False) if self.drive_tbl.rowCount() else []
        with open(os.path.join(out_dir, "drive_table_before.csv"), "w", encoding="utf-8-sig") as fh:
            fh.write("f_TX_GHz,P_TX_display_dBm,f_RX_GHz,P_RX_display_dBm\n")
            for r in old:
                fh.write(",".join(f"{x:.9g}" if i in (0, 2) else f"{x:g}" for i, x in enumerate(r)) + "\n")
        self.cal_plot.clear()
        if self.cal_plot.plotItem.legend:
            self.cal_plot.plotItem.legend.clear()
        self.cal_curves.clear()
        self.cal_log = []

    def _cal_cc(self):
        c = self.cfg
        return dict(
            target=c["acal_target"], p_lo=c["acal_plo"], p_hi=c["acal_phi"], floor=c["acal_floor"],
            coarse=c["acal_coarse"], fine=c["acal_fine"], knee=c["acal_knee"],
            margin=c["acal_margin"], iters=c["acal_iters"],
        )

    def run_cal_only(self):
        if self.capture_active:
            return
        self._sync_main_to_cfg()
        self._load_losses()
        if self.loss_load_warnings:
            QtWidgets.QMessageBox.warning(self, "线损配置有误", "\n".join(self.loss_load_warnings))
            return
        try:
            rows = self._drive_rows(check_limits=False)
            ecfg = self._build_engine_cfg(rows, optimize=True)
            cal_f_list = cal_tx_freqs(self.cfg, ecfg["zif_pairs"])
            if not cal_f_list:
                raise ValueError("驱动优化频点为空")
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "参数错误", str(e))
            return
        self.engine = self._make_engine()
        if not self.engine:
            return
        self.save_cfg()
        dut = sanitize_filename(self.dut_id.text())
        self.out_dir = create_result_dir(self.cfg["out_root"], f"{dut}_DriveOpt")
        self._prepare_cal_ui(cal_f_list, self.out_dir)
        self.run_cfg = dict(self.cfg)
        self._save_run_snapshot(ecfg["zif_pairs"])
        self.right.setCurrentIndex(1)
        self._append_log(f"===== [{dut}] 开始单独优化 LO 驱动功率 ({len(cal_f_list)} 个频点) =====")
        cc = self._cal_cc()
        fi = float(self.cfg["acal_fif"])
        def job():
            first_path = ecfg["paths"][0]
            if ecfg["prompt_path"] and not self._ask_blocking(
                    f"请连接 {first_path} 通道后开始驱动优化，另一路接 50Ω 负载。\n"
                    "IF、TX、RX 三台源的 RF 已关闭并核验。OK 继续，Cancel 中止。"):
                self.engine.stop()
                return "CANCELLED"
            if self.engine.bench is not None:
                self.engine.bench.path = first_path
            return self.engine.auto_drive_cal(ecfg, cal_f_list, fi, cc)
        self._start_worker(job, "cal")

    def run_one_click_test(self):
        if self.capture_active:
            return
        self._sync_main_to_cfg()
        self._load_losses()
        if self.loss_load_warnings:
            QtWidgets.QMessageBox.warning(self, "线损配置有误", "\n".join(self.loss_load_warnings))
            return
        do_opt = self.opt_before.isChecked()
        try:
            rows = self._drive_rows(check_limits=not do_opt)
            if not rows and not do_opt:
                raise ValueError("驱动功率表为空，请勾选【测试前先自动优化 LO 驱动功率】或先导入驱动表")
            ecfg = self._build_engine_cfg(rows, optimize=do_opt)
            cal_f_list = cal_tx_freqs(self.cfg, ecfg["zif_pairs"]) if do_opt else []
            if do_opt and not cal_f_list:
                raise ValueError("驱动优化频点为空")
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "参数提示", str(e))
            return

        self.engine = self._make_engine()
        if not self.engine:
            return
        self.save_cfg()

        dut_raw = self.dut_id.text().strip() or "IQ_001"
        dut_safe = sanitize_filename(dut_raw)
        self.out_dir = create_result_dir(self.cfg["out_root"], dut_safe)
        with open(os.path.join(self.out_dir, "config.json"), "w", encoding="utf-8") as fh:
            json.dump(self._cfg_snapshot(ecfg["zif_pairs"]), fh, ensure_ascii=False, indent=2)

        self._clear_plots()
        self.current_run_rows = []
        self.expected_keys = self.engine.expected_keys(ecfg)
        self.expected_points = len(self.expected_keys)
        self.run_cfg = dict(self.cfg)
        self._save_run_snapshot(ecfg["zif_pairs"])
        self.kpi_dut.setText(dut_raw)
        self.kpi_min.setText("-- dB")
        self.kpi_avg.setText("-- dB")
        self.kpi_max.setText("测试中...")
        self.kpi_max_box.setStyleSheet("QFrame { background:#fafafa; border:1px solid #cfd8dc; border-radius:6px; }")
        self.kpi_max.setStyleSheet("color:#37474f; font-size:15pt; font-weight:bold; border:none;")

        self._current_dut_meta = dict(
            dut_id=dut_raw, note=self.dut_note.text().strip(),
            paths=",".join(ecfg["paths"]), drive_opt="是" if do_opt else "复用",
            out_dir=self.out_dir,
        )
        if do_opt:
            self._prepare_cal_ui(cal_f_list, self.out_dir)

        cc = self._cal_cc()
        cal_fif = float(self.cfg["acal_fif"])
        first_path = ecfg["paths"][0]
        if_ip = getattr(self.inst[2], "ip", "中频源")
        sa_ip = getattr(self.inst[3], "ip", "频谱仪")

        def job():
            nonlocal ecfg
            if do_opt:
                self.br.phase.emit("cal")
                if ecfg["prompt_path"]:
                    if not self.engine.all_rf_off():
                        raise RuntimeError("换线前 RF OFF 未能全部确认")
                    self.engine._check()
                    tx_p, rx_p = first_path.split("-")
                    ok = self._ask_blocking(
                        f"【第 1 步：LO 驱动优化 + {first_path} 通道测试】\n\n"
                        f"请先接好 {first_path} 通道连线：\n"
                        f"  • 中频源 ({if_ip}) → 发端 {tx_p} 中频口（另一口接 50Ω 负载）\n"
                        f"  • 收端 {rx_p} 中频口 → 频谱仪 ({sa_ip})（另一口接 50Ω 负载）\n\n"
                        f"接好后点 OK 开始自动优化驱动并测量，Cancel 取消。"
                    )
                    if not ok:
                        self.engine.stop()
                        self.br.log.emit("测试已取消")
                        return "CANCELLED"
                if self.engine.bench is not None:
                    self.engine.bench.path = first_path
                cal_cfg = dict(ecfg, rf_off_end=False)
                cal_res = self.engine.auto_drive_cal(cal_cfg, cal_f_list, cal_fif, cc)
                if self.engine.stop_evt.is_set():
                    if ecfg["rf_off_end"]:
                        self.engine.all_rf_off()
                    return "STOPPED"
                # 合并优化后的驱动功率到本次扫频使用的新 DriveTable
                new_rows = [(f_k, round(ptx, 2), frx, round(prx, 2))
                            for f_k, (ptx, prx, frx) in cal_res.items()]
                merged = E.merge_drive_rows(rows, new_rows, cc["target"])
                if not new_rows or not merged:
                    raise RuntimeError("驱动优化未获得有效频点，请检查连线和信号强度")
                ecfg = dict(ecfg, drive=E.DriveTable(merged))

            self.br.phase.emit("sweep")
            if do_opt and ecfg["prompt_path"]:
                ecfg = dict(ecfg, preconnected_path=first_path)
            return self.engine.run_sweep(ecfg, self.out_dir)

        self._append_log(f"===== 开始批量测试器件 [{dut_raw}] → {self.out_dir} =====")
        self._start_worker(job, "batch")

    def stop(self):
        if self.engine:
            self.engine.stop()
            self._ask_ok = False
            self._ask_evt.set()

    def _toggle_pause(self, on):
        if self.engine:
            (self.engine.pause_evt.set if on else self.engine.pause_evt.clear)()
        self.btn_pause.setText("继续测试" if on else "暂停")

    def rf_off_all(self):
        self.stop()
        if not self.inst:
            self._append_log("未连接仪器")
            return True
        engine = self.engine or E.TestEngine(*self.inst[:4], log=self._append_log)
        verified = engine.all_rf_off()
        self._append_log("紧急 RF OFF 已全部确认" if verified else "紧急 RF OFF 未能全部确认，请检查仪器状态")
        return verified

    def _ask_blocking(self, msg):
        self.engine._check()
        if not self.engine.all_rf_off():
            raise RuntimeError("换线前 RF OFF 未能全部确认")
        self.engine._check()
        self._ask_ok = False
        self._ask_evt.clear()
        self.br.ask.emit("IF、TX、RX 三台源 RF OFF 已确认。\n\n" + msg)
        while not self._ask_evt.wait(0.1):
            if self.engine.stop_evt.is_set():
                return False
        if not self._ask_ok:
            self.engine.stop()
        return self._ask_ok and not self.engine.stop_evt.is_set()

    # =================================================================== 回调与绘图
    @QtCore.Slot(str)
    def _on_ask(self, msg):
        if self.engine and self.engine.stop_evt.is_set():
            self._ask_ok = False
            self._ask_evt.set()
            return
        r = QtWidgets.QMessageBox.question(self, "换线提示", msg,
                                           QtWidgets.QMessageBox.Ok | QtWidgets.QMessageBox.Cancel)
        self._ask_ok = r == QtWidgets.QMessageBox.Ok
        if not self._ask_ok and self.engine:
            self.engine.stop()
        self._ask_evt.set()

    @QtCore.Slot(str)
    def _on_phase(self, phase):
        if phase == "cal":
            self.right.setCurrentIndex(1)
            self.status.setText("阶段 1/2：正在自动优化 LO 驱动功率...")
        elif phase == "sweep":
            self.right.setCurrentIndex(0)
            self.status.setText("阶段 2/2：正在扫描 30 MHz–10 GHz 变频损耗...")

    @QtCore.Slot(str)
    def _append_log(self, s):
        line = f"{time.strftime('%H:%M:%S')}  {s}"
        self.logw.appendPlainText(line)
        if self.out_dir:
            try:
                with open(os.path.join(self.out_dir, "log.txt"), "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass

    @staticmethod
    def _row_loss(row):
        if row.get("conv_loss_dB") not in ("", None):
            try:
                return float(row["conv_loss_dB"])
            except (TypeError, ValueError):
                pass
        if row.get("gain_dB") not in ("", None):
            try:
                return round(-float(row["gain_dB"]), 2)
            except (TypeError, ValueError):
                pass
        return None

    @QtCore.Slot(dict)
    def _on_point(self, row):
        self.all_rows.append(dict(row))
        if self.capture_active:
            self.current_run_rows.append(dict(row))
            self._update_kpis()
        self._add_to_loss_curve(row)

    def _run_assessment(self, status="completed"):
        cfg = getattr(self, "run_cfg", self.cfg)
        return E.assess_rows(self.current_run_rows, getattr(self, "expected_keys", []), status=status,
                             simulate=cfg.get("simulate", False), enable_limit=cfg.get("enable_limit", True),
                             limit=float(cfg.get("max_loss_limit", 35.0)))

    def _update_kpis(self, status="running"):
        stats = self._run_assessment(status)
        self.loss_vals = stats["losses"]
        if self.loss_vals:
            self.kpi_min.setText(f"{min(self.loss_vals):.2f} dB")
            self.kpi_avg.setText(f"{np.mean(self.loss_vals):.2f} dB")
            maximum = f"{max(self.loss_vals):.2f} dB"
        else:
            self.kpi_min.setText("-- dB")
            self.kpi_avg.setText("-- dB")
            maximum = "-- dB"
        verdict = "采集中" if status == "running" else stats["verdict"]
        self.kpi_max.setText(f"{maximum}  {verdict}\n有效 {stats['valid']}/{stats['planned']}，异常 {stats['abnormal']}")
        passed = status == "completed" and stats["verdict"] in ("PASS", "仿真通过", "完成", "仿真-完成")
        color = "#1b5e20" if passed else "#c62828"
        self.kpi_max.setStyleSheet(f"color:{color}; font-size:13pt; font-weight:bold; border:none;")
        return stats

    def _add_to_loss_curve(self, row):
        loss = self._row_loss(row)
        sb = row.get("sideband", "ZIF")
        single_tone = row.get("measurement_method") == "HIGH_SINGLE_TONE"
        invalid = not E.valid_row(row)
        if sb in ("ZIF_USB", "ZIF_LSB") and not single_tone and not invalid and not self.cb_show_tones.isChecked():
            return
        path = row.get("path", "I-I")
        if path not in self.plots:
            return
        f_tx = round(float(row["f_tx_GHz"]), 9)
        raw_rx = row.get("f_rx_GHz", "")
        try:
            f_rx = round(float(raw_rx), 9) if raw_rx not in ("", None) else None
            if f_rx is not None and not np.isfinite(f_rx):
                f_rx = None
        except (TypeError, ValueError):
            f_rx = None
        x = float(row["f_if_GHz"])
        if invalid:
            marker_y = loss if loss is not None and np.isfinite(loss) else float(self.cfg.get("max_loss_limit", 35.0))
            self.plots[path].plot([x], [marker_y], pen=None, symbol="x", symbolSize=11,
                                  symbolPen=pg.mkPen("#d32f2f", width=2), name="异常/缺测")
            loss = float("nan")
        elif loss is None or not np.isfinite(loss):
            return
        key = (path, f_tx, sb) if f_rx is None else (path, f_tx, f_rx, sb)
        if key not in self.curves:
            freq_txt = f"{_fmt_ghz(f_tx)} GHz" if f_rx is None else f"{_fmt_ghz(f_tx)}/{_fmt_ghz(f_rx)} GHz"
            name = freq_txt + ("" if sb in ("ZIF", "ZIF_SUM") else f" {sb[4:]}")
            n = sum(1 for k in self.curves if k[0] == path)
            color = pg.intColor(n, hues=9, values=1, maxValue=210)
            style = QtCore.Qt.SolidLine if sb in ("ZIF", "ZIF_SUM") else QtCore.Qt.DotLine
            self.curves[key] = self.plots[path].plot(
                [], [], pen=pg.mkPen(color, width=1.8, style=style), name=name
            )
            self.curve_data[key] = ([], [])
        xs, ys = self.curve_data[key]
        xs.append(float(row["f_if_GHz"]))
        ys.append(loss)
        self.curves[key].setData(xs, ys)

    def _replot_loss(self):
        for pl in self.plots.values():
            pl.clear()
            if pl.legend:
                pl.legend.clear()
        for p, pl in self.plots.items():
            pl.addItem(self.limit_lines[p])
        self._update_limit_lines()
        self.curves.clear()
        self.curve_data.clear()
        for r in self.all_rows:
            self._add_to_loss_curve(r)

    @QtCore.Slot(int, int, str)
    def _on_progress(self, i, n, msg):
        self.prog.setMaximum(max(n, 1))
        self.prog.setValue(i)
        self.status.setText(f"进度 {i}/{n}：{msg}")

    @QtCore.Slot(str, float, float)
    def _on_cal_point(self, label, p, g):
        loss = -g  # 转为正值变频损耗，直观显示越低越好
        self.cal_log.append((label, p, g, loss))
        if label not in self.cal_curves:
            parts = label.split(" ")
            fkey = parts[0]
            lo = parts[1][:2] if len(parts) > 1 else "TX"
            freqs = []
            for k in list(self.cal_curves) + [label]:
                if k.split(" ")[0] not in freqs:
                    freqs.append(k.split(" ")[0])
            color = pg.intColor(freqs.index(fkey), hues=9, values=1, maxValue=210)
            style = QtCore.Qt.SolidLine if lo == "TX" else QtCore.Qt.DashLine
            cur = self.cal_plot.plot(
                [], [], pen=pg.mkPen(color, width=1.6, style=style), name=label,
                symbol="o" if lo == "TX" else "t", symbolSize=4, symbolBrush=color,
            )
            self.cal_curves[label] = (cur, {})
        cur, pts = self.cal_curves[label]
        pts[p] = loss
        xs = sorted(pts)
        cur.setData(xs, [pts[x] for x in xs])

    @QtCore.Slot(float, float, float, float)
    def _on_cal_result(self, f, ptx, frx, prx):
        old_rows = self._drive_rows(check_limits=False) if self.drive_tbl.rowCount() else []
        target = getattr(self, "run_cfg", self.cfg).get("acal_target", "BOTH")
        merged = E.merge_drive_rows(old_rows, [(f, round(ptx, 2), frx, round(prx, 2))], target)
        self.drive_tbl.setRowCount(0)
        for row in merged:
            self._add_drive_row(*row)
        self._refresh_drive_summary()
        self._append_log(f"驱动表更新：{_fmt_ghz(f)} GHz → TX {ptx:.2f} dBm / RX {prx:.2f} dBm")

    @QtCore.Slot(str, object)
    def _on_done(self, kind, outcome):
        self._set_running(False)
        self.btn_pause.setChecked(False)
        status = outcome["status"]
        if self.cal_log and self.out_dir:
            with open(os.path.join(self.out_dir, "cal_sweeps.csv"), "w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.writer(fh)
                writer.writerow(["label", "P_display_dBm", "gain_dB", "conv_loss_dB"])
                writer.writerows(self.cal_log)
            self.cal_plot.grab().save(os.path.join(self.out_dir, "drive_opt_curves.png"))
        if self.out_dir and self.drive_tbl.rowCount():
            with open(os.path.join(self.out_dir, "drive_table.csv"), "w", newline="", encoding="utf-8-sig") as fh:
                writer = csv.writer(fh)
                writer.writerow(["f_TX_GHz", "P_TX_display_dBm", "f_RX_GHz", "P_RX_display_dBm"])
                writer.writerows(self._drive_rows(check_limits=False))
            self.save_cfg()
        if kind == "cal":
            text = {"completed": "驱动功率优化完成", "stopped": "驱动功率优化已中止",
                    "cancelled": "驱动功率优化已取消", "error": "驱动功率优化失败"}.get(status, "驱动功率优化不完整")
            self.status.setText(text + (f"，{outcome['error']}" if outcome.get("error") else ""))
            self._append_log(self.status.text())
            return
        if kind != "batch":
            return
        self.current_run_rows = outcome.get("rows", [])
        leakage_rows = outcome.get("leakage_rows", [])
        stats = self._update_kpis(status)
        losses = stats["losses"]
        rec = dict(time=time.strftime("%Y-%m-%d %H:%M:%S"),
                   dut_id=self._current_dut_meta.get("dut_id", ""), paths=self._current_dut_meta.get("paths", ""),
                   min_loss_dB=round(min(losses), 2) if losses else "",
                   avg_loss_dB=round(float(np.mean(losses)), 2) if losses else "",
                   max_loss_dB=round(max(losses), 2) if losses else "",
                   verdict=stats["verdict"], acquisition_mode="SIMULATION" if self.run_cfg["simulate"] else "HARDWARE",
                   measurement_method=("同频单音背靠背" if not float(self.run_cfg.get("lo_offset_mhz", 0.0)) else
                                       "高输出单音背靠背" if self.run_cfg.get("zif_measure_mode", "SUM") == "HIGH" else "双音功率和背靠背"),
                   planned_points=stats["planned"], valid_points=stats["valid"],
                   abnormal_points=stats["abnormal"] + stats["missing"] + stats["duplicate"] + stats["extra"],
                   leakage_points=len(leakage_rows),
                   leakage_abnormal=sum(bool(row["flags"]) for row in leakage_rows),
                   drive_opt=self._current_dut_meta.get("drive_opt", ""), note=self._current_dut_meta.get("note", ""),
                   result_dir=self.out_dir or "")
        self._record_batch_row(rec)
        if self.out_dir:
            self._export_png(os.path.join(self.out_dir, "conversion_loss.png"))
            with open(os.path.join(self.out_dir, "summary.json"), "w", encoding="utf-8") as fh:
                json.dump(dict(rec, completion_status=status, error=outcome.get("error", "")), fh, ensure_ascii=False, indent=2)
        self.status.setText(f"器件 [{rec['dut_id']}] {rec['verdict']}，有效 {stats['valid']}/{stats['planned']} 点")
        if outcome.get("error"):
            self._append_log(outcome["error"])
        if status == "completed" and stats["valid"] == stats["planned"] and stats["planned"]:
            if self.auto_inc.isChecked():
                self.dut_id.setText(increment_dut_id(rec["dut_id"]))
                self.save_cfg()
        QtWidgets.QMessageBox.information(self, "本次测试结果", self.status.text() + f"\n数据目录\n{self.out_dir}")

    # =================================================================== 批量台账
    def _batch_csv_path(self):
        root = self.cfg.get("out_root") or os.path.join(APP_DIR, "Results")
        os.makedirs(root, exist_ok=True)
        return os.path.join(root, "batch_summary.csv")

    def _insert_batch_table_row(self, rec, at_top=True):
        r = 0 if at_top else self.batch_tbl.rowCount()
        self.batch_tbl.insertRow(r)
        verdict = str(rec.get("verdict", ""))
        for col, k in enumerate(BATCH_COLS):
            it = QtWidgets.QTableWidgetItem(str(rec.get(k, "")))
            if k == "verdict":
                if verdict == "PASS":
                    it.setBackground(QtGui.QBrush(QtGui.QColor("#e8f5e9")))
                    it.setForeground(QtGui.QBrush(QtGui.QColor("#1b5e20")))
                elif verdict == "FAIL":
                    it.setBackground(QtGui.QBrush(QtGui.QColor("#ffebee")))
                    it.setForeground(QtGui.QBrush(QtGui.QColor("#c62828")))
            self.batch_tbl.setItem(r, col, it)

    def _record_batch_row(self, rec):
        path = self._batch_csv_path()
        exists = os.path.isfile(path) and os.path.getsize(path) > 0
        fields = list(BATCH_COLS)
        if exists:
            with open(path, newline="", encoding="utf-8-sig") as fh:
                reader = csv.DictReader(fh)
                old_fields = reader.fieldnames or []
                old_rows = list(reader)
            fields = list(dict.fromkeys(BATCH_COLS + old_fields))
            if fields != old_fields:
                backup = path + ".bak"
                if not os.path.exists(backup):
                    shutil.copy2(path, backup)
                with open(path, "w", newline="", encoding="utf-8-sig") as fh:
                    writer = csv.DictWriter(fh, fieldnames=fields)
                    writer.writeheader()
                    writer.writerows(old_rows)
        encoding = "utf-8" if exists else "utf-8-sig"
        with open(path, "a", newline="", encoding=encoding) as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            if not exists:
                writer.writeheader()
            writer.writerow({key: rec.get(key, "") for key in fields})
        self._insert_batch_table_row(rec, at_top=True)

    def _load_batch_history(self):
        path = self._batch_csv_path()
        if not os.path.exists(path):
            return
        try:
            with open(path, encoding="utf-8-sig") as fh:
                rows = list(csv.DictReader(fh))
            for rec in rows[-200:]:
                self._insert_batch_table_row(rec, at_top=True)
        except Exception:
            pass

    def _open_batch_row_dir(self, row, _col):
        item = self.batch_tbl.item(row, len(BATCH_COLS) - 1)
        if item and os.path.isdir(item.text()):
            self._open_dir(item.text())

    def _open_batch_csv(self):
        p = self._batch_csv_path()
        if os.path.exists(p):
            try:
                os.startfile(p)
            except Exception:
                pass
        else:
            QtWidgets.QMessageBox.information(self, "提示", "尚未产生批量台账文件")

    def _export_batch_xlsx(self):
        fn, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出批量台账 Excel",
                                                      os.path.join(self.cfg["out_root"], "batch_summary.xlsx"),
                                                      "Excel (*.xlsx)")
        if not fn:
            return
        try:
            import openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Batch_Summary"
            ws.append(BATCH_HEADERS)
            for r in range(self.batch_tbl.rowCount()):
                vals = []
                for c in range(len(BATCH_COLS)):
                    txt = self.batch_tbl.item(r, c).text() if self.batch_tbl.item(r, c) else ""
                    if c in (3, 4, 5) and txt:
                        try:
                            txt = float(txt)
                        except ValueError:
                            pass
                    vals.append(txt)
                ws.append(vals)
            wb.save(fn)
            self._append_log(f"批量台账已导出 Excel → {fn}")
        except Exception as e:
            QtWidgets.QMessageBox.warning(self, "导出失败", str(e))

    # =================================================================== 辅助动作
    def _set_running(self, on):
        self.capture_active = on
        controls = [self.btn_start, self.btn_cal_only, self.btn_conn, self.btn_disc, self.btn_settings]
        controls += [getattr(self, name, None) for name in ("btn_load_results", "btn_clear_plots", "drive_tbl")]
        controls += getattr(self, "drive_edit_buttons", [])
        controls += list(self.path_cb.values()) + [self.dut_id, self.dut_note, self.opt_before, self.auto_inc]
        controls += [self.lo_tx_scan, self.lo_tx_fixed, self.lo_tx_start,
                     self.lo_tx_stop, self.lo_tx_step, self.lo_offset]
        for control in controls:
            if control is not None:
                control.setEnabled(not on)
        self.btn_pause.setEnabled(on)
        self.btn_stop.setEnabled(on)

    def _clear_plots(self):
        if self.capture_active:
            return
        self.all_rows.clear()
        self.loss_vals.clear()
        self.kpi_min.setText("-- dB")
        self.kpi_avg.setText("-- dB")
        self.kpi_max.setText("--")
        self._replot_loss()

    def _load_results_csv(self):
        if self.capture_active:
            return
        fn, _ = QtWidgets.QFileDialog.getOpenFileName(self, "载入历史结果 CSV", self.cfg["out_root"], "CSV (*.csv)")
        if not fn:
            return
        self._clear_plots()
        with open(fn, encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                self._on_point(row)
        self.kpi_dut.setText(os.path.basename(os.path.dirname(fn)))
        self.status.setText(f"历史结果，共 {len(self.all_rows)} 行")
        self._append_log(f"已载入历史结果：{fn}")

    def _export_png(self, fn=None):
        if not fn:
            fn, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出曲线 PNG", os.path.join(APP_DIR, "conversion_loss.png"),
                                                          "PNG (*.png)")
            if not fn:
                return
        self.plot_widget.grab().save(fn)
        self._append_log(f"变频损耗曲线已保存 → {fn}")

    def _open_dir(self, d):
        os.makedirs(d, exist_ok=True)
        try:
            os.startfile(d)
        except Exception:
            subprocess.Popen(["explorer", d])

    def _open_results_dir(self):
        d = self.out_dir if (self.out_dir and os.path.isdir(self.out_dir)) else self.cfg["out_root"]
        self._open_dir(d)

    def closeEvent(self, ev):
        running = self.worker and self.worker.is_alive()
        if running and QtWidgets.QMessageBox.question(self, "退出确认", "测试正在进行，停止并关闭全部 RF 后退出？") != QtWidgets.QMessageBox.Yes:
            ev.ignore()
            return
        self.stop()
        verified = self.rf_off_all()
        if running:
            self.worker.join(5)
        if self.worker and self.worker.is_alive():
            self.status.setText("已请求停止并关闭 RF，后台测量尚未退出，请稍后重试关闭")
            ev.ignore()
            return
        if not verified:
            self.status.setText("RF OFF 未能全部确认，请检查仪器状态后重试关闭")
            ev.ignore()
            return
        self.save_cfg()
        self.disconnect_instruments()
        if self.inst:
            ev.ignore()
            return
        ev.accept()


def main():
    pg.setConfigOptions(antialias=True)
    app = QtWidgets.QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setFont(QtGui.QFont("Microsoft YaHei", 9))
    w = LiteMainWindow()
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
