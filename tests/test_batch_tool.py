"""Offline regression suite. Socket creation is blocked in every test."""
import copy
import csv
import json
import math
import os
from pathlib import Path
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

os.environ["QT_QPA_PLATFORM"] = "offscreen"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pytest
from PySide6 import QtGui, QtWidgets

import engine as E
import instruments as I
import iq_b2b_lite_gui as G


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    attempts = []
    def forbidden(*args, **kwargs):
        attempts.append(args)
        raise AssertionError("Offline tests must never open an instrument socket")
    monkeypatch.setattr(I.socket, "create_connection", forbidden)
    yield
    assert not attempts, "An instrument connection was attempted and possibly caught by application code"


@pytest.fixture(scope="session")
def app():
    application = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    font_file = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "msyh.ttc"
    if font_file.is_file():
        QtGui.QFontDatabase.addApplicationFont(str(font_file))
    application.setStyle("Fusion")
    application.setFont(QtGui.QFont("Microsoft YaHei", 9))
    return application


def make_engine(**callbacks):
    bench = I.SimBench()
    sources = [I.SimSG(bench, role, role.upper(), f"sim-{role}", mult, pmax, log=lambda _: None)
               for role, mult, pmax in (("tx", 16, 3), ("rx", 16, 3), ("if", 1, -7))]
    for source in sources:
        source.ppm = 0.0
    sa = I.SimSA(bench, "sim-sa", log=lambda _: None)
    engine = E.TestEngine(*sources, sa, bench=bench, log=lambda _: None, **callbacks)
    engine._wait = lambda _seconds: engine._check()
    return engine


def config(**changes):
    cfg = dict(
        do_zif=True, do_het=False, do_lo_sweep=False, use_queue=False,
        zif_list=[200.0, 216.0], zif_offset_ghz=0.16, zif_measure_mode="HIGH",
        if_list=[0.16, 2.0], paths=["I-I"], prompt_path=False,
        p_if=-20.0, sideband="AUTO", measure_image=False,
        lo_fmin=195.0, lo_fmax=225.0, sa_fmin=0.01, sa_fmax=50.0,
        sa_span_hz=2e6, sa_rbw_hz=1e4, sa_ref=0.0, sa_atten=10,
        sa_avg=2, sa_peak_mode="PEAK", noise_thr=-85.0,
        settle_lo=0.0, settle_if=0.0, rf_off_end=True,
        drive=E.FixedDrive(-5, -5), loss_in=E.InterpTable(), loss_out=E.InterpTable(),
    )
    cfg.update(changes)
    return cfg


def cal_config(**changes):
    cc = dict(p_lo=-8.0, p_hi=-5.0, floor=-11.0, coarse=3.0, fine=1.0,
              knee=0.5, margin=0.0, iters=1, target="BOTH")
    cc.update(changes)
    return cc


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    cfg = copy.deepcopy(G.DEFAULTS)
    cfg.update(simulate=True, out_root=str(tmp_path / "runs"),
               lo_tx_scan=True, lo_tx_start=200.0, lo_tx_stop=216.0, lo_tx_step=16.0, lo_offset_mhz=160.0,
               if_expr="0.16,2",
               zif_measure_mode="HIGH", p_if=-20, paths=["I-I"], measure_2xlo_leakage=False,
               acal_flist="", acal_fif=2.0, acal_plo=-8, acal_phi=-5,
               acal_floor=-11, acal_coarse=3, acal_fine=1, acal_margin=0, acal_iters=1,
               settle_lo=0, settle_if=0)
    monkeypatch.setattr(G.LiteMainWindow, "_load_initial_cfg", lambda _: copy.deepcopy(cfg))
    monkeypatch.setattr(G, "CFG_FILE", str(tmp_path / "config.json"))
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, lambda *args, **kwargs: QtWidgets.QMessageBox.Ok)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *args, **kwargs: QtWidgets.QMessageBox.Ok)
    w = G.LiteMainWindow()
    original_make = w._make_engine
    def fast_engine():
        engine = original_make()
        if engine:
            engine._wait = lambda _seconds: engine._check()
            for source in w.inst[:3]:
                source.ppm = 0
        return engine
    monkeypatch.setattr(w, "_make_engine", fast_engine)
    yield w
    if w.engine:
        w.stop()
    if w.worker:
        w.worker.join(3)
        assert not w.worker.is_alive()
    app.processEvents()
    w.rf_off_all()
    w.close()
    w.deleteLater()
    app.processEvents()


def finish_worker(window, app):
    deadline = time.monotonic() + 10
    while window.worker and window.worker.is_alive() and time.monotonic() < deadline:
        app.processEvents()
        window.worker.join(0.01)
    assert window.worker and not window.worker.is_alive()
    app.processEvents()
    assert not window.capture_active


def assert_rf_off(engine):
    assert all(not source.rf_on for source in (engine.tx, engine.rx, engine.ifs))


class MemoryIO:
    def __init__(self, replies=None):
        self.commands = []
        self.replies = replies or {}

    def write(self, command):
        self.commands.append(command)

    def query(self, command):
        self.commands.append(command)
        result = self.replies.get(command, "0,No error")
        if callable(result):
            return result()
        return result

    def close(self):
        pass


def test_line_loss_bad_rows_stay_paired(tmp_path):
    path = tmp_path / "loss.csv"
    path.write_text("GHz,dB\n1,2\n3,bad\n4,5\n6,nan\ninf,7\n8,9\n10\n", encoding="utf-8-sig")
    table = E.InterpTable.load_csv(path)
    np.testing.assert_array_equal(table.f, [1, 4, 8])
    np.testing.assert_array_equal(table.v, [2, 5, 9])
    assert table(3) == 4


@pytest.mark.parametrize("tx,rx,label", [(200, 200.16, "ZIF_LSB"), (216, 215.84, "ZIF_USB")])
def test_high_output_frequency(tx, rx, label):
    outputs = E.outputs_for("ZIF", tx, rx, 0.16, "AUTO", False, "HIGH")
    assert outputs[0][0] == label
    assert outputs[0][1] == pytest.approx(0.32)


def test_high_single_tone_and_separate_leakage(tmp_path):
    engine = make_engine()
    cfg = config(measure_2xlo_leakage=True)
    states = []
    original = engine.sa.measure
    def measure(frequency, *args, **kwargs):
        states.append((frequency, engine.ifs.rf_on, engine.tx.rf_on, engine.rx.rf_on))
        return original(frequency, *args, **kwargs)
    engine.sa.measure = measure
    result = engine.run_sweep(cfg, tmp_path)
    rows = list(csv.DictReader(Path(result).open(encoding="utf-8-sig")))
    leaks = list(csv.DictReader((tmp_path / "leakage.csv").open(encoding="utf-8-sig")))
    assert len(rows) == 4 and len(leaks) == 2
    assert all(row["measurement_method"] == "HIGH_SINGLE_TONE" for row in rows)
    assert all(float(row["f_out_exp_GHz"]) == pytest.approx(float(row["f_if_GHz"]) + .16) for row in rows)
    assert all(not row["flags"] for row in rows + leaks)
    assert sum(not state[1] for state in states) == 2
    assert all(tx and rx for _, _, tx, rx in states)
    assert all(not if_on for frequency, if_on, _, _ in states if abs(frequency - .16) < 1e-6)
    assert_rf_off(engine)
    stats = E.assess_rows(engine.rows, engine.expected_keys(cfg), simulate=True)
    assert stats["verdict"] == "仿真通过"


@pytest.mark.parametrize("failure", ["floor", "frequency", "nan", "collision"])
def test_zif_sum_inherits_component_flags(tmp_path, failure):
    engine = make_engine()
    cfg = config(zif_list=[200], if_list=[2], zif_measure_mode="SUM")
    flag = {"floor": "NEAR_FLOOR", "frequency": "FREQ_OFF", "nan": "NON_FINITE", "collision": "IF_FEED_OVERLAP"}[failure]
    def measure(frequency, span, *_args, **_kwargs):
        if failure == "floor":
            return frequency, -100
        if failure == "frequency":
            return frequency + span / 1e9 * .45, -50
        if failure == "nan":
            return frequency, float("nan")
        return frequency, -50
    engine.sa.measure = measure
    if failure == "collision":
        cfg["zif_offset_ghz"] = .001
        cfg["sa_span_hz"] = 5e6
    engine.run_sweep(cfg, tmp_path)
    summed = engine.rows[-1]
    assert summed["sideband"] == "ZIF_SUM"
    assert summed["measurement_method"] == "TWO_TONE_SUM"
    assert flag in summed["flags"]
    if failure == "nan":
        assert "TONE_MISSING" in summed["flags"]
        assert summed["gain_dB"] == ""
    assert E.assess_rows(engine.rows, engine.expected_keys(cfg))["verdict"] == "含异常点"


def test_power_offset_uses_actual_output(tmp_path):
    engine = make_engine()
    engine.ifs.pow_offset = 3
    engine.sa.measure = lambda frequency, *_args, **_kwargs: (frequency, -40)
    cfg = config(zif_list=[200], if_list=[2], p_if=-10,
                 loss_in=E.InterpTable([2], [1]), loss_out=E.InterpTable([2.16], [2]))
    engine.run_sweep(cfg, tmp_path)
    row = engine.rows[0]
    assert row["p_if_dBm"] == -10 and row["p_if_actual_dBm"] == -13
    assert row["gain_dB"] == -24


def test_source_frequency_display_and_errors():
    source = I.E8257D("TX", "memory", 16, 3, log=lambda _: None)
    source.io = MemoryIO()
    source.set_freq_ghz(200)
    assert source.io.commands[0] == ":FREQ 200000000000.000HZ"
    source.io.replies[":SYST:ERR?"] = '-222,"Data out of range"'
    with pytest.raises(I.InstrumentError, match="-222"):
        source.set_power(-5)
    assert source.io.commands.count(":SYST:ERR?") == 11


@pytest.mark.parametrize("offset,expected", [(3, 3), (-4, -1)])
def test_source_power_clamps_display_and_actual(offset, expected):
    source = I.E8257D("TX", "memory", 16, 3, log=lambda _: None)
    source.io = MemoryIO()
    source.pow_offset = offset
    assert source.set_power(20) == expected
    assert source.actual_power() <= 3


def test_instrument_error_aborts_sweep_and_closes_all_rf(tmp_path):
    engine = make_engine()
    def failed(_frequency):
        raise I.InstrumentError("-222 frequency rejected")
    engine.rx.set_freq_ghz = failed
    with pytest.raises(I.InstrumentError, match="-222"):
        engine.run_sweep(config(), tmp_path)
    assert_rf_off(engine)


def test_socket_query_and_write_are_serialized():
    entered, release, written = threading.Event(), threading.Event(), threading.Event()
    events = []
    class MemorySocket:
        def sendall(self, data):
            events.append(data.decode().strip())
            if data == b"RF OFF\n":
                written.set()
        def recv(self, _size):
            entered.set()
            assert release.wait(2)
            events.append("REPLY")
            return b"answer\n"
    io = I.ScpiSocket("memory")
    io.sock = MemorySocket()
    replies = []
    reader = threading.Thread(target=lambda: replies.append(io.query("STATUS?")))
    writer = threading.Thread(target=lambda: io.write("RF OFF"))
    reader.start()
    assert entered.wait(2)
    writer.start()
    assert not written.wait(.03)
    release.set()
    reader.join(2)
    writer.join(2)
    assert events == ["STATUS?", "REPLY", "RF OFF"]
    assert replies == ["answer"]


@pytest.mark.parametrize("role,method", [("tx", "set_power"), ("rx", "set_power"),
                                        ("tx", "set_freq_ghz"), ("rx", "set_freq_ghz"),
                                        ("tx", "rf"), ("rx", "rf")])
def test_stop_between_lo_actions_prevents_reopening(role, method):
    engine = make_engine()
    source = getattr(engine, role)
    original = getattr(source, method)
    def stop_after(*args):
        result = original(*args)
        if method != "rf" or args[0]:
            engine.stop()
        return result
    setattr(source, method, stop_after)
    with pytest.raises(StopIteration):
        engine.set_los(200, 200.16, -5, -5)
    assert_rf_off(engine)
    with pytest.raises(StopIteration):
        engine.set_if(2, -20)


@pytest.mark.parametrize("method", ["set_power", "set_freq_ghz", "rf"])
def test_stop_between_if_actions_closes_all_sources(method):
    engine = make_engine()
    engine.set_los(200, 200.16, -5, -5)
    original = getattr(engine.ifs, method)
    def stop_after(*args):
        result = original(*args)
        if method != "rf" or args[0]:
            engine.stop()
        return result
    setattr(engine.ifs, method, stop_after)
    with pytest.raises(StopIteration):
        engine.set_if(2, -20)
    assert_rf_off(engine)


def test_emergency_shutdown_race_with_blocked_setting():
    engine = make_engine()
    entered, release = threading.Event(), threading.Event()
    original = engine.tx.set_freq_ghz
    def blocked(frequency):
        entered.set()
        assert release.wait(2)
        original(frequency)
    engine.tx.set_freq_ghz = blocked
    outcomes = []
    def run():
        try:
            engine.set_los(200, 200.16, -5, -5)
        except StopIteration:
            outcomes.append("stopped")
    worker = threading.Thread(target=run)
    worker.start()
    assert entered.wait(2)
    engine.stop()
    shutdown = threading.Thread(target=lambda: outcomes.append(engine.all_rf_off()))
    shutdown.start()
    release.set()
    worker.join(2)
    shutdown.join(2)
    assert not worker.is_alive() and not shutdown.is_alive()
    assert set(outcomes) == {"stopped", True}
    assert_rf_off(engine)
    with pytest.raises(StopIteration):
        engine.tx.rf(True)


def test_driver_catches_stop_during_rf_write():
    engine = make_engine()
    source = I.E8257D("TX", "memory", 16, 3, log=lambda _: None)
    source._rf_stop_evt = engine.stop_evt
    source.io = MemoryIO()
    write = source.io.write
    def stop_during_write(command):
        write(command)
        if command == ":OUTP ON":
            engine.stop()
    source.io.write = stop_during_write
    with pytest.raises(StopIteration):
        source.rf(True)
    assert source.io.commands == [":OUTP ON", ":OUTP OFF"]
    assert not source.rf_on


def test_cancel_channel_switch_never_passes_partial_data(tmp_path):
    engine = make_engine()
    confirmations = iter([True, False])
    def ask(_message):
        assert_rf_off(engine)
        return next(confirmations)
    engine.ask = ask
    cfg = config(paths=["I-I", "Q-Q"], prompt_path=True)
    engine.run_sweep(cfg, tmp_path)
    assert engine.stop_evt.is_set()
    stats = E.assess_rows(engine.rows, engine.expected_keys(cfg), status="stopped")
    assert stats["verdict"] == "已中止" and stats["missing"] == 4
    assert_rf_off(engine)


@pytest.mark.parametrize("change", [dict(if_list=[0]), dict(if_list=[float("nan")]),
                                  dict(zif_list=[230]), dict(p_if=float("inf")),
                                  dict(sa_fmax=.1), dict(sa_span_hz=0), dict(if_list=[])])
def test_invalid_sweep_rejected_before_rf(change, tmp_path):
    engine = make_engine()
    with pytest.raises(ValueError):
        engine.run_sweep(config(**change), tmp_path)
    assert_rf_off(engine)


@pytest.mark.parametrize("change", [dict(p_lo=0), dict(p_hi=4), dict(coarse=0),
                                  dict(fine=float("nan")), dict(iters=0), dict(floor=-1)])
def test_invalid_calibration_rejected_before_rf(change):
    engine = make_engine()
    with pytest.raises(ValueError):
        engine.auto_drive_cal(config(), [200], 2, cal_config(**change))
    assert_rf_off(engine)


def test_calibration_records_actual_rx_frequency():
    records = []
    engine = make_engine(on_cal_result=lambda *values: records.append(values))
    result = engine.auto_drive_cal(config(), [200, 216], 2, cal_config())
    assert len(result) == 2
    assert [row[2] for row in records] == pytest.approx([200.16, 216.16])
    table = E.DriveTable([[f, tx, rx_frequency, rx] for f, tx, rx_frequency, rx in records])
    assert table.rx_power(200.16) == records[0][3]
    assert_rf_off(engine)


@pytest.mark.parametrize("first", [(-10, -11, -30, -10, -11), (-10, -20, -10, -10, -11)])
def test_continuous_3db_bandwidth_excludes_deep_notch(first):
    rows = [dict(task="ZIF", path="I-I", mode="ZIF", f_tx_GHz=200, f_rx_GHz=200.16,
                 sideband="ZIF_SUM", f_if_GHz=index, gain_dB=value, flags="") for index, value in enumerate(first)]
    summary = E.summarize_rows(rows)[0]
    assert summary["bw_3db"] == (1 if first[1] == -11 else 2)


def test_missing_point_breaks_bandwidth_and_flagged_peak_is_excluded():
    rows = [dict(f_if_GHz=index, gain_dB=gain, flags=flag)
            for index, (gain, flag) in enumerate([(-10, ""), ("", "TONE_MISSING"), (-11, ""), (20, "FREQ_OFF")])]
    summary = E.summarize_rows(rows)[0]
    assert summary["gmax"] == -10 and summary["bw_3db"] == 0 and summary["flagged"] == 2


def test_assessment_requires_coverage_validity_and_unique_points(tmp_path):
    engine = make_engine()
    cfg = config()
    engine.run_sweep(cfg, tmp_path)
    expected = engine.expected_keys(cfg)
    assert E.assess_rows(engine.rows, expected)["verdict"] == "PASS"
    assert E.assess_rows(engine.rows[:-1], expected)["verdict"] == "不完整"
    assert E.assess_rows(engine.rows + engine.rows[:1], expected)["verdict"] == "不完整"
    bad = [dict(row, flags="FREQ_OFF") for row in engine.rows]
    assert E.assess_rows(bad, expected)["verdict"] == "含异常点"
    assert E.assess_rows(engine.rows, expected, status="error")["verdict"] == "失败"
    assert E.assess_rows(engine.rows, expected, simulate=True)["verdict"] == "仿真通过"


def test_result_directory_exclusive_even_at_same_millisecond(tmp_path, monkeypatch):
    monkeypatch.setattr(G.time, "strftime", lambda _format: "20261210_120000")
    monkeypatch.setattr(G.time, "time_ns", lambda: 123000000)
    with ThreadPoolExecutor(max_workers=4) as pool:
        dirs = list(pool.map(lambda _: G.create_result_dir(tmp_path, "DUT"), range(12)))
    assert len(set(dirs)) == 12
    engine = make_engine()
    engine.run_sweep(config(), dirs[0])
    path = Path(dirs[0]) / "results.csv"
    before = path.read_bytes()
    with pytest.raises(FileExistsError):
        engine.run_sweep(config(), dirs[0])
    assert path.read_bytes() == before
    assert_rf_off(engine)


def test_sa_trace_marker_units_and_average_reset():
    sa = I.N9030B("memory")
    sa.io = MemoryIO({":INIT:IMM;*OPC?": "1", ":CALC:MARK1:X?": "2160000000",
                      ":CALC:MARK1:Y?": "-40", ":TRAC:DATA? TRACE1": "-50,-40,-50"})
    sa.configure(0, 10, 3)
    assert ":UNIT:POW DBM" in sa.io.commands
    assert ":TRAC:TYPE WRIT" in sa.io.commands
    assert ":CALC:MARK1:TRAC 1" in sa.io.commands
    assert sa.measure(2.16, 2e6, 1e4) == (2.16, -40)
    sa.fetch_trace(2.16, 10e6, 1e4)
    sa.measure(2.16, 2e6, 1e4)
    assert sa.io.commands.count(":AVER:CLE") == 3
    assert sa.io.commands.count(":FREQ:SPAN 2000000.000HZ") == 2


@pytest.mark.parametrize("first_result", ["floor", "frequency"])
def test_capture_recovery_expands_span_once(first_result):
    engine = make_engine()
    spans = []
    def measure(frequency, span, *_args, **_kwargs):
        spans.append(span)
        if len(spans) == 1:
            return (frequency, -100) if first_result == "floor" else (frequency + span * .45 / 1e9, -50)
        return frequency, -50
    engine.sa.measure = measure
    xm, ym, flags, attempts, span = engine._capture_peak(config(), 2.16)
    assert flags == [] and attempts == 2 and spans == [2e6, 8e6]


def test_running_disables_history_and_drive_editing(window, monkeypatch):
    row_count = window.drive_tbl.rowCount()
    window.all_rows = [dict(marker="history")]
    window._set_running(True)
    assert all(not control.isEnabled() for control in [window.btn_load_results, window.btn_clear_plots,
                                                      window.drive_tbl] + window.drive_edit_buttons)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *_args: pytest.fail("Dialog opened during run"))
    window._load_results_csv()
    window._load_drive_csv()
    window._clear_plots()
    window._del_drive_row()
    assert window.all_rows == [dict(marker="history")]
    assert window.drive_tbl.rowCount() == row_count
    window._set_running(False)
    assert window.btn_load_results.isEnabled() and window.drive_tbl.isEnabled()


@pytest.mark.parametrize("key", G.DRIVER_KEYS)
def test_settings_changes_disconnect_old_driver(window, monkeypatch, key):
    window.connect_instruments()
    old_sources = window.inst[:3]
    class Settings:
        def __init__(self, _parent, cfg, _log):
            self.cfg = dict(cfg)
            value = self.cfg[key]
            self.cfg[key] = not value if isinstance(value, bool) else value + 1 if isinstance(value, (int, float)) else value + "-new"
        def exec(self):
            return QtWidgets.QDialog.Accepted
    monkeypatch.setattr(G, "SettingsDialog", Settings)
    window.open_settings()
    assert window.inst is None
    assert all(not source.rf_on for source in old_sources)


def test_lower_pmax_reconnects_new_driver(window, monkeypatch):
    window.connect_instruments()
    old = window.inst[0]
    window.cfg["tx_pmax"] = -12
    engine = window._make_engine()
    assert engine.tx is not old and engine.tx.p_max == -12
    assert engine.tx.set_power(0) == -12


def test_duplicate_roles_rejected_before_any_socket(window):
    window.cfg["simulate"] = False
    window.cfg["rx_ip"] = window.cfg["tx_ip"]
    window.connect_instruments()
    assert window.inst is None
    assert "不同的 IP:端口" in window.logw.toPlainText()


def test_bad_line_loss_blocks_run(window, tmp_path):
    window.cfg["loss_in_file"] = str(tmp_path / "missing.csv")
    window.run_one_click_test()
    assert window.loss_load_warnings
    assert window.worker is None and window.inst is None


def test_auto_optimization_replaces_overlimit_table_incrementally(window, app):
    for row in range(window.drive_tbl.rowCount()):
        for col in (1, 3):
            window.drive_tbl.item(row, col).setText("10")
    old_count = window.drive_tbl.rowCount()
    window.opt_before.setChecked(True)
    window.run_one_click_test()
    finish_worker(window, app)
    assert "仿真通过" in window.status.text()
    rows = window._drive_rows(check_limits=False)
    assert len(rows) == old_count + 2
    table = E.DriveTable(rows)
    assert table.tx_power(195) == 10 and table.rx_power(195) == 10
    for frequency, rx_frequency in ((200.0, 200.16), (216.0, 216.16)):
        assert table.tx_power(frequency) <= 3 and table.rx_power(rx_frequency) <= 3
        assert any(abs(row[0] - frequency) < 1e-6 and row[1] <= 3 for row in rows)
        assert any(abs(row[2] - rx_frequency) < 1e-6 and row[3] <= 3 for row in rows)


def test_batch_cancel_and_historical_rows_do_not_contaminate_verdict(window, app, monkeypatch):
    window.opt_before.setChecked(False)
    window.path_cb["Q-Q"].setChecked(True)
    original = window._build_engine_cfg
    monkeypatch.setattr(window, "_build_engine_cfg", lambda *args, **kwargs: dict(original(*args, **kwargs), prompt_path=True))
    answers = iter([QtWidgets.QMessageBox.Ok, QtWidgets.QMessageBox.Cancel])
    def question(*_args, **_kwargs):
        assert_rf_off(window.engine)
        return next(answers)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", question)
    window.all_rows = [dict(gain_dB=0, conv_loss_dB=0, flags="")]
    window.run_one_click_test()
    finish_worker(window, app)
    summary = json.loads((Path(window.out_dir) / "summary.json").read_text(encoding="utf-8"))
    assert summary["verdict"] == "仿真-已中止"
    assert summary["planned_points"] == 8 and summary["valid_points"] == 4
    assert len(window.current_run_rows) == 4
    assert_rf_off(window.engine)


def test_standalone_optimization_cancel_has_wiring_guide(window, app, monkeypatch):
    original = window._build_engine_cfg
    monkeypatch.setattr(window, "_build_engine_cfg", lambda *args, **kwargs: dict(original(*args, **kwargs), prompt_path=True))
    prompts = []
    def cancel(_parent, _title, message, *_args):
        assert_rf_off(window.engine)
        prompts.append(message)
        return QtWidgets.QMessageBox.Cancel
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", cancel)
    window.run_cal_only()
    finish_worker(window, app)
    assert prompts and "I-I" in prompts[0]
    assert window.engine.stop_evt.is_set()
    assert "完成" not in window.status.text()


def test_worker_exception_does_not_report_optimization_complete(window, app):
    window.engine = window._make_engine()
    def fail():
        raise RuntimeError("injected calibration failure")
    window._start_worker(fail, "cal")
    finish_worker(window, app)
    assert "优化失败" in window.status.text()
    assert_rf_off(window.engine)


def test_partial_calibration_keeps_unmeasured_old_points(window):
    window.engine = window._make_engine()
    before = window._drive_rows(check_limits=False)
    window.engine.on_cal_result = window._on_cal_result
    window.engine._measure_gain = lambda *_args: (-30, -50) if window.engine.tx.f_ghz == 200 else (-60, -80)
    window.engine._find_drive = lambda *_args: (-5, -5, -30, False)
    cfg = window._build_engine_cfg(before, optimize=True)
    assert cfg["zif_offset_ghz"] == pytest.approx(0.16)
    with pytest.raises(RuntimeError, match="不完整"):
        window.engine.auto_drive_cal(cfg, [200, 216], 2, cal_config())
    after = window._drive_rows(check_limits=False)
    assert {(row[0], row[1]) for row in before if row[0] != 200} <= {(row[0], row[1]) for row in after}
    assert {(row[2], row[3]) for row in before} <= {(row[2], row[3]) for row in after}
    assert any(abs(row[2] - 200.16) < 1e-6 for row in after)
    assert E.DriveTable(after).rx_power(200.16) == -5


def test_shutdown_failure_blocks_close(window, monkeypatch):
    window.engine = window._make_engine()
    monkeypatch.setattr(window.engine.tx, "verify_rf_state", lambda _on: (_ for _ in ()).throw(I.InstrumentError("state unknown")))
    event = QtGui.QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and window.inst is not None
    assert window.engine.stop_evt.is_set()


def test_busy_worker_blocks_close_without_clearing_stop(window, monkeypatch):
    window.engine = window._make_engine()
    class BusyWorker:
        def is_alive(self):
            return True
        def join(self, _timeout):
            pass
    window.worker = BusyWorker()
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *_args: QtWidgets.QMessageBox.Yes)
    event = QtGui.QCloseEvent()
    window.closeEvent(event)
    assert not event.isAccepted() and window.engine.stop_evt.is_set()
    assert_rf_off(window.engine)
    window.worker = None


def test_batch_snapshot_and_legacy_ledger(window, app):
    ledger = Path(window._batch_csv_path())
    ledger.write_text("time,dut_id,verdict,custom\nold,OLD,PASS,keep\n", encoding="utf-8-sig")
    window.opt_before.setChecked(False)
    window.cfg["measure_2xlo_leakage"] = True
    window.run_one_click_test()
    finish_worker(window, app)
    snapshot = json.loads((Path(window.out_dir) / "run_snapshot.json").read_text(encoding="utf-8"))
    assert snapshot["acquisition_mode"] == "SIMULATION"
    assert len(snapshot["instruments"]) == 4
    assert all(item["idn"] for item in snapshot["instruments"])
    assert "loss_in" in snapshot and "loss_out" in snapshot
    rows = list(csv.DictReader(ledger.open(encoding="utf-8-sig")))
    assert rows[0]["custom"] == "keep" and rows[0]["verdict"] == "PASS"
    assert rows[1]["verdict"] == "仿真通过" and rows[1]["acquisition_mode"] == "SIMULATION"
    assert rows[1]["leakage_points"] == "2"
    assert ledger.read_bytes().count(b"\xef\xbb\xbf") == 1


def test_abnormal_points_have_red_markers_and_broken_curve(window):
    row = dict(mode="ZIF", task="ZIF", path="I-I", f_tx_GHz=200, f_rx_GHz=200.16,
               f_if_GHz=2, gain_dB=-30, conv_loss_dB=30, sideband="ZIF_LSB",
               measurement_method="HIGH_SINGLE_TONE", flags="FREQ_OFF")
    window._add_to_loss_curve(row)
    assert math.isnan(window.curve_data[("I-I", 200.0, 200.16, "ZIF_LSB")][1][0])
    markers = [item for item in window.plots["I-I"].listDataItems() if item.opts.get("symbol") == "x"]
    assert markers and markers[0].opts["symbolPen"].color().name() == "#d32f2f"


def test_headless_main_window_and_settings_render(window, app, tmp_path):
    window.resize(1440, 880)
    window.show()
    app.processEvents()
    assert window.grab().save(str(tmp_path / "main.png"))
    settings = G.SettingsDialog(window, window.cfg, window._append_log)
    settings.show()
    app.processEvents()
    assert settings.grab().save(str(tmp_path / "settings.png"))
    assert settings.zif_measure_mode.currentData() == "HIGH"
    assert not settings.measure_2xlo_leakage.isChecked()  # 夹具关闭了泄漏采集
    tabs = settings.findChild(QtWidgets.QTabWidget)
    tabs.setCurrentIndex(1)
    app.processEvents()
    assert settings.grab().save(str(tmp_path / "measurement-settings.png"))
    settings.close()


def test_single_point_uses_actual_if_power_and_recovery():
    engine = make_engine()
    engine.ifs.pow_offset = 3
    calls = []
    def measure(frequency, span, *_args, **_kwargs):
        calls.append(span)
        return frequency, -100 if len(calls) == 1 else -40
    engine.sa.measure = measure
    result = engine.single_point(config(p_if=-10), "ZIF", 200, 200.16, 2)
    assert result[0][-1] == -27
    assert calls == [2e6, 8e6]
    assert_rf_off(engine)


@pytest.mark.parametrize("target", ["IF", "TX_LO", "RX_LO"])
def test_power_sweep_offsets_and_recapture(target, tmp_path):
    engine = make_engine()
    for source in (engine.ifs, engine.tx, engine.rx):
        source.pow_offset = 3
    calls = []
    def measure(frequency, span, *_args, **_kwargs):
        calls.append(span)
        return frequency, -100 if len(calls) == 1 else -40
    engine.sa.measure = measure
    pcfg = dict(target=target, mode="ZIF", f_tx=200, f_rx=200.16, f_if=2,
                p_start=-20, p_stop=-18, p_step=1, path="I-I")
    path = engine.run_power_sweep(config(p_if=-10), pcfg, tmp_path)
    rows = list(csv.DictReader(Path(path).open(encoding="utf-8-sig")))
    assert len(rows) == 3 and calls[:2] == [2e6, 8e6]
    assert float(rows[0]["p_swept_actual_dBm"]) == -23
    assert float(rows[0]["gain_dB"]) == (-17 if target == "IF" else -27)
    assert all(not row["flags"] for row in rows)
    assert_rf_off(engine)


def test_rf_off_readback_failure_cannot_report_success(tmp_path):
    engine = make_engine()
    engine.tx.verify_rf_state = lambda _state: (_ for _ in ()).throw(I.InstrumentError("unconfirmed"))
    with pytest.raises(RuntimeError, match="RF OFF"):
        engine.run_sweep(config(), tmp_path)


@pytest.mark.parametrize("method", ["single_point", "auto_drive_cal"])
def test_zero_if_rejected_in_other_entry_points(method):
    engine = make_engine()
    with pytest.raises(ValueError):
        if method == "single_point":
            engine.single_point(config(), "ZIF", 200, 200.16, 0)
        else:
            engine.auto_drive_cal(config(), [200], 0, cal_config())
    assert_rf_off(engine)


def test_successful_close_confirms_all_rf_before_disconnect(window):
    window.engine = window._make_engine()
    sources = window.inst[:3]
    window.engine.set_los(200, 200.16, -5, -5)
    window.engine.set_if(2, -20)
    event = QtGui.QCloseEvent()
    window.closeEvent(event)
    assert event.isAccepted() and window.inst is None
    assert all(not source.rf_on for source in sources)


def test_legacy_three_column_drive_import(window, tmp_path, monkeypatch):
    path = tmp_path / "drive.csv"
    path.write_text("f,tx,rx\n\n200,-5,-6\ninvalid\n216,-4,-5\n", encoding="utf-8-sig")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *_args: (str(path), "CSV"))
    window._load_drive_csv()
    assert window._drive_rows() == [[200, -5, 200, -6], [216, -4, 216, -5]]


def test_refused_shutdown_prevents_reuse_of_stale_driver(window, monkeypatch):
    window.connect_instruments()
    old = window.inst[0]
    monkeypatch.setattr(old, "verify_rf_state", lambda _on: (_ for _ in ()).throw(I.InstrumentError("unconfirmed")))
    window.cfg["sa_preset"] = "通用 SCPI"
    assert window._make_engine() is None
    assert window.inst[0] is old


def test_four_application_sources_compile():
    root = Path(__file__).resolve().parents[1]
    for name in ("engine.py", "instruments.py", "iq_b2b_lite_gui.py", "build_exe.py"):
        compile((root / name).read_text(encoding="utf-8-sig"), str(root / name), "exec")


def test_calibration_checks_actual_clamp_with_negative_offset():
    engine = make_engine()
    engine.tx.pow_offset = -10
    with pytest.raises(ValueError, match="钳位上限"):
        engine.auto_drive_cal(config(), [200], 2, cal_config())
    assert_rf_off(engine)


def test_done_snapshot_survives_connection_teardown(window):
    window.run_cfg = dict(window.cfg)
    window.engine = None
    window._on_done("batch", dict(status="stopped", rows=[], error="",
                                 leakage_rows=[dict(flags="BELOW_SA_MIN")]))
    assert "已中止" in window.status.text()
    path = Path(window._batch_csv_path())
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
    assert rows[0]["leakage_points"] == "1" and rows[0]["leakage_abnormal"] == "1"


# ---- 本振计划与界面交互
def test_zif_pairs_plan_mixed_offsets_and_sidebands():
    engine = make_engine()
    cfg = config(zif_pairs=[(200.0, 200.16), (216.0, 215.84)], zif_measure_mode="HIGH")
    steps = engine.build_steps(cfg)
    assert [(s.f_tx, s.f_rx) for s in steps] == [(200.0, 200.16), (216.0, 215.84)]
    labels = [E.outputs_for("ZIF", s.f_tx, s.f_rx, 1.0, "AUTO", False, "HIGH")[0] for s in steps]
    assert labels[0][0] == "ZIF_LSB" and labels[0][1] == pytest.approx(1.16)
    assert labels[1][0] == "ZIF_USB" and labels[1][1] == pytest.approx(1.16)


def test_offset_beyond_upper_limit_is_rejected_not_flipped():
    engine = make_engine()
    cfg = config(zif_list=[224.9], zif_offset_ghz=0.16)
    assert E.zif_rx(224.9, 0.16, cfg) == pytest.approx(225.06)
    with pytest.raises(ValueError):
        engine.validate_plan(cfg)


def test_auto_drive_cal_accepts_pairs():
    engine = make_engine()
    result = engine.auto_drive_cal(config(), [(216.0, 215.84)], 2, cal_config())
    assert result[216.0][2] == pytest.approx(215.84)


def test_window_engine_cfg_uses_pairs(window):
    ecfg = window._build_engine_cfg([], optimize=False)
    assert ecfg["zif_pairs"] == [(200.0, 200.16), (216.0, 216.16)]
    assert ecfg["zif_offset_ghz"] == pytest.approx(0.16)


# ---- 固定频差本振计划与驱动表合并（纯函数）
@pytest.fixture
def lo_spec():
    return dict(lo_tx_scan=False, lo_tx_fixed=200.0,
                lo_tx_start=200.0, lo_tx_stop=216.0, lo_tx_step=1.0,
                lo_offset_mhz=160.0, lo_offset_max_mhz=500.0,
                lo_fmin=195.0, lo_fmax=225.0, sa_span_mhz=2.0)


@pytest.mark.parametrize("offset", [160.0, -160.0])
def test_build_lo_pairs_fixed(lo_spec, offset):
    pairs = E.build_lo_pairs(dict(lo_spec, lo_offset_mhz=offset))
    assert pairs == [(200.0, 200.0 + offset / 1000.0)]


@pytest.mark.parametrize("start,stop,step", [
    (200, 202, 1), (200, 202.5, 1), (200, 200, 1),
    (200, 200.3, .1), (200, 200.0000000005, 1),
    (200, 200.0000000011, 1), (200.0000000006, 200.1, .01),
])
def test_lo_scan_count_matches_generated_pairs(lo_spec, start, stop, step):
    expected = E.frange(start, stop, step)
    count = E.lo_scan_count(start, stop, step)
    pairs = E.build_lo_pairs(dict(lo_spec, lo_tx_scan=True, lo_tx_start=start,
                                 lo_tx_stop=stop, lo_tx_step=step))
    assert count == len(expected) == len(pairs)
    assert [tx for tx, _rx in pairs] == expected
    assert [rx - tx for tx, rx in pairs] == pytest.approx([.16] * count)


def test_build_lo_pairs_scan_negative_offset_and_appended_endpoint(lo_spec):
    pairs = E.build_lo_pairs(dict(lo_spec, lo_tx_scan=True, lo_tx_start=200,
                                 lo_tx_stop=202.5, lo_tx_step=1, lo_offset_mhz=-160))
    assert [tx for tx, _rx in pairs] == [200, 201, 202, 202.5]
    assert [rx for _tx, rx in pairs] == pytest.approx([199.84, 200.84, 201.84, 202.34])


@pytest.mark.parametrize("start,stop,step,message", [
    (202, 200, 1, "起点不能大于终点"), (200, 202, 0, "步进必须大于 0"),
    (200, 202, -1, "步进必须大于 0"), (float("nan"), 202, 1, "有限数值"),
    (200, float("inf"), 1, "有限数值"), (200, 202, None, "有限数值"),
    (200, 202, float("inf"), "有限数值"), (200, 202, 1e-320, "可计算范围"),
])
def test_lo_scan_count_rejects_invalid_values(start, stop, step, message):
    with pytest.raises(ValueError, match=message):
        E.lo_scan_count(start, stop, step)


@pytest.mark.parametrize("change,message", [
    (dict(lo_tx_start=217), "起点不能大于终点"),
    (dict(lo_tx_step=0), "步进必须大于 0"),
])
def test_build_lo_pairs_rejects_invalid_scan(lo_spec, change, message):
    with pytest.raises(ValueError, match=message):
        E.build_lo_pairs(dict(lo_spec, lo_tx_scan=True, **change))


def test_lo_scan_count_does_not_generate_points(monkeypatch):
    def forbidden(*_args):
        pytest.fail("lo_scan_count must not generate a frequency list")
    monkeypatch.setattr(E, "frange", forbidden)
    assert E.lo_scan_count(200, 202, .001) == 2001


def test_build_lo_pairs_accepts_2000_pairs(lo_spec):
    assert E.LO_MAX_PAIRS == 2000
    pairs = E.build_lo_pairs(dict(lo_spec, lo_tx_scan=True, lo_tx_start=200,
                                 lo_tx_stop=201.999, lo_tx_step=.001))
    assert len(pairs) == 2000
    assert pairs[0][0] == 200 and pairs[-1][0] == 201.999


def test_build_lo_pairs_rejects_2001_before_frange(lo_spec, monkeypatch):
    def forbidden(*_args):
        pytest.fail("Oversized LO plans must be rejected before frange")
    monkeypatch.setattr(E, "frange", forbidden)
    with pytest.raises(ValueError, match="2001.*2000"):
        E.build_lo_pairs(dict(lo_spec, lo_tx_scan=True, lo_tx_start=200,
                             lo_tx_stop=202, lo_tx_step=.001))


def test_build_lo_pairs_checks_generated_count(lo_spec, monkeypatch):
    monkeypatch.setattr(E, "frange", lambda *_args: [200])
    with pytest.raises(ValueError, match="预计 17 组.*实际生成 1 组"):
        E.build_lo_pairs(dict(lo_spec, lo_tx_scan=True))


@pytest.mark.parametrize("offset,message", [
    (0, "不能为 0"), (1, "不能小于"), (-1, "不能小于"),
    (501, "不能大于"), (-501, "不能大于"),
])
def test_build_lo_pairs_rejects_invalid_offset(lo_spec, offset, message):
    with pytest.raises(ValueError, match=message):
        E.build_lo_pairs(dict(lo_spec, lo_offset_mhz=offset))


@pytest.mark.parametrize("offset", [2, -2, 500, -500])
def test_build_lo_pairs_accepts_offset_limits(lo_spec, offset):
    assert E.build_lo_pairs(dict(lo_spec, lo_offset_mhz=offset)) == [
        (200.0, 200.0 + offset / 1000.0)]


@pytest.mark.parametrize("change,message", [
    (dict(lo_tx_fixed=194.9), "第 1 组发端本振 194.9 GHz"),
    (dict(lo_tx_fixed=225.1), "第 1 组发端本振 225.1 GHz"),
    (dict(lo_tx_fixed=224.9), "第 1 组收端本振 225.06 GHz"),
    (dict(lo_tx_fixed=195.1, lo_offset_mhz=-160), "第 1 组收端本振 194.94 GHz"),
    (dict(lo_tx_scan=True, lo_tx_start=224, lo_tx_stop=225, lo_tx_step=.5),
     "第 3 组收端本振 225.16 GHz"),
    (dict(lo_tx_scan=True, lo_tx_start=194, lo_tx_stop=196, lo_tx_step=1),
     "第 1 组发端本振 194 GHz"),
])
def test_build_lo_pairs_reports_first_out_of_range_point(lo_spec, change, message):
    with pytest.raises(ValueError, match=message):
        E.build_lo_pairs(dict(lo_spec, **change))


@pytest.mark.parametrize("change", [
    dict(lo_tx_fixed=float("nan")), dict(lo_tx_scan=True, lo_tx_start=float("inf")),
    dict(lo_tx_scan=True, lo_tx_stop=None), dict(lo_tx_scan=True, lo_tx_step="bad"),
    dict(lo_offset_mhz=float("nan")), dict(lo_offset_max_mhz=float("inf")),
    dict(lo_fmin=float("nan")), dict(lo_fmax=float("inf")), dict(sa_span_mhz=None),
])
def test_build_lo_pairs_rejects_nonfinite_settings(lo_spec, change):
    with pytest.raises(ValueError, match="有限数值"):
        E.build_lo_pairs(dict(lo_spec, **change))


@pytest.mark.parametrize("change,message", [
    (dict(lo_fmin=226), "下限不能大于上限"),
    (dict(lo_offset_max_mhz=0), "必须大于 0"),
    (dict(sa_span_mhz=0), "必须大于 0"),
])
def test_build_lo_pairs_rejects_invalid_limits(lo_spec, change, message):
    with pytest.raises(ValueError, match=message):
        E.build_lo_pairs(dict(lo_spec, **change))


@pytest.mark.parametrize("offset", [.16, -.16])
def test_cal_pairs_uses_offset_even_with_conflicting_test_pairs(offset):
    cfg = dict(zif_pairs=[(200, 199.7), (216, 215.8)], zif_offset_ghz=offset)
    pairs = E.cal_pairs([200, 216, 205], cfg)
    assert pairs == [(200.0, 200.0 + offset), (216.0, 216.0 + offset),
                     (205.0, 205.0 + offset)]
    assert all(195 <= frequency <= 225 for pair in pairs for frequency in pair)


def test_cal_pairs_preserves_explicit_pairs():
    assert E.cal_pairs([(200, 199.84), [216, 216.32]], dict(zif_offset_ghz=.16)) == [
        (200.0, 199.84), (216.0, 216.32)]
    assert E.cal_pairs([200], {}) == [(200.0, 200.0)]
    assert E.cal_pairs([], {}) == []


def test_cal_pairs_accepts_point_count_list_syntax():
    frequencies = E.parse_list("195~220/6")
    pairs = E.cal_pairs(frequencies, dict(zif_pairs=[(200, 199.84)], zif_offset_ghz=.16))
    assert [tx for tx, _rx in pairs] == [195, 200, 205, 210, 215, 220]
    assert [rx for _tx, rx in pairs] == pytest.approx([195.16, 200.16, 205.16, 210.16, 215.16, 220.16])


@pytest.mark.parametrize("target,tx_power,rx_power", [
    ("BOTH", -8, -10), ("TX_ONLY", -8, -5), ("RX_ONLY", -5, -10),
])
def test_merge_drive_rows_resolves_rx_overlap(target, tx_power, rx_power):
    old_rows = [(200, -5, 200, -5)]
    new_rows = [(199.84, -8, 200, -10)]
    before = copy.deepcopy((old_rows, new_rows))
    merged = E.merge_drive_rows(old_rows, new_rows, target)
    table = E.DriveTable(merged)
    assert table.tx_power(199.84) == tx_power
    assert table.tx_power(200) == -5
    assert table.rx_power(200) == rx_power
    assert (old_rows, new_rows) == before
    assert E.merge_drive_rows(merged, new_rows, target) == merged


@pytest.mark.parametrize("target", ["BOTH", "TX_ONLY", "RX_ONLY"])
def test_merge_drive_rows_preserves_unoptimized_axis_samples(target):
    old_rows = [(200, -5, 200.16, -6), (210, -4, 210.16, -7)]
    new_rows = [(205, -8, 205.16, -10)]
    merged = E.merge_drive_rows(old_rows, new_rows, target)
    tx_points = {(row[0], row[1]) for row in merged}
    rx_points = {(row[2], row[3]) for row in merged}
    assert tx_points == ({(200, -5), (205, -8), (210, -4)} if target != "RX_ONLY"
                         else {(200, -5), (210, -4)})
    assert rx_points == ({(200.16, -6), (205.16, -10), (210.16, -7)} if target != "TX_ONLY"
                         else {(200.16, -6), (210.16, -7)})
    table = E.DriveTable(merged)
    assert table.tx_power(205) == (-8 if target != "RX_ONLY" else -4.5)
    assert table.rx_power(205.16) == (-10 if target != "TX_ONLY" else -6.5)


@pytest.mark.parametrize("target", ["BOTH", "TX_ONLY", "RX_ONLY"])
def test_merge_drive_rows_replaces_overlaps_within_tolerance(target):
    old_rows = [(200, -5, 201, -6), (210, -4, 211, -7)]
    new_rows = [(200.0000005, -8, 201.0000005, -10)]
    merged = E.merge_drive_rows(old_rows, new_rows, target)
    table = E.DriveTable(merged)
    assert table.tx_power(200.0000005) == (-8 if target != "RX_ONLY" else pytest.approx(-5))
    assert table.rx_power(201.0000005) == (-10 if target != "TX_ONLY" else pytest.approx(-6))
    assert len({row[0] for row in merged}) == 2
    assert len({row[2] for row in merged}) == 2
    assert (200 in table.f_tx) == (target == "RX_ONLY")
    assert (201 in table.f_rx) == (target == "TX_ONLY")


def test_merge_drive_rows_keeps_distinct_fine_frequency_samples():
    old_rows = [(200, -5, 201, -6)]
    new_rows = [(200.0001, -8, 201.0001, -10)]
    merged = E.merge_drive_rows(old_rows, new_rows, "BOTH")
    assert len(merged) == 2
    table = E.DriveTable(merged)
    assert table.tx_power(200) == -5 and table.tx_power(200.0001) == -8
    assert table.rx_power(201) == -6 and table.rx_power(201.0001) == -10


def test_merge_drive_rows_keeps_latest_value_per_frequency():
    old_rows = [(200, -4, 201, -5), (200, -5, 201, -6)]
    new_rows = [(200, -8, 201, -10), (200, -9, 201, -11)]
    merged = E.merge_drive_rows(old_rows, new_rows, "BOTH")
    assert merged == [(200, -9, 201, -11)]
    assert E.merge_drive_rows(old_rows, [], "BOTH") == [(200, -5, 201, -6)]


def test_merge_drive_rows_keeps_distinct_new_samples_within_tolerance():
    old_rows = [(200, -5, 201, -6)]
    new_rows = [(200.0000002, -8, 201.0000002, -10),
                (200.0000005, -9, 201.0000005, -11)]
    merged = E.merge_drive_rows(old_rows, new_rows, "BOTH")
    table = E.DriveTable(merged)
    for f_tx, p_tx, f_rx, p_rx in new_rows:
        assert table.tx_power(f_tx) == p_tx
        assert table.rx_power(f_rx) == p_rx
    assert len(merged) == 2
    assert E.merge_drive_rows(merged, new_rows, "BOTH") == merged


@pytest.mark.parametrize("target,column", [("TX_ONLY", 2), ("RX_ONLY", 0)])
def test_merge_drive_rows_preserves_close_unoptimized_samples(target, column):
    old_rows = [(200, -5, 201, -6), (200.0000005, -7, 201.0000005, -8)]
    new_rows = [(205, -10, 206, -11)]
    merged = E.merge_drive_rows(old_rows, new_rows, target)
    assert {(row[column], row[column + 1]) for row in merged} == {
        (row[column], row[column + 1]) for row in old_rows}


@pytest.mark.parametrize("target", ["BOTH", "TX_ONLY", "RX_ONLY"])
def test_merge_drive_rows_handles_empty_tables(target):
    rows = [(200, -8, 200.16, -10)]
    assert E.merge_drive_rows([], rows, target) == rows
    assert E.merge_drive_rows(rows, [], target) == rows
    assert E.merge_drive_rows([], [], target) == []


@pytest.mark.parametrize("rows", [[(200, -5, 200)], [(200, -5, 200, float("nan"))],
                                  [(200, "bad", 200, -5)]])
def test_merge_drive_rows_rejects_invalid_samples(rows):
    with pytest.raises(ValueError, match="驱动表"):
        E.merge_drive_rows(rows, [], "BOTH")


def test_merge_drive_rows_rejects_invalid_target():
    with pytest.raises(ValueError, match="驱动优化对象无效"):
        E.merge_drive_rows([], [], "INVALID")


# ---- 交互、迁移、驱动表精度、历史曲线分组与端到端仿真
@pytest.mark.parametrize("acal_flist,expected", [
    ("", [200.0, 216.0]),
    ("200", [200.0]),
    ("205, 210", [205.0, 210.0]),
    ("195~220/6", [195.0, 200.0, 205.0, 210.0, 215.0, 220.0]),
])
def test_acal_flist_resolution_and_validation(window, acal_flist, expected):
    window.cfg["acal_flist"] = acal_flist
    ecfg = window._build_engine_cfg([], optimize=True)
    tx_freqs = G.cal_tx_freqs(window.cfg, ecfg["zif_pairs"])
    assert tx_freqs == expected
    assert E.cal_pairs(tx_freqs, ecfg) == [(f, pytest.approx(f + 0.16)) for f in expected]


@pytest.mark.parametrize("bad_flist", ["200/200.16", "224.9"])
def test_acal_flist_rejects_invalid_syntax_and_out_of_range(window, bad_flist):
    window.cfg["acal_flist"] = bad_flist
    with pytest.raises(ValueError):
        window._build_engine_cfg([], optimize=True)


def test_cal_only_runs_with_outside_test_list_and_point_count_syntax(window, app):
    window.lo_tx_scan.setChecked(False)
    window.lo_tx_fixed.setValue(200.0)
    window.lo_offset.setValue(160.0)
    window.cfg["acal_flist"] = "205~210/2"
    window.run_cal_only()
    finish_worker(window, app)
    assert "驱动功率优化完成" in window.status.text()
    rows = window._drive_rows(check_limits=False)
    assert any(abs(r[0] - 205.0) < 1e-6 for r in rows)
    assert any(abs(r[0] - 210.0) < 1e-6 for r in rows)
    assert any(abs(r[2] - 205.16) < 1e-6 for r in rows)
    assert any(abs(r[2] - 210.16) < 1e-6 for r in rows)


def test_gui_drive_table_and_csv_roundtrip_preserves_fine_frequency(window, tmp_path, monkeypatch):
    window.drive_tbl.setRowCount(0)
    expected = [
        [200.0, -5.0, 200.16, -6.0],
        [200.0001, -4.5, 200.1601, -5.5],
        [200.000001, -4.0, 200.160001, -5.0],
    ]
    for row in expected:
        window._add_drive_row(*row)
    assert window.drive_tbl.item(1, 0).text() == "200.0001"
    assert window.drive_tbl.item(1, 2).text() == "200.1601"
    assert window.drive_tbl.item(2, 0).text() == "200.000001"
    assert window.drive_tbl.item(2, 2).text() == "200.160001"
    csv_path = tmp_path / "fine_drive.csv"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", lambda *_args: (str(csv_path), "CSV"))
    window._save_drive_csv()
    window.drive_tbl.setRowCount(0)
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *_args: (str(csv_path), "CSV"))
    window._load_drive_csv()
    assert window._drive_rows(check_limits=False) == expected


@pytest.mark.parametrize("target,tx_p,rx_p", [
    ("BOTH", -8.0, -10.0),
    ("TX_ONLY", -8.0, -5.0),
    ("RX_ONLY", -5.0, -10.0),
])
def test_gui_on_cal_result_merges_overlapping_rx_by_target(window, target, tx_p, rx_p):
    window.drive_tbl.setRowCount(0)
    window._add_drive_row(200.0, -5.0, 200.0, -5.0)
    window.cfg["acal_target"] = target
    window._on_cal_result(199.84, -8.0, 200.0, -10.0)
    table = E.DriveTable(window._drive_rows(check_limits=False))
    assert table.tx_power(199.84) == tx_p
    assert table.tx_power(200.0) == -5.0
    assert table.rx_power(200.0) == rx_p


def test_one_click_sweep_uses_new_merged_rx_power_on_overlap(window, app):
    window.drive_tbl.setRowCount(0)
    window._add_drive_row(200.0, -10.0, 200.0, -10.0)
    window.lo_tx_scan.setChecked(False)
    window.lo_tx_fixed.setValue(199.84)
    window.lo_offset.setValue(160.0)
    window.opt_before.setChecked(True)
    window.run_one_click_test()
    finish_worker(window, app)
    assert "仿真通过" in window.status.text()
    table = E.DriveTable(window._drive_rows(check_limits=False))
    expected_rx_p = table.rx_power(200.0)
    assert expected_rx_p != -10.0
    rows = list(csv.DictReader((Path(window.out_dir) / "results.csv").open(encoding="utf-8-sig")))
    assert rows
    assert all(float(r["p_rx_dBm"]) == pytest.approx(expected_rx_p) for r in rows)


def test_migrate_legacy_single_point():
    loaded = dict(zif_list="200", zif_offset_mhz=160, acal_flist="195~220/6")
    c = dict(G.DEFAULTS)
    c.update(loaded)
    G.migrate_lo_cfg(c, loaded)
    assert c["lo_cfg_invalid"] == ""
    assert c["lo_tx_scan"] is False
    assert c["lo_tx_fixed"] == 200.0
    assert c["lo_offset_mhz"] == 160.0
    assert c["acal_flist"] == "195~220/6"
    assert "zif_list" not in c and "zif_offset_mhz" not in c and "zif_pairs" not in c


@pytest.mark.parametrize("raw_list,offset,start,stop,step", [
    ("200:2:216", 160, 200.0, 216.0, 2.0),
    ("200, 204, 208", -160, 200.0, 208.0, 4.0),
    ("200~216/5", 160, 200.0, 216.0, 4.0),
])
def test_migrate_legacy_equal_step(raw_list, offset, start, stop, step):
    loaded = dict(zif_list=raw_list, zif_offset_mhz=offset, acal_flist="200/200.16")
    c = dict(G.DEFAULTS)
    c.update(loaded)
    G.migrate_lo_cfg(c, loaded)
    assert c["lo_cfg_invalid"] == ""
    assert c["lo_tx_scan"] is True
    assert (c["lo_tx_start"], c["lo_tx_stop"], c["lo_tx_step"]) == (start, stop, step)
    assert c["lo_offset_mhz"] == float(offset)
    assert c["acal_flist"] == "200/200.16"
    assert "zif_list" not in c and "zif_offset_mhz" not in c


@pytest.mark.parametrize("raw_list", [
    "200, 205, 216",
    "200:2:204, 210:2:214",
    "216, 200",
    "bad_expr",
    "",
])
def test_migrate_legacy_non_uniform_or_bad_list_fails(raw_list):
    loaded = dict(zif_list=raw_list, zif_offset_mhz=160)
    c = dict(G.DEFAULTS)
    c.update(loaded)
    G.migrate_lo_cfg(c, loaded)
    assert c["lo_cfg_invalid"]
    assert raw_list in c["lo_cfg_invalid"]
    assert c["zif_list"] == raw_list
    assert c["zif_offset_mhz"] == 160


@pytest.mark.parametrize("bad_offset", [0, 1.0, -1.0, 600.0, -600.0])
def test_migrate_legacy_invalid_offset_fails(bad_offset):
    loaded = dict(zif_list="200:2:216", zif_offset_mhz=bad_offset)
    c = dict(G.DEFAULTS)
    c.update(loaded)
    G.migrate_lo_cfg(c, loaded)
    assert c["lo_cfg_invalid"]
    assert "200:2:216" in c["lo_cfg_invalid"]
    assert c["zif_list"] == "200:2:216"
    assert c["zif_offset_mhz"] == bad_offset


def test_migrate_unreleased_zif_pairs_fails():
    loaded = dict(zif_pairs="200/200.16, 216/215.84")
    c = dict(G.DEFAULTS)
    c.update(loaded)
    G.migrate_lo_cfg(c, loaded)
    assert c["lo_cfg_invalid"]
    assert "200/200.16, 216/215.84" in c["lo_cfg_invalid"]
    assert c["zif_pairs"] == "200/200.16, 216/215.84"


@pytest.mark.parametrize("legacy_payload,legacy_key,expected_fragment", [
    (dict(zif_pairs="200/200.16, 216/215.84"), "zif_pairs", "200/200.16, 216/215.84"),
    (dict(zif_list="200, 205, 216", zif_offset_mhz=160), "zif_list", "200, 205, 216"),
])
def test_failed_migration_persists_across_restart_and_recovers_after_valid_save(
    app, tmp_path, monkeypatch, legacy_payload, legacy_key, expected_fragment
):
    cfg_file = tmp_path / "config.json"
    runs_dir = tmp_path / "runs"
    base_payload = dict(
        simulate=True, out_root=str(runs_dir), if_expr="0.16,2", zif_measure_mode="HIGH",
        p_if=-20.0, acal_flist="", acal_fif=2.0, acal_plo=-8.0, acal_phi=-5.0,
        acal_floor=-11.0, acal_coarse=3.0, acal_fine=1.0, acal_margin=0.0, acal_iters=1,
        settle_lo=0.0, settle_if=0.0,
    )
    base_payload.update(legacy_payload)
    cfg_file.write_text(json.dumps(base_payload, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(G, "CFG_FILE", str(cfg_file))
    warnings = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda _p, _t, m, *_a: warnings.append(m) or QtWidgets.QMessageBox.Ok)
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *_a, **_k: QtWidgets.QMessageBox.Ok)
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical", lambda *_a, **_k: QtWidgets.QMessageBox.Ok)
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *_a, **_k: QtWidgets.QMessageBox.Ok)

    def make_window():
        w = G.LiteMainWindow()
        orig = w._make_engine
        def fast():
            eng = orig()
            if eng:
                eng._wait = lambda _s: eng._check()
                for s in w.inst[:3]:
                    s.ppm = 0
            return eng
        monkeypatch.setattr(w, "_make_engine", fast)
        return w

    # 第 1 次启动：迁移失败，拒绝运行，关闭时保留旧字段与 lo_cfg_invalid
    w1 = make_window()
    try:
        assert expected_fragment in w1.cfg["lo_cfg_invalid"]
        assert expected_fragment in w1.lo_count_lbl.text()
        assert "#c62828" in w1.lo_count_lbl.styleSheet()
        w1.run_one_click_test()
        w1.run_cal_only()
        assert w1.worker is None and w1.inst is None
        assert len(warnings) == 2
        w1.close()
    finally:
        w1.deleteLater()
        app.processEvents()

    saved1 = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert expected_fragment in saved1["lo_cfg_invalid"]
    assert saved1[legacy_key] == legacy_payload[legacy_key]

    # 第 2 次启动：仍拒绝运行；不改本振仅保存设置弹窗不清除；改成无效值保存也不清除；改成有效值保存后清除
    w2 = make_window()
    try:
        warnings.clear()
        w2.run_one_click_test()
        w2.run_cal_only()
        assert w2.worker is None and w2.inst is None
        assert len(warnings) == 2

        orig_dialog = G.SettingsDialog
        def accept_settings_only(parent, cfg, log_fn):
            dlg = orig_dialog(parent, cfg, log_fn)
            monkeypatch.setattr(dlg, "exec", lambda: (dlg._save_and_accept(), dlg.result())[1])
            return dlg
        monkeypatch.setattr(G, "SettingsDialog", accept_settings_only)
        w2.open_settings()
        monkeypatch.setattr(G, "SettingsDialog", orig_dialog)
        saved_after_settings = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert expected_fragment in saved_after_settings["lo_cfg_invalid"]
        assert saved_after_settings[legacy_key] == legacy_payload[legacy_key]

        w2.lo_offset.setValue(0.0)
        w2.save_cfg()
        saved_bad = json.loads(cfg_file.read_text(encoding="utf-8"))
        assert saved_bad["lo_cfg_invalid"]
        assert legacy_key in saved_bad

        w2.lo_tx_scan.setChecked(False)
        w2.lo_tx_fixed.setValue(202.0)
        w2.lo_offset.setValue(160.0)
        w2.save_cfg()
        assert w2.cfg["lo_cfg_invalid"] == ""
        w2.close()
    finally:
        w2.deleteLater()
        app.processEvents()

    saved2 = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert saved2["lo_cfg_invalid"] == ""
    assert "zif_pairs" not in saved2 and "zif_list" not in saved2 and "zif_offset_mhz" not in saved2

    # 第 3 次启动：一键测试和单独优化均可正常运行
    w3 = make_window()
    try:
        assert w3.cfg["lo_cfg_invalid"] == ""
        assert w3.lo_tx_fixed.value() == 202.0
        w3.run_cal_only()
        finish_worker(w3, app)
        assert "驱动功率优化完成" in w3.status.text()
        w3.opt_before.setChecked(False)
        w3.run_one_click_test()
        finish_worker(w3, app)
        assert "仿真通过" in w3.status.text()
        w3.close()
    finally:
        w3.deleteLater()
        app.processEvents()


@pytest.mark.parametrize("offset_mhz,mode", [
    (160.0, "SUM"),
    (-160.0, "SUM"),
    (160.0, "HIGH"),
    (-160.0, "HIGH"),
])
def test_simulation_offset_sign_and_measure_mode_end_to_end(window, app, offset_mhz, mode):
    window.cfg["zif_measure_mode"] = mode
    window.cfg["if_expr"] = "1.0, 2.0"
    window.lo_tx_scan.setChecked(False)
    window.lo_tx_fixed.setValue(205.0)
    window.lo_offset.setValue(offset_mhz)
    window.opt_before.setChecked(False)
    window.run_one_click_test()
    finish_worker(window, app)
    assert "仿真通过" in window.status.text()

    expected_rx = round(205.0 + offset_mhz / 1000.0, 9)
    rows = list(csv.DictReader((Path(window.out_dir) / "results.csv").open(encoding="utf-8-sig")))
    assert rows
    assert all(float(r["f_tx_GHz"]) == pytest.approx(205.0) for r in rows)
    assert all(float(r["f_rx_GHz"]) == pytest.approx(expected_rx) for r in rows)
    if mode == "HIGH":
        expected_sb = "ZIF_LSB" if offset_mhz > 0 else "ZIF_USB"
        assert {r["sideband"] for r in rows} == {expected_sb}
        assert all(float(r["f_out_exp_GHz"]) == pytest.approx(float(r["f_if_GHz"]) + 0.16) for r in rows)
    else:
        assert {r["sideband"] for r in rows} == {"ZIF_USB", "ZIF_LSB", "ZIF_SUM"}
        for r in rows:
            f_if = float(r["f_if_GHz"])
            if r["sideband"] == "ZIF_USB":
                assert float(r["f_out_exp_GHz"]) == pytest.approx(abs(f_if - offset_mhz / 1000.0))
            elif r["sideband"] == "ZIF_LSB":
                assert float(r["f_out_exp_GHz"]) == pytest.approx(abs(f_if + offset_mhz / 1000.0))

    ledger_rows = list(csv.DictReader(Path(window._batch_csv_path()).open(encoding="utf-8-sig")))
    expected_method = "高输出单音背靠背" if mode == "HIGH" else "双音功率和背靠背"
    assert ledger_rows[-1]["measurement_method"] == expected_method

    cfg_snap = json.loads((Path(window.out_dir) / "config.json").read_text(encoding="utf-8"))
    run_snap = json.loads((Path(window.out_dir) / "run_snapshot.json").read_text(encoding="utf-8"))
    assert cfg_snap["zif_pairs"] == [[205.0, expected_rx]]
    assert run_snap["configuration"]["zif_pairs"] == [[205.0, expected_rx]]
    persisted = json.loads(Path(G.CFG_FILE).read_text(encoding="utf-8"))
    assert "zif_pairs" not in persisted


def test_main_window_lo_edit_runs_directly_without_opening_settings(window, app):
    window.lo_tx_scan.setChecked(True)
    window.lo_tx_start.setValue(201.0)
    window.lo_tx_stop.setValue(203.0)
    window.lo_tx_step.setValue(1.0)
    window.lo_offset.setValue(-120.0)
    window.opt_before.setChecked(False)
    window.run_one_click_test()
    finish_worker(window, app)
    assert "仿真通过" in window.status.text()

    expected_pairs = [[201.0, 200.88], [202.0, 201.88], [203.0, 202.88]]
    cfg_snap = json.loads((Path(window.out_dir) / "config.json").read_text(encoding="utf-8"))
    assert cfg_snap["zif_pairs"] == expected_pairs
    rows = list(csv.DictReader((Path(window.out_dir) / "results.csv").open(encoding="utf-8-sig")))
    seen_pairs = sorted({(round(float(r["f_tx_GHz"]), 9), round(float(r["f_rx_GHz"]), 9)) for r in rows})
    assert seen_pairs == [(201.0, 200.88), (202.0, 201.88), (203.0, 202.88)]


def test_history_csv_splits_same_tx_different_rx_into_separate_curves(window, tmp_path, monkeypatch):
    csv_path = tmp_path / "hist.csv"
    csv_path.write_text(
        "path,f_tx_GHz,f_rx_GHz,f_if_GHz,sideband,gain_dB,conv_loss_dB,flags\n"
        "I-I,200,200.16,1,ZIF_SUM,-20,20,\n"
        "I-I,200,200.16,2,ZIF_SUM,-21,21,\n"
        "I-I,200,199.84,1,ZIF_SUM,-22,22,\n"
        "I-I,200,199.84,2,ZIF_SUM,-23,23,\n",
        encoding="utf-8-sig",
    )
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *_a: (str(csv_path), "CSV"))
    window._load_results_csv()
    assert ("I-I", 200.0, 200.16, "ZIF_SUM") in window.curves
    assert ("I-I", 200.0, 199.84, "ZIF_SUM") in window.curves
    assert window.curve_data[("I-I", 200.0, 200.16, "ZIF_SUM")] == ([1.0, 2.0], [20.0, 21.0])
    assert window.curve_data[("I-I", 200.0, 199.84, "ZIF_SUM")] == ([1.0, 2.0], [22.0, 23.0])


def test_legacy_history_csv_without_rx_column_loads_cleanly(window, tmp_path, monkeypatch):
    csv_path = tmp_path / "legacy_hist.csv"
    csv_path.write_text(
        "path,f_tx_GHz,f_if_GHz,sideband,gain_dB,conv_loss_dB,flags\n"
        "I-I,200,1,ZIF_SUM,-20,20,\n"
        "I-I,200,2,ZIF_SUM,-21,21,\n",
        encoding="utf-8-sig",
    )
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *_a: (str(csv_path), "CSV"))
    window._load_results_csv()
    assert len(window.all_rows) == 2
    assert ("I-I", 200.0, "ZIF_SUM") in window.curves
    assert window.curve_data[("I-I", 200.0, "ZIF_SUM")] == ([1.0, 2.0], [20.0, 21.0])


def test_headless_lo_widgets_toggle_labels_running_and_persistence(app, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.setattr(G, "CFG_FILE", str(cfg_file))
    monkeypatch.setattr(G, "LEGACY_CFG", str(tmp_path / "legacy.json"))
    monkeypatch.setitem(G.DEFAULTS, "zif_measure_mode", "SUM")
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(QtWidgets.QMessageBox, name, lambda *_a, **_k: QtWidgets.QMessageBox.Ok)

    w1 = G.LiteMainWindow()
    try:
        assert w1.lo_tx_scan.isChecked() is False
        assert w1.lo_tx_stack.currentIndex() == 0
        assert w1.lo_rx_lbl.text() == "收端 200.16 GHz"
        assert w1.lo_side_lbl.text() == "两边带功率求和（f_IF ± |Δ|）"
        assert w1.lo_count_lbl.text() == "本振 1 组，频差 +160 MHz"

        w1.lo_tx_scan.setChecked(True)
        assert w1.lo_tx_stack.currentIndex() == 1
        assert w1.lo_rx_lbl.text() == "收端 200.16～216.16 GHz"
        assert w1.lo_count_lbl.text() == "本振 17 组，频差 +160 MHz"

        w1.lo_offset.setValue(-160.0)
        assert w1.lo_rx_lbl.text() == "收端 199.84～215.84 GHz"
        assert w1.lo_count_lbl.text() == "本振 17 组，频差 -160 MHz"
        assert w1.lo_side_lbl.text() == "两边带功率求和（f_IF ± |Δ|）"

        # 通过设置弹窗切换为 HIGH 并修改最大频差
        orig_dialog = G.SettingsDialog
        def auto_accept_dialog(parent, cfg, log_fn):
            dlg = orig_dialog(parent, cfg, log_fn)
            assert not hasattr(dlg, "zif_pairs")
            assert hasattr(dlg, "lo_offset_max")
            dlg.zif_measure_mode.setCurrentIndex(1)  # HIGH
            dlg.lo_offset_max.setValue(300.0)
            monkeypatch.setattr(dlg, "exec", lambda: (dlg._save_and_accept(), dlg.result())[1])
            return dlg
        monkeypatch.setattr(G, "SettingsDialog", auto_accept_dialog)
        w1.open_settings()
        assert w1.cfg["zif_measure_mode"] == "HIGH"
        assert w1.cfg["lo_offset_max_mhz"] == 300.0
        assert w1.lo_side_lbl.text() == "读发端上边带（f_IF + |Δ|）"

        w1.lo_offset.setValue(160.0)
        assert w1.lo_side_lbl.text() == "读发端下边带（f_IF + |Δ|）"

        w1.lo_offset.setValue(350.0)
        assert "最大频差" in w1.lo_count_lbl.text()
        assert "#c62828" in w1.lo_count_lbl.styleSheet()

        # 运行期间禁用全部本振控件
        lo_widgets = [w1.lo_tx_scan, w1.lo_tx_fixed, w1.lo_tx_start,
                      w1.lo_tx_stop, w1.lo_tx_step, w1.lo_offset]
        w1._set_running(True)
        assert all(not ctrl.isEnabled() for ctrl in lo_widgets)
        w1._set_running(False)
        assert all(ctrl.isEnabled() for ctrl in lo_widgets)

        # 保存再载入后界面状态一致
        w1.lo_tx_start.setValue(201.5)
        w1.lo_tx_stop.setValue(211.5)
        w1.lo_tx_step.setValue(2.5)
        w1.lo_offset.setValue(-125.0)
        w1.save_cfg()
        w1.close()
    finally:
        w1.deleteLater()
        app.processEvents()

    w2 = G.LiteMainWindow()
    try:
        assert w2.lo_tx_scan.isChecked() is True
        assert w2.lo_tx_stack.currentIndex() == 1
        assert w2.lo_tx_start.value() == 201.5
        assert w2.lo_tx_stop.value() == 211.5
        assert w2.lo_tx_step.value() == 2.5
        assert w2.lo_offset.value() == -125.0
        assert w2.cfg["lo_offset_max_mhz"] == 300.0
        assert w2.lo_rx_lbl.text() == "收端 201.375～211.375 GHz"
        assert w2.lo_side_lbl.text() == "读发端上边带（f_IF + |Δ|）"
        assert w2.lo_count_lbl.text() == "本振 5 组，频差 -125 MHz"
        w2.close()
    finally:
        w2.deleteLater()
        app.processEvents()
