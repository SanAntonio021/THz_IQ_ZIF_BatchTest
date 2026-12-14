"""主窗口：顶栏（可点击状态灯、紧急关 RF）+ 左侧分组导航 + 页面栈（台架与线损、各测试页、历史记录）。"""
import copy
import csv
import os
import shutil
import sys
import tempfile
import threading
import time

from PySide6 import QtCore, QtGui, QtWidgets

from ..core import config as cfgmod
from ..core import results as resmod
from ..test_types import TEST_TYPES
from . import result_views as rvmod
from . import theme
from .bench_page import BenchPage
from .bridge import Bridge
from .ledger_page import LedgerPage
from .test_page import TestPage, _read_snapshot
from .widgets import ClickableStatusDot


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def res_dir():
    return getattr(sys, "_MEIPASS", app_dir())


CFG_NAME = "mixer_bench_config.json"
ROLE_NAMES = theme.ROLE_NAMES
PAGE_BENCH, PAGE_LEDGER = "bench", "ledger"


def _abs_root(root):
    """结果根目录为空或是相对路径时，统一放到程序所在目录下，避免随启动位置漂移。"""
    root = root or "Results"
    return root if os.path.isabs(root) else os.path.join(app_dir(), root)


def _connected(status):
    return bool(status) and all((status.get(r) or {}).get("connected") for r, _ in ROLE_NAMES)


class MainWindow(QtWidgets.QMainWindow):
    sa_read_finished = QtCore.Signal(object, dict, str)

    def __init__(self, cfg_path=None):
        super().__init__()
        self.setWindowTitle(f"{theme.APP_TITLE} v{theme.APP_VERSION}")
        ico = os.path.join(res_dir(), "app_icon.ico")
        if os.path.exists(ico):
            self.setWindowIcon(QtGui.QIcon(ico))
        self.resize(1480, 900)
        self.setMinimumSize(1280, 780)
        self.cfg_path = cfg_path or os.path.join(app_dir(), CFG_NAME)
        self.cfg = self._load_cfg()
        self.cfg["common"]["out_root"] = _abs_root(self.cfg["common"].get("out_root"))

        self.bench = None
        self._bench_lock = threading.RLock()
        self._closing = False  # 关窗流程开始后不再建立新连接
        self.reading_sa = False
        self.sa_read_finished.connect(self._finish_sa_read)
        self.status = {}
        self.bridge = Bridge()
        self.bridge.status.connect(self._on_status)
        self.bridge.log.connect(self._on_bench_log)
        self.bridge.failed.connect(lambda t: QtWidgets.QMessageBox.warning(self, "仪器操作失败", t))

        self.pages = {}
        self.current_key = None
        self._build()
        self.bench_page.load(self.cfg["common"])
        self._show_initial()

    # ------------------------------------------------------------------ 配置
    def _load_cfg(self):
        try:
            return cfgmod.load_config(self.cfg_path)
        except cfgmod.ConfigError as exc:
            bak = f"{self.cfg_path}.broken_{time.strftime('%Y%m%d_%H%M%S')}"
            try:
                shutil.copy2(self.cfg_path, bak)
                kept = f"原文件已另存为：\n{bak}"
            except OSError as e2:
                kept = f"原文件备份失败（{e2}），请手工备份后再继续。"
            QtWidgets.QMessageBox.critical(None, "配置文件读取失败",
                                           f"{exc}\n\n本次改用默认设置启动。{kept}")
            empty = tempfile.mkdtemp(prefix="mixer_bench_")
            try:
                return cfgmod.load_config(os.path.join(empty, CFG_NAME))
            finally:
                shutil.rmtree(empty, ignore_errors=True)

    def save_cfg(self):
        try:
            cfgmod.save_config(self.cfg_path, self.cfg)
        except Exception as exc:
            self.statusBar().showMessage(f"配置保存失败：{exc}", 8000)

    def common(self):
        return copy.deepcopy(self.cfg["common"])

    def update_common(self, **changes):
        """修改公共设置；连接参数变化时先关 RF、断开旧连接。返回是否已应用。"""
        if "out_root" in changes:
            changes["out_root"] = _abs_root(changes["out_root"])
        old = self.common()
        new = dict(old)
        new.update(changes)
        bench = self.bench
        if bench is not None:
            try:
                need = bench.needs_reconnect(old, new)
            except Exception:
                need = True
            if need:
                if not self._close_bench():
                    QtWidgets.QMessageBox.warning(
                        self, "未能断开旧连接",
                        "修改仪器连接参数前需要关闭全部 RF 并断开旧连接，但 RF OFF 没有全部确认。\n"
                        "本次修改未生效，请检查仪器后重试。")
                    self.bench_page.load(old)
                    return False
        self.cfg["common"].update(changes)
        self.save_cfg()
        self._update_sim_label()
        if "loss_in_file" in changes or "loss_out_file" in changes:
            self._update_loss_dot()
        if "simulate" in changes:
            self.bench_page.set_status(self.status)
        for page in self.pages.values():
            page.refresh_history_banner()
            page._check_timer.start()
        return True

    # ------------------------------------------------------------------ 仪器
    def get_bench(self, connect=False, log=None):
        """供测试页后台线程调用：取得（必要时连接）台架。"""
        from ..instruments.bench import Bench
        with self._bench_lock:
            if self._closing:
                raise RuntimeError("程序正在退出，不再连接仪器")
            if self.bench is None:
                self.bench = Bench(self.common(), self._bench_log)
            if connect:
                st = self._safe_status()
                if not _connected(st):
                    self._bench_log("正在连接仪器…")
                    self.bench.connect()
                self.bridge.status.emit(self._safe_status())
            return self.bench

    def _bench_log(self, text):
        self.bridge.log.emit(str(text))

    def _safe_status(self):
        try:
            return self.bench.status() if self.bench is not None else {}
        except Exception as exc:
            return {"error": str(exc)}

    def _close_bench(self):
        """关闭全部 RF 并断开；RF OFF 未确认时保留连接，返回 False。"""
        with self._bench_lock:
            if self.bench is None:
                return True
            # Bench.close() 先关 RF 并读回确认，确认失败时不断开、返回 False
            try:
                ok = bool(self.bench.close())
            except Exception as exc:
                self._bench_log(f"关闭 RF 或断开连接出错：{exc}")
                ok = False
            if not ok:
                self.bridge.status.emit(self._safe_status())
                return False
            self.bench = None
        self._on_status({})
        return True

    def connect_bench(self):
        def work():
            try:
                self.get_bench(connect=True)
            except Exception as exc:
                if not self._closing:
                    self.bridge.failed.emit(f"连接仪器失败：{exc}")
                    self.bridge.status.emit(self._safe_status())

        self.statusBar().showMessage("正在连接仪器…")
        threading.Thread(target=work, daemon=True).start()

    def disconnect_bench(self):
        if self.any_running():
            return
        if not self._close_bench():
            QtWidgets.QMessageBox.warning(self, "RF OFF 未确认", "RF OFF 没有全部确认，连接已保留，请检查仪器。")

    def read_sa_settings(self):
        """只查询当前已连接的频谱仪，不自动连接，不占用紧急关源所需的台架锁。"""
        from ..test_types.base import read_back_sa
        bench = self.bench
        if (self.reading_sa or self.any_running() or self._closing or self.cfg["common"].get("simulate")
                or bench is None or bench.simulation or not (self.status.get("sa") or {}).get("connected")
                or bench.sa is None):
            return
        sa = bench.sa
        self.reading_sa = True
        self._on_running(False)
        self.statusBar().showMessage("正在读取频谱仪设置…")

        def work():
            try:
                values = read_back_sa(sa)
            except Exception as exc:
                self.sa_read_finished.emit(sa, {}, str(exc))
            else:
                self.sa_read_finished.emit(sa, values, "")

        threading.Thread(target=work, daemon=True).start()

    def _finish_sa_read(self, sa, values, error):
        self.reading_sa = False
        self._on_running(False)
        self.bench_page.set_status(self.status)
        if (self._closing or self.bench is None or self.bench.sa is not sa or self.cfg["common"].get("simulate")
                or not (self.status.get("sa") or {}).get("connected")):
            return
        if not values:
            self.statusBar().showMessage("未能更新频谱仪设置", 5000)
            QtWidgets.QMessageBox.warning(self, "读取频谱仪设置失败", error or "无法读取，请检查频谱仪连接。")
            return
        if self.update_common(**values):
            self.bench_page.show_sa_settings(self.cfg["common"])
            self.statusBar().showMessage("已更新频谱仪设置", 5000)

    def emergency_rf_off(self):
        for page in self.pages.values():
            if page.is_running():
                page.stop()

        def work():
            with self._bench_lock:
                if self.bench is None:
                    self.bridge.log.emit("未连接仪器，无需关闭 RF")
                    return
                try:
                    ok = self.bench.all_rf_off()
                except Exception as exc:
                    self.bridge.failed.emit(f"紧急关闭 RF 出错：{exc}")
                    return
            self.bridge.log.emit("已关闭全部 RF 并读回确认" if ok else "RF OFF 未能全部确认，请立即人工检查仪器！")
            if not ok:
                self.bridge.failed.emit("RF OFF 未能全部确认，请立即人工检查仪器！")

        threading.Thread(target=work, daemon=True).start()

    def _update_loss_dot(self):
        from ..core.tables import load_loss_table
        c = self.cfg["common"]
        paths = [str(c.get("loss_in_file") or "").strip(), str(c.get("loss_out_file") or "").strip()]
        bad = False
        for p in paths:
            if p:
                try:
                    load_loss_table(p)
                except Exception:
                    bad = True
        color = theme.RED if bad else (theme.GREEN if all(paths) else theme.ORANGE)
        self.dots["loss"].setText(f"{theme.dot(color)} 线损")

    def _on_status(self, status):
        with self._bench_lock:
            has_bench = self.bench is not None
        self.status = status if (has_bench and isinstance(status, dict)) else {}
        for role, _name in ROLE_NAMES:
            s = self.status.get(role, {}) or {}
            color = theme.GREEN if s.get("connected") else (theme.RED if s.get("error") else theme.GREY)
            self.dots[role].setText(f"{theme.dot(color)} {self._role_short[role]}")
        self._update_loss_dot()
        self.bench_page.set_status(self.status)
        c = self.cfg["common"]
        if self.status.get("error"):
            self.statusBar().showMessage(f"仪器状态读取失败：{self.status['error']}", 8000)
        elif _connected(self.status):
            self.statusBar().showMessage("4 台仪器已连接" + ("（离线仿真）" if c.get("simulate") else ""), 5000)

    def _on_bench_log(self, text):
        self.statusBar().showMessage(text, 6000)
        page = self.pages.get(self.current_key)
        if page is not None:
            page.view.log.append_line(f"[{time.strftime('%H:%M:%S')}] {text}")

    # ------------------------------------------------------------------ 界面
    def _build(self):
        central = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(central)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(0)
        v.addWidget(self._build_top())
        body = QtWidgets.QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._build_nav())
        self.stack = QtWidgets.QStackedWidget()
        body.addWidget(self.stack, 1)
        v.addLayout(body, 1)
        self.setCentralWidget(central)

        self.bench_page = BenchPage(self)
        self.bench_page.common_changed.connect(lambda ch: self.update_common(**ch))
        self.bench_page.connect_requested.connect(self.connect_bench)
        self.bench_page.disconnect_requested.connect(self.disconnect_bench)
        self.stack.addWidget(self.bench_page)

        self.ledger = LedgerPage(self)
        self.stack.addWidget(self.ledger)
        self._on_status({})

    def _build_top(self):
        bar = QtWidgets.QFrame()
        bar.setObjectName("topBar")
        h = QtWidgets.QHBoxLayout(bar)
        h.setContentsMargins(12, 6, 12, 6)
        h.setSpacing(4)
        self.sim_lbl = QtWidgets.QLabel()  # 仿真模式提醒，避免误以为在测真实仪器
        self.sim_lbl.setTextFormat(QtCore.Qt.RichText)
        h.addWidget(self.sim_lbl)
        h.addStretch(1)
        self._role_short = {"tx": "发端本振", "rx": "收端本振", "if": "中频源", "sa": "频谱仪"}
        self.dots = {}
        for key in ("tx", "rx", "if", "sa", "loss"):
            lbl = ClickableStatusDot()
            lbl.setToolTip("点击跳转到「台架与线损」")
            lbl.clicked.connect(self.jump_to_bench)
            self.dots[key] = lbl
            h.addWidget(lbl)
        h.addSpacing(10)
        self.btn_rf = QtWidgets.QPushButton("紧急关闭全部 RF")
        self.btn_rf.setObjectName("danger")
        self.btn_rf.setToolTip("立即停止测试并关闭三台信号源 RF（正常测试结束后也会自动关闭并读回确认）。")
        self.btn_rf.clicked.connect(self.emergency_rf_off)
        h.addWidget(self.btn_rf)
        self._update_sim_label()
        return bar

    def _update_sim_label(self):
        on = bool(self.cfg["common"].get("simulate"))
        self.sim_lbl.setText(f'<b style="color:{theme.ORANGE}">离线仿真模式</b>' if on else "")

    def _build_nav(self):
        """左侧分组导航：准备（台架与线损）→ 测试（四种测试）→ 数据（历史记录）。"""
        self.nav = QtWidgets.QListWidget()
        self.nav.setObjectName("nav")
        self.nav.setFixedWidth(186)
        self.nav.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        groups = [
            ("准备", [(PAGE_BENCH, "台架与线损")]),
            ("测试", [(key, tt.title) for key, tt in TEST_TYPES.items()]),
            ("数据", [(PAGE_LEDGER, "历史记录")]),
        ]
        header_font = QtGui.QFont(theme.APP_FONT_FAMILY)
        header_font.setPointSizeF(9.5)
        header_font.setBold(True)
        for group_title, items in groups:
            hdr = QtWidgets.QListWidgetItem(group_title)
            hdr.setFlags(QtCore.Qt.NoItemFlags)
            hdr.setData(QtCore.Qt.UserRole, None)
            hdr.setFont(header_font)
            hdr.setForeground(QtGui.QColor(theme.TEXT_MUTED))
            hdr.setSizeHint(QtCore.QSize(0, 30))
            self.nav.addItem(hdr)
            for key, text in items:
                it = QtWidgets.QListWidgetItem(text)
                it.setData(QtCore.Qt.UserRole, key)
                self.nav.addItem(it)
        self.nav.currentRowChanged.connect(self._on_nav_row)
        return self.nav

    def _nav_keys(self):
        return [self.nav.item(i).data(QtCore.Qt.UserRole) for i in range(self.nav.count())]

    def _on_nav_row(self, row):
        if row < 0:
            return
        key = self.nav.item(row).data(QtCore.Qt.UserRole)
        if key == PAGE_BENCH:
            self.show_bench()
        elif key == PAGE_LEDGER:
            self.show_ledger()
        elif key in TEST_TYPES:
            self.open_test(key)

    def _mark_page(self, key):
        """同步导航高亮并记下当前页，供下次启动直接进入。"""
        keys = self._nav_keys()
        if key in keys:
            self.nav.blockSignals(True)
            self.nav.setCurrentRow(keys.index(key))
            self.nav.blockSignals(False)
        if self.cfg.get("last_page") != key:
            self.cfg["last_page"] = key
            self.save_cfg()

    def _show_initial(self):
        page = self.cfg.get("last_page")
        if isinstance(page, str) and page in TEST_TYPES:
            self.open_test(page)
        elif page == PAGE_LEDGER:
            self.show_ledger()
        else:  # 首次运行、旧配置或无效值
            self.show_bench()

    def jump_to_bench(self):
        """点击顶栏状态灯跳转：已在台架页时只切回第一标签，保留未失焦或正在编辑的内容。"""
        if self.any_running():
            return
        fw = QtWidgets.QApplication.focusWidget()
        if fw is not None and isinstance(fw, (QtWidgets.QLineEdit, QtWidgets.QAbstractSpinBox)):
            fw.clearFocus()
        if self.stack.currentWidget() is self.bench_page:
            self.bench_page.tabs.setCurrentIndex(0)
            return
        self.show_bench()
        self.bench_page.tabs.setCurrentIndex(0)

    def show_bench(self):
        self.current_key = None
        self.bench_page.load(self.cfg["common"])
        self.bench_page.set_status(self.status)
        self.stack.setCurrentWidget(self.bench_page)
        self._mark_page(PAGE_BENCH)

    def show_ledger(self):
        self.current_key = None
        self.ledger.enter()
        self.stack.setCurrentWidget(self.ledger)
        self._mark_page(PAGE_LEDGER)

    def _ensure_test_page(self, key):
        page = self.pages.get(key)
        if page is None:
            page = TestPage(self, TEST_TYPES[key])
            page.running_changed.connect(self._on_running)
            self.pages[key] = page
            self.stack.addWidget(page)
        return page

    def open_test(self, key, preset=None):
        page = self._ensure_test_page(key)
        force = bool(preset)
        if preset:
            self.cfg.setdefault("last_preset", {})[key] = preset
        page.enter(force_preset=force)
        self.current_key = key
        self.stack.setCurrentWidget(page)
        self._mark_page(key)

    @staticmethod
    def _infer_result_type(test_type_key, out_dir, snap_data=None, primary_name=None, first_row=None):
        """主文件优先区分大类，背靠背结果再按记录类型、快照或数据行 mode 区分零中频/外差。"""
        if primary_name == "power_sweep.csv":
            return "if_power_sweep"
        if primary_name == "lo_drive_sweep.csv":
            return "lo_drive_sweep"
        if primary_name is None:
            try:
                primary_name = resmod.find_primary_csv(out_dir).name
            except (FileNotFoundError, ValueError):
                return None
            if primary_name == "power_sweep.csv":
                return "if_power_sweep"
            if primary_name == "lo_drive_sweep.csv":
                return "lo_drive_sweep"
        if test_type_key in ("zif_b2b", "het_b2b"):
            return test_type_key
        snap = snap_data if isinstance(snap_data, dict) else _read_snapshot(out_dir)
        k = snap.get("test_type") if isinstance(snap, dict) else None
        if k in ("zif_b2b", "het_b2b"):
            return k
        plan = snap.get("plan") if isinstance(snap, dict) else None
        if isinstance(plan, list) and plan and isinstance(plan[0], dict):
            m = str(plan[0].get("mode", "")).strip().upper()
            if m == "HET":
                return "het_b2b"
            if m == "ZIF":
                return "zif_b2b"
        if first_row is not None:
            return "het_b2b" if str(first_row.get("mode", "")).strip().upper() == "HET" else "zif_b2b"
        return "zif_b2b"

    def open_saved_result(self, test_type_key, out_dir, meta=None):
        """从历史记录或外部目录直接跳到对应测试页并只读载入；失败或空数据时留在原页。"""
        if self.any_running():
            return False
        if not out_dir or not os.path.isdir(out_dir):
            QtWidgets.QMessageBox.warning(
                self, "找不到结果目录", f"该次测试的结果文件夹不存在或已被移动：\n{out_dir}")
            return False
        try:
            primary = resmod.find_primary_csv(out_dir)
        except FileNotFoundError:
            QtWidgets.QMessageBox.warning(
                self, "无法识别结果",
                f"目录中没有可绘制的结果数据文件：\n{out_dir}\n\n可点“打开文件夹”查看日志。")
            return False
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "无法识别结果", str(exc))
            return False
        try:
            cols, rows = rvmod.read_csv(str(primary))
        except (OSError, UnicodeError, csv.Error) as exc:
            QtWidgets.QMessageBox.warning(self, "读取失败", str(exc))
            return False
        if not rows:
            QtWidgets.QMessageBox.warning(
                self, "没有结果数据",
                f"该次测试的数据文件（{primary.name}）没有数据行，无法绘制曲线。\n可点“打开文件夹”查看日志。")
            return False
        snap_data = _read_snapshot(out_dir)
        key = self._infer_result_type(
            test_type_key, out_dir, snap_data=snap_data, primary_name=primary.name, first_row=rows[0])
        if key not in TEST_TYPES:
            QtWidgets.QMessageBox.warning(
                self, "无法识别结果", f"无法确定目录的结果类型：\n{out_dir}")
            return False
        preloaded = {primary.name: (cols, rows)}
        is_new = key not in self.pages
        page = self._ensure_test_page(key)
        if is_new:
            page.enter()
        if not page.load_result(out_dir, meta=meta, preloaded=preloaded, snap_data=snap_data):
            return False
        if not is_new:
            page.enter()
        self.current_key = key
        self.stack.setCurrentWidget(page)
        self._mark_page(key)
        return True

    def any_running(self):
        return any(p.is_running() for p in self.pages.values())

    def _on_running(self, on):
        running = self.any_running() or on or self.reading_sa
        self.nav.setEnabled(not running)  # 运行中不能切页
        self.bench_page.setEnabled(not running)
        self.ledger.setEnabled(not running)
        for dot in self.dots.values():
            dot.setEnabled(not running)

    def after_run(self, error=False):
        self._on_running(False)
        threading.Thread(target=lambda: self.bridge.status.emit(self._safe_status()), daemon=True).start()

    # ------------------------------------------------------------------ 关闭
    def closeEvent(self, ev):
        running = [p for p in self.pages.values() if p.is_running()]
        if running and QtWidgets.QMessageBox.question(
                self, "退出确认", "测试正在进行，停止并关闭全部 RF 后退出？") != QtWidgets.QMessageBox.Yes:
            ev.ignore()
            return
        for p in running:
            p.stop()
        for p in running:
            if p.worker is not None:
                p.worker.join(5)
        if any(p.is_running() for p in self.pages.values()):
            self.statusBar().showMessage("已请求停止，后台测量尚未退出，请稍后再关闭", 8000)
            ev.ignore()
            return
        self.bench_page.stop_scan()
        # 拿到台架锁：正在进行的连接先做完，之后的连接请求一律拒绝，再统一关 RF、断开
        with self._bench_lock:
            self._closing = True
        if not self._close_bench():
            self._closing = False
            QtWidgets.QMessageBox.warning(self, "不能关闭", "RF OFF 没有全部确认，连接已保留。请检查仪器后再关闭程序。")
            ev.ignore()
            return
        self.save_cfg()
        ev.accept()
