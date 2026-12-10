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
    cfg.update(simulate=True, out_root=str(tmp_path / "runs"), zif_list="200,216", if_expr="0.16,2",
               zif_offset_mhz=160, zif_measure_mode="HIGH", p_if=-20,
               acal_flist="200,216", acal_fif=2.0, acal_plo=-8, acal_phi=-5,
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
    assert len(rows) == old_count + 1
    assert any(row == [195, 10, 195, 10] for row in rows)
    for frequency in (200, 216):
        row = next(row for row in rows if row[0] == frequency)
        assert row[2] == pytest.approx(frequency + .16) and row[1] <= 3 and row[3] <= 3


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
    with pytest.raises(RuntimeError, match="不完整"):
        window.engine.auto_drive_cal(cfg, [200, 216], 2, cal_config())
    after = window._drive_rows(check_limits=False)
    assert all(row in after for row in before if row[0] != 200)
    assert len(after) == len(before)
    assert next(row for row in after if row[0] == 200)[2] == pytest.approx(200.16)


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
    assert math.isnan(window.curve_data[("I-I", 200.0, "ZIF_LSB")][1][0])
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
    assert not settings.measure_2xlo_leakage.isChecked()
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
