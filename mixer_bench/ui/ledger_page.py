"""历史记录页：以中文汇总每次测试，统一提供曲线回看、外部目录载入、按新线损重算和旧版记录查看。"""
import csv
import os

from PySide6 import QtCore, QtGui, QtWidgets

from ..test_types import TEST_TYPES
from . import theme
from .widgets import muted

COLUMNS = (
    ("time", "测试时间"),
    ("dut_id", "器件编号"),
    ("test_type", "测试类型"),
    ("paths", "通道"),
    ("loss", "损耗范围 (dB)"),
    ("points", "有效点数"),
    ("verdict", "结果"),
    ("mode", "模式"),
    ("note", "备注"),
)

_VERDICT_LABELS = {
    "PASS": "合格",
    "FAIL": "超限",
}
_STATUS_LABELS = {
    "completed": "完成",
    "stopped": "已中止",
    "cancelled": "已取消",
    "error": "失败",
}
_MODE_LABELS = {
    "HARDWARE": "实机",
    "SIMULATION": "仿真",
}
_PASS_VERDICTS = {"合格", "仿真通过", "完成", "仿真-完成"}
_FAIL_VERDICTS = {"超限", "仿真超限", "失败", "仿真-失败", "含异常点", "仿真-含异常点", "不完整", "仿真-不完整"}


def _clean(val):
    return str(val or "").strip()


def _fmt_test_type(row):
    key = _clean(row.get("test_type"))
    if key in TEST_TYPES:
        return TEST_TYPES[key].title
    method = _clean(row.get("measurement_method"))
    if method and any("\u4e00" <= ch <= "\u9fff" for ch in method):
        return method
    if key:
        return key
    return "零中频背靠背（旧版）" if _clean(row.get("result_dir") or row.get("out_dir")) else "—"


def _fmt_num2(raw):
    text = _clean(raw)
    if not text:
        return ""
    try:
        return f"{float(text):.2f}"
    except ValueError:
        return text


def _fmt_loss(row):
    mn, avg, mx = _fmt_num2(row.get("min_loss_dB")), _fmt_num2(row.get("avg_loss_dB")), _fmt_num2(row.get("max_loss_dB"))
    if mn and mx:
        span = mn if mn == mx else f"{mn}～{mx}"
        return f"{span}（均 {avg}）" if avg else span
    if avg:
        return f"均 {avg}"
    return "—"


def _fmt_points(row):
    planned, valid, abn = _clean(row.get("planned_points")), _clean(row.get("valid_points")), _clean(row.get("abnormal_points"))
    if not planned and not valid:
        return "—"
    base = f"{valid or 0}/{planned or '?'}"
    try:
        abn_n = int(float(abn)) if abn else 0
    except ValueError:
        abn_n = 0
    return f"{base}（异常 {abn_n}）" if abn_n > 0 else base


def _fmt_verdict(row):
    v = _clean(row.get("verdict"))
    st = _clean(row.get("status")).lower()
    is_sim = _clean(row.get("acquisition_mode")).upper() == "SIMULATION" or v.startswith("仿真")
    if st == "cancelled":
        return "仿真-已取消" if is_sim else "已取消"
    if st == "error" and v in ("", "completed", "完成"):
        return "仿真-失败" if is_sim else "失败"
    if v:
        return _VERDICT_LABELS.get(v, v)
    if st in _STATUS_LABELS:
        label = _STATUS_LABELS[st]
        return f"仿真-{label}" if is_sim else label
    return st or "—"


def _fmt_mode(row):
    m = _clean(row.get("acquisition_mode")).upper()
    return _MODE_LABELS.get(m, m or "—")


def _row_dir(row):
    return _clean(row.get("out_dir") or row.get("result_dir"))


def format_ledger_row(row):
    """将一条底层台账字典格式化为界面显示的中文列文本。"""
    return {
        "time": _clean(row.get("time")) or "—",
        "dut_id": _clean(row.get("dut_id")) or "—",
        "test_type": _fmt_test_type(row),
        "paths": _clean(row.get("paths")) or "—",
        "loss": _fmt_loss(row),
        "points": _fmt_points(row),
        "verdict": _fmt_verdict(row),
        "mode": _fmt_mode(row),
        "note": _clean(row.get("note")),
    }


class LedgerPage(QtWidgets.QWidget):
    def __init__(self, app, parent=None):
        super().__init__(parent)
        self.app = app
        self._rows = []
        self._legacy_path = ""

        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(16, 12, 16, 12)
        lay.setSpacing(8)
        self.source = muted("")
        lay.addWidget(self.source)

        h = QtWidgets.QHBoxLayout()
        h.setSpacing(8)
        self.btn_view = QtWidgets.QPushButton("查看曲线和数据")
        self.btn_view.setObjectName("primary")
        self.btn_view.setEnabled(False)
        self.btn_view.clicked.connect(self.view_selected)
        h.addWidget(self.btn_view)

        self.btn_dir = QtWidgets.QPushButton("打开文件夹")
        self.btn_dir.setEnabled(False)
        self.btn_dir.clicked.connect(self.open_selected_dir)
        h.addWidget(self.btn_dir)

        self.btn_recalc = QtWidgets.QPushButton("按新线损重算…")
        self.btn_recalc.setToolTip("选中一条记录时按「台架与线损」页当前线损直接重算；未选中时弹出目录选择框。"
                                   "结果另存为 *_recalc.csv，原始结果不改。")
        self.btn_recalc.clicked.connect(lambda: self.recalc_losses_ui())
        h.addWidget(self.btn_recalc)

        h.addStretch(1)

        self.btn_load = QtWidgets.QPushButton("载入已有结果…")
        self.btn_load.setToolTip("选择一个结果目录（新平台或旧程序均可），只读载入并查看曲线，不改原文件。")
        self.btn_load.clicked.connect(lambda: self.load_external_result())
        h.addWidget(self.btn_load)

        self.btn_back = QtWidgets.QPushButton("返回当前记录")
        self.btn_back.setVisible(False)
        self.btn_back.clicked.connect(self.refresh)
        h.addWidget(self.btn_back)

        self.btn_legacy = QtWidgets.QPushButton("查看旧版记录…")
        self.btn_legacy.setToolTip("只读打开旧程序的汇总文件（batch_summary.csv），不修改原文件。")
        self.btn_legacy.clicked.connect(lambda: self.load_legacy())
        h.addWidget(self.btn_legacy)

        self.btn_refresh = QtWidgets.QPushButton("刷新")
        self.btn_refresh.clicked.connect(self._reload_current)
        h.addWidget(self.btn_refresh)
        lay.addLayout(h)

        self.table = QtWidgets.QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels([title for _k, title in COLUMNS])
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(32)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.cellDoubleClicked.connect(self._on_double_click)
        for key in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter):
            shortcut = QtGui.QShortcut(QtGui.QKeySequence(key), self.table)
            shortcut.setContext(QtCore.Qt.WidgetShortcut)
            shortcut.activated.connect(self.view_selected)
        self.table.itemSelectionChanged.connect(self._sync_buttons)
        lay.addWidget(self.table, 1)

    def enter(self):
        # 旧版记录保持原来源、选中行和滚动位置，用户点“刷新”时才重读。
        if not self._legacy_path:
            self.refresh()

    def _reload_current(self):
        if self._legacy_path:
            self.load_legacy(self._legacy_path)
        else:
            self.refresh()

    def refresh(self):
        from ..core.results import read_ledger
        self._legacy_path = ""
        self.btn_back.setVisible(False)
        try:
            rows = read_ledger(self.app.common().get("out_root", ""))
        except Exception as exc:
            QtWidgets.QMessageBox.warning(self, "读取历史记录失败", str(exc))
            rows = []
        self._show(rows)
        if rows:
            self.source.setText(f"共 {len(rows)} 条记录。双击一行或选中后按回车查看曲线和数据。")
        else:
            self.source.setText("还没有测试记录。跑完一次测试后会自动记录在这里。")
        self.source.setToolTip("")

    def load_legacy(self, path=None):
        if not path:
            path, _ = QtWidgets.QFileDialog.getOpenFileName(
                self, "选择旧版汇总文件", self.app.common().get("out_root", ""),
                "旧版汇总 (batch_summary.csv);;CSV (*.csv)")
        if not path:
            return
        try:
            with open(path, newline="", encoding="utf-8-sig") as fh:
                rows = list(csv.DictReader(fh))
        except (OSError, UnicodeError, csv.Error) as exc:
            QtWidgets.QMessageBox.warning(self, "读取旧版记录失败", str(exc))
            return
        self._legacy_path = path
        self.btn_back.setVisible(True)
        self._show(rows)
        self.source.setText(f"正在查看旧版记录（只读，共 {len(rows)} 条）：{os.path.basename(path)}")
        self.source.setToolTip(path)

    def _show(self, rows):
        self._rows = list(reversed(rows))  # 最新的在最上面
        self.table.setRowCount(0)
        self.table.setColumnCount(len(COLUMNS))
        self.table.setHorizontalHeaderLabels([title for _k, title in COLUMNS])
        self.table.setRowCount(len(self._rows))
        for r_idx, raw in enumerate(self._rows):
            shown = format_ledger_row(raw)
            tip = _row_dir(raw)
            for c_idx, (key, _title) in enumerate(COLUMNS):
                text = shown[key]
                it = QtWidgets.QTableWidgetItem(text)
                if tip:
                    it.setToolTip(f"结果目录：{tip}")
                if key == "verdict":
                    if text in _PASS_VERDICTS:
                        it.setForeground(QtGui.QBrush(QtGui.QColor(theme.GREEN)))
                    elif text in _FAIL_VERDICTS:
                        it.setForeground(QtGui.QBrush(QtGui.QColor(theme.RED)))
                elif key in ("loss", "points", "mode"):
                    it.setTextAlignment(QtCore.Qt.AlignCenter)
                self.table.setItem(r_idx, c_idx, it)
        self.table.resizeColumnsToContents()
        for c_idx in range(len(COLUMNS) - 1):
            self.table.setColumnWidth(c_idx, max(self.table.columnWidth(c_idx) + 12, 60))
        self._sync_buttons()

    def _selected_row(self):
        sel = self.table.selectionModel()
        if sel is None:
            return None
        rows = sel.selectedRows()
        if not rows:
            return None
        idx = rows[0].row()
        if 0 <= idx < len(self._rows):
            return self._rows[idx]
        return None

    def _sync_buttons(self):
        has_row = self._selected_row() is not None
        self.btn_view.setEnabled(has_row)
        self.btn_dir.setEnabled(has_row)

    def _on_double_click(self, row, _col):
        if 0 <= row < len(self._rows):
            self.table.selectRow(row)
            self.view_selected()

    def view_selected(self):
        raw = self._selected_row()
        if raw is None:
            return
        d = _row_dir(raw)
        if not d or not os.path.isdir(d):
            QtWidgets.QMessageBox.warning(
                self, "找不到结果目录",
                f"该次测试的结果文件夹不存在或已被移动：\n{d or '（记录中未保存路径）'}")
            return
        self.app.open_saved_result(_clean(raw.get("test_type")), d, meta=raw)

    def open_selected_dir(self):
        raw = self._selected_row()
        if raw is None:
            return
        d = _row_dir(raw)
        if not d or not os.path.isdir(d):
            QtWidgets.QMessageBox.warning(
                self, "找不到结果目录",
                f"该次测试的结果文件夹不存在或已被移动：\n{d or '（记录中未保存路径）'}")
            return
        os.startfile(d)

    def load_external_result(self, d=None):
        """选择任意结果目录（新平台或旧程序）并在对应测试页只读打开。"""
        if not d:
            d = QtWidgets.QFileDialog.getExistingDirectory(
                self, "选择已有结果目录", self.app.common().get("out_root", ""))
        if not d:
            return False
        return self.app.open_saved_result(None, d)

    def recalc_losses_ui(self, d=None):
        """按「台架与线损」页当前线损重算；优先使用选中记录，未选中时弹目录选择器。"""
        from ..core.results import find_primary_csv, recalc_losses
        if d is None:
            raw = self._selected_row()
            if raw is not None:
                d = _row_dir(raw)
                if not d or not os.path.isdir(d):
                    QtWidgets.QMessageBox.warning(
                        self, "找不到结果目录",
                        f"该次测试的结果文件夹不存在或已被移动：\n{d or '（记录中未保存路径）'}")
                    return None
            else:
                d = QtWidgets.QFileDialog.getExistingDirectory(
                    self, "选择要重算的结果目录", self.app.common().get("out_root", ""))
                if not d:
                    return None
        try:
            find_primary_csv(d)
        except (FileNotFoundError, ValueError) as exc:
            QtWidgets.QMessageBox.warning(self, "无法重算", str(exc))
            return None
        common = self.app.common()
        lin, lout = common.get("loss_in_file", ""), common.get("loss_out_file", "")
        if not lin and not lout:
            QtWidgets.QMessageBox.warning(self, "没有线损文件", "请先在「台架与线损」页加载线损文件。")
            return None
        try:
            path = recalc_losses(d, lin, lout)
        except FileExistsError as exc:
            QtWidgets.QMessageBox.warning(
                self, "已存在重算文件",
                f"该目录已存在重算结果，为保护数据不自动覆盖：\n{exc}")
            return None
        except Exception as exc:
            QtWidgets.QMessageBox.critical(self, "重算失败", str(exc))
            return None
        extra = ""
        p1db = path.parent / "p1db_summary_recalc.csv"
        if path.name == "power_sweep_recalc.csv" and p1db.exists():
            extra = f"\n{p1db}"
        QtWidgets.QMessageBox.information(self, "重算完成", f"已另存为：\n{path}{extra}\n原始结果未改动。")
        return path
