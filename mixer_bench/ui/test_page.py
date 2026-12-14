"""测试页框架：页内顶部操作条 + 左侧参数与自检区 + 右侧结果区。"""
import copy
import math
import os
import threading
import time
import traceback

from PySide6 import QtCore, QtWidgets

from ..core.runner import RunControl
from . import theme
from .bridge import Bridge, RunCallbacks
from .forms import FORMS
from .result_views import VIEWS
from .widgets import combo

LAST_PRESET = "上次使用"

# 载入已有结果时各类型读取的文件及对应的行类型；新旧程序的文件名相同
RESULT_FILES = {
    "zif_b2b": (("results.csv", "results"), ("leakage.csv", "leakage")),
    "het_b2b": (("results.csv", "results"), ("leakage.csv", "leakage")),
    "if_power_sweep": (("power_sweep.csv", "power_sweep"),),
    "lo_drive_sweep": (("lo_drive_sweep.csv", "lo_drive_sweep"),),
}
LOSS_ROW_KINDS = ("results", "power_sweep", "lo_drive_sweep")  # 带线损标志、参与超范围计数的行


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _read_snapshot(out_dir):
    """优先读取新平台 snapshot.json，缺失时兼容读取旧版 run_snapshot.json。"""
    import json
    for name in ("snapshot.json", "run_snapshot.json"):
        path = os.path.join(out_dir, name)
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):
                    return data
            except (OSError, ValueError):
                return {}
    return {}


class TestPage(QtWidgets.QWidget):
    running_changed = QtCore.Signal(bool)

    def __init__(self, app, test_type, parent=None):
        super().__init__(parent)
        self.app = app              # MainWindow：提供 cfg、common()、get_bench()、save_cfg()
        self.tt = test_type
        self.key = test_type.key
        self.worker = None
        self.ctl = None
        self.cb = None
        self.out_dir = ""
        self._check_ok = False
        self._initialized = False
        self._loss_rows = []
        self._history_info = None

        self.bridge = Bridge()
        self.bridge.log.connect(self._on_log)
        self.bridge.progress.connect(self._on_progress)
        self.bridge.row.connect(self._on_row)
        self.bridge.curve_done.connect(self._on_curve_done)
        self.bridge.sa_settings.connect(self._on_sa_settings)
        self.bridge.ask.connect(self._on_ask)
        self.bridge.done.connect(self._on_done)
        self.bridge.failed.connect(self._on_failed)

        self.form = FORMS[self.key]()
        self.view = VIEWS[self.key]()
        self._build()
        self._check_timer = QtCore.QTimer(self, singleShot=True, interval=300)
        self._check_timer.timeout.connect(self.run_check)
        self.form.changed.connect(self._check_timer.start)
        self.dut.textChanged.connect(self._dut_changed)
        if self.key != "lo_drive_sweep":
            self.app.bench_page.drive_error_changed.connect(self._drive_changed)

    # ------------------------------------------------------------------ 界面
    def _build(self):
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)
        root.addWidget(self._build_action_bar())

        split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        root.addWidget(split, 1)

        left = QtWidgets.QWidget()
        lv = QtWidgets.QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(6)
        lv.addLayout(self._build_preset_bar())
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        inner = QtWidgets.QWidget()
        iv = QtWidgets.QVBoxLayout(inner)
        iv.setContentsMargins(0, 0, 6, 0)
        iv.addWidget(self.form)
        scroll.setWidget(inner)
        lv.addWidget(scroll, 1)

        self.preview_box = QtWidgets.QScrollArea()
        self.preview_box.setObjectName("previewBox")
        self.preview_box.setWidgetResizable(True)
        self.preview_box.setMinimumHeight(132)
        self.preview_box.setMaximumHeight(185)
        self.preview = QtWidgets.QLabel()
        self.preview.setWordWrap(True)
        self.preview.setTextFormat(QtCore.Qt.RichText)
        self.preview.setAlignment(QtCore.Qt.AlignTop | QtCore.Qt.AlignLeft)
        self.preview.setContentsMargins(10, 8, 10, 8)
        self.preview_box.setWidget(self.preview)
        lv.addWidget(self.preview_box)
        left.setMinimumWidth(420)
        split.addWidget(left)

        right = QtWidgets.QWidget()
        rv = QtWidgets.QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(6)
        self.history_banner = QtWidgets.QLabel()  # 载入历史结果时显示来源信息，平时隐藏
        self.history_banner.setWordWrap(True)
        self.history_banner.setVisible(False)
        rv.addWidget(self.history_banner)
        self.loss_warn = QtWidgets.QLabel()  # 线损超范围警告，平时隐藏
        self.loss_warn.setStyleSheet(f"color:{theme.ORANGE}; font-weight:bold;")
        self.loss_warn.setWordWrap(True)
        self.loss_warn.setVisible(False)
        loss_row = QtWidgets.QHBoxLayout()
        loss_row.addWidget(self.loss_warn, 1)
        self.btn_recalc = QtWidgets.QPushButton("按新线损重算")
        self.btn_recalc.setObjectName("cornerBtn")
        self.btn_recalc.setToolTip("用当前线损另存重算结果，保留原文件。")
        self.btn_recalc.clicked.connect(self._recalc)
        self.btn_recalc.hide()
        loss_row.addWidget(self.btn_recalc)
        rv.addLayout(loss_row)
        rv.addWidget(self.view, 1)

        self.btn_dir = QtWidgets.QPushButton("打开目录")
        self.btn_dir.setObjectName("cornerBtn")
        self.btn_dir.setToolTip("打开当前结果目录（未运行时打开结果根目录）")
        self.btn_dir.clicked.connect(self._open_dir)
        self.view.tabs.setCornerWidget(self.btn_dir, QtCore.Qt.TopRightCorner)

        split.addWidget(right)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([450, 990])

        # 所有控件构建完成后统一初始化运行态
        self._set_running(False)

    def _build_action_bar(self):
        bar = QtWidgets.QFrame()
        bar.setObjectName("actionBar")
        h = QtWidgets.QHBoxLayout(bar)
        h.setContentsMargins(10, 6, 10, 6)
        h.setSpacing(8)
        h.addWidget(QtWidgets.QLabel("器件编号"))
        self.dut = QtWidgets.QLineEdit()
        self.dut.setPlaceholderText("请填写器件编号")
        self.dut.setMinimumWidth(105)
        self.dut.setMaximumWidth(150)
        self.dut.setStyleSheet("font-weight:bold;")
        self.dut.textEdited.connect(lambda t: self.app.cfg["common"].__setitem__("dut_id", t))
        h.addWidget(self.dut)
        h.addWidget(QtWidgets.QLabel("备注"))
        self.note = QtWidgets.QLineEdit()
        self.note.setPlaceholderText("备注（写入历史记录）")
        self.note.setMinimumWidth(105)
        self.note.setMaximumWidth(185)
        self.note.textEdited.connect(lambda t: self.app.cfg["common"].__setitem__("dut_note", t))
        h.addWidget(self.note)

        self.prog = QtWidgets.QProgressBar()
        self.prog.setMinimumWidth(80)
        self.prog.setMaximumWidth(145)
        self.prog.setFixedHeight(22)
        self.prog.setFormat("%v / %m")
        h.addWidget(self.prog)
        self.status = QtWidgets.QLabel("就绪")
        self.status.setMinimumWidth(110)
        self.status.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
        h.addWidget(self.status, 1)

        self.btn_start = QtWidgets.QPushButton("开始测试")
        self.btn_start.setObjectName("primary")
        self.btn_start.clicked.connect(self.start)
        self.btn_pause = QtWidgets.QPushButton("暂停")
        self.btn_pause.clicked.connect(self.toggle_pause)
        self.btn_stop = QtWidgets.QPushButton("停止")
        self.btn_stop.clicked.connect(self.stop)
        for b in (self.btn_start, self.btn_pause, self.btn_stop):
            h.addWidget(b)
        return bar

    def _build_preset_bar(self):
        h = QtWidgets.QHBoxLayout()
        h.addWidget(QtWidgets.QLabel("预设"))
        self.preset = combo([], block_wheel=True)
        self.preset.setMinimumWidth(160)
        self.preset.setPlaceholderText("暂无预设，可点“另存为”")
        self.preset.activated.connect(self._preset_selected)
        h.addWidget(self.preset, 1)
        for text, slot in (("保存", self._preset_save), ("另存为", self._preset_save_as), ("删除", self._preset_delete)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(slot)
            h.addWidget(b)
            setattr(self, "btn_preset_" + {"保存": "save", "另存为": "saveas", "删除": "del"}[text], b)
        return h

    # ------------------------------------------------------------------ 进入页面 / 预设
    def presets_store(self):
        return self.app.cfg.setdefault("presets", {}).setdefault(self.key, {})

    def all_presets(self):
        out = {}
        try:
            out.update({name: (p, True) for name, p in (self.tt.builtin_presets() or {}).items()})
        except Exception:  # 内置预设读取失败不影响自定义预设
            pass
        out.update({name: (p, False) for name, p in self.presets_store().items()})
        return out

    def enter(self, force_preset=False):
        """每次切到本页时调用：同步器件编号与备注；仅首次进入或显式指定预设时载入参数。"""
        common = self.app.common()
        with QtCore.QSignalBlocker(self.dut):
            self.dut.setText(str(common.get("dut_id") or ""))
        self.note.setText(str(common.get("dut_note", "")))
        if not self._initialized or force_preset:
            presets = self.all_presets()
            want = self.app.cfg.get("last_preset", {}).get(self.key)
            if want not in presets:
                want = LAST_PRESET if LAST_PRESET in presets else next(iter(presets), None)
            self._fill_presets(want)
            self._load_preset(want)
            self._initialized = True
        self.refresh_history_banner()
        self.run_check()

    def _fill_presets(self, select=None):
        self.preset.blockSignals(True)
        self.preset.clear()
        for name, (_p, builtin) in self.all_presets().items():
            self.preset.addItem(f"{name}（内置）" if builtin else name, name)
        if select is not None:
            i = self.preset.findData(select)
            if i >= 0:
                self.preset.setCurrentIndex(i)
        self.preset.blockSignals(False)
        self._update_preset_buttons()

    def _update_preset_buttons(self):
        name = self.preset.currentData()
        builtin = self.all_presets().get(name, (None, True))[1] if name else True
        self.btn_preset_del.setEnabled(bool(name) and not builtin and not self._running)
        self.btn_preset_save.setEnabled(bool(name) and not builtin and not self._running)

    def _load_preset(self, name):
        params = dict(self.tt.default_params())
        if name:
            p = self.all_presets().get(name, ({}, True))[0]
            params.update(copy.deepcopy(p))
        self.form.set_params(params)
        self.app.cfg.setdefault("last_preset", {})[self.key] = name
        self._update_preset_buttons()

    def _preset_selected(self, _i):
        self._load_preset(self.preset.currentData())
        self.app.save_cfg()

    def _set_status(self, text, tip=None):
        self.status.setText(text)
        self.status.setToolTip(text if tip is None else tip)

    def _preset_save(self):
        name = self.preset.currentData()
        if not name:
            return
        self.presets_store()[name] = self.form.get_params()
        self.app.save_cfg()
        self._set_status(f"已保存预设“{name}”")

    def _preset_save_as(self):
        cur = self.preset.currentData() or ""
        name, ok = QtWidgets.QInputDialog.getText(self, "另存为预设", "预设名称：", text=cur if cur != LAST_PRESET else "")
        name = (name or "").strip()
        if not ok or not name:
            return
        builtin = {n for n, (_p, b) in self.all_presets().items() if b}
        if name in builtin:
            QtWidgets.QMessageBox.warning(self, "名称已占用", "这个名称是内置预设，请换一个名称。")
            return
        if name in self.presets_store() and QtWidgets.QMessageBox.question(
                self, "覆盖确认", f"预设“{name}”已存在，覆盖吗？") != QtWidgets.QMessageBox.Yes:
            return
        self.presets_store()[name] = self.form.get_params()
        self.app.cfg.setdefault("last_preset", {})[self.key] = name
        self.app.save_cfg()
        self._fill_presets(name)
        self._set_status(f"已另存为预设“{name}”")

    def _preset_delete(self):
        name = self.preset.currentData()
        if not name or name not in self.presets_store():
            return
        if QtWidgets.QMessageBox.question(self, "删除预设", f"删除预设“{name}”？") != QtWidgets.QMessageBox.Yes:
            return
        del self.presets_store()[name]
        self.app.save_cfg()
        nxt = next(iter(self.all_presets()), None)
        self._fill_presets(nxt)
        self._load_preset(nxt)

    # ------------------------------------------------------------------ 本次测试摘要与检查
    def _dut_changed(self):
        if not self.dut.text().strip() or not self._check_ok:
            self.run_check()

    def _drive_changed(self):
        if self.app.bench_page.drive_error:
            self.run_check()
        else:
            self._check_timer.start()

    def _style_preview(self, level):
        styles = {
            "ok": (f"QScrollArea#previewBox {{ background:#f4fbf5; border:1px solid #a5d6a7; "
                   f"border-left:4px solid {theme.GREEN}; border-radius:6px; }}"),
            "warn": (f"QScrollArea#previewBox {{ background:#fffbf4; border:1px solid #ffcc80; "
                     f"border-left:4px solid {theme.ORANGE}; border-radius:6px; }}"),
            "err": (f"QScrollArea#previewBox {{ background:#fff8f8; border:1px solid #ef9a9a; "
                    f"border-left:4px solid {theme.RED}; border-radius:6px; }}"),
        }
        self.preview_box.setStyleSheet(styles[level])

    def run_check(self):
        self._check_timer.stop()
        params = self.form.get_params()
        try:
            res = self.tt.check(params, self.app.common())
        except Exception as exc:  # 检查函数本身出错也要显示出来，不能让开始按钮可用
            self._check_ok = False
            msg = f"参数检查出错：{exc}"
            self.preview.setText(f'<b style="color:{theme.RED}">暂不能开始</b><br>'
                                 f'<span style="color:{theme.RED}">{msg}</span>')
            self.preview_box.verticalScrollBar().setValue(0)
            self._style_preview("err")
            self.btn_start.setToolTip(msg)
            self._sync_start()
            return None
        errors = list(_get(res, "errors", []) or [])
        if not self.dut.text().strip():
            errors.insert(0, "请填写器件编号。")
        if self.key != "lo_drive_sweep" and self.app.bench_page.drive_error:
            errors.insert(0, self.app.bench_page.drive_error)
        if isinstance(res, dict):
            res["errors"] = errors
        else:
            res.errors = errors
        warnings = list(_get(res, "warnings", []) or [])
        lines = list(_get(res, "preview_lines", []) or [])
        n = _get(res, "n_points", 0) or 0
        est = _get(res, "est_seconds", 0) or 0
        self._check_ok = not errors and n > 0

        html = []
        if not self._check_ok:
            reasons = errors or ["当前参数没有可测频点"]
            html.append(f'<b style="color:{theme.RED}">暂不能开始</b>')
            html += [f'<span style="color:{theme.RED}">{e}</span>' for e in reasons]
            self._style_preview("err")
            self.btn_start.setToolTip("暂不能开始：" + "；".join(reasons))
        elif warnings:
            html.append(f'<b style="color:{theme.ORANGE}">可以开始：共 {n} 点（至少约 {self._fmt_dur(est)}）</b>')
            html += [f'<span style="color:{theme.ORANGE}">• {w}</span>' for w in warnings]
            html += [f'<span style="color:#37474f">{x}</span>' for x in lines]
            self._style_preview("warn")
            self.btn_start.setToolTip("")
        else:
            html.append(f'<b style="color:{theme.GREEN}">参数检查通过：共 {n} 点（至少约 {self._fmt_dur(est)}）</b>')
            html += [f'<span style="color:#37474f">{x}</span>' for x in lines]
            self._style_preview("ok")
            self.btn_start.setToolTip("")
        self.preview.setText("<br>".join(html))
        self.preview_box.verticalScrollBar().setValue(0)
        self._sync_start()
        return res

    @staticmethod
    def _fmt_dur(sec):
        sec = int(round(float(sec or 0)))
        if sec < 60:
            return f"{sec} 秒"
        if sec < 3600:
            return f"{sec // 60} 分 {sec % 60} 秒"
        return f"{sec // 3600} 小时 {sec % 3600 // 60} 分"

    def _sync_start(self):
        self.btn_start.setEnabled(self._check_ok and not self._running)

    # ------------------------------------------------------------------ 运行
    @property
    def _running(self):
        return self.worker is not None and self.worker.is_alive()

    def _set_running(self, on):
        self.btn_pause.setEnabled(on)
        self.btn_stop.setEnabled(on)
        self.btn_recalc.setEnabled(not on and bool(self.out_dir))
        self.btn_pause.setText("暂停")
        self.form.setEnabled(not on)
        for w in (self.preset, self.btn_preset_saveas, self.dut, self.note):
            w.setEnabled(not on)
        self.btn_start.setEnabled(self._check_ok and not on)
        if not on:
            self._update_preset_buttons()
        else:
            self.btn_preset_save.setEnabled(False)
            self.btn_preset_del.setEnabled(False)
        self.running_changed.emit(on)

    def start(self):
        if self._running or self.app.reading_sa:
            return
        res = self.run_check()
        dut = self.dut.text().strip()
        if not dut:
            QtWidgets.QMessageBox.warning(self, "缺少器件编号", "请先填写器件编号。")
            self.dut.setFocus()
            return
        if res is None or not self._check_ok:
            return
        params = self.form.get_params()
        common = self.app.common()
        note = self.note.text().strip()
        common.update(dut_id=dut, dut_note=note)
        self.app.update_common(dut_id=dut, dut_note=note)
        self.presets_store()[LAST_PRESET] = copy.deepcopy(params)
        self._fill_presets(self.preset.currentData() or LAST_PRESET)
        self.app.save_cfg()

        self.view.reset(params)
        self._history_info = None
        self.history_banner.setVisible(False)
        self._set_loss_rows([])
        self.prog.setRange(0, max(1, int(_get(res, "n_points", 1) or 1)))
        self.prog.setValue(0)
        self.out_dir = ""
        self.ctl = RunControl()
        self.cb = RunCallbacks(self.bridge, self.ctl)
        self._set_status("正在连接仪器…")
        self._t0 = time.time()
        self.worker = threading.Thread(target=self._work, args=(params, common), daemon=True)
        self.worker.start()
        self._set_running(True)

    def _work(self, params, common):
        try:
            bench = self.app.get_bench(connect=True, log=self.cb.log)
            result = self.tt.run(bench, params, common, self.ctl, self.cb)
            self.bridge.done.emit(result)
        except Exception:
            self.bridge.failed.emit(traceback.format_exc())

    def toggle_pause(self):
        if not self.ctl:
            return
        if getattr(self.ctl, "paused", False):
            self.ctl.resume()
            self.btn_pause.setText("暂停")
            self._set_status("继续测试")
        else:
            self.ctl.pause()
            self.btn_pause.setText("继续")
            self._set_status("已暂停（RF 保持当前状态）")

    def stop(self):
        if self.ctl:
            self.ctl.stop()
            self._set_status("正在停止…")
        if self.cb:
            self.cb.answer(False)

    # ------------------------------------------------------------------ 回调（界面线程）
    def _on_log(self, text):
        self.view.log.append_line(f"[{time.strftime('%H:%M:%S')}] {text}")

    def _on_progress(self, done, total, text):
        self.prog.setRange(0, max(1, total))
        self.prog.setValue(done)
        self._set_status(text)

    def _on_row(self, kind, row):
        self.view.on_row(kind, row)
        if kind in LOSS_ROW_KINDS:
            self._loss_rows.append(row)
            self._update_loss_warn()

    def _set_loss_rows(self, rows):
        self._loss_rows = list(rows)
        self._update_loss_warn()

    def _update_loss_warn(self):
        """按测点（不是结果行）统计线损超范围，计数规则在后端 analysis 里。"""
        from ..core.analysis import loss_out_of_range_count
        n = loss_out_of_range_count(self._loss_rows)
        self.loss_warn.setText(f"有 {n} 个点超出线损表范围，损耗留空。请先在台架页加载新线损。")
        self.loss_warn.setVisible(n > 0)
        self.btn_recalc.setVisible(n > 0)
        self.btn_recalc.setEnabled(not self._running and bool(self.out_dir))

    def _recalc(self):
        if not self._running and self.out_dir:
            self.app.ledger.recalc_losses_ui(self.out_dir)

    def _reread_loss_rows(self, d):
        """测试结束后按结果文件重新计数，不与过程中收到的行累加。"""
        from ..core.results import read_csv
        name, kind = RESULT_FILES[self.key][0]
        fn = os.path.join(d, name) if d else ""
        if kind in LOSS_ROW_KINDS and os.path.isfile(fn):
            try:
                self._set_loss_rows(read_csv(fn))  # core.results.read_csv 直接返回行列表
            except (OSError, UnicodeError, ValueError):
                pass

    def _on_sa_settings(self, values):
        """开始测试时回读的频谱仪设置写回公共设置，“台架与线损”页随之显示。"""
        self.app.update_common(**values)
        self.app.bench_page.show_sa_settings(self.app.cfg["common"])

    def _on_curve_done(self, kind, info):
        self.view.on_curve_done(kind, info)

    def _on_ask(self, text):
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Question, "换线确认", text,
                                    QtWidgets.QMessageBox.Ok | QtWidgets.QMessageBox.Cancel, self)
        box.button(QtWidgets.QMessageBox.Ok).setText("已接好，继续")
        box.button(QtWidgets.QMessageBox.Cancel).setText("停止测试")
        ok = box.exec() == QtWidgets.QMessageBox.Ok
        if self.cb:
            self.cb.answer(ok)

    def _on_done(self, result):
        self._finish()
        status = _get(result, "status", "")
        self.out_dir = _get(result, "out_dir", "") or ""
        summary = _get(result, "summary", {}) or {}
        err = _get(result, "error", "")
        verdict = summary.get("verdict", "") if isinstance(summary, dict) else ""
        names = {"completed": "完成", "stopped": "已停止", "cancelled": "已取消", "error": "出错"}
        text = f"{names.get(status, status)}"
        if verdict:
            text += f"｜判定：{verdict}"
        if err:
            text += f"｜{err}"
        self._set_status(text)
        self._on_log(f"测试{text}；结果目录：{self.out_dir}")
        try:
            self._update_loss_warn()
            self.view.on_finished(result)
            self._reread_loss_rows(self.out_dir)
            self._save_plots()
        except Exception as exc:
            self._on_log(f"结果展示失败：{exc}")
        finally:
            self.app.after_run()
            if err and "RF OFF" in err:
                QtWidgets.QMessageBox.critical(
                    self, "RF OFF 未确认",
                    f"测试结束时未能确认全部 RF 已关闭，请立即人工检查仪器！\n\n详情：{err}")

    def _on_failed(self, tb):
        self._finish()
        tip = tb.strip() or "未知错误"
        self._set_status("出错，已停止（详见运行日志）", tip=tip)
        self._on_log("测试出错：\n" + tb)
        self.app.after_run(error=True)
        QtWidgets.QMessageBox.critical(self, "测试出错", tip.splitlines()[-1])

    def _finish(self):
        if self.worker is not None:
            self.worker.join(0.5)
        self.worker = None
        self._set_running(False)

    def _save_plots(self):
        if not self.out_dir or not os.path.isdir(self.out_dir):
            return
        for name, w in self.view.plot_widgets():
            fn = os.path.join(self.out_dir, f"{name}.png")
            if os.path.exists(fn):
                continue
            try:
                w.grab().save(fn)
            except Exception as exc:
                self._on_log(f"曲线图保存失败 {fn}：{exc}")

    # ------------------------------------------------------------------ 其他
    def _open_dir(self):
        d = self.out_dir if self.out_dir and os.path.isdir(self.out_dir) else self.app.common().get("out_root", "")
        if d:
            os.makedirs(d, exist_ok=True)
            os.startfile(d)

    def _show_history_banner(self, d, meta, snap_data):
        self._history_info = (
            d,
            dict(meta or {}),
            dict(snap_data) if isinstance(snap_data, dict) else {},
        )
        self.refresh_history_banner()

    def refresh_history_banner(self):
        if not self._history_info:
            self.history_banner.setVisible(False)
            return
        d, meta, snap_data = self._history_info
        common_snap = snap_data.get("common") if isinstance(snap_data, dict) else {}
        if not isinstance(common_snap, dict):
            common_snap = {}
        legacy_cfg = snap_data.get("configuration") if isinstance(snap_data, dict) else {}
        if not isinstance(legacy_cfg, dict):
            legacy_cfg = {}
        dut = str(meta.get("dut_id") or common_snap.get("dut_id") or legacy_cfg.get("dut_id") or "").strip()
        when = str(meta.get("time") or "").strip()

        meta_mode = str(meta.get("acquisition_mode") or "").strip().upper()
        if meta_mode not in ("SIMULATION", "HARDWARE"):
            meta_mode = ""
        snap_mode = ""
        if isinstance(snap_data, dict):
            sim_val = snap_data.get("simulation")
            if isinstance(sim_val, bool):
                snap_mode = "SIMULATION" if sim_val else "HARDWARE"
            else:
                legacy_mode = str(snap_data.get("acquisition_mode") or "").strip().upper()
                if legacy_mode in ("SIMULATION", "HARDWARE"):
                    snap_mode = legacy_mode
        mode_raw = meta_mode or snap_mode
        mode_txt = {"SIMULATION": "仿真数据", "HARDWARE": "实机数据"}.get(mode_raw, "模式未知")

        parts = []
        if dut:
            parts.append(f"器件 {dut}")
        if when:
            parts.append(when)
        parts.append(mode_txt)
        if not dut and not when:
            parts.insert(0, os.path.basename(d))
        text = "历史结果（只读）：" + " ｜ ".join(parts)
        warn_in_hw = (not self.app.common().get("simulate")) and (mode_raw != "HARDWARE")
        if warn_in_hw:
            style = (f"background:#fff3e0; color:{theme.ORANGE}; border:1px solid {theme.ORANGE};"
                     "border-radius:4px; padding:4px 8px; font-weight:bold;")
        else:
            style = (f"background:{theme.PANEL_BG}; color:{theme.BLUE}; border:1px solid {theme.BORDER};"
                     "border-radius:4px; padding:4px 8px; font-weight:bold;")
        self.history_banner.setStyleSheet(style)
        self.history_banner.setText(text)
        self.history_banner.setToolTip(f"结果目录：{d}")
        self.history_banner.setVisible(True)

    def load_result(self, d=None, meta=None, preloaded=None, snap_data=None):
        """只读载入一次已有结果并显示；不写任何文件。成功返回 True，取消或失败返回 False。"""
        import csv
        from types import SimpleNamespace
        from .result_views import read_csv as read_view_csv
        if self._running:
            return False
        if not d:
            start = self.out_dir or self.app.common().get("out_root", "")
            d = QtWidgets.QFileDialog.getExistingDirectory(self, "选择已有结果目录", start)
        if not d:
            return False
        names = RESULT_FILES[self.key]
        if not os.path.isfile(os.path.join(d, names[0][0])):
            QtWidgets.QMessageBox.warning(self, "没有结果文件", f"该目录里没有 {names[0][0]}，不是本类型的结果目录。")
            return False
        params = self.form.get_params()
        if snap_data is None:
            snap_data = _read_snapshot(d)
        if isinstance(snap_data, dict):
            params.update(snap_data.get("parameters") or {})
        # 一次性把主文件和附属汇总 CSV 读进内存，复用已有预读内容，重置画面后不再二次读盘
        try:
            data = []
            cache = dict(preloaded or {})
            for name, kind in names:
                p = os.path.join(d, name)
                if os.path.isfile(p):
                    if name not in cache:
                        cache[name] = read_view_csv(p)
                    _cols, rows = cache[name]
                    data.append((kind, rows))
            files = {f: os.path.join(d, f) for f in os.listdir(d) if f.lower().endswith(".csv")}
            expected_aux = {
                "zif_b2b": ("iq_balance.csv",),
                "het_b2b": ("curve_stats.csv",),
                "if_power_sweep": ("p1db_summary.csv",),
                "lo_drive_sweep": ("saturation_summary.csv",),
            }.get(self.key, ())
            for aux in expected_aux:
                if aux in files and aux not in cache:
                    cache[aux] = read_view_csv(files[aux])
        except (OSError, UnicodeError, csv.Error) as exc:
            QtWidgets.QMessageBox.warning(self, "读取失败", str(exc))
            return False
        # 无快照参数的外差结果：按有限数值去重推断横轴维度，不借用当前表单设置
        if self.key == "het_b2b" and not (isinstance(snap_data, dict) and snap_data.get("parameters")):
            het_rows = data[0][1] if data else []
            tx_vals, if_vals = set(), set()
            for r in het_rows:
                for col, bucket in (("f_tx_GHz", tx_vals), ("f_if_GHz", if_vals)):
                    try:
                        v = float(r.get(col, ""))
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(v):
                        bucket.add(round(v, 9))
            if len(tx_vals) > 1 and len(if_vals) == 1:
                params["lo_tx_scan"] = True
                params["if_expr"] = f"{next(iter(if_vals)):g}"
            else:
                params["lo_tx_scan"] = False
        self.view.reset(params)
        n = 0
        loss_rows = []
        for kind, rows in data:
            for row in rows:
                self.view.on_row(kind, row)
            n += len(rows)
            if kind in LOSS_ROW_KINDS:
                loss_rows.extend(rows)
        self.out_dir = d
        self._set_loss_rows(loss_rows)
        self.view.on_finished(SimpleNamespace(
            status="loaded", out_dir=d, files=files, preloaded=cache, summary={}, error=""))
        self._show_history_banner(d, meta, snap_data)
        self._set_status(f"已载入 {n} 行（只读）：{os.path.basename(d)}")
        self._on_log(f"已载入已有结果：{d}")
        return True

    def is_running(self):
        return self._running
