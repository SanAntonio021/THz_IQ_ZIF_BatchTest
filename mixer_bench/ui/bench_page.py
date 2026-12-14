"""台架与线损页（公共页面）：仪器与线损一屏配置、局域网扫描弹窗、驱动表与高级设置。

所有修改立即写入公共设置；改动仪器地址、倍频等连接参数时，由主窗口负责先关闭 RF 再断开旧连接。
"""
import math
import os
import threading

import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets

from . import theme
from .bridge import Bridge
from ..instruments.drivers import SA_PRESETS
from .widgets import RadioGroup, combo, dspin, ispin, muted, set_combo

# 开始测试时从频谱仪回读、这里只显示的项：公共设置键、名称、单位
SA_READBACK_FIELDS = (
    ("sa_span_mhz", "Span", " MHz"), ("sa_rbw_khz", "RBW", " kHz"), ("sa_vbw_khz", "VBW", " kHz"),
    ("sa_ref", "参考电平", " dBm"), ("sa_atten", "输入衰减", " dB"), ("sa_preamp", "前置放大", ""),
    ("sa_avg", "平均次数", ""),
)
SRC_ROLES = (("tx", "发端本振源 (TX LO)"), ("rx", "收端本振源 (RX LO)"), ("if", "中频源 (IF)"))
ROLE_LABELS = {"tx": "发端本振", "rx": "收端本振", "if": "中频源", "sa": "频谱仪"}
PMAX_SAFE = {"tx": 3.0, "rx": 3.0, "if": -7.0}
PMAX_UNLOCKED = 20.0


def _finite_number(text):
    try:
        return math.isfinite(float(text))
    except ValueError:
        return False


def _drive_text(value):
    # 重新载入或编辑其他单元格时，不能将原数值截短为 9 位有效数字。
    return str(float(value)).removesuffix(".0")


class _DriveEditor(QtWidgets.QStyledItemDelegate):
    """输入过程中即时提示，提交时才改表格。单格粘贴仍由编辑框处理。"""
    draft_changed = QtCore.Signal(int, int, str)
    paste_block = QtCore.Signal(str, object)

    def createEditor(self, parent, option, index):
        edit = super().createEditor(parent, option, index)
        row, col = index.row(), index.column()

        def changed(text):
            edit.setStyleSheet("" if _finite_number(text) else "background:#ffcdd2; color:#b71c1c;")
            self.draft_changed.emit(row, col, text)

        edit.textChanged.connect(changed)
        return edit

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if not _finite_number(option.text):
            option.palette.setColor(QtGui.QPalette.Highlight, QtGui.QColor(theme.RED))

    def eventFilter(self, editor, event):
        if event.type() == QtCore.QEvent.KeyPress and event.matches(QtGui.QKeySequence.Paste):
            text = QtWidgets.QApplication.clipboard().text()
            if "\t" in text or "\n" in text:
                self.paste_block.emit(text, editor)
                return True
        return super().eventFilter(editor, event)


class BenchPage(QtWidgets.QWidget):
    common_changed = QtCore.Signal(dict)
    connect_requested = QtCore.Signal()
    disconnect_requested = QtCore.Signal()
    drive_error_changed = QtCore.Signal()

    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.app = app
        self.bridge = Bridge()
        self.bridge.scan_found.connect(self._scan_found)
        self.bridge.scan_done.connect(self._scan_done)
        self.bridge.log.connect(self._on_scan_log)
        self._scan_stop = threading.Event()
        self._scan_thread = None
        self._scan_token = 0
        self._loading = False
        self._last_simulate = None
        self.drive_error = ""
        self.w = {}  # 公共设置键 → 控件

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)
        self.tabs = QtWidgets.QTabWidget()
        root.addWidget(self.tabs, 1)

        self.tab_main = self._build_main_tab()
        self.tab_advanced = self._build_advanced_tab()
        self.tabs.addTab(self.tab_main, "仪器与线损")
        self.tabs.addTab(self.tab_advanced, "驱动表与高级设置")

        self.scan_dialog = self._build_scan_dialog()
        self._sync_scan_mode()

    # ------------------------------------------------------------------ 构建
    def _bind(self, key, w):
        self.w[key] = w
        if isinstance(w, QtWidgets.QAbstractSpinBox):
            w.valueChanged.connect(lambda *_: self._changed(key))
        elif isinstance(w, RadioGroup):
            w.changed.connect(lambda: self._changed(key))
        elif isinstance(w, QtWidgets.QComboBox):
            w.currentIndexChanged.connect(lambda *_: self._changed(key))
        elif isinstance(w, QtWidgets.QCheckBox):
            w.toggled.connect(lambda *_: self._changed(key))
        elif isinstance(w, QtWidgets.QLineEdit):
            w.editingFinished.connect(lambda: self._changed(key))
        return w

    def _value(self, w):
        if isinstance(w, (RadioGroup, QtWidgets.QComboBox)):
            return w.currentData()
        if isinstance(w, QtWidgets.QCheckBox):
            return w.isChecked()
        if isinstance(w, QtWidgets.QLineEdit):
            return w.text().strip()
        return w.value()

    def _changed(self, key):
        if self._loading:
            return
        if key == "unlock_pmax" and self.w[key].isChecked():
            r = QtWidgets.QMessageBox.warning(
                self, "安全提示", "默认硬限（本振源 ≤ 3 dBm，中频源 ≤ −7 dBm）用于保护硬件，确定放宽至 20 dBm？",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No)
            if r != QtWidgets.QMessageBox.Yes:
                self._loading = True
                self.w[key].setChecked(False)
                self._loading = False
                return
        if key == "unlock_pmax":
            self._loading = True
            self._apply_pmax_limits()
            self._loading = False
            self._sync_unlock_style()
            changes = {"unlock_pmax": self._value(self.w["unlock_pmax"])}
            for role, _ in SRC_ROLES:
                changes[role + "_pmax"] = self._value(self.w[role + "_pmax"])
            self.common_changed.emit(changes)
            return
        self.common_changed.emit({key: self._value(self.w[key])})
        if key in ("loss_in_file", "loss_out_file"):
            self._refresh_loss()
        elif key == "simulate":
            self._on_simulate_toggled(bool(self.w["simulate"].isChecked()))

    def _apply_pmax_limits(self):
        unlocked = self.w["unlock_pmax"].isChecked()
        for role, _ in SRC_ROLES:
            sp = self.w[role + "_pmax"]
            sp.setMaximum(PMAX_UNLOCKED if unlocked else PMAX_SAFE[role])

    def _sync_unlock_style(self):
        cb = self.w.get("unlock_pmax")
        if cb is not None:
            cb.setStyleSheet(f"color:{theme.RED}; font-weight:bold;" if cb.isChecked() else "")

    def _build_main_tab(self):
        page = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(page)
        v.setContentsMargins(8, 8, 8, 8)
        v.setSpacing(8)

        # 顶部快捷操作条
        bar = QtWidgets.QFrame()
        bar.setObjectName("actionBar")
        h = QtWidgets.QHBoxLayout(bar)
        h.setContentsMargins(10, 6, 10, 6)
        h.setSpacing(8)
        self.btn_conn = QtWidgets.QPushButton("连接并核验 4 台仪器")
        self.btn_conn.setObjectName("primary")
        self.btn_conn.clicked.connect(self.connect_requested)
        self.btn_disc = QtWidgets.QPushButton("关闭 RF 并断开")
        self.btn_disc.setEnabled(False)
        self.btn_disc.clicked.connect(self.disconnect_requested)
        self.btn_swap = QtWidgets.QPushButton("互换发/收本振")
        self.btn_swap.clicked.connect(self._swap)
        self.btn_open_scan = QtWidgets.QPushButton("局域网扫描…")
        self.btn_open_scan.setToolTip("自动查找网段内的仪器并识别型号，支持蜂鸣定位和一键指派角色。")
        self.btn_open_scan.clicked.connect(self.open_scan_dialog)
        for b in (self.btn_conn, self.btn_disc, self.btn_swap, self.btn_open_scan):
            h.addWidget(b)
        h.addStretch(1)
        sim_cb = self._bind("simulate", QtWidgets.QCheckBox("离线仿真模式"))
        sim_cb.setToolTip("离线仿真模式（不连接真实仪器，适合离线演练与参数预检）。")
        h.addWidget(sim_cb)
        v.addWidget(bar)

        # 主体：左侧 2×2 四台仪器卡片 + 右侧线损与曲线
        body = QtWidgets.QHBoxLayout()
        body.setSpacing(10)
        body.addLayout(self._build_cards(), 11)
        body.addWidget(self._build_loss(), 9)
        v.addLayout(body, 1)
        return page

    def _build_cards(self):
        grid = QtWidgets.QGridLayout()
        grid.setSpacing(10)
        self.card_status = {}
        for i, (role, title) in enumerate(SRC_ROLES + (("sa", "频谱仪 (SA)"),)):
            box = QtWidgets.QGroupBox(title)
            f = QtWidgets.QFormLayout(box)
            f.setContentsMargins(12, 10, 12, 10)
            f.setVerticalSpacing(8)
            f.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
            f.addRow("IP", self._bind(role + "_ip", QtWidgets.QLineEdit()))
            self.w[role + "_ip"].setMinimumWidth(110)
            f.addRow("端口", self._bind(role + "_port", ispin(1, 65535, 5025)))
            if role == "sa":
                f.addRow("型号预设", self._bind("sa_preset", combo(SA_PRESETS)))
                rng = QtWidgets.QHBoxLayout()
                rng.setContentsMargins(0, 0, 0, 0)
                rng.setSpacing(4)
                fmin = self._bind("sa_fmin", dspin(0.0, 2000, 2, 0.1, " GHz"))
                fmax = self._bind("sa_fmax", dspin(0.0, 2000, 2, 1.0, " GHz"))
                for sp in (fmin, fmax):
                    sp.setButtonSymbols(QtWidgets.QAbstractSpinBox.NoButtons)
                    sp.setMinimumWidth(76)
                rng.addWidget(fmin, 1)
                rng.addWidget(QtWidgets.QLabel("–"))
                rng.addWidget(fmax, 1)
                f.addRow("频率范围", rng)
            else:
                f.addRow("倍频", self._bind(role + "_mult", ispin(1, 1000, 1)))
                pmax = self._bind(role + "_pmax", dspin(-150, PMAX_UNLOCKED, 2, 0.5, " dBm"))
                pmax.setToolTip("默认上限受硬件保护；如需放宽，请到“驱动表与高级设置”页勾选“放宽功率上限”。")
                f.addRow("功率上限", pmax)
            st = QtWidgets.QLabel("未连接")
            st.setWordWrap(True)
            st.setStyleSheet(f"color:{theme.GREY};")
            f.addRow("状态", st)
            self.card_status[role] = st
            grid.addWidget(box, i // 2, i % 2)
        grid.setRowStretch(0, 1)
        grid.setRowStretch(1, 1)
        return grid

    def _build_loss(self):
        box = QtWidgets.QGroupBox("线损文件与曲线")
        v = QtWidgets.QVBoxLayout(box)
        v.setContentsMargins(12, 10, 12, 10)
        v.setSpacing(8)
        f = QtWidgets.QFormLayout()
        f.setVerticalSpacing(6)
        self.loss_info = {}
        self.loss_clear = {}
        self._loss_tips = {"loss_in_file": "中频源 → 发端混频器，按中频频率查表。",
                           "loss_out_file": "收端混频器 → 频谱仪，按频谱仪读数频率查表。"}
        for key, label in (("loss_in_file", "输入线损"), ("loss_out_file", "输出线损")):
            h = QtWidgets.QHBoxLayout()
            h.setSpacing(5)
            edit = self._bind(key, QtWidgets.QLineEdit())
            edit.setMinimumWidth(90)
            edit.setPlaceholderText("选择 CSV 文件…")
            edit.setToolTip(self._loss_tips[key])
            h.addWidget(edit, 1)
            b1 = QtWidgets.QPushButton("选择…")
            b1.setStyleSheet("padding: 3px 9px;")
            b1.clicked.connect(lambda _=False, k=key: self._pick_loss(k))
            b2 = QtWidgets.QPushButton("清除")
            self.loss_clear[key] = b2
            b2.setEnabled(False)
            edit.textChanged.connect(lambda text, btn=b2: btn.setEnabled(bool(text.strip())))
            b2.setStyleSheet("padding: 3px 9px;")
            b2.clicked.connect(lambda _=False, k=key: self._set_field(k, ""))
            h.addWidget(b1)
            h.addWidget(b2)
            f.addRow(label, h)
            info = muted("")
            self.loss_info[key] = info
            f.addRow("", info)
        v.addLayout(f)
        self.loss_plot = pg.PlotWidget(background="w")
        tick_font = QtGui.QFont(theme.APP_FONT_FAMILY)
        tick_font.setPointSizeF(9.5)
        for side in ("left", "bottom"):
            ax = self.loss_plot.getAxis(side)
            ax.enableAutoSIPrefix(False)
            ax.setStyle(tickFont=tick_font)
        self.loss_plot.showGrid(x=True, y=True, alpha=0.25)
        self.loss_plot.setLabel("bottom", "频率 (GHz)", **{"font-size": "10pt"})
        self.loss_plot.setLabel("left", "线损 (dB)", **{"font-size": "10pt"})
        self.loss_plot.addLegend(offset=(10, 10))
        self.loss_plot.setMinimumHeight(180)
        v.addWidget(self.loss_plot, 1)
        return box

    def _build_advanced_tab(self):
        page = QtWidgets.QWidget()
        h = QtWidgets.QHBoxLayout(page)
        h.setContentsMargins(10, 10, 10, 10)
        h.setSpacing(12)

        # 左栏（约 55%）：本振驱动表纵向拉满
        h.addWidget(self._build_drive(), 11)

        # 右栏（约 45%）：读数设置与安全流程，放进无框滚动容器防窄屏裁切
        right_scroll = QtWidgets.QScrollArea()
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        right = QtWidgets.QWidget()
        rv = QtWidgets.QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 4, 0)
        rv.setSpacing(12)

        sa_box = QtWidgets.QGroupBox("频谱仪读数设置")
        sv = QtWidgets.QVBoxLayout(sa_box)
        sv.setContentsMargins(12, 10, 12, 12)
        sv.setSpacing(10)
        f1 = QtWidgets.QFormLayout()
        f1.setVerticalSpacing(8)
        f1.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
        peak = self._bind("sa_peak_mode", RadioGroup(
            [("PEAK", "找峰值 (PEAK)"), ("FIXED", "固定频点 (FIXED)")], "PEAK"))
        peak.setToolTip("找峰值时在扫宽内寻找最高点，固定频点时只读理论频率处的功率。")
        f1.addRow("测峰方式", peak)
        thr = self._bind("noise_thr", dspin(-200.0, 0.0, 1, 1.0, " dBm"))
        thr.setToolTip("读数低于此值的点标为“只读到底噪”。")
        f1.addRow("底噪阈值", thr)
        sv.addLayout(f1)

        rb_frame = QtWidgets.QFrame()
        rb_frame.setObjectName("kpi")
        rb_v = QtWidgets.QVBoxLayout(rb_frame)
        rb_v.setContentsMargins(10, 8, 10, 8)
        rb_v.setSpacing(6)
        header = QtWidgets.QHBoxLayout()
        header.addWidget(muted("最近读取的设置（只读）"), 1)
        self.btn_read_sa = QtWidgets.QPushButton("重新读取频谱仪设置")
        self.btn_read_sa.setObjectName("cornerBtn")
        self.btn_read_sa.clicked.connect(self.app.read_sa_settings)
        header.addWidget(self.btn_read_sa)
        rb_v.addLayout(header)
        rb_grid = QtWidgets.QGridLayout()
        rb_grid.setHorizontalSpacing(14)
        rb_grid.setVerticalSpacing(4)
        self.sa_readback = {}
        for idx, (key, label, unit) in enumerate(SA_READBACK_FIELDS):
            r_i, c_i = divmod(idx, 2)
            cell = QtWidgets.QHBoxLayout()
            cell.setContentsMargins(0, 0, 0, 0)
            cell.setSpacing(6)
            k_lbl = muted(f"{label}：")
            v_lbl = QtWidgets.QLabel("--")
            v_lbl.setProperty("unit", unit)
            v_lbl.setStyleSheet("font-weight:bold; color:#263238;")
            cell.addWidget(k_lbl)
            cell.addWidget(v_lbl, 1)
            self.sa_readback[key] = v_lbl
            rb_grid.addLayout(cell, r_i, c_i)
        rb_v.addLayout(rb_grid)
        sv.addWidget(rb_frame)

        flow_box = QtWidgets.QGroupBox("安全与流程设置")
        f2 = QtWidgets.QFormLayout(flow_box)
        f2.setContentsMargins(12, 10, 12, 12)
        f2.setVerticalSpacing(8)
        f2.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)

        lo_rng = QtWidgets.QHBoxLayout()
        lo_rng.setSpacing(6)
        lo_rng.addWidget(self._bind("lo_fmin", dspin(0, 2000, 3, 1, " GHz")), 1)
        lo_rng.addWidget(QtWidgets.QLabel("–"))
        lo_rng.addWidget(self._bind("lo_fmax", dspin(0, 2000, 3, 1, " GHz")), 1)
        f2.addRow("本振频率范围", lo_rng)

        settle_row = QtWidgets.QHBoxLayout()
        settle_row.setSpacing(6)
        settle_row.addWidget(QtWidgets.QLabel("本振"))
        settle_row.addWidget(self._bind("settle_lo", dspin(0, 60, 3, 0.05, " s")), 1)
        settle_row.addWidget(QtWidgets.QLabel("中频"))
        settle_row.addWidget(self._bind("settle_if", dspin(0, 60, 3, 0.01, " s")), 1)
        f2.addRow("稳定等待", settle_row)

        f2.addRow("", self._bind("check_mult", QtWidgets.QCheckBox("连接时核对信号源倍频")))
        f2.addRow("", self._bind("prompt_path", QtWidgets.QCheckBox("切换通道前弹窗提示换线")))
        unlock = self._bind("unlock_pmax", QtWidgets.QCheckBox("放宽功率上限"))
        unlock.setToolTip("默认硬件保护上限：本振源 ≤ 3 dBm，中频源 ≤ −7 dBm。勾选后会弹窗二次确认。")
        f2.addRow("", unlock)

        out = QtWidgets.QHBoxLayout()
        out.setSpacing(6)
        out.addWidget(self._bind("out_root", QtWidgets.QLineEdit()), 1)
        b = QtWidgets.QPushButton("选择…")
        b.clicked.connect(self._pick_out_root)
        out.addWidget(b)
        f2.addRow("结果根目录", out)

        rv.addWidget(sa_box)
        rv.addWidget(flow_box)
        rv.addStretch(1)
        right_scroll.setWidget(right)
        h.addWidget(right_scroll, 9)
        return page

    def _build_drive(self):
        box = QtWidgets.QGroupBox("本振驱动表")
        v = QtWidgets.QVBoxLayout(box)
        v.setContentsMargins(12, 10, 12, 12)
        v.setSpacing(8)
        h = QtWidgets.QHBoxLayout()
        h.setSpacing(6)
        for text, slot in (("加一行", self._drive_add), ("删除选中行", self._drive_del)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(slot)
            h.addWidget(b)
            if slot == self._drive_del:
                self.btn_drive_del = b
                b.setEnabled(False)
        h.addStretch(1)
        for text, slot in (("导入 CSV…", self._drive_import), ("导出 CSV…", self._drive_export)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(slot)
            if slot == self._drive_import:
                b.setToolTip("支持旧版三列（频率、发端功率、收端功率）和四列格式。")
            h.addWidget(b)
        v.addLayout(h)

        self.drive = QtWidgets.QTableWidget(0, 4)
        self.drive.setToolTip("发端、收端各按自己的本振频率插值。按 Ctrl+V 从选中行起粘贴四列数据，未选行时追加。")
        self.drive.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.drive.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        self.drive.itemSelectionChanged.connect(self._sync_drive_selection)
        self.drive_delegate = _DriveEditor(self.drive)
        self.drive.setItemDelegate(self.drive_delegate)
        self.drive_delegate.draft_changed.connect(self._drive_draft)
        self.drive_delegate.closeEditor.connect(lambda *_: self._validate_drive())
        self.drive_delegate.paste_block.connect(self._drive_paste)
        paste = QtGui.QShortcut(QtGui.QKeySequence.Paste, self.drive)
        paste.setContext(QtCore.Qt.WidgetShortcut)
        paste.activated.connect(lambda: self._drive_paste(QtWidgets.QApplication.clipboard().text()))
        self.drive.setHorizontalHeaderLabels(["发端本振 (GHz)", "发端功率 (dBm)", "收端本振 (GHz)", "收端功率 (dBm)"])
        self.drive.verticalHeader().setVisible(False)
        self.drive.verticalHeader().setDefaultSectionSize(30)
        self.drive.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.Stretch)
        self.drive.itemChanged.connect(self._drive_edited)
        v.addWidget(self.drive, 1)
        self.drive_warning = QtWidgets.QLabel()
        self.drive_warning.setWordWrap(True)
        self.drive_warning.setStyleSheet(f"color:{theme.RED};")
        self.drive_warning.hide()
        v.addWidget(self.drive_warning)
        self.drive_empty = muted("未设置驱动表，发端和收端本振均使用 +3 dBm")
        v.addWidget(self.drive_empty)
        return box

    def _build_scan_dialog(self):
        dlg = QtWidgets.QDialog(self)
        dlg.setWindowTitle("局域网扫描与蜂鸣定位")
        dlg.setModal(True)
        dlg.resize(860, 520)
        v = QtWidgets.QVBoxLayout(dlg)
        v.setContentsMargins(14, 12, 14, 12)
        v.setSpacing(10)

        top = QtWidgets.QHBoxLayout()
        top.setSpacing(8)
        top.addWidget(QtWidgets.QLabel("网段"))
        subnet = self._bind("scan_subnet", QtWidgets.QLineEdit())
        subnet.setPlaceholderText("192.168.1.0/24、192.168.1.1-50 或单个 IP:端口")
        subnet.setToolTip("支持 192.168.1.0/24、192.168.1.1-50 或单个 IP:端口。")
        top.addWidget(subnet, 1)
        top.addWidget(QtWidgets.QLabel("端口"))
        top.addWidget(self._bind("scan_port", ispin(1, 65535, 5025)))
        self.btn_scan = QtWidgets.QPushButton("开始扫描")
        self.btn_scan.setObjectName("primary")
        self.btn_scan.clicked.connect(self._scan)
        self.btn_scan_stop = QtWidgets.QPushButton("停止")
        self.btn_scan_stop.setEnabled(False)
        self.btn_scan_stop.clicked.connect(self._scan_stop.set)
        top.addWidget(self.btn_scan)
        top.addWidget(self.btn_scan_stop)
        top.addSpacing(24)
        self.btn_scan_rf = QtWidgets.QPushButton("紧急关闭全部 RF")
        self.btn_scan_rf.setObjectName("danger")
        self.btn_scan_rf.clicked.connect(self.app.emergency_rf_off)
        top.addWidget(self.btn_scan_rf)
        v.addLayout(top)

        self.scan_status = muted("")
        v.addWidget(self.scan_status)

        self.found = QtWidgets.QTableWidget(0, 4)
        self.found.setHorizontalHeaderLabels(["地址", "型号", "类型", "当前状态"])
        self.found.verticalHeader().setVisible(False)
        self.found.verticalHeader().setDefaultSectionSize(30)
        self.found.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.found.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.found.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        for col in (0, 1, 2):
            self.found.horizontalHeader().setSectionResizeMode(col, QtWidgets.QHeaderView.ResizeToContents)
        self.found.horizontalHeader().setSectionResizeMode(3, QtWidgets.QHeaderView.Stretch)
        v.addWidget(self.found, 1)

        assign_row = QtWidgets.QHBoxLayout()
        assign_row.setSpacing(8)
        assign_row.addWidget(QtWidgets.QLabel("把选中仪器设为："))
        self.assign_btns = {}
        for role, label in (("tx", "发端本振"), ("rx", "收端本振"),
                            ("if", "中频源"), ("sa", "频谱仪")):
            b = QtWidgets.QPushButton(label)
            b.clicked.connect(lambda _=False, r=role: self._assign(r))
            self.assign_btns[role] = b
            assign_row.addWidget(b)
        assign_row.addStretch(1)
        v.addLayout(assign_row)

        bottom = QtWidgets.QHBoxLayout()
        bottom.setSpacing(8)
        self.btn_beep = QtWidgets.QPushButton("蜂鸣定位")
        self.btn_beep.setToolTip("让选中的仪器“哔”一声，并读回它当前的频率、功率和 RF 开关状态，\n"
                                 "用来分清桌上同型号的几台仪器。不改变仪器设置。")
        self.btn_beep.clicked.connect(self._beep)
        self.found.itemSelectionChanged.connect(self._sync_scan_mode)
        self.found.cellDoubleClicked.connect(self._beep_row)
        bottom.addWidget(self.btn_beep)
        bottom.addStretch(1)
        btn_close = QtWidgets.QPushButton("关闭")
        btn_close.clicked.connect(dlg.accept)
        bottom.addWidget(btn_close)
        v.addLayout(bottom)

        # 禁用弹窗按钮默认回车触发，避免在网段框按回车误启动扫描或误触关断
        for btn in dlg.findChildren(QtWidgets.QPushButton):
            btn.setAutoDefault(False)
            btn.setDefault(False)

        dlg.finished.connect(self._on_scan_dialog_closed)
        self._found_items = []
        return dlg

    def open_scan_dialog(self):
        self._sync_scan_mode()
        self.scan_dialog.exec()

    def stop_scan(self):
        self._scan_token += 1
        self._scan_stop.set()
        if self.scan_dialog.isVisible():
            self.scan_dialog.reject()

    def _on_scan_dialog_closed(self, _result=0):
        self._scan_token += 1
        self._scan_stop.set()
        if not self.btn_scan.isEnabled():
            self.scan_status.setText("已停止扫描")

    def _on_simulate_toggled(self, simulate):
        self._scan_token += 1
        self._scan_stop.set()
        self._last_simulate = bool(simulate)
        self._clear_scan_results()
        self._sync_scan_mode()

    def _clear_scan_results(self):
        self.found.setRowCount(0)
        self._found_items = []
        self.scan_status.setText("")

    def _sync_scan_mode(self):
        sim = bool(self.w["simulate"].isChecked())
        selected = self.found.selectionModel().hasSelection()
        self.btn_beep.setEnabled(selected)
        for b in self.assign_btns.values():
            b.setEnabled(selected and not sim)
            b.setToolTip("离线仿真模式下仅演示扫描与蜂鸣，不覆写实机仪器配置。" if sim else "")

    # ------------------------------------------------------------------ 载入 / 刷新
    def load(self, common):
        self._loading = True
        try:
            # 先设置 unlock_pmax 并刷新功率上限范围，避免高上限值被先截断
            if "unlock_pmax" in common:
                self.w["unlock_pmax"].setChecked(bool(common["unlock_pmax"]))
            self._apply_pmax_limits()
            for key, w in self.w.items():
                if key not in common or key == "unlock_pmax":
                    continue
                v = common[key]
                if isinstance(w, RadioGroup):
                    w.set_value(v)
                elif isinstance(w, QtWidgets.QComboBox):
                    set_combo(w, v)
                elif isinstance(w, QtWidgets.QCheckBox):
                    w.setChecked(bool(v))
                elif isinstance(w, QtWidgets.QLineEdit):
                    w.setText(str(v))
                elif isinstance(w, QtWidgets.QSpinBox):
                    w.setValue(int(v))
                else:
                    w.setValue(float(v))
            self.show_sa_settings(common)
            if not self.drive_error:
                self._load_drive(common.get("drive_rows", []))
        finally:
            self._loading = False
        sim = bool(self.w["simulate"].isChecked())
        if self._last_simulate is not None and self._last_simulate != sim:
            self._scan_token += 1
            self._scan_stop.set()
            self._clear_scan_results()
        self._last_simulate = sim
        self._sync_unlock_style()
        self._sync_scan_mode()
        self._refresh_loss()

    def show_sa_settings(self, common):
        for key, w in self.sa_readback.items():
            v = common.get(key)
            w.setText("" if v is None else f"{v:g}{w.property('unit')}" if isinstance(v, (int, float)) else str(v))

    def set_status(self, status):
        self.btn_disc.setEnabled(any(((status or {}).get(r) or {}).get("connected") for r in ROLE_LABELS))
        connected = ((status or {}).get("sa") or {}).get("connected")
        sim = self.app.common().get("simulate")
        self.btn_read_sa.setEnabled(bool(connected and not sim and not self.app.reading_sa))
        self.btn_read_sa.setToolTip("仿真模式下不读取仪器。" if sim else "请先连接频谱仪。" if not connected
                                    else "先在仪器面板调好参数再读取。开始测试时会自动再读一次。")
        for role, lbl in self.card_status.items():
            s = (status or {}).get(role, {}) or {}
            if s.get("connected"):
                line1 = [s.get("model") or s.get("idn") or "已连接"]
                if s.get("mult") not in (None, ""):
                    line1.append(f"×{s.get('mult')}")
                line2 = []
                if s.get("rf") not in (None, ""):
                    line2.append("RF ON" if s.get("rf") in (True, 1, "ON") else "RF OFF")
                if s.get("pow_offset") not in (None, ""):
                    line2.append(f"偏置 {s.get('pow_offset')} dB")
                text = "已连接｜" + " ".join(str(p) for p in line1)
                if line2:
                    text += "\n" + "｜".join(line2)
                lbl.setText(text)
                lbl.setStyleSheet(f"color:{theme.GREEN};")
            else:
                lbl.setText(s.get("error") or "未连接")
                lbl.setStyleSheet(f"color:{theme.RED if s.get('error') else theme.GREY};")

    def _refresh_loss(self):
        from ..core.tables import load_loss_table
        self.loss_plot.clear()
        colors = {"loss_in_file": theme.BLUE, "loss_out_file": theme.ORANGE}
        for key, info in self.loss_info.items():
            path = self.w[key].text().strip()
            self.w[key].setToolTip(f"{path}\n{self._loss_tips[key]}" if path else self._loss_tips[key])
            if not path:
                info.setText("未加载（按 0 dB 计算）")
                info.setStyleSheet("")
                continue
            try:
                t = load_loss_table(path)
                pts = list(t.points)
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                info.setText(f"{len(xs)} 点，覆盖 {t.fmin:g} – {t.fmax:g} GHz，线损 {min(ys):.2f} – {max(ys):.2f} dB")
                info.setStyleSheet("")
                self.loss_plot.plot(xs, ys, pen=pg.mkPen(colors[key], width=2), symbol="o", symbolSize=4,
                                    symbolBrush=colors[key], name="输入线损" if key == "loss_in_file" else "输出线损")
            except Exception as exc:
                info.setText(f"读取失败：{exc}")
                info.setStyleSheet(f"color:{theme.RED};")

    # ------------------------------------------------------------------ 操作
    def _set_field(self, key, value):
        w = self.w[key]
        if isinstance(w, QtWidgets.QLineEdit):
            w.setText(value)
        self._changed(key)

    def _pick_loss(self, key):
        cur = self.w[key].text().strip()
        fn, _ = QtWidgets.QFileDialog.getOpenFileName(self, "选择线损文件", os.path.dirname(cur) if cur else "",
                                                      "CSV (*.csv);;所有文件 (*.*)")
        if fn:
            self._set_field(key, fn)

    def _pick_out_root(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "选择结果根目录", self.w["out_root"].text())
        if d:
            self._set_field("out_root", d)

    def _swap(self):
        keys = ("ip", "port", "mult", "pmax")
        vals = {k: (self._value(self.w["tx_" + k]), self._value(self.w["rx_" + k])) for k in keys}
        self._loading = True
        for k, (a, b) in vals.items():
            for role, v in (("tx", b), ("rx", a)):
                w = self.w[f"{role}_{k}"]
                if isinstance(w, QtWidgets.QLineEdit):
                    w.setText(str(v))
                else:
                    w.setValue(v)
        self._loading = False
        changes = {f"{role}_{k}": self._value(self.w[f"{role}_{k}"]) for k in keys for role in ("tx", "rx")}
        self.common_changed.emit(changes)

    @staticmethod
    def _drive_four(row):
        """三列旧格式（频率、发端功率、收端功率）转成四列：收发本振频率相同。"""
        row = [float(x) for x in row]
        return row[:4] if len(row) >= 4 else [row[0], row[1], row[0], row[2]]

    def _load_drive(self, rows):
        with QtCore.QSignalBlocker(self.drive):
            self.drive.setRowCount(0)
            for r in rows or []:
                self._write_drive_row(self.drive.rowCount(), [_drive_text(v) for v in self._drive_four(r)])
        self._validate_drive()

    def _write_drive_row(self, i, texts):
        if i == self.drive.rowCount():
            self.drive.insertRow(i)
        for c, text in enumerate(texts):
            self.drive.setItem(i, c, QtWidgets.QTableWidgetItem(text))

    def _sync_drive_selection(self):
        self.btn_drive_del.setEnabled(self.drive.selectionModel().hasSelection())

    def _drive_draft(self, row, col, text):
        self._validate_drive((row, col, text))

    def _validate_drive(self, draft=None):
        rows, invalid = [], []
        with QtCore.QSignalBlocker(self.drive):
            for i in range(self.drive.rowCount()):
                values = []
                for c in range(4):
                    item = self.drive.item(i, c)
                    text = item.text() if item else ""
                    if draft and draft[:2] == (i, c):
                        text = draft[2]
                    valid = _finite_number(text)
                    if valid:
                        values.append(float(text))
                    else:
                        invalid.append(f"第 {i + 1} 行第 {c + 1} 列")
                    if item and draft is None:
                        item.setBackground(QtGui.QBrush() if valid else QtGui.QColor("#ffcdd2"))
                rows.append(values)
        self.drive_empty.setVisible(not rows)
        self._sync_drive_selection()
        error = ""
        if invalid:
            where = "、".join(invalid[:3])
            if len(invalid) > 3:
                where += f" 等 {len(invalid)} 格"
            error = f"本振驱动表{where}需要填写有限数字，不能留空。"
        if error != self.drive_error:
            self.drive_error = error
            self.drive_warning.setText(error)
            self.drive_warning.setVisible(bool(error))
            self.drive_error_changed.emit()
        return None if invalid else sorted(rows)

    def _drive_edited(self, _item=None):
        if self._loading:
            return
        rows = self._validate_drive()
        if rows is not None:
            self.common_changed.emit({"drive_rows": rows})

    def _drive_incomplete(self):
        QtWidgets.QMessageBox.warning(self, "驱动表未填完", self.drive_error)

    def _drive_add(self):
        rows = self._validate_drive()
        if rows is None:  # 有未填完的格子时不能当成空表，否则会丢掉原有数据
            self._drive_incomplete()
            return
        last = rows[-1] if rows else None
        values = [last[0] + 1, last[1], last[2] + 1, last[3]] if last else [200, 3, 200, 3]
        i = self.drive.rowCount()
        with QtCore.QSignalBlocker(self.drive):
            self._write_drive_row(i, [_drive_text(v) for v in values])
        self._drive_edited()
        self.drive.setCurrentCell(i, 0, QtCore.QItemSelectionModel.ClearAndSelect | QtCore.QItemSelectionModel.Rows)
        self.drive.scrollToBottom()
        self.drive.setFocus()
        self.drive.editItem(self.drive.item(i, 0))

    def _drive_del(self):
        selected = sorted((idx.row() for idx in self.drive.selectionModel().selectedRows()), reverse=True)
        if not selected:
            return
        if len(selected) > 1 and QtWidgets.QMessageBox.question(
                self, "删除驱动表数据", f"确定删除选中的 {len(selected)} 行？",
                QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No, QtWidgets.QMessageBox.No
        ) != QtWidgets.QMessageBox.Yes:
            return
        with QtCore.QSignalBlocker(self.drive):
            for i in selected:
                self.drive.removeRow(i)
            self.drive.clearSelection()
        self._drive_edited()

    def _drive_paste(self, text, editor=None):
        block = []
        for i, line in enumerate(text.splitlines() or [""], 1):
            cells = [s.strip() for s in line.split("\t")]
            if len(cells) != 4:
                QtWidgets.QMessageBox.warning(self, "无法粘贴", f"第 {i} 行需要四列，请从表格复制完整的四列数字。")
                return
            for c, cell in enumerate(cells, 1):
                if not _finite_number(cell):
                    QtWidgets.QMessageBox.warning(self, "无法粘贴", f"第 {i} 行第 {c} 列需要填写有限数字。")
                    return
            block.append(cells)
        if editor is not None:
            start = self.drive.currentRow()
            self.drive_delegate.closeEditor.emit(editor, QtWidgets.QAbstractItemDelegate.RevertModelCache)
        else:
            start = min((idx.row() for idx in self.drive.selectionModel().selectedRows()), default=self.drive.rowCount())
        with QtCore.QSignalBlocker(self.drive):
            for i, cells in enumerate(block, start):
                self._write_drive_row(i, cells)
        self._drive_edited()
        self.drive.setCurrentCell(start, 0, QtCore.QItemSelectionModel.ClearAndSelect | QtCore.QItemSelectionModel.Rows)

    def _drive_import(self):
        fn, _ = QtWidgets.QFileDialog.getOpenFileName(self, "导入驱动表", "", "CSV (*.csv)")
        if not fn:
            return
        rows = []
        try:
            with open(fn, encoding="utf-8-sig") as fh:
                for line in fh:
                    parts = [x.strip() for x in line.strip().split(",")]
                    if len(parts) < 3:
                        continue
                    try:
                        values = [float(x) for x in parts[:4]]
                    except ValueError:
                        continue  # 表头或注释行
                    if all(math.isfinite(x) for x in values):
                        rows.append(self._drive_four(values))
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, "导入失败", str(exc))
            return
        if not rows:
            QtWidgets.QMessageBox.warning(self, "驱动表无效", "文件里没有有效的三列或四列驱动数据。")
            return
        rows.sort()
        self._load_drive(rows)
        self.common_changed.emit({"drive_rows": rows})

    def _drive_export(self):
        rows = self._validate_drive()
        if rows is None:
            self._drive_incomplete()
            return
        if not rows:
            QtWidgets.QMessageBox.information(self, "驱动表为空", "驱动表为空（全频段 +3 dBm），没有可导出的行。")
            return
        fn, _ = QtWidgets.QFileDialog.getSaveFileName(self, "导出驱动表", "drive_table.csv", "CSV (*.csv)")
        if not fn:
            return
        try:
            with open(fn, "w", encoding="utf-8-sig", newline="") as fh:
                fh.write("f_TX_GHz,P_TX_display_dBm,f_RX_GHz,P_RX_display_dBm\n")
                for r in rows:
                    fh.write(",".join(_drive_text(x) for x in r) + "\n")
        except OSError as exc:
            QtWidgets.QMessageBox.warning(self, "导出失败", str(exc))

    # ---- 扫描
    def _scan(self):
        from ..instruments import discovery
        if self._scan_thread is not None and self._scan_thread.is_alive():
            return
        self._scan_token += 1
        token = self._scan_token
        self.found.setRowCount(0)
        self._found_items = []
        self._scan_stop.clear()
        self.btn_scan.setEnabled(False)
        self.btn_scan_stop.setEnabled(True)
        subnet = self.w["scan_subnet"].text().strip()
        port = self.w["scan_port"].value()
        self.scan_status.setText(f"正在扫描 {subnet} …")

        simulate = bool(self.app.common().get("simulate"))  # 仿真模式下不碰真实网络

        def work():
            try:
                n = discovery.scan(subnet, port, lambda it: self.bridge.scan_found.emit((token, it)),
                                   self._scan_stop, simulate=simulate)
                n = n if isinstance(n, int) else len(n or [])
                self.bridge.scan_done.emit(token, "")
            except Exception as exc:
                self.bridge.scan_done.emit(token, str(exc))

        self._scan_thread = threading.Thread(target=work, daemon=True)
        self._scan_thread.start()

    def _scan_found(self, payload):
        if isinstance(payload, tuple) and len(payload) == 2:
            token, it = payload
            if token != self._scan_token or self._scan_stop.is_set():
                return
        else:
            it = payload
        self._found_items.append(it)
        r = self.found.rowCount()
        self.found.insertRow(r)
        kind = {"SG": "信号源", "SA": "频谱仪"}.get(getattr(it, "kind", ""), "其他")
        vals = [f"{it.ip}:{it.port}", getattr(it, "model", "") or getattr(it, "idn", ""), kind,
                getattr(it, "summary", "")]
        for c, v in enumerate(vals):
            self.found.setItem(r, c, QtWidgets.QTableWidgetItem(str(v)))

    def _scan_done(self, token, err):
        self.btn_scan.setEnabled(True)
        self.btn_scan_stop.setEnabled(False)
        if token != self._scan_token:
            return
        self.scan_status.setText(f"扫描出错：{err}" if err else f"扫描结束，找到 {len(self._found_items)} 台仪器。")

    def _selected(self):
        r = self.found.currentRow()
        if not self.found.selectionModel().hasSelection() or r < 0 or r >= len(self._found_items):
            QtWidgets.QMessageBox.information(self.scan_dialog, "未选择", "请先在扫描结果里选中一台仪器。")
            return None
        return self._found_items[r]

    def _beep_row(self, row, _column):
        self.found.selectRow(row)
        self._beep()

    def _beep(self):
        from ..instruments import discovery
        row = self.found.currentRow()
        it = self._selected()
        if it is None:
            return

        simulate = bool(self.app.common().get("simulate"))
        token = self._scan_token
        addr = f"{it.ip}:{it.port}"

        def work():
            try:
                msg = str(discovery.beep(it.ip, it.port, simulate=simulate))
                self.bridge.log.emit(f"__BEEP__|{token}|{row}|{addr}|{msg}")
            except Exception as exc:
                self.bridge.log.emit(f"__BEEP_ERR__|{token}|蜂鸣失败：{exc}")

        threading.Thread(target=work, daemon=True).start()

    def _on_scan_log(self, text):
        if text.startswith("__BEEP__|"):
            parts = text.split("|", 4)
            if len(parts) == 5:
                token_s, row_s, addr, msg = parts[1:]
                if token_s != str(self._scan_token):
                    return
                self.scan_status.setText(msg)
                r = int(row_s)
                if 0 <= r < self.found.rowCount():
                    it0 = self.found.item(r, 0)
                    if it0 is not None and it0.text() == addr:
                        self.found.setItem(r, 3, QtWidgets.QTableWidgetItem(msg))
                return
        if text.startswith("__BEEP_ERR__|"):
            parts = text.split("|", 2)
            if len(parts) == 3:
                token_s, msg = parts[1:]
                if token_s == str(self._scan_token):
                    self.scan_status.setText(msg)
                return
        self.scan_status.setText(text)

    def _assign(self, role):
        if self.app.common().get("simulate"):
            self.scan_status.setText("离线仿真模式下不将虚拟地址写入实机配置。")
            return
        it = self._selected()
        if it is None:
            return
        changes = {role + "_ip": it.ip, role + "_port": int(it.port)}
        if role != "sa" and getattr(it, "mult", None):
            try:
                changes[role + "_mult"] = int(round(float(it.mult)))
            except (TypeError, ValueError):
                pass
        if role == "sa" and getattr(it, "sa_preset", None) in SA_PRESETS:
            changes["sa_preset"] = it.sa_preset
        ok = self.app.update_common(**changes)
        if not ok:
            self.scan_status.setText("未能切换：旧连接 RF OFF 未确认，已保留原配置。")
            return
        self._loading = True
        for k, v in changes.items():
            w = self.w[k]
            if isinstance(w, QtWidgets.QLineEdit):
                w.setText(str(v))
            elif isinstance(w, QtWidgets.QComboBox):
                set_combo(w, v)
            else:
                w.setValue(v)
        self._loading = False
        self.scan_status.setText(f"已将 {it.ip}:{it.port} 设为{ROLE_LABELS.get(role, role)}。")
