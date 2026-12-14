import csv
import json
import math
from pathlib import Path

import pytest

import engine as legacy
from instruments import SimBench, SimSA, SimSG
from mixer_bench.core.runner import RunControl
from mixer_bench.instruments.bench import Bench
from mixer_bench.test_types import TEST_TYPES


class FixedSpectrum:
    def __init__(self, values):
        self.values = dict(values)
        self.last_center_ghz = 1
        self.last_span_hz = 2e6
        self.last_rbw_hz = 10e3
        self.idn = "FIXED,SA,TEST,1"

    def configure(self, *args, **kwargs):
        pass

    def measure(self, frequency, span_hz, rbw_hz, peak_mode="PEAK", vbw_hz=None):
        self.last_center_ghz = frequency
        self.last_span_hz = span_hz
        self.last_rbw_hz = rbw_hz
        return frequency, self.values.get(round(frequency, 6), -60.0)


class CallbackRecorder:
    def __init__(self, stop_after=None):
        self.rows = []
        self.progress_events = []
        self.curves = []
        self.stop_after = stop_after
        self.control = None

    def log(self, text):
        pass

    def progress(self, done, total, text):
        self.progress_events.append((done, total, text))
        if self.stop_after and done >= self.stop_after:
            self.control.stop()

    def row(self, kind, row):
        self.rows.append((kind, dict(row)))

    def ask(self, text):
        return True

    def curve_done(self, kind, info):
        self.curves.append((kind, info))


def make_simulated_bench():
    model = SimBench()
    tx = SimSG(model, "tx", "TX", "sim-tx", 16, 3, log=lambda _text: None)
    rx = SimSG(model, "rx", "RX", "sim-rx", 16, 3, log=lambda _text: None)
    ifs = SimSG(model, "if", "IF", "sim-if", 1, -7, log=lambda _text: None)
    for source in (tx, rx, ifs):
        source.ppm = 0
    sa = SimSA(model, "sim-sa", log=lambda _text: None)
    bench = Bench({
        "simulate": True, "tx_ip": "sim-tx", "rx_ip": "sim-rx",
        "if_ip": "sim-if", "sa_ip": "sim-sa",
    }, log=lambda _text: None)
    bench.tx, bench.rx, bench.ifs, bench.sa, bench.model = tx, rx, ifs, sa, model
    return bench


def common_config(tmp_path, **overrides):
    common = {
        "simulate": True,
        "dut_id": "TEST_DUT",
        "out_root": str(tmp_path / "runs"),
        "lo_fmin": 195.0, "lo_fmax": 225.0,
        "sa_fmin": 0.01, "sa_fmax": 50.0,
        "sa_span_mhz": 2.0, "sa_rbw_khz": 10.0, "sa_vbw_khz": 10.0,
        "sa_ref": 0.0, "sa_atten": 10, "sa_preamp": "OFF",
        "sa_avg": 1, "sa_peak_mode": "PEAK", "noise_thr": -85,
        "settle_lo": 0, "settle_if": 0, "prompt_path": False,
        "rf_off_end": True, "tx_pmax": 3.0, "rx_pmax": 3.0, "if_pmax": -7.0,
        "tx_pow_offset": 0.0, "rx_pow_offset": 0.0, "if_pow_offset": 0.0,
        "drive_rows": [],
    }
    common.update(overrides)
    return common


def run_type(key, bench, params, common, callback=None):
    control = RunControl()
    if callback is not None:
        callback.control = control
    return TEST_TYPES[key].run(bench, params, common, control, callback)


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as stream:
        return list(csv.DictReader(stream))


def test_all_test_types_run_offline_and_create_expected_files(tmp_path):
    zif = run_type(
        "zif_b2b", make_simulated_bench(),
        {"lo_tx_scan": False, "lo_tx_fixed": 200, "lo_offset_mhz": 160,
         "lo_offset_max_mhz": 500, "paths": ["I-I", "Q-Q"], "if_expr": "2",
         "p_if": -20, "zif_measure_mode": "HIGH", "measure_2xlo_leakage": True,
         "enable_limit": False, "max_loss_limit": 35},
        common_config(tmp_path),
    )
    assert zif.status == "completed"
    assert {"results.csv", "leakage.csv", "iq_balance.csv", "summary.json", "run.log"} <= set(zif.files)
    result_rows = read_csv(zif.files["results.csv"])
    assert len(result_rows) == 2
    assert all(row["measurement_method"] == "HIGH_SINGLE_TONE" for row in result_rows)

    het = run_type(
        "het_b2b", make_simulated_bench(),
        {"lo_tx_fixed": 200, "lo_delta_ghz": 15, "min_delta_ghz": 0.1,
         "paths": ["I-I"], "if_expr": "1,2", "p_if": -20, "sideband": "BOTH",
         "judge_sideband": "USB", "measure_lo_leakage": False,
         "enable_limit": False, "max_loss_limit": 35},
        common_config(tmp_path),
    )
    assert het.status == "completed"
    assert {"results.csv", "curve_stats.csv", "summary.json"} <= set(het.files)
    assert len(read_csv(het.files["results.csv"])) == 4
    assert len(read_csv(het.files["curve_stats.csv"])) == 2

    power = run_type(
        "if_power_sweep", make_simulated_bench(),
        {"lo_mode": "ZIF", "f_tx": 200, "lo_offset_mhz": 160,
         "sideband": "AUTO", "if_expr": "2", "p_start": -30,
         "p_stop": -27, "p_step": 1, "paths": ["I-I"]},
        common_config(tmp_path),
    )
    assert power.status == "completed"
    assert {"power_sweep.csv", "p1db_summary.csv", "summary.json"} <= set(power.files)
    power_rows = read_csv(power.files["power_sweep.csv"])
    assert len(power_rows) == 4
    assert {"p_in_dut_dBm", "p_out_dut_dBm", "device_input_dBm", "device_output_dBm"} <= set(power_rows[0])
    p1db_rows = read_csv(power.files["p1db_summary.csv"])
    assert {"g0_dB", "ip1db_dut_dBm", "op1db_dut_dBm", "ip1db_sg_display_dBm"} <= set(p1db_rows[0])

    drive = run_type(
        "lo_drive_sweep", make_simulated_bench(),
        {"lo_mode": "ZIF", "tx_expr": "200", "lo_offset_mhz": 160,
         "sideband": "AUTO", "sweep_target": "TX_LO", "p_start": -8,
         "p_stop": -6, "p_step": 1, "p_other_dbm": -5,
         "f_if": 2, "p_if": -20, "paths": ["I-I"]},
        common_config(tmp_path),
    )
    assert drive.status == "completed"
    assert {"lo_drive_sweep.csv", "summary.json"} <= set(drive.files)
    assert len(read_csv(drive.files["lo_drive_sweep.csv"])) == 3


def test_run_control_stops_and_keeps_partial_power_rows(tmp_path):
    recorder = CallbackRecorder(stop_after=2)
    bench = make_simulated_bench()
    result = run_type(
        "if_power_sweep", bench,
        {"lo_mode": "ZIF", "f_tx": 200, "lo_offset_mhz": 160,
         "sideband": "AUTO", "if_expr": "2", "p_start": -30,
         "p_stop": -25, "p_step": 1, "paths": ["I-I"]},
        common_config(tmp_path),
        recorder,
    )
    assert result.status == "stopped"
    assert len(read_csv(result.files["power_sweep.csv"])) == 2
    assert all(not source.rf_on for source in (bench.tx, bench.rx, bench.ifs))


def test_power_sweep_runs_each_requested_if_frequency(tmp_path):
    result = run_type(
        "if_power_sweep", make_simulated_bench(),
        {"lo_mode": "ZIF", "f_tx": 200, "lo_offset_mhz": 160,
         "sideband": "AUTO", "if_expr": "1,2", "p_start": -30,
         "p_stop": -29, "p_step": 1, "paths": ["I-I"]},
        common_config(tmp_path),
    )
    assert result.status == "completed"
    rows = read_csv(result.files["power_sweep.csv"])
    assert len(rows) == 4
    assert {row["f_if_GHz"] for row in rows} == {"1.0", "2.0"}
    assert len(read_csv(result.files["p1db_summary.csv"])) == 2


def test_back_to_back_limit_and_sideband_mismatch_are_checked(tmp_path):
    params = {
        "lo_tx_fixed": 200, "lo_delta_ghz": 15, "min_delta_ghz": 0.1,
        "paths": ["I-I"], "if_expr": "2", "p_if": -20,
        "sideband": "USB", "judge_sideband": "LSB",
    }
    checked = TEST_TYPES["het_b2b"].check(params, common_config(tmp_path))
    assert checked.errors and "判定边带" in checked.errors[0]

    run_params = {
        "lo_tx_fixed": 200, "lo_offset_mhz": 160, "lo_offset_max_mhz": 500,
        "paths": ["I-I"], "if_expr": "2", "p_if": -20, "zif_measure_mode": "HIGH",
        "measure_2xlo_leakage": False, "enable_limit": True, "max_loss_limit": 0.5,
    }
    result = run_type("zif_b2b", make_simulated_bench(), run_params, common_config(tmp_path))
    assert result.status == "completed"
    assert result.summary["verdict"] == "仿真超限"


def test_power_sweep_rejects_any_point_that_would_be_clamped(tmp_path):
    params = {
        "lo_mode": "ZIF", "f_tx": 200, "lo_offset_mhz": 160,
        "sideband": "AUTO", "if_expr": "2", "p_start": -10,
        "p_stop": -5, "p_step": 1, "paths": ["I-I"],
    }
    check = TEST_TYPES["if_power_sweep"].check(
        params, common_config(tmp_path, if_pmax=-7, if_pow_offset=-2)
    )
    assert check.errors and "钳位" in check.errors[0]

    result = run_type(
        "if_power_sweep", make_simulated_bench(), params,
        common_config(tmp_path, if_pmax=-7, if_pow_offset=-2),
    )
    assert result.status == "error"
    assert "钳位" in result.error


def test_loss_outside_coverage_is_blank_then_recalculates(tmp_path):
    loss_in = tmp_path / "li.csv"
    loss_out = tmp_path / "lo.csv"
    loss_in.write_text("1,1\n3,1\n", encoding="utf-8")
    loss_out.write_text("3,2\n4,2\n", encoding="utf-8")
    params = {
        "lo_tx_fixed": 200, "lo_offset_mhz": 160, "lo_offset_max_mhz": 500,
        "paths": ["I-I"], "if_expr": "2,5", "p_if": -20, "zif_measure_mode": "HIGH",
        "measure_2xlo_leakage": False, "enable_limit": False, "max_loss_limit": 35,
    }
    common = common_config(tmp_path, loss_in_file=str(loss_in), loss_out_file=str(loss_out))
    checked = TEST_TYPES["zif_b2b"].check(params, common)
    assert not checked.errors
    assert checked.warnings and "照常测试" in checked.warnings[0]
    result = run_type("zif_b2b", make_simulated_bench(), params, common)
    rows = read_csv(result.files["results.csv"])
    missing = [row for row in rows if row["f_if_GHz"] == "5.0"]
    assert missing
    assert all(row["loss_in_dB"] == "" and row["loss_out_dB"] == "" for row in missing)
    assert all("LOSS_OUT_OF_RANGE" in row["flags"] for row in missing)
    recalculated = Path(__import__("mixer_bench.core.results", fromlist=["recalc_losses"]).recalc_losses(
        result.out_dir, loss_in, loss_out
    ))
    assert recalculated.name == "results_recalc.csv"


@pytest.mark.parametrize("mode", ["HIGH", "SUM"])
@pytest.mark.parametrize("offset_mhz", [160.0, -160.0])
def test_fixed_reading_zero_if_legacy_result_rows_match_without_time(tmp_path, mode, offset_mhz):
    old_bench = make_simulated_bench()
    new_bench = make_simulated_bench()
    for bench in (old_bench, new_bench):
        bench.ifs.pow_offset = 1.0
        bench.tx.pow_offset = 0.5
        bench.rx.pow_offset = -0.5
    values = {1.84: -45.25, 2.16: -46.25, 2.84: -43.5, 3.16: -44.5, 0.16: -60.0}
    old_bench.sa = FixedSpectrum(values)
    new_bench.sa = FixedSpectrum(values)
    old_engine = legacy.TestEngine(
        old_bench.tx, old_bench.rx, old_bench.ifs, old_bench.sa,
        bench=old_bench.model, log=lambda _text: None,
    )
    old_engine._wait = lambda _seconds: old_engine._check()
    old_cfg = {
        "do_zif": True, "do_het": False, "do_lo_sweep": False, "use_queue": False,
        "zif_list": [200.0], "zif_pairs": [(200.0, round(200 + offset_mhz / 1000, 9))],
        "zif_offset_ghz": offset_mhz / 1000,
        "zif_measure_mode": mode, "if_list": [2.0, 3.0], "paths": ["I-I", "I-Q", "Q-I", "Q-Q"],
        "p_if": -20.0, "sideband": "AUTO", "measure_image": False,
        "measure_2xlo_leakage": True, "lo_fmin": 195.0, "lo_fmax": 225.0,
        "sa_fmin": 0.01, "sa_fmax": 50.0, "sa_span_hz": 2e6, "sa_rbw_hz": 1e4,
        "sa_vbw_hz": 1e4, "sa_ref": 0, "sa_atten": 10, "sa_preamp": "OFF",
        "sa_avg": 1, "sa_peak_mode": "PEAK", "noise_thr": -85.0,
        "settle_lo": 0, "settle_if": 0, "rf_off_end": True, "prompt_path": False,
        "drive": legacy.FixedDrive(-5, -5),
        "loss_in": legacy.InterpTable([0.1, 10], [1, 2]),
        "loss_out": legacy.InterpTable([0.1, 10], [2, 3]),
    }
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    old_engine.run_sweep(old_cfg, old_dir)

    params = {
        "lo_tx_fixed": 200.0, "lo_offset_mhz": offset_mhz, "lo_offset_max_mhz": 500,
        "paths": ["I-I", "I-Q", "Q-I", "Q-Q"], "if_expr": "2,3", "p_if": -20.0, "zif_measure_mode": mode,
        "measure_2xlo_leakage": True, "enable_limit": False, "max_loss_limit": 35,
    }
    li, lo = tmp_path / "li.csv", tmp_path / "lo.csv"
    li.write_text("0.1,1\n10,2\n", encoding="utf-8")
    lo.write_text("0.1,2\n10,3\n", encoding="utf-8")
    new_common = common_config(tmp_path, loss_in_file=str(li), loss_out_file=str(lo), drive_rows=[
        [195, -5, 195, -5], [225, -5, 225, -5],
    ])
    new_result = run_type("zif_b2b", new_bench, params, new_common)
    assert new_result.status == "completed"
    for name in ("results.csv", "leakage.csv"):
        old_rows = read_csv(old_dir / name)
        new_rows = read_csv(new_result.files[name])
        assert [[value for key, value in row.items() if key != "time"] for row in old_rows] == [
            [value for key, value in row.items() if key != "time"] for row in new_rows
        ]


def test_backend_package_does_not_import_qt():
    import subprocess
    import sys

    code = (
        "import sys, mixer_bench; from mixer_bench.test_types import TEST_TYPES; "
        "from mixer_bench.instruments.bench import Bench; "
        "assert not any(name.startswith(('PySide', 'PyQt', 'matplotlib')) for name in sys.modules)"
    )
    subprocess.run([sys.executable, "-Xutf8", "-c", code], cwd=Path(__file__).resolve().parents[1], check=True)


@pytest.mark.parametrize("key", list(TEST_TYPES))
def test_channel_prompt_rf_off_cancel_and_early_stop(tmp_path, key):
    bench = make_simulated_bench()
    params = TEST_TYPES[key].default_params()
    if key == "zif_b2b":
        params["if_expr"] = "2"
    if key == "if_power_sweep":
        params.update(p_start=-35, p_stop=-33)
    recorder = CallbackRecorder()
    prompts = []

    def reject(text):
        prompts.append(text)
        assert all(not source.rf_on for source in (bench.tx, bench.rx, bench.ifs))
        return False

    recorder.ask = reject
    result = run_type(key, bench, params, common_config(tmp_path, prompt_path=True), recorder)
    assert result.status == "cancelled", result.error
    assert prompts and not recorder.rows
    assert all(not source.rf_on for source in (bench.tx, bench.rx, bench.ifs))
    assert result.summary["valid"] == 0
    control = RunControl()
    control.stop()
    result = TEST_TYPES[key].run(bench, params, common_config(tmp_path), control, recorder)
    assert result.status == "stopped" and not result.error


@pytest.mark.parametrize("key", list(TEST_TYPES))
def test_stopping_each_type_saves_partial_data_and_ledger_status(tmp_path, key):
    from mixer_bench.core.results import read_ledger

    bench = make_simulated_bench()
    params = TEST_TYPES[key].default_params()
    params["paths"] = ["I-I"]
    if key in ("zif_b2b", "het_b2b"):
        params["if_expr"] = "1,2,3"
    if key == "if_power_sweep":
        params.update(p_start=-35, p_stop=-32)
    recorder = CallbackRecorder(stop_after=1)
    result = run_type(key, bench, params, common_config(tmp_path), recorder)
    assert result.status == "stopped", result.error
    filename = TEST_TYPES[key].result_kind + ".csv"
    assert len(read_csv(result.files[filename])) == 1
    assert all(not source.rf_on for source in (bench.tx, bench.rx, bench.ifs))
    assert read_ledger(common_config(tmp_path)["out_root"])[-1]["status"] == "stopped"


@pytest.mark.parametrize("out_of_range", [False, True])
def test_sum_coverage_live_rows_and_recalculation(tmp_path, out_of_range):
    from mixer_bench.core.results import recalc_losses

    li, lo = tmp_path / "input.csv", tmp_path / "output.csv"
    li.write_text("0.1,1\n1,1\n", encoding="utf-8")
    lo.write_text("0.5,2\n0.7,2\n" if out_of_range else "0.3,2\n0.7,2\n", encoding="utf-8")
    params = dict(TEST_TYPES["zif_b2b"].default_params(), if_expr="0.16", paths=["I-I"],
                  lo_offset_mhz=500, zif_measure_mode="SUM")
    bench = make_simulated_bench()
    bench.sa = FixedSpectrum({0.34: -40, 0.66: -41})
    recorder = CallbackRecorder()
    result = run_type("zif_b2b", bench, params, common_config(
        tmp_path, loss_in_file=str(li), loss_out_file=str(lo)), recorder)
    assert result.status == "completed", result.error
    rows = read_csv(result.files["results.csv"])
    assert len(rows) == 3 and rows[-1]["sideband"] == "ZIF_SUM"
    live = [{key: str(value) for key, value in row.items()} for kind, row in recorder.rows if kind == "results"]
    assert live == rows
    assert ("LOSS_OUT_OF_RANGE" in rows[-1]["flags"]) is out_of_range
    assert bool(rows[-1]["gain_dB"]) is not out_of_range
    assert recorder.curves and recorder.progress_events[-1][:2] == (1, 1)
    before = Path(result.files["results.csv"]).read_bytes()
    new_lo = tmp_path / "new_output.csv"
    new_lo.write_text("0.3,2\n0.7,2\n", encoding="utf-8")
    recalculated = read_csv(recalc_losses(result.out_dir, li, new_lo))
    summed = recalculated[-1]
    expected = 10 * math.log10(10 ** (-38 / 10) + 10 ** (-39 / 10)) - (-21)
    assert float(summed["gain_dB"]) == pytest.approx(expected, abs=0.001)
    assert summed["flags"] == "" and summed["loss_out_dB"] == ""
    assert Path(result.files["results.csv"]).read_bytes() == before


def test_power_starts_at_requested_low_power_and_recalc_rebuilds_summary(tmp_path):
    from mixer_bench.core.results import recalc_losses

    bench = make_simulated_bench()
    settings = []
    original = bench.ifs.set_power

    def record(power):
        settings.append(power)
        return original(power)

    bench.ifs.set_power = record
    params = dict(TEST_TYPES["if_power_sweep"].default_params(), paths=["I-I"], p_start=-40, p_stop=-37)
    result = run_type("if_power_sweep", bench, params, common_config(tmp_path))
    assert result.status == "completed", result.error
    assert settings[0] == -40 and max(settings) == -37
    li, lo = tmp_path / "li.csv", tmp_path / "lo.csv"
    li.write_text("1,2\n3,2\n", encoding="utf-8")
    lo.write_text("1,3\n3,3\n", encoding="utf-8")
    before = Path(result.files["power_sweep.csv"]).read_bytes()
    rows = read_csv(recalc_losses(result.out_dir, li, lo))
    for row in rows:
        assert float(row["device_input_dBm"]) == pytest.approx(float(row["p_swept_actual_dBm"]) - 2)
        assert float(row["device_output_dBm"]) == pytest.approx(float(row["p_out_meas_dBm"]) + 3)
    assert (Path(result.out_dir) / "p1db_summary_recalc.csv").exists()
    assert Path(result.files["power_sweep.csv"]).read_bytes() == before


def test_lo_error_preserves_rows_and_never_changes_drive_table(tmp_path):
    import copy

    bench = make_simulated_bench()
    sa = FixedSpectrum({2.16: -40})
    measure = sa.measure
    calls = []

    def fail_third(*args, **kwargs):
        calls.append(args)
        if len(calls) == 3:
            raise RuntimeError("intentional offline capture failure")
        return measure(*args, **kwargs)

    sa.measure = fail_third
    bench.sa = sa
    drive_rows = [[195, -5, 195, -5], [225, -4, 225, -4]]
    common = common_config(tmp_path, drive_rows=drive_rows)
    before = copy.deepcopy(common)
    params = dict(TEST_TYPES["lo_drive_sweep"].default_params(), paths=["I-I"], p_other_dbm=-5)
    result = run_type("lo_drive_sweep", bench, params, common)
    assert result.status == "error" and "intentional" in result.error
    assert len(read_csv(result.files["lo_drive_sweep.csv"])) == 2
    assert result.summary["valid"] == 2
    assert common == before
    assert all(not source.rf_on for source in (bench.tx, bench.rx, bench.ifs))


@pytest.mark.parametrize("key", ["if_power_sweep", "lo_drive_sweep"])
def test_actual_source_clamp_is_checked_before_result_directory(tmp_path, key):
    bench = make_simulated_bench()
    params = TEST_TYPES[key].default_params()
    params.update(paths=["I-I"], p_start=-12, p_stop=-10)
    source = bench.ifs if key == "if_power_sweep" else bench.tx
    source.pow_offset = -20
    result = run_type(key, bench, params, common_config(tmp_path))
    assert result.status == "error" and "钳位" in result.error
    assert not result.out_dir and not (tmp_path / "runs").exists()


def test_rf_off_failure_still_creates_summary_and_keeps_connections(tmp_path):
    bench = make_simulated_bench()
    bench.all_rf_off = lambda: False
    params = dict(TEST_TYPES["zif_b2b"].default_params(), if_expr="2", paths=["I-I"])
    result = run_type("zif_b2b", bench, params, common_config(tmp_path, rf_off_end=False))
    assert result.status == "error" and "RF OFF" in result.error
    assert {"summary.json", "run.log"} <= set(result.files)
    assert not bench.close()
    assert bench.tx is not None


def test_lo_scan_count_and_successful_drive_table_preservation(tmp_path):
    import copy

    params = dict(TEST_TYPES["lo_drive_sweep"].default_params(), sweep_target="TX_THEN_RX",
                  tx_expr="200,201", p_start=-8, p_stop=-7, paths=["I-I"], p_other_dbm=-5)
    common = common_config(tmp_path, drive_rows=[[195, -5, 195, -5], [225, -5, 225, -5]])
    original = copy.deepcopy(common)
    checked = TEST_TYPES["lo_drive_sweep"].check(params, common)
    assert not checked.errors and checked.n_points == 8
    result = run_type("lo_drive_sweep", make_simulated_bench(), params, common)
    assert result.status == "completed", result.error
    assert len(read_csv(result.files["lo_drive_sweep.csv"])) == 8
    assert common == original


@pytest.mark.parametrize("sa", [{"span_mhz": "bad"}, {"avg": 1.5}, {"preamp": "bad"},
                                 {"vbw_khz": -1}, {"fmax": 100}])
def test_sa_overrides_rejected_before_creating_results(tmp_path, sa):
    params = dict(TEST_TYPES["het_b2b"].default_params(), sa=sa)
    checked = TEST_TYPES["het_b2b"].check(params, common_config(tmp_path))
    assert checked.errors
    result = run_type("het_b2b", make_simulated_bench(), params, common_config(tmp_path))
    assert result.status == "error" and not result.out_dir


def test_sa_override_span_participates_in_frequency_check(tmp_path):
    params = dict(TEST_TYPES["zif_b2b"].default_params(), if_expr="2", sa={"span_mhz": 200})
    assert TEST_TYPES["zif_b2b"].check(params, common_config(tmp_path)).errors


def test_heterodyne_judges_selected_band_and_counts_all_acquired_points(tmp_path):
    bench = make_simulated_bench()
    bench.sa = FixedSpectrum({13: -40, 17: -70})
    params = dict(TEST_TYPES["het_b2b"].default_params(), if_expr="2", paths=["I-I"],
                  sideband="BOTH", judge_sideband="USB", max_loss_limit=30)
    result = run_type("het_b2b", bench, params, common_config(tmp_path))
    assert result.status == "completed", result.error
    assert result.summary["verdict"] == "仿真通过"
    assert result.summary["planned"] == result.summary["valid"] == 2
    assert result.summary["judged_planned"] == result.summary["judged_valid"] == 1
    params["judge_sideband"] = "BOTH"
    result = run_type("het_b2b", make_simulated_bench(), params, common_config(tmp_path))
    assert result.status == "completed"


def test_power_p1db_device_plane_through_normal_entry_point(tmp_path):
    li, lo = tmp_path / "li.csv", tmp_path / "lo.csv"
    li.write_text("1,2\n3,2\n", encoding="utf-8")
    lo.write_text("1,3\n3,3\n", encoding="utf-8")
    bench = make_simulated_bench()
    bench.ifs.pow_offset = 1
    sa = FixedSpectrum({})
    gains = {-30: 10, -29: 10, -28: 10, -27: 9.5, -26: 9, -25: 8.5}

    def measure(frequency, span_hz, rbw_hz, **kwargs):
        pin = bench.ifs.actual_power(bench.ifs.p_dbm) - 2
        return frequency, pin + gains[round(bench.ifs.p_dbm)] - 3

    sa.measure = measure
    bench.sa = sa
    params = dict(TEST_TYPES["if_power_sweep"].default_params(), p_start=-30, p_stop=-25, paths=["I-I"])
    result = run_type("if_power_sweep", bench, params,
                      common_config(tmp_path, loss_in_file=str(li), loss_out_file=str(lo)))
    assert result.status == "completed", result.error
    p1db = read_csv(result.files["p1db_summary.csv"])[0]
    assert p1db["status"] == "已压缩"
    assert float(p1db["device_input_p1db_dBm"]) == -29
    assert float(p1db["device_output_p1db_dBm"]) == -20
    assert float(p1db["source_setting_p1db_dBm"]) == -26


@pytest.mark.parametrize("key", ["if_power_sweep", "lo_drive_sweep"])
def test_power_sweeps_lookup_loss_at_measured_frequency(tmp_path, key):
    li, lo = tmp_path / "li.csv", tmp_path / "lo.csv"
    li.write_text("1,1\n3,1\n", encoding="utf-8")
    lo.write_text("2.1599,2\n2.1601,2\n", encoding="utf-8")
    bench = make_simulated_bench()
    bench.sa = FixedSpectrum({})
    bench.sa.measure = lambda frequency, *args, **kwargs: (frequency + 0.0002, -40)
    params = dict(TEST_TYPES[key].default_params(), paths=["I-I"], p_start=-30, p_stop=-28)
    result = run_type(key, bench, params, common_config(
        tmp_path, loss_in_file=str(li), loss_out_file=str(lo)))
    assert result.status == "completed", result.error
    rows = read_csv(result.files[TEST_TYPES[key].result_kind + ".csv"])
    assert all(row["flags"] == "LOSS_OUT_OF_RANGE" for row in rows)
    assert all(row["loss_in_dB"] == row["loss_out_dB"] == row["conv_loss_dB"] == "" for row in rows)


def test_non_finite_lo_reading_does_not_claim_missing_loss(tmp_path):
    bench = make_simulated_bench()
    bench.sa = FixedSpectrum({})
    bench.sa.measure = lambda *args, **kwargs: (math.nan, math.nan)
    params = dict(TEST_TYPES["lo_drive_sweep"].default_params(), paths=["I-I"], p_start=-8, p_stop=-7)
    result = run_type("lo_drive_sweep", bench, params, common_config(tmp_path))
    assert result.status == "completed", result.error
    rows = read_csv(result.files["lo_drive_sweep.csv"])
    assert all(row["flags"] == "NON_FINITE" for row in rows)


def test_pause_and_resume_through_run_control(tmp_path):
    import threading

    control = RunControl()
    control.pause()
    bench = make_simulated_bench()
    entered = threading.Event()
    recorder = CallbackRecorder()
    original = bench.tx.mod_off

    def prepared():
        entered.set()
        original()

    bench.tx.mod_off = prepared
    params = dict(TEST_TYPES["if_power_sweep"].default_params(), paths=["I-I"], p_start=-35, p_stop=-33)
    outcomes = []
    thread = threading.Thread(target=lambda: outcomes.append(TEST_TYPES["if_power_sweep"].run(
        bench, params, common_config(tmp_path), control, recorder)))
    thread.start()
    assert control.paused
    assert not entered.wait(0.1)
    control.resume()
    assert entered.wait(2)
    thread.join(3)
    if thread.is_alive():
        control.stop()
        thread.join(3)
    assert not thread.is_alive()
    assert outcomes[0].status == "completed"
    assert not control.paused


class _SettingsRecorder(CallbackRecorder):
    def __init__(self):
        super().__init__()
        self.sa_values = []

    def sa_settings(self, values):
        self.sa_values.append(dict(values))


def _hardware_like(tmp_path, settings):
    bench = make_simulated_bench()
    calls = []
    bench.sa.read_settings = lambda: dict(settings)
    bench.sa.resume_continuous = lambda: calls.append("resume")
    return bench, calls, common_config(tmp_path, simulate=False)


def test_sa_settings_read_back_at_start_and_override_preset(tmp_path):
    settings = dict(center_ghz=1.0, span_mhz=3.0, rbw_khz=30.0, vbw_khz=30.0,
                    ref_dbm=-10.0, atten_db=6.0, avg=4, preamp="ON")
    bench, calls, common = _hardware_like(tmp_path, settings)
    params = dict(TEST_TYPES["het_b2b"].default_params(), sa={"span_mhz": 1.0, "peak_mode": "FIXED"})
    recorder = _SettingsRecorder()
    result = run_type("het_b2b", bench, params, common, recorder)
    assert result.status == "completed", result.error
    expected = {"sa_span_mhz": 3.0, "sa_rbw_khz": 30.0, "sa_vbw_khz": 30.0, "sa_ref": -10.0,
                "sa_atten": 6.0, "sa_avg": 4, "sa_preamp": "ON"}
    assert recorder.sa_values == [expected]
    snap = json.loads(Path(result.files["snapshot.json"]).read_text(encoding="utf-8"))
    for key, value in expected.items():
        assert snap["common"][key] == value
    used = snap["instrument_settings"]
    assert used["sa_span_hz"] == 3e6 and used["sa_rbw_hz"] == 3e4 and used["sa_avg"] == 4
    assert used["sa_peak_mode"] == "FIXED"  # 不在回读范围内的预设项照常生效
    assert calls == ["resume"]
    assert common["sa_span_mhz"] == 2.0  # 调用方传入的公共设置不被改动


def test_sa_read_back_failure_stops_before_results(tmp_path):
    settings = dict(span_mhz=float("nan"), rbw_khz=10.0, vbw_khz=10.0, ref_dbm=0.0, atten_db=10.0, avg=1)
    bench, calls, common = _hardware_like(tmp_path, settings)
    result = run_type("het_b2b", bench, TEST_TYPES["het_b2b"].default_params(), common)
    assert result.status == "error" and "Span" in result.error and not result.out_dir
    assert calls == ["resume"]


def test_simulation_skips_sa_read_back(tmp_path):
    bench = make_simulated_bench()
    bench.sa.read_settings = lambda: pytest.fail("仿真模式不应回读频谱仪")
    recorder = _SettingsRecorder()
    result = run_type("het_b2b", bench, TEST_TYPES["het_b2b"].default_params(), common_config(tmp_path), recorder)
    assert result.status == "completed", result.error
    assert recorder.sa_values == []
