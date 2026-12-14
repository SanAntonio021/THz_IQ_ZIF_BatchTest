"""四种测试类型的参数页。每页只放本类型参数，参数键与接口约定一致。"""
from PySide6 import QtCore, QtWidgets

from .widgets import CollapsibleSection, PathChecks, RadioGroup, TxLoBlock, dspin

SIDEBAND_ITEMS = [("AUTO", "自动"), ("USB", "上边带"), ("LSB", "下边带")]
SIDEBAND_TIP = "自动选择靠近收端本振的一侧。上、下边带分别为发端本振频率加、减中频。"


class ParamForm(QtWidgets.QWidget):
    """参数页基类：登记字段后统一读写。"""
    changed = QtCore.Signal()
    type_key = ""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._fields = {}
        self._extra = {}
        self.lay = QtWidgets.QVBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.lay.setSpacing(10)
        self.paths = None
        self.tx = None

    # ---- 构建辅助
    def group(self, title):
        box = QtWidgets.QGroupBox(title)
        form = QtWidgets.QFormLayout(box)
        form.setContentsMargins(12, 10, 12, 10)
        form.setVerticalSpacing(8)
        form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
        self.lay.addWidget(box)
        return form

    def reg(self, key, w):
        self._fields[key] = w
        if isinstance(w, QtWidgets.QAbstractSpinBox):
            w.valueChanged.connect(self.changed)
        elif isinstance(w, RadioGroup):
            w.changed.connect(self.changed)
        elif isinstance(w, QtWidgets.QCheckBox):
            w.toggled.connect(self.changed)
        elif isinstance(w, QtWidgets.QLineEdit):
            w.textChanged.connect(self.changed)
        return w

    def add_paths(self, form, default=("I-I", "Q-Q")):
        self.paths = PathChecks()
        self.paths.set_value(list(default))
        self.paths.changed.connect(self.changed)
        form.addRow("测试通道", self.paths)

    def finish(self):
        self.lay.addStretch(1)

    # ---- 读写
    def get_params(self):
        p = dict(self._extra)
        for k, w in self._fields.items():
            if isinstance(w, RadioGroup):
                p[k] = w.currentData()
            elif isinstance(w, QtWidgets.QCheckBox):
                p[k] = w.isChecked()
            elif isinstance(w, QtWidgets.QLineEdit):
                p[k] = w.text().strip()
            else:
                p[k] = w.value()
        if self.tx is not None:
            p.update(self.tx.value())
        if self.paths is not None:
            p["paths"] = self.paths.value()
        return p

    def set_params(self, p):
        self.blockSignals(True)
        try:
            # 未在界面上出现的键原样保留，保存预设时不丢
            self._extra = {k: v for k, v in p.items() if k not in self._fields}
            for k, w in self._fields.items():
                if k not in p:
                    continue
                v = p[k]
                if isinstance(w, RadioGroup):
                    w.set_value(v)
                elif isinstance(w, QtWidgets.QCheckBox):
                    w.setChecked(bool(v))
                elif isinstance(w, QtWidgets.QLineEdit):
                    w.setText(str(v))
                elif isinstance(w, QtWidgets.QSpinBox):
                    w.setValue(int(v))
                else:
                    w.setValue(float(v))
            if self.tx is not None:
                self.tx.set_value(p)
            if self.paths is not None and "paths" in p:
                self.paths.set_value(p["paths"])
            for k in ("paths", "sa", "lo_tx_scan", "lo_tx_fixed", "lo_tx_start", "lo_tx_stop", "lo_tx_step"):
                self._extra.pop(k, None)
        finally:
            self.blockSignals(False)
        self.refresh_visibility()
        self.changed.emit()

    def refresh_visibility(self):
        """子类按选项显示 / 隐藏相关字段。"""

    def _show_row(self, form, w, visible):
        w.setVisible(visible)
        lbl = form.labelForField(w)
        if lbl is not None:
            lbl.setVisible(visible)

    def _add_limit(self, mode):
        en = self.reg("enable_limit", QtWidgets.QCheckBox("启用损耗上限判定"))
        en.setChecked(True)
        self.adv_box.form.addRow("", en)
        limit = self.reg("max_loss_limit", dspin(0, 200, 1, 1, " dB", 30.0))
        self.adv_box.form.addRow("损耗上限", limit)

        def update_title():
            limit.setEnabled(en.isChecked())
            text = f"损耗 ≤ {limit.value():g} dB" if en.isChecked() else "未启用合格线"
            self.adv_box.set_title(f"高级与合格线 · {mode.currentText()} · {text}")

        en.toggled.connect(update_title)
        limit.valueChanged.connect(update_title)
        mode.changed.connect(update_title)
        update_title()
        self.lay.addWidget(self.adv_box)


def _if_line(text="0.04, 0.1:0.1:2.5, 3, 4"):
    w = QtWidgets.QLineEdit(text)
    w.setPlaceholderText("如 0.04, 0.1:0.1:2.5, 3, 4（起点:步进:终点）")
    w.setToolTip("单位 GHz。逗号分隔单点，起点:步进:终点 表示等间隔扫描。")
    return w


class ZifForm(ParamForm):
    type_key = "zif_b2b"

    def __init__(self, parent=None):
        super().__init__(parent)
        f = self.group("通道与本振")
        self.add_paths(f)
        self.tx = TxLoBlock(self)
        self.tx.changed.connect(self.changed)
        self.tx.attach(f)
        off = self.reg("lo_offset_mhz", dspin(-100000, 100000, 3, 10, " MHz", 160.0))
        off.setToolTip("收端本振 − 发端本振，可填正或负值。")
        f.addRow("收发频差 Δ", off)
        f = self.group("中频与测量")
        f.addRow("中频频点 (GHz)", self.reg("if_expr", _if_line()))
        f.addRow("中频功率", self.reg("p_if", dspin(-150, 30, 2, 1, " dBm", -15.0)))
        leak = self.reg("measure_2xlo_leakage", QtWidgets.QCheckBox("同时测 2×LO 泄漏"))
        leak.setToolTip("关闭中频源后，在 |f_TX − f_RX| 处采集本振差频泄漏。")
        f.addRow("", leak)
        self.adv_box = CollapsibleSection("高级与合格线", expanded=False)
        af = self.adv_box.form
        af.addRow("频差上限 |Δ|", self.reg("lo_offset_max_mhz", dspin(0.001, 100000, 3, 10, " MHz", 500.0)))
        mode = self.reg("zif_measure_mode", RadioGroup(
            [("HIGH", "只读高频点"), ("SUM", "双音功率和")], "HIGH"))
        mode.setToolTip("只读高频点时，读取中频频率加收发频差绝对值处的功率。双音功率和按线性功率相加。")
        af.addRow("读数方式", mode)
        self._add_limit(mode)
        self.finish()


class HetForm(ParamForm):
    type_key = "het_b2b"

    def __init__(self, parent=None):
        super().__init__(parent)
        f = self.group("通道与本振")
        self.add_paths(f)
        self.tx = TxLoBlock(self)
        self.tx.changed.connect(self.changed)
        self.tx.attach(f)
        delta = self.reg("lo_delta_ghz", dspin(-1000, 1000, 4, 0.5, " GHz", 5.0))
        delta.setToolTip("收端本振 − 发端本振（收发固定频差）。")
        f.addRow("收发频差 ΔLO", delta)
        f = self.group("中频与测量")
        f.addRow("中频频点 (GHz)", self.reg("if_expr", _if_line("0.5:0.5:4")))
        f.addRow("中频功率", self.reg("p_if", dspin(-150, 30, 2, 1, " dBm", -15.0)))
        f.addRow("", self.reg("measure_lo_leakage", QtWidgets.QCheckBox("同时测本振差频泄漏")))
        self.adv_box = CollapsibleSection("高级与合格线", expanded=False)
        af = self.adv_box.form
        af.addRow("最小 |ΔLO|", self.reg("min_delta_ghz", dspin(0, 1000, 4, 0.1, " GHz", 0.5)))
        self._sb_form = af
        side = self.reg("sideband", RadioGroup(SIDEBAND_ITEMS + [("BOTH", "双边带")], "AUTO", columns=2))
        side.setToolTip(SIDEBAND_TIP)
        af.addRow("读数边带", side)
        af.addRow("判定边带", self.reg("judge_sideband", RadioGroup(
            [("BOTH", "两边带"), ("USB", "仅上边带"), ("LSB", "仅下边带")], "BOTH")))
        side.changed.connect(self.refresh_visibility)
        self._add_limit(side)
        self.finish()
        self.refresh_visibility()

    def refresh_visibility(self):
        self._show_row(self._sb_form, self._fields["judge_sideband"],
                       self._fields["sideband"].currentData() == "BOTH")

    def get_params(self):
        p = super().get_params()
        if p.get("sideband") != "BOTH":
            # 只读一个边带时判定边带控件隐藏，按“判读到的那条”处理，避免隐藏值挡住开跑
            p["judge_sideband"] = "BOTH"
        return p


class _LoPointMixin:
    """功率扫描类测试共用的本振设定：零中频（发端 + 频差）或外差（发端 + ΔLO + 边带）。"""

    def _add_lo_mode(self, form):
        self._lo_form = form
        mode = self.reg("lo_mode", RadioGroup([("ZIF", "零中频"), ("HET", "外差")], "ZIF"))
        mode.setToolTip("零中频时错开小频差，外差时使用固定频差。")
        form.addRow("本振方式", mode)
        mode.changed.connect(self.refresh_visibility)

    def _add_lo_offsets(self, form):
        form.addRow("频差 Δ（零中频）", self.reg("lo_offset_mhz", dspin(-100000, 100000, 3, 10, " MHz", 160.0)))
        form.addRow("频差 ΔLO（外差）", self.reg("lo_delta_ghz", dspin(-1000, 1000, 4, 0.5, " GHz", 5.0)))
        form.addRow("读数边带", self.reg("sideband", RadioGroup(SIDEBAND_ITEMS, "AUTO")))
        self._fields["lo_offset_mhz"].setToolTip("零中频方式读高输出频点 f_IF + |Δ|。")
        self._fields["sideband"].setToolTip(SIDEBAND_TIP)
        self._lo_visibility()

    def _lo_visibility(self):
        het = self._fields["lo_mode"].currentData() == "HET"
        f = self._lo_form
        self._show_row(f, self._fields["lo_offset_mhz"], not het)
        self._show_row(f, self._fields["lo_delta_ghz"], het)
        self._show_row(f, self._fields["sideband"], het)


class IfPowerForm(ParamForm, _LoPointMixin):
    type_key = "if_power_sweep"

    def __init__(self, parent=None):
        super().__init__(parent)
        f = self.group("通道与测试频点")
        self.add_paths(f)
        self._add_lo_mode(f)
        f.addRow("发端频率", self.reg("f_tx", dspin(1.0, 2000.0, 4, 1.0, " GHz", 200.0)))
        self._add_lo_offsets(f)
        f.addRow("中频频点 (GHz)", self.reg("if_expr", _if_line("1.0")))
        f = self.group("中频源功率扫描")
        f.addRow("起点", self.reg("p_start", dspin(-150, 30, 2, 1, " dBm", -30.0)))
        f.addRow("终点", self.reg("p_stop", dspin(-150, 30, 2, 1, " dBm", -7.0)))
        f.addRow("步进", self.reg("p_step", dspin(0.01, 50, 2, 0.5, " dB", 1.0)))
        self.finish()

    def refresh_visibility(self):
        self._lo_visibility()


class LoDriveForm(ParamForm, _LoPointMixin):
    type_key = "lo_drive_sweep"

    def __init__(self, parent=None):
        super().__init__(parent)
        f = self.group("通道与测试频点")
        self.add_paths(f)
        self._add_lo_mode(f)
        tx = QtWidgets.QLineEdit("200")
        tx.setPlaceholderText("一个或多个发端频点，如 200, 216")
        f.addRow("发端频点 (GHz)", self.reg("tx_expr", tx))
        self._add_lo_offsets(f)
        f.addRow("中频频点", self.reg("f_if", dspin(0.0001, 1000, 4, 0.1, " GHz", 1.0)))
        f.addRow("中频功率", self.reg("p_if", dspin(-150, 30, 2, 1, " dBm", -15.0)))
        f = self.group("本振功率扫描")
        f.addRow("扫描对象", self.reg("sweep_target", RadioGroup(
            [("TX_LO", "发端"), ("RX_LO", "收端"), ("TX_THEN_RX", "先发后收")], "TX_LO")))
        f.addRow("起点", self.reg("p_start", dspin(-150, 30, 2, 1, " dBm", -10.0)))
        f.addRow("终点", self.reg("p_stop", dspin(-150, 30, 2, 1, " dBm", 3.0)))
        f.addRow("步进", self.reg("p_step", dspin(0.01, 50, 2, 0.5, " dB", 0.5)))
        f.addRow("另一侧固定功率", self.reg("p_other_dbm", dspin(-150, 30, 2, 0.5, " dBm", 3.0)))
        for k in ("p_start", "p_stop", "p_other_dbm"):
            self._fields[k].setToolTip("信号源面板设定值。")
        self.finish()

    def refresh_visibility(self):
        self._lo_visibility()


FORMS = {cls.type_key: cls for cls in (ZifForm, HetForm, IfPowerForm, LoDriveForm)}
