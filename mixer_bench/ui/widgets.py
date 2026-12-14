"""各页面共用的小控件。"""
import math

from PySide6 import QtCore, QtGui, QtWidgets

from . import theme

PATHS = ("I-I", "Q-Q", "I-Q", "Q-I")


class _WheelGuard(QtCore.QObject):
    """只有主动点过且仍有焦点时才允许滚轮调值，其他滚轮事件交给外层。"""

    def __init__(self, field, always=False):
        super().__init__(field)
        self.clicked = False
        self.always = always
        field.setFocusPolicy(QtCore.Qt.StrongFocus)
        field.installEventFilter(self)
        if isinstance(field, QtWidgets.QAbstractSpinBox):
            field.lineEdit().installEventFilter(self)

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind == QtCore.QEvent.MouseButtonPress:
            self.clicked = True
        elif (kind == QtCore.QEvent.FocusOut and obj is self.parent()
              and event.reason() != QtCore.Qt.PopupFocusReason):
            self.clicked = False
        elif kind == QtCore.QEvent.Wheel and (self.always or not self.clicked or not self.parent().hasFocus()):
            event.ignore()
            return True
        return False


def dspin(lo, hi, dec=3, step=0.1, suffix="", value=0.0, width=None):
    w = QtWidgets.QDoubleSpinBox()
    _WheelGuard(w)
    w.setRange(lo, hi)
    w.setDecimals(dec)
    w.setSingleStep(step)
    w.setKeyboardTracking(False)
    if suffix:
        w.setSuffix(suffix)
    w.setValue(value)
    if width:
        w.setMinimumWidth(width)
    return w


def ispin(lo, hi, value=0, suffix=""):
    w = QtWidgets.QSpinBox()
    _WheelGuard(w)
    w.setRange(lo, hi)
    w.setKeyboardTracking(False)
    if suffix:
        w.setSuffix(suffix)
    w.setValue(value)
    return w


def combo(items, value=None, *, block_wheel=False):
    """items: [(数据, 显示文字)] 或 [文字]。"""
    w = QtWidgets.QComboBox()
    _WheelGuard(w, always=block_wheel)
    for it in items:
        if isinstance(it, tuple):
            w.addItem(it[1], it[0])
        else:
            w.addItem(str(it), it)
    if value is not None:
        set_combo(w, value)
    return w


def set_combo(w, value):
    i = w.findData(value)
    if i >= 0:
        w.setCurrentIndex(i)


class RadioGroup(QtWidgets.QWidget):
    """短选项单选组，显示文字与配置值分开。"""
    changed = QtCore.Signal()

    def __init__(self, items, value, *, columns=None):
        super().__init__()
        grid = QtWidgets.QGridLayout(self)
        grid.setContentsMargins(0, 2, 0, 2)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        columns = columns or len(items)
        self.group = QtWidgets.QButtonGroup(self)
        self.buttons = {}
        for i, (data, label) in enumerate(items):
            button = QtWidgets.QRadioButton(label)
            self.group.addButton(button)
            self.buttons[data] = button
            grid.addWidget(button, *divmod(i, columns))
        grid.setColumnStretch(columns, 1)
        self.set_value(value)
        self.group.buttonToggled.connect(self._toggled)

    def _toggled(self, button, checked):
        if checked:
            self.changed.emit()

    def currentData(self):
        return next(key for key, button in self.buttons.items() if button.isChecked())

    def currentText(self):
        return self.group.checkedButton().text()

    def set_value(self, value):
        if value in self.buttons:
            self.buttons[value].setChecked(True)


def muted(text):
    lbl = QtWidgets.QLabel(text)
    lbl.setObjectName("muted")
    lbl.setWordWrap(True)
    return lbl


class ClickableStatusDot(QtWidgets.QLabel):
    """顶栏可点击状态灯：带焦点切换，点击前先让当前输入控件提交编辑。"""
    clicked = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("statusDot")
        self.setTextFormat(QtCore.Qt.RichText)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setFocusPolicy(QtCore.Qt.ClickFocus)

    def mouseReleaseEvent(self, ev):
        super().mouseReleaseEvent(ev)
        if self.isEnabled() and ev.button() == QtCore.Qt.LeftButton and self.rect().contains(ev.position().toPoint()):
            self.clicked.emit()


class CollapsibleSection(QtWidgets.QWidget):
    """默认收起的折叠参数区；收起时仅隐藏内容容器，内部字段仍参与正常读写。"""

    def __init__(self, title, expanded=False, parent=None):
        super().__init__(parent)
        self._title = title
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        self.toggle = QtWidgets.QPushButton()
        self.toggle.setObjectName("foldToggle")
        self.toggle.setCheckable(True)
        self.toggle.setAutoDefault(False)
        self.toggle.setDefault(False)
        self.toggle.toggled.connect(self._sync)
        lay.addWidget(self.toggle)

        self.body = QtWidgets.QFrame()
        self.body.setObjectName("foldBody")
        self.form = QtWidgets.QFormLayout(self.body)
        self.form.setContentsMargins(12, 10, 12, 10)
        self.form.setVerticalSpacing(8)
        self.form.setFieldGrowthPolicy(QtWidgets.QFormLayout.AllNonFixedFieldsGrow)
        lay.addWidget(self.body)
        self.set_expanded(expanded)

    def _sync(self, on):
        self.body.setVisible(bool(on))
        self.toggle.setText(f"{'▼' if on else '▶'} {self._title}")

    def is_expanded(self):
        return self.toggle.isChecked()

    def set_title(self, title):
        self._title = title
        self._sync(self.is_expanded())

    def set_expanded(self, on):
        on = bool(on)
        self.toggle.setChecked(on)
        self._sync(on)


class PathChecks(QtWidgets.QWidget):
    """测试通道多选。"""
    changed = QtCore.Signal()

    def __init__(self, paths=PATHS, parent=None):
        super().__init__(parent)
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.boxes = {}
        for p in paths:
            cb = QtWidgets.QCheckBox(p)
            cb.toggled.connect(self.changed)
            lay.addWidget(cb)
            self.boxes[p] = cb
        lay.addStretch(1)

    def value(self):
        return [p for p, cb in self.boxes.items() if cb.isChecked()]

    def set_value(self, paths):
        for p, cb in self.boxes.items():
            cb.setChecked(p in (paths or []))


class TxLoBlock(QtCore.QObject):
    """发端本振：固定频点或扫描（起点、终点、步进），直接挂到外层表单对齐标签列。"""
    changed = QtCore.Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.scan = QtWidgets.QCheckBox("扫描发端本振")
        self.fixed = dspin(1.0, 2000.0, 4, 1.0, " GHz", 200.0)
        self.start = dspin(1.0, 2000.0, 4, 1.0, " GHz", 200.0)
        self.stop = dspin(1.0, 2000.0, 4, 1.0, " GHz", 216.0)
        self.step = dspin(0.0001, 1000.0, 4, 0.5, " GHz", 1.0)
        self._lbl_fixed = QtWidgets.QLabel("发端频率")
        self._lbl_start = QtWidgets.QLabel("起点")
        self._lbl_stop = QtWidgets.QLabel("终点")
        self._lbl_step = QtWidgets.QLabel("步进")
        self.scan.toggled.connect(self._mode)
        for w in (self.fixed, self.start, self.stop, self.step):
            w.valueChanged.connect(self.changed)
        self.scan.toggled.connect(self.changed)

    def attach(self, form):
        form.addRow("", self.scan)
        form.addRow(self._lbl_fixed, self.fixed)
        form.addRow(self._lbl_start, self.start)
        form.addRow(self._lbl_stop, self.stop)
        form.addRow(self._lbl_step, self.step)
        self._mode(self.scan.isChecked())

    def _mode(self, scan):
        for w in (self.start, self.stop, self.step, self._lbl_start, self._lbl_stop, self._lbl_step):
            w.setVisible(scan)
        self.fixed.setVisible(not scan)
        self._lbl_fixed.setVisible(not scan)

    def value(self):
        return dict(lo_tx_scan=self.scan.isChecked(), lo_tx_fixed=self.fixed.value(),
                    lo_tx_start=self.start.value(), lo_tx_stop=self.stop.value(), lo_tx_step=self.step.value())

    def set_value(self, p):
        self.scan.setChecked(bool(p.get("lo_tx_scan", False)))
        self.fixed.setValue(float(p.get("lo_tx_fixed", 200.0)))
        self.start.setValue(float(p.get("lo_tx_start", 200.0)))
        self.stop.setValue(float(p.get("lo_tx_stop", 216.0)))
        self.step.setValue(float(p.get("lo_tx_step", 1.0)))


class Kpi(QtWidgets.QFrame):
    """关键指标卡片。"""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setObjectName("kpi")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(12, 8, 12, 8)
        lay.setSpacing(2)
        t = muted(title)
        self.val = QtWidgets.QLabel("--")
        self.val.setStyleSheet("font-size:15pt; font-weight:bold;")
        lay.addWidget(t)
        lay.addWidget(self.val)

    def set(self, text, color=None):
        self.val.setText(text)
        self.val.setStyleSheet(f"font-size:15pt; font-weight:bold; color:{color or '#263238'};")


class _FollowLatest:
    """表格和日志都按行滚动。用户离开末尾时暂停跟随，直到主动回到底部。"""

    def _init_follow(self):
        # 挂在滚动区本身，避免随 viewport 内的数据一起滚出可见范围。
        self.btn_latest = QtWidgets.QPushButton("回到最新", self)
        self.btn_latest.setObjectName("cornerBtn")
        self.btn_latest.setFocusPolicy(QtCore.Qt.NoFocus)
        self.btn_latest.clicked.connect(self._to_latest)
        self.btn_latest.hide()
        bar = self.verticalScrollBar()
        bar.rangeChanged.connect(self._update_latest)
        bar.valueChanged.connect(self._update_latest)

    def _near_end(self):
        bar = self.verticalScrollBar()
        return bar.maximum() - bar.value() <= 1

    def _update_latest(self):
        self.btn_latest.setVisible(not self._near_end())

    def _to_latest(self):
        bar = self.verticalScrollBar()
        bar.setValue(bar.maximum())
        self._update_latest()

    def resizeEvent(self, event):
        follow = self._near_end()
        super().resizeEvent(event)
        if follow:
            self._to_latest()
        self.btn_latest.adjustSize()
        area = self.viewport().geometry()
        self.btn_latest.move(max(area.left(), area.right() - self.btn_latest.width() - 8),
                             max(area.top(), area.bottom() - self.btn_latest.height() - 8))


class LogView(_FollowLatest, QtWidgets.QPlainTextEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setMaximumBlockCount(5000)
        self._init_follow()

    def append_line(self, text):
        follow = self._near_end()
        self.appendPlainText(text)
        if follow:
            self._to_latest()


def format_cell_value(key, value):
    """按物理量类型格式化实时与回看表数值：频率保留至 9 位小数去尾零，功率/损耗保留两位小数。"""
    if value in ("", None):
        return ""
    col = str(key or "")
    is_freq = "_GHz" in col or "_MHz" in col
    is_db = "_dB" in col or "_dBm" in col
    num = None
    if isinstance(value, float):
        num = value
    elif isinstance(value, str) and (is_freq or is_db):
        try:
            num = float(value.strip())
        except ValueError:
            return value
    if num is not None:
        if not math.isfinite(num):
            return ""
        if is_freq:
            return f"{num:.9f}".rstrip("0").rstrip(".") or "0"
        if is_db:
            return f"{num:.2f}"
        return f"{num:.4g}" if abs(num) < 1e5 else f"{num:.6g}"
    return str(value)


class DictTable(_FollowLatest, QtWidgets.QTableWidget):
    """按列名显示字典行的只读表格。"""

    def __init__(self, columns, headers=None, parent=None):
        super().__init__(0, len(columns), parent)
        self.columns = list(columns)
        self.setHorizontalHeaderLabels(headers or self.columns)
        self.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.setSelectionMode(QtWidgets.QAbstractItemView.ExtendedSelection)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(30)
        self.horizontalHeader().setSectionResizeMode(QtWidgets.QHeaderView.ResizeToContents)
        self._init_follow()

    def keyPressEvent(self, event):
        if not event.matches(QtGui.QKeySequence.Copy):
            return super().keyPressEvent(event)
        cells = {(idx.row(), idx.column()): idx.data() or "" for idx in self.selectedIndexes()}
        if cells:
            rows, cols = zip(*cells)
            selected_cols = range(min(cols), max(cols) + 1)
            text = "\n".join("\t".join(cells.get((r, c), "") for c in selected_cols)
                             for r in range(min(rows), max(rows) + 1))
            QtWidgets.QApplication.clipboard().setText(text)
        event.accept()

    def add_row(self, row):
        follow = self._near_end()
        r = self.rowCount()
        self.insertRow(r)
        for c, key in enumerate(self.columns):
            v = format_cell_value(key, row.get(key, ""))
            self.setItem(r, c, QtWidgets.QTableWidgetItem(v))
        if row.get("flags"):
            for c in range(len(self.columns)):
                it = self.item(r, c)
                if it is not None:
                    it.setForeground(QtCore.Qt.red)
        if follow:
            self.scrollToBottom()

    def clear_rows(self):
        self.setRowCount(0)
