"""四种测试类型的结果区：关键指标、专属曲线和数据表。

后端逐点通过 row(kind, row) 推送结果，运行结束后再读取汇总文件补充显示。
"""
import csv
import math
import os

import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets

from . import theme
from .widgets import DictTable, Kpi, LogView, format_cell_value, muted


def fnum(row, *keys):
    """取第一个存在且为有限数的字段，取不到返回 NaN。"""
    for k in keys:
        v = row.get(k, "")
        if v in ("", None):
            continue
        try:
            x = float(v)
        except (TypeError, ValueError):
            continue
        if math.isfinite(x):
            return x
    return float("nan")


def read_csv(path):
    if not path or not os.path.isfile(path):
        return [], []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rd = csv.DictReader(fh)
        rows = list(rd)
        return list(rd.fieldnames or []), rows


# 运行结束后从汇总文件载入的表格：已知列给中文表头，未知列保留原名
FILE_HEADERS = {
    "task": "任务", "path": "通道", "sideband": "边带",
    "f_tx_GHz": "发端 GHz", "f_rx_GHz": "收端 GHz", "f_if_GHz": "中频 GHz",
    "II_loss_dB": "I-I 损耗 dB", "QQ_loss_dB": "Q-Q 损耗 dB",
    "signed_diff_dB": "I-I 减 Q-Q dB", "abs_diff_dB": "差值绝对值 dB",
    "four_path_mean_loss_dB": "四通道平均损耗 dB", "closure_error_dB": "闭合误差 dB",
    "tx_iq_diff_dB": "发端 I/Q 差 dB", "rx_iq_diff_dB": "收端 I/Q 差 dB",
    "loss_min_dB": "最小损耗 dB", "loss_mean_dB": "平均损耗 dB", "loss_max_dB": "最大损耗 dB",
    "ripple_dB": "起伏 dB", "bw_3db_GHz": "3 dB 带宽 GHz", "bw_3db_status": "带宽状态",
}


def file_table(cols):
    return DictTable(cols, [FILE_HEADERS.get(c, c) for c in cols])


def make_plot(xlabel, ylabel):
    pw = pg.PlotWidget(background="w")
    tick_font = QtGui.QFont(theme.APP_FONT_FAMILY)
    tick_font.setPointSizeF(9.5)
    for side in ("left", "bottom"):  # dB、dBm、GHz 不加 ×0.001 之类的自动缩放
        ax = pw.getAxis(side)
        ax.enableAutoSIPrefix(False)
        ax.setStyle(tickFont=tick_font)
    pw.showGrid(x=True, y=True, alpha=0.25)
    pw.setLabel("bottom", xlabel, **{"font-size": "10pt"})
    pw.setLabel("left", ylabel, **{"font-size": "10pt"})
    pw.addLegend(offset=(10, 10), brush=pg.mkBrush(255, 255, 255, 230),
                 labelTextColor="#37474f", verSpacing=-4)
    return pw


class CurveSet:
    """按曲线键累积数据点；异常点断线并用红叉标出。"""

    def __init__(self, plot):
        self.plot = plot
        self.curves = {}
        self.bad = pg.ScatterPlotItem(symbol="x", size=11, pen=pg.mkPen(theme.RED, width=2), brush=None)
        self.bad.setZValue(10)
        plot.addItem(self.bad)
        self._bad_pts = []
        self._legend_names = set()

    def clear(self):
        for item, *_ in self.curves.values():
            self.plot.removeItem(item)
        self.curves.clear()
        self._bad_pts = []
        self.bad.setData([])
        legend = self.plot.plotItem.legend
        if legend is not None:
            legend.clear()
            legend.setColumnCount(1)
        self._legend_names.clear()

    def add(self, key, x, y, ok, color, name, dash=False, y_bad=None, symbol="o"):
        if key not in self.curves:
            pen = pg.mkPen(color, width=2, style=QtCore.Qt.DashLine if dash else QtCore.Qt.SolidLine)
            show_name = name if name not in self._legend_names else None
            self._legend_names.add(name)
            item = self.plot.plot([], [], pen=pen, symbol=symbol, symbolSize=6, symbolBrush=color,
                                  symbolPen=None, name=show_name, connect="finite")
            self.curves[key] = (item, [], [])
            legend = self.plot.plotItem.legend
            if legend is not None:
                # pyqtgraph 自动换列后仍可能沿用单列行高，按实际布局收紧。
                legend.setColumnCount(min(3, max(1, math.ceil(len(legend.items) / 16))))
                legend.resize(legend.layout.effectiveSizeHint(QtCore.Qt.PreferredSize))
        item, xs, ys = self.curves[key]
        if not math.isfinite(x):
            return
        xs.append(x)
        ys.append(y if (ok and math.isfinite(y)) else float("nan"))
        if math.isfinite(ys[-1]) or item.xData is not None:
            order = sorted(range(len(xs)), key=lambda i: xs[i])
            item.setData([xs[i] for i in order], [ys[i] for i in order], connect="finite")
        if not ok:
            yb = y if math.isfinite(y) else y_bad
            if yb is not None and math.isfinite(yb):
                self._bad_pts.append((x, yb))
                self.bad.setData([p[0] for p in self._bad_pts], [p[1] for p in self._bad_pts])


class ResultView(QtWidgets.QWidget):
    """结果区基类：上方指标卡片，下方标签页（含运行日志）。"""

    kpi_titles = ()

    def __init__(self, parent=None):
        super().__init__(parent)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        row = QtWidgets.QHBoxLayout()
        self.kpis = {}
        for t in self.kpi_titles:
            k = Kpi(t)
            self.kpis[t] = k
            row.addWidget(k)
        lay.addLayout(row)
        self.tabs = QtWidgets.QTabWidget()
        lay.addWidget(self.tabs, 1)
        self.log = LogView()
        self.params = {}
        self.build()
        self.tabs.addTab(self.log, "运行日志")

    def build(self):
        raise NotImplementedError

    def reset(self, params):
        self.params = dict(params)
        for k in self.kpis.values():
            k.set("--")

    def on_row(self, kind, row):
        pass

    def on_curve_done(self, kind, info):
        pass

    def on_finished(self, result):
        """result 为后端 RunResult；读取汇总文件补充显示。"""

    def plot_widgets(self):
        """返回可导出图片的曲线控件。"""
        return []


def _files(result):
    files = getattr(result, "files", None)
    if files is None and isinstance(result, dict):
        files = result.get("files")
    return files or {}


def _read_result_csv(result, *keys):
    preloaded = getattr(result, "preloaded", None)
    if preloaded is None and isinstance(result, dict):
        preloaded = result.get("preloaded")
    if isinstance(preloaded, dict):
        for k in keys:
            if k in preloaded:
                return preloaded[k]
    files = _files(result)
    for k in keys:
        if files.get(k):
            return read_csv(files[k])
    return [], []


def _summary(result):
    s = getattr(result, "summary", None)
    if s is None and isinstance(result, dict):
        s = result.get("summary")
    return s or {}


class _LossStats:
    def __init__(self):
        self.losses = []
        self.n = 0
        self.bad = 0

    def add(self, loss, ok):
        self.n += 1
        if ok and math.isfinite(loss):
            self.losses.append(loss)
        else:
            self.bad += 1

    def text(self):
        if not self.losses:
            return "--", "--", "--"
        return (f"{min(self.losses):.2f} dB", f"{sum(self.losses) / len(self.losses):.2f} dB",
                f"{max(self.losses):.2f} dB")


RESULT_COLS = ["path", "f_tx_GHz", "f_rx_GHz", "f_if_GHz", "sideband", "f_out_exp_GHz", "f_out_meas_GHz",
               "p_out_meas_dBm", "loss_in_dB", "loss_out_dB", "conv_loss_dB", "flags"]
RESULT_HEADERS = ["通道", "发端 GHz", "收端 GHz", "中频 GHz", "边带", "理论频率 GHz", "实测频率 GHz",
                  "读数 dBm", "输入线损 dB", "输出线损 dB", "变频损耗 dB", "标志"]


def _is_component(row):
    return "COMPONENT" in str(row.get("measurement_method", ""))


def _tx_label(tx):
    return f"发端 {format_cell_value('f_tx_GHz', tx)} GHz" if tx not in ("", None) else ""


class _BackToBackView(ResultView):
    kpi_titles = ("完成点数", "最小损耗", "平均损耗", "最大损耗", "异常点")

    def build(self):
        self.pw = make_plot("中频频率 f_IF (GHz)", "背靠背变频损耗 (dB)")
        self.cs = CurveSet(self.pw)
        self.tabs.addTab(self.pw, "变频损耗")
        self._build_stats()
        self.leak = DictTable(["path", "f_tx_GHz", "f_rx_GHz", "f_leak_exp_GHz", "f_leak_meas_GHz",
                               "p_leak_meas_dBm", "flags"],
                              ["通道", "发端 GHz", "收端 GHz", "期望频率 GHz", "实测频率 GHz",
                               "链路泄漏原始读数 dBm（未扣线损）", "标志"])
        self.tabs.addTab(self.leak, self.leak_title)
        self.table = DictTable(RESULT_COLS, RESULT_HEADERS)
        self.tabs.addTab(self.table, "数据表")

    def reset(self, params):
        super().reset(params)
        self.cs.clear()
        self.leak.clear_rows()
        self.table.clear_rows()
        self.stats = _LossStats()
        self._frequencies = {}

    def on_row(self, kind, row):
        if kind == "leakage":
            self.leak.add_row(row)
            return
        if kind != "results":
            return
        self.table.add_row(row)
        if _is_component(row):
            return
        path = row.get("path", "")
        loss = fnum(row, "conv_loss_dB")
        ok = not row.get("flags") and math.isfinite(loss)
        self.stats.add(loss, ok)
        self._add_curve(row, path, loss, ok)
        mn, avg, mx = self.stats.text()
        self.kpis["完成点数"].set(str(self.stats.n))
        self.kpis["最小损耗"].set(mn)
        self.kpis["平均损耗"].set(avg)
        self.kpis["最大损耗"].set(mx)
        self.kpis["异常点"].set(str(self.stats.bad), theme.RED if self.stats.bad else None)

    def _add_curve(self, row, path, loss, ok, sb="", x_tx=False):
        tx, rx = row.get("f_tx_GHz"), row.get("f_rx_GHz")
        name = path + {"USB": " 上边带", "LSB": " 下边带"}.get(sb, "")
        if x_tx:
            key, x, index = (path, sb), fnum(row, "f_tx_GHz"), 0
        else:
            key = (path, sb, tx, rx) if sb else (path, tx, rx)
            x = fnum(row, "f_if_GHz")
            name = (name + " " + _tx_label(tx)).strip()
            index = self._frequencies.setdefault(tx, len(self._frequencies))
        symbols = ("o", "s", "t", "d", "+", "star", "p", "h")
        color = theme.PATH_COLORS.get(path, theme.BLUE)
        if index:
            color = QtGui.QColor(color)
            color = QtGui.QColor.fromHsv((color.hue() + 43 * index) % 360, 195, 175)
        self.cs.add(key, x, loss, ok, color, name, dash=sb == "LSB", symbol=symbols[index % len(symbols)])


class ZifView(_BackToBackView):
    leak_title = "2×LO 泄漏"

    def _build_stats(self):
        self.iq_tab = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(self.iq_tab)
        self.iq_plot = make_plot("中频频率 f_IF (GHz)", "I-I 与 Q-Q 损耗差 (dB)")
        self.iq_table_box = QtWidgets.QVBoxLayout()
        self.iq_hint = muted("")  # 随状态变化：未测 / 等待结束 / 有数据（不判合格）
        v.addWidget(self.iq_hint)
        v.addWidget(self.iq_plot, 2)
        v.addLayout(self.iq_table_box, 1)
        self.tabs.addTab(self.iq_tab, "I/Q 一致性")
        self._iq_table = None

    def reset(self, params):
        super().reset(params)
        self.iq_plot.clear()
        if self._iq_table is not None:
            self._iq_table.setParent(None)
            self._iq_table = None
        paths = set(params.get("paths") or [])
        self.iq_hint.setText("测试结束后显示" if {"I-I", "Q-Q"} <= paths
                             else "本次未同时测 I-I 和 Q-Q，不生成此项")

    def on_finished(self, result):
        cols, rows = _read_result_csv(result, "iq_balance.csv", "iq_balance")
        loaded = getattr(result, "status", "") == "loaded"
        if not rows:
            if loaded:  # 载入的结果只看数据本身，不看当前表单
                self.iq_hint.setText("本结果没有 I/Q 一致性数据")
            elif self.iq_hint.text() == "测试结束后显示":
                self.iq_hint.setText("本次没有生成 I/Q 一致性数据")
            return
        self.iq_hint.setText("只给数值，不作合格判定")
        self._iq_table = file_table(cols)
        for r in rows:
            self._iq_table.add_row(r)
        self.iq_table_box.addWidget(self._iq_table)
        diff_key = "signed_diff_dB" if "signed_diff_dB" in cols else None
        if diff_key:
            groups = {}
            for r in rows:
                groups.setdefault((r.get("f_tx_GHz"), r.get("f_rx_GHz")), []).append(
                    (fnum(r, "f_if_GHz"), fnum(r, diff_key)))
            for i, ((tx, _rx), pts) in enumerate(groups.items()):
                pts.sort()
                self.iq_plot.plot([p[0] for p in pts], [p[1] for p in pts],
                                  pen=pg.mkPen(theme.CURVE_COLORS[i % len(theme.CURVE_COLORS)], width=2),
                                  name=_tx_label(tx), symbol="o", symbolSize=5, connect="finite")

    def plot_widgets(self):
        return [("loss", self.pw), ("iq_diff", self.iq_plot)]


def _single_if(expr):
    """与后端相同的解析规则判断中频是否只有一个点（如 "2"、"2:1:2"）。"""
    from ..core.freq import parse_if_expression
    try:
        return len(parse_if_expression(expr)) == 1
    except Exception:
        return False


class HetView(_BackToBackView):
    leak_title = "本振差频泄漏"

    def _build_stats(self):
        self.stats_box = QtWidgets.QWidget()
        self.stats_lay = QtWidgets.QVBoxLayout(self.stats_box)
        self.stats_hint = muted("测试结束后显示")
        self.stats_lay.addWidget(self.stats_hint)
        self.tabs.addTab(self.stats_box, "曲线统计")
        self._stats_table = None

    def reset(self, params):
        super().reset(params)
        if self._stats_table is not None:
            self._stats_table.setParent(None)
            self._stats_table = None
        self.stats_hint.setText("测试结束后显示")
        self.stats_hint.setVisible(True)
        self.x_tx = _single_if(params.get("if_expr", "")) and bool(params.get("lo_tx_scan"))
        self.pw.setLabel("bottom", "发端本振 f_TX (GHz)" if self.x_tx else "中频频率 f_IF (GHz)")

    def _add_curve(self, row, path, loss, ok):
        super()._add_curve(row, path, loss, ok, row.get("sideband", ""), self.x_tx)

    def on_finished(self, result):
        cols, rows = _read_result_csv(result, "curve_stats.csv", "curve_stats")
        if rows:
            self.stats_hint.setVisible(False)
            self._stats_table = file_table(cols)
            for r in rows:
                self._stats_table.add_row(r)
            self.stats_lay.addWidget(self._stats_table)
        else:
            self.stats_hint.setText("没有曲线统计数据")

    def plot_widgets(self):
        return [("loss", self.pw)]


class PowerView(ResultView):
    kpi_titles = ("完成点数", "小信号增益", "链路输入 P1dB", "链路输出 P1dB", "异常点")

    def build(self):
        self.p1_hint = muted("")
        self.p1_hint.hide()
        self.layout().insertWidget(1, self.p1_hint)
        w = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(w)
        self.pw_gain = make_plot("器件输入功率 P_in (dBm)", "背靠背增益 (dB)")
        # 增益曲线平台段在上方，图例放左下角免得遮挡
        self.pw_gain.plotItem.legend.anchor(itemPos=(0, 1), parentPos=(0, 1), offset=(10, -10))
        self.pw_out = make_plot("器件输入功率 P_in (dBm)", "器件输出功率 P_out (dBm)")
        v.addWidget(self.pw_gain, 1)
        v.addWidget(self.pw_out, 1)
        self.cs_gain = CurveSet(self.pw_gain)
        self.cs_out = CurveSet(self.pw_out)
        self.tabs.addTab(w, "压缩曲线")
        self.p1 = DictTable(["path", "f_tx_GHz", "f_rx_GHz", "f_if_GHz", "sideband", "g0_dB",
                             "ip1db_dut_dBm", "op1db_dut_dBm", "ip1db_sg_display_dBm", "status"],
                            ["通道", "发端 GHz", "收端 GHz", "中频 GHz", "边带", "小信号增益 dB",
                             "链路输入 P1dB dBm（器件参考面，已扣线损）",
                             "链路输出 P1dB dBm（器件参考面，已扣线损）", "对应中频源设定 dBm", "状态"])
        self.tabs.addTab(self.p1, "P1dB 汇总")
        self.table = DictTable(["path", "f_if_GHz", "p_if_dBm", "p_in_dut_dBm", "p_out_meas_dBm",
                                "p_out_dut_dBm", "gain_dB", "compression_dB", "flags"],
                               ["通道", "中频 GHz", "中频源设定 dBm", "器件输入 dBm", "读数 dBm",
                                "器件输出 dBm", "增益 dB", "压缩量 dB", "标志"])
        self.tabs.addTab(self.table, "数据表")

    def reset(self, params):
        super().reset(params)
        self.cs_gain.clear()
        self.cs_out.clear()
        for pw in (self.pw_gain, self.pw_out):
            for it in list(pw.items()):
                if isinstance(it, pg.InfiniteLine):
                    pw.removeItem(it)
        self.p1.clear_rows()
        self.p1_hint.hide()
        self.table.clear_rows()
        self.n = self.bad = 0
        self._ci = {}
        self._p1_from_cb = False

    def _color(self, key):
        if key not in self._ci:
            self._ci[key] = theme.CURVE_COLORS[len(self._ci) % len(theme.CURVE_COLORS)]
        return self._ci[key]

    def on_row(self, kind, row):
        if kind != "power_sweep":
            return
        self.table.add_row(row)
        self.n += 1
        ok = not row.get("flags")
        self.bad += 0 if ok else 1
        key = (row.get("path"), row.get("f_tx_GHz"), row.get("f_rx_GHz"), row.get("f_if_GHz"))
        name = f"{row.get('path', '')} {_tx_label(key[1])} 中频 {format_cell_value('f_if_GHz', key[3])} GHz"
        x = fnum(row, "p_in_dut_dBm", "p_if_actual_dBm", "p_if_dBm")
        self.cs_gain.add(key, x, fnum(row, "gain_dB"), ok, self._color(key), name)
        self.cs_out.add(key, x, fnum(row, "p_out_dut_dBm", "p_out_meas_dBm"), ok, self._color(key), name)
        self.kpis["完成点数"].set(str(self.n))
        self.kpis["异常点"].set(str(self.bad), theme.RED if self.bad else None)

    def _show_p1(self, info):
        self.p1.add_row(info)
        g0 = fnum(info, "g0_dB")
        ip = fnum(info, "ip1db_dut_dBm")
        op = fnum(info, "op1db_dut_dBm")
        status = str(info.get("status") or "")
        freq = format_cell_value("f_if_GHz", info.get("f_if_GHz"))
        label = f"当前曲线  {info.get('path') or '--'}，中频 {freq + ' GHz' if freq else '--'}"
        self.p1_hint.setText(f"{label}，{status}" if status else label)
        self.p1_hint.show()
        if status in ("范围内未压缩", "未压缩", "数据不足"):
            ip = op = math.nan
        for title, value, unit in (("小信号增益", g0, "dB"), ("链路输入 P1dB", ip, "dBm"),
                                   ("链路输出 P1dB", op, "dBm")):
            self.kpis[title].set(f"{value:.2f} {unit}" if math.isfinite(value) else "--")
        if math.isfinite(ip):
            self.pw_gain.addItem(pg.InfiniteLine(ip, angle=90, pen=pg.mkPen(theme.RED, style=QtCore.Qt.DashLine)))

    def on_curve_done(self, kind, info):
        if kind != "p1db":
            return
        self._show_p1({k: v for k, v in info.items() if k != "rows"})
        self._p1_from_cb = True

    def on_finished(self, result):
        # 后端结束时把压缩量写回 power_sweep.csv，数据表按文件重新载入
        _cols, rows = _read_result_csv(result, "power_sweep.csv")
        if rows:
            bar = self.table.verticalScrollBar()
            old_position = None if self.table._near_end() else bar.value()
            self.table.clear_rows()
            for r in rows:
                self.table.add_row(r)
            if old_position is not None:
                bar.setValue(old_position)
        if getattr(self, "_p1_from_cb", False):
            return
        _cols, rows = _read_result_csv(result, "p1db_summary.csv")
        for r in rows:
            self._show_p1(r)

    def plot_widgets(self):
        return [("gain", self.pw_gain), ("pout", self.pw_out)]


class LoDriveView(ResultView):
    kpi_titles = ("完成点数", "曲线数", "+3 dBm 处损耗", "异常点")

    REF_DBM = 3.0

    def build(self):
        self.pw = make_plot("本振信号源面板功率 (dBm)", "背靠背变频损耗 (dB)")
        self.cs = CurveSet(self.pw)
        self.tabs.addTab(self.pw, "损耗—驱动功率")
        self.table = DictTable(["sweep_role", "path", "f_tx_GHz", "f_rx_GHz", "f_if_GHz", "p_swept_dBm",
                                "p_swept_actual_dBm", "p_out_meas_dBm", "conv_loss_dB", "flags"],
                               ["扫描端", "通道", "发端 GHz", "收端 GHz", "中频 GHz", "面板设定 dBm",
                                "实际输出 dBm", "读数 dBm", "变频损耗 dB", "标志"])
        self.tabs.addTab(self.table, "数据表")

    def reset(self, params):
        super().reset(params)
        self.cs.clear()
        for it in list(self.pw.items()):
            if isinstance(it, pg.InfiniteLine):
                self.pw.removeItem(it)
        line = pg.InfiniteLine(self.REF_DBM, angle=90, pen=pg.mkPen(theme.GREEN, width=2, style=QtCore.Qt.DashLine),
                               label="+3 dBm 参考", labelOpts={"position": 0.92, "color": theme.GREEN})
        self.pw.addItem(line)
        self.table.clear_rows()
        self.n = self.bad = 0
        self._ci = {}
        self._ref_losses = []

    def on_row(self, kind, row):
        if kind != "lo_drive_sweep":
            return
        self.table.add_row(row)
        self.n += 1
        loss = fnum(row, "conv_loss_dB")
        ok = not row.get("flags") and math.isfinite(loss)
        self.bad += 0 if ok else 1
        role = row.get("sweep_role") or row.get("sweep_target", "")
        key = (role, row.get("path"), row.get("f_tx_GHz"), row.get("f_rx_GHz"))
        if key not in self._ci:
            self._ci[key] = theme.CURVE_COLORS[len(self._ci) % len(theme.CURVE_COLORS)]
        x = fnum(row, "p_swept_dBm")
        name = f"{'扫发端' if 'TX' in str(role) else '扫收端'} {row.get('path', '')} {_tx_label(key[2])}"
        self.cs.add(key, x, loss, ok, self._ci[key], name)
        if ok and abs(x - self.REF_DBM) < 1e-6:
            self._ref_losses.append(loss)
        self.kpis["完成点数"].set(str(self.n))
        self.kpis["曲线数"].set(str(len(self._ci)))
        if self._ref_losses:
            if len(self._ref_losses) == 1:
                self.kpis["+3 dBm 处损耗"].set(f"{self._ref_losses[0]:.2f} dB")
            else:
                self.kpis["+3 dBm 处损耗"].set(f"{min(self._ref_losses):.2f}～{max(self._ref_losses):.2f} dB")
            self.kpis["+3 dBm 处损耗"].setToolTip("各曲线 +3 dBm 处损耗：" + " / ".join(f"{v:.2f} dB" for v in self._ref_losses))
        self.kpis["异常点"].set(str(self.bad), theme.RED if self.bad else None)

    def plot_widgets(self):
        return [("loss_vs_drive", self.pw)]


VIEWS = {"zif_b2b": ZifView, "het_b2b": HetView, "if_power_sweep": PowerView, "lo_drive_sweep": LoDriveView}
