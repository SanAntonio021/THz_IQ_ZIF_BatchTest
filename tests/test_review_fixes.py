"""针对跨模型审查发现的问题的回归测试（全部离线）。"""
import os
import socket
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from mixer_bench.core import analysis
from mixer_bench.instruments import discovery
from mixer_bench.instruments.bench import Bench
from mixer_bench.instruments.drivers import E8257D, InstrumentError


# ---------------------------------------------------------------- 后端


class FakeIO:
    def __init__(self, answers):
        self.answers = answers
        self.sock = None
        self.writes = []

    def open(self):
        self.sock = object()

    def close(self):
        self.sock = None

    def write(self, cmd):
        self.writes.append(cmd)

    def query(self, cmd):
        value = self.answers.get(cmd, "0")
        if isinstance(value, Exception):
            raise value
        return value

    def query_safe(self, cmd, default=""):
        try:
            return self.query(cmd)
        except Exception:
            return default


def _source(answers):
    dev = E8257D("TX", "10.0.0.1", 16, 3.0, log=lambda text: None)
    dev.io = FakeIO({"*IDN?": "Keysight Technologies,E8257D,X,1", ":FREQ:MULT?": "16",
                     ":FREQ:OFFS?": "0", ":POW:REF:STAT?": "0", ":POW:OFFS?": "0",
                     ":OUTP?": "0", ":POW?": "-10", ":FREQ?": "12.5e9", **answers})
    return dev


@pytest.mark.parametrize("answer", [socket.timeout("timed out"), "abc", "nan"])
def test_unreadable_power_offset_refuses_connection_and_keeps_socket(answer):
    dev = _source({":POW:OFFS?": answer})
    with pytest.raises((InstrumentError, socket.timeout)):
        dev.connect()
    assert dev.io.sock is not None  # 由台架统一确认 RF OFF 后再断开


def test_unreadable_reference_state_refuses_connection():
    dev = _source({":POW:REF:STAT?": "??"})
    with pytest.raises(InstrumentError):
        dev.connect()


def test_valid_power_offset_is_used():
    dev = _source({":POW:OFFS?": "-5"})
    dev.connect()
    assert dev.pow_offset == -5.0


def _bench_with(patch):
    bench = Bench({"simulate": True}, log=lambda text: None)
    build = bench._build

    def patched_build():
        build()
        patch(bench)

    bench._build = patched_build
    return bench


def _fail(text):
    def raiser(*_args):
        raise RuntimeError(text)
    return raiser


def test_connect_failure_keeps_connections_when_rf_off_unconfirmed():
    def patch(bench):
        bench.rx.connect = _fail("rx unreachable")
        bench.tx.rf = _fail("tx rf failure")

    bench = _bench_with(patch)
    with pytest.raises(RuntimeError):
        bench.connect()
    assert bench.tx is not None and bench.status()["tx"]["connected"]
    # RF 仍未确认时不允许重连，也不允许断开
    with pytest.raises(RuntimeError):
        bench.connect()
    assert not bench.close()
    del bench.tx.rf  # 恢复类方法
    assert bench.close()
    assert bench.tx is None


def test_connect_failure_without_opened_sources_closes_cleanly():
    class NeverOpened:
        sock = None

    calls = []

    def patch(bench):
        if not calls:  # 只让第一次连接失败
            bench.tx.io = NeverOpened()
            bench.tx.connect = _fail("tx unreachable")
            bench.rx.rf = _fail("rx was never opened")
        calls.append(1)

    bench = _bench_with(patch)
    with pytest.raises(RuntimeError):
        bench.connect()
    assert bench.tx is None  # 信号源都没连上，RF OFF 无需确认，直接断开
    bench.connect()
    assert all(role["connected"] for role in bench.status().values())
    assert bench.close()


def test_scan_and_beep_in_simulation_never_touch_network():
    found = []
    discovery.scan("192.168.1.0/24", 5025, found.append, None, simulate=True)
    assert found
    assert "仿真" in discovery.beep("192.168.1.4", 5025, simulate=True)


def _p1db_rows(gains, flags=None):
    return [{"device_input_dBm": -20 + i, "gain_dB": g, "flags": (flags or {}).get(i, ""),
             "p_swept_dBm": -15 + i, "p_swept_actual_dBm": -15 + i, "loss_in_dB": 5}
            for i, g in enumerate(gains)]


def test_p1db_missing_high_power_points_is_insufficient_not_uncompressed():
    rows = _p1db_rows([10.0, 10.0, 10.0, 9.9, 9.9], {3: "NON_FINITE", 4: "NON_FINITE"})
    assert analysis.estimate_p1db(rows)["status"] == "数据不足"
    full = _p1db_rows([10.0, 10.0, 10.0, 9.9, 9.9])
    assert analysis.estimate_p1db(full)["status"] == "范围内未压缩"
    assert analysis.estimate_p1db(full, expected_points=8)["status"] == "数据不足"


# ---------------------------------------------------------------- 界面

QtWidgets = pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(scope="module")
def qapp():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def win(qapp, tmp_path, monkeypatch):
    from mixer_bench.ui import main_window as mw, test_page as tp
    monkeypatch.setattr(tp.TestPage, "_on_ask", lambda self, text: self.cb.answer(True))
    for name in ("warning", "critical", "information"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, lambda *a, **k: QtWidgets.QMessageBox.Ok)
    w = mw.MainWindow(cfg_path=str(tmp_path / "cfg.json"))
    w.update_common(out_root=str(tmp_path / "Results"), simulate=True, settle_lo=0.0, settle_if=0.0)
    yield w
    w._close_bench()
    w.deleteLater()
    qapp.processEvents()


def pump(qapp, cond, timeout=60.0):
    t_end = time.time() + timeout
    while time.time() < t_end:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_main_window_keeps_bench_when_close_unconfirmed(win, monkeypatch):
    bench = win.get_bench(connect=True)
    monkeypatch.setattr(bench, "close", lambda: False)
    assert not win._close_bench()
    assert win.bench is bench
    monkeypatch.undo()


def test_scan_button_in_simulation_uses_no_network(win, qapp):
    page = win.bench_page
    page._scan()
    assert pump(qapp, lambda: page.btn_scan.isEnabled(), 20)
    assert page._found_items


def test_four_column_drive_table_survives_edit(win, qapp):
    win.update_common(drive_rows=[[200.0, -5.0, 200.16, -6.0]])
    page = win.bench_page
    page.load(win.common())
    assert page.drive.item(0, 2).text() == "200.16"
    page.drive.item(0, 1).setText("-4")
    qapp.processEvents()
    assert win.common()["drive_rows"] == [[200.0, -4.0, 200.16, -6.0]]


def test_drive_table_import_old_three_columns_and_export(win, tmp_path, monkeypatch):
    src = tmp_path / "old_drive.csv"
    src.write_text("f_GHz,P_TX,P_RX\n201,2,1\n200,3,2.5\n", encoding="utf-8")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *a, **k: (str(src), ""))
    win.bench_page._drive_import()
    assert win.common()["drive_rows"] == [[200.0, 3.0, 200.0, 2.5], [201.0, 2.0, 201.0, 1.0]]
    out = tmp_path / "exported.csv"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *a, **k: (str(out), ""))
    win.bench_page._drive_export()
    lines = out.read_text(encoding="utf-8-sig").splitlines()
    assert lines[0] == "f_TX_GHz,P_TX_display_dBm,f_RX_GHz,P_RX_display_dBm"
    assert lines[1:] == ["200,3,200,2.5", "201,2,201,1"]


def test_hidden_judge_sideband_does_not_block_run(win):
    from mixer_bench.test_types import TEST_TYPES
    win.open_test("het_b2b")
    page = win.pages["het_b2b"]
    p = page.form.get_params()
    page.form.set_params(dict(p, sideband="BOTH", judge_sideband="LSB"))
    assert page.form.get_params()["judge_sideband"] == "LSB"
    page.form.set_params(dict(page.form.get_params(), sideband="USB"))
    params = page.form.get_params()
    assert params["judge_sideband"] == "BOTH"
    assert not TEST_TYPES["het_b2b"].check(params, win.common()).errors


def test_het_view_treats_degenerate_range_as_single_if():
    from mixer_bench.ui.result_views import HetView
    view = HetView()
    view.reset({"if_expr": "2:1:2", "lo_tx_scan": True})
    assert view.x_tx


def test_legacy_ledger_loads_read_only(win, tmp_path):
    path = tmp_path / "batch_summary.csv"
    path.write_text("time,dut_id,verdict,result_dir\n2026-01-01,P1_100,PASS,C:/nowhere\n", encoding="utf-8-sig")
    before = path.read_bytes()
    win.show_ledger()
    win.ledger.load_legacy(str(path))
    assert win.ledger.table.rowCount() == 1
    assert win.ledger.table.item(0, 1).text() == "P1_100"
    assert path.read_bytes() == before


def test_load_existing_result_directory(win, qapp, tmp_path):
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    page.start()
    assert pump(qapp, lambda: page.worker is None, 120)
    run_dir = page.out_dir
    rows = page.view.table.rowCount()
    before = {f: os.path.getsize(os.path.join(run_dir, f)) for f in os.listdir(run_dir)}
    # 模拟旧程序的结果目录：只有 results.csv，没有快照
    old = tmp_path / "old_run"
    old.mkdir()
    with open(os.path.join(run_dir, "results.csv"), "rb") as fh:
        (old / "results.csv").write_bytes(fh.read())
    for d in (run_dir, str(old)):
        page.load_result(d)
        assert page.view.table.rowCount() == rows
        assert page.out_dir == d
    assert {f: os.path.getsize(os.path.join(run_dir, f)) for f in os.listdir(run_dir)} == before
    assert os.listdir(old) == ["results.csv"]


# ---------------------------------------------------------------- 第二轮复查


def test_no_connection_after_close_accepted(win, qapp):
    from PySide6 import QtGui
    ev = QtGui.QCloseEvent()
    win.closeEvent(ev)
    assert ev.isAccepted()
    with pytest.raises(RuntimeError):
        win.get_bench(connect=True)  # 关窗后迟到的连接请求被拒绝
    assert win.bench is None


def test_incomplete_drive_cell_does_not_wipe_table(win, qapp):
    rows = [[200.0, -5.0, 200.0, -5.0], [201.0, -4.0, 201.0, -4.0]]
    win.update_common(drive_rows=rows)
    page = win.bench_page
    page.load(win.common())
    page.drive.item(1, 1).setText("")
    page._drive_add()
    page._drive_export()
    assert win.common()["drive_rows"] == rows


def test_relative_out_root_changed_later_is_made_absolute(win):
    from mixer_bench.ui.main_window import app_dir
    win.update_common(out_root="MyResults")
    assert win.common()["out_root"] == os.path.join(app_dir(), "MyResults")
