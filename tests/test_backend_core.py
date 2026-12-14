import csv
import json
import math
from pathlib import Path

import pytest

from mixer_bench.core import analysis, freq, results
from mixer_bench.core.config import ConfigError, load_config, save_config
from mixer_bench.core.tables import LossTable, check_loss_coverage
from mixer_bench.test_types import TEST_TYPES


def test_frequency_planning_and_output_band():
    params = {
        "lo_tx_scan": True,
        "lo_tx_start": 200,
        "lo_tx_stop": 202,
        "lo_tx_step": 1,
        "lo_offset_mhz": -160,
    }
    assert freq.zif_pairs(params) == [(200.0, 199.84), (201.0, 200.84), (202.0, 201.84)]
    assert freq.outputs_for("ZIF", 200, 199.84, 2, zif_measure_mode="HIGH") == [
        ("ZIF_USB", 2.16)
    ]
    assert freq.outputs_for("HET", 200, 215, 2, "AUTO") == [("USB", 13.0)]
    with pytest.raises(ValueError, match="频差"):
        freq.heterodyne_pairs({"lo_tx_fixed": 200, "lo_delta_ghz": 0.05, "min_delta_ghz": 0.1})
    with pytest.raises(ValueError, match="超出范围"):
        freq.check_frequency_range([226], 195, 225, "本振")


def _check_plan(key, common=None, **changes):
    kind = TEST_TYPES[key]
    result = kind.check(dict(kind.default_params(), **changes), common or {})
    assert not result.errors
    assert len(result.preview_lines) == 2
    text = "".join(result.preview_lines + result.warnings)
    for code in ("计划测点数", "本振频差组合数", "ZIF", "HET", "USB", "LSB", "AUTO", "BOTH", "_OVERLAP"):
        assert code not in text
    return result


def test_zif_preview_fixed_and_scanned_los():
    fixed = _check_plan("zif_b2b")
    assert fixed.preview_lines == [
        "通道 I-I、Q-Q，发端 200 GHz，收端 200.16 GHz",
        "中频 0.16～2 GHz（2 点），频谱仪预计读数 0.32～2.16 GHz（找峰值）",
    ]
    assert fixed.warnings == ["未加载输入、输出线损表，当前按 0 dB 计算"]
    scan = _check_plan("zif_b2b", lo_tx_scan=True, measure_2xlo_leakage=True,
                       zif_measure_mode="SUM", if_expr="2", paths=["Q-I"])
    assert scan.n_points == 17
    assert scan.preview_lines == [
        "通道 Q-I，发端 200～216 GHz（17 点），频差 +160 MHz",
        "中频 2 GHz（1 点），频谱仪预计读数 1.84～2.16 GHz（找峰值），同时测 2×LO 泄漏",
    ]


@pytest.mark.parametrize("sideband,judge,description,readings", [
    ("AUTO", "BOTH", "自动选边带", "13"),
    ("USB", "BOTH", "只读上边带", "17"),
    ("LSB", "BOTH", "只读下边带", "13"),
    ("BOTH", "USB", "两边带都测，按上边带判定", "13～17"),
    ("BOTH", "LSB", "两边带都测，按下边带判定", "13～17"),
    ("BOTH", "BOTH", "两边带都测，按两边带判定", "13～17"),
])
def test_heterodyne_preview_labels_and_negative_delta(sideband, judge, description, readings):
    result = _check_plan("het_b2b", lo_tx_scan=True, lo_tx_start=215, lo_tx_stop=216,
                         lo_delta_ghz=-15, sideband=sideband, judge_sideband=judge)
    assert "发端 215～216 GHz（2 点），频差 -15 GHz" in result.preview_lines[0]
    assert result.preview_lines[1] == f"{description}，中频 2 GHz（1 点），频谱仪预计读数 {readings} GHz（找峰值）"


def test_if_power_counts_all_frequencies_per_channel_and_only_affected_readings():
    result = _check_plan("if_power_sweep", if_expr="7.5,2", lo_mode="HET", p_start=-12, p_stop=-8, p_step=2)
    assert result.n_points == 12
    assert result.preview_lines == [
        "通道 I-I、Q-Q，中频功率 -12～-8 dBm，步进 2 dB，每通道 6 点",
        "外差，发端 200 GHz，收端 215 GHz，中频 2～7.5 GHz（2 点），频谱仪预计读数 7.5～13 GHz（找峰值）",
    ]
    assert "中频直通重叠，涉及 6 个读数点（7.5 GHz）" in result.warnings


@pytest.mark.parametrize("target,label,count", [
    ("TX_LO", "发端本振", 12), ("RX_LO", "收端本振", 12), ("TX_THEN_RX", "先发端再收端", 24),
])
def test_drive_preview_and_overlap_count_both_directions(target, label, count):
    result = _check_plan("lo_drive_sweep", sweep_target=target, tx_expr="200,216", f_if=0.001,
                         p_start=-2, p_stop=0, p_step=1, p_other_dbm=2)
    assert result.n_points == count
    assert result.preview_lines == [
        f"{label}，功率 -2～0 dBm，步进 1 dB，另一端固定 2 dBm",
        "通道 I-I、Q-Q，发端 200～216 GHz（2 点），中频 0.001 GHz，频谱仪预计读数 0.161 GHz（找峰值）",
    ]
    assert f"本振泄漏重叠，涉及 {count} 个读数点（0.161 GHz）" in result.warnings


@pytest.mark.parametrize("key", TEST_TYPES)
def test_peak_mode_in_preview(key):
    result = _check_plan(key, {"sa_peak_mode": "FIXED"})
    assert "固定频点" in result.preview_lines[1] and "找峰值" not in result.preview_lines[1]


def test_overlap_warnings_group_each_reason_across_los_tones_and_channels():
    result = _check_plan("het_b2b", {"sa_preset": "R&S FSW/FSV"}, sideband="BOTH",
                         lo_tx_scan=True, lo_tx_stop=204, if_expr="0.0005,2,7.5")
    assert result.warnings[1:] == [
        "本振泄漏重叠，涉及 20 个读数点（14.9995～15.0005 GHz）",
        "边带重叠，涉及 20 个读数点（14.9995～15.0005 GHz）",
        "中频直通重叠，涉及 10 个读数点（7.5 GHz）",
        "所选频谱仪型号尚未在实机核对读数指令，建议先单点试测确认",
    ]


def test_loss_warnings_distinguish_unloaded_tables_from_uncovered_frequencies(tmp_path):
    table = tmp_path / "loss.csv"
    table.write_text("1,1\n3,2\n", encoding="utf-8")
    for key, absent in (("loss_in_file", "输出"), ("loss_out_file", "输入")):
        checked = _check_plan("zif_b2b", {key: str(table)}, if_expr="2")
        assert checked.warnings == [f"未加载{absent}线损表，该侧按 0 dB 计算"]
    common = {"loss_in_file": str(table), "loss_out_file": str(table)}
    assert not _check_plan("zif_b2b", common, if_expr="2").warnings
    short = _check_plan("zif_b2b", common, if_expr="10,2,4,5", lo_tx_scan=True)
    assert len(short.warnings) == 2
    assert "输入线损表未覆盖 4、5、10 GHz" in short.warnings[0]
    assert "输出线损表未覆盖 4.16、5.16、10.16 GHz" in short.warnings[1]
    long = _check_plan("zif_b2b", common, if_expr="4:0.01:5", lo_tx_scan=True)
    assert len(long.warnings) == 2
    assert "输入线损表未覆盖 101 个频点（4～5 GHz）" in long.warnings[0]
    assert "输出线损表未覆盖 101 个频点（4.16～5.16 GHz）" in long.warnings[1]
    assert all("超范围点损耗留空" in message and len(message) < 60 for message in long.warnings)


def test_loss_table_range_is_explicit_and_interpolation_stays_inside():
    table = LossTable([(1, 1.0), (3, 3.0)])
    assert table(2) == 2.0
    assert math.isnan(table(0.9))
    assert check_loss_coverage(table, [1, 2, 3, 3.1]) == [3.1]
    assert LossTable([])(100) == 0


def test_loss_out_of_range_count_deduplicates_single_tone_results():
    row = {
        "task": "ZIF", "path": "I-I", "mode": "ZIF", "f_tx_GHz": 200,
        "f_rx_GHz": 200.16, "f_if_GHz": 2, "sideband": "ZIF_USB",
        "measurement_method": "HIGH_SINGLE_TONE", "flags": "FREQ_OFF|LOSS_OUT_OF_RANGE",
    }
    duplicate = dict(row, f_tx_GHz="200.0000000", flags="LOSS_OUT_OF_RANGE")
    assert analysis.loss_out_of_range_count([row, duplicate]) == 1


def test_loss_out_of_range_count_counts_two_tone_sum_once():
    common = {
        "task": "ZIF", "path": "I-I", "mode": "ZIF", "f_tx_GHz": 200,
        "f_rx_GHz": 200.16, "f_if_GHz": 0.16,
    }
    rows = [
        dict(common, sideband="ZIF_USB", measurement_method="TWO_TONE_COMPONENT",
             flags="LOSS_OUT_OF_RANGE"),
        dict(common, sideband="ZIF_LSB", measurement_method="TWO_TONE_COMPONENT",
             flags="LOSS_OUT_OF_RANGE"),
        dict(common, sideband="ZIF_SUM", measurement_method="TWO_TONE_SUM",
             flags="LOSS_OUT_OF_RANGE"),
    ]
    assert analysis.loss_out_of_range_count(rows) == 1


def test_loss_out_of_range_count_distinguishes_power_sweep_steps():
    row = {
        "sweep_target": "IF", "path": "I-I", "mode": "ZIF", "f_tx_GHz": 200,
        "f_rx_GHz": 200.16, "f_if_GHz": 2, "sideband": "ZIF_USB",
        "p_swept_dBm": -20, "flags": "LOSS_OUT_OF_RANGE",
    }
    rows = [row, dict(row, p_swept_dBm="-20.00"), dict(row, p_swept_dBm=-19)]
    assert analysis.loss_out_of_range_count(rows) == 2


def test_loss_out_of_range_count_distinguishes_lo_drive_sweep_steps():
    row = {
        "sweep_target": "TX_LO", "path": "I-I", "mode": "ZIF", "f_tx_GHz": 200,
        "f_rx_GHz": 200.16, "f_if_GHz": 2, "sideband": "ZIF_USB",
        "p_swept_dBm": -10, "flags": "LOSS_OUT_OF_RANGE",
    }
    rows = [row, dict(row, p_swept_dBm="-10.00"), dict(row, p_swept_dBm=-9)]
    assert analysis.loss_out_of_range_count(rows) == 2


def test_loss_out_of_range_count_ignores_unflagged_and_malformed_rows():
    assert analysis.loss_out_of_range_count([]) == 0
    assert analysis.loss_out_of_range_count([
        None, "not a row", {}, {"flags": ""}, {"flags": None},
        {"flags": "FREQ_OFF"}, {"flags": "LOSS_OUT_OF_RANGE"},
    ]) == 1


def test_iq_balance_four_channel_metrics():
    losses = {"I-I": 10.0, "I-Q": 11.0, "Q-I": 12.0, "Q-Q": 13.0}
    rows = [
        {
            "task": "ZIF", "path": path, "mode": "ZIF", "f_tx_GHz": 200,
            "f_rx_GHz": 200.16, "f_if_GHz": 2, "sideband": "ZIF_USB",
            "conv_loss_dB": loss,
        }
        for path, loss in losses.items()
    ]
    row = analysis.iq_balance_rows(rows, list(losses))[0]
    assert row["four_path_mean_loss_dB"] == 11.5
    assert row["closure_error_dB"] == 0
    assert row["tx_iq_diff_dB"] == -2
    assert row["rx_iq_diff_dB"] == -1
    assert row["signed_diff_dB"] == -3
    assert row["abs_diff_dB"] == 3


def test_p1db_uses_device_reference_and_reports_gaps():
    rows = []
    for index, gain in enumerate((10.0, 10.05, 9.95, 9.5, 9.0, 8.5)):
        rows.append({
            "device_input_dBm": -20 + index,
            "gain_dB": gain,
            "flags": "",
            "p_swept_dBm": -15 + index,
            "p_swept_actual_dBm": -16 + index,
            "loss_in_dB": 4,
        })
    result = analysis.estimate_p1db(rows)
    assert result["status"] == "已压缩"
    assert result["device_input_p1db_dBm"] == pytest.approx(-16.0)
    assert result["device_output_p1db_dBm"] == pytest.approx(-7.0)
    assert result["source_setting_p1db_dBm"] == pytest.approx(-11.0)

    rows[0]["flags"] = "NEAR_FLOOR"
    assert analysis.estimate_p1db(rows)["status"] == "小信号参考无效"
    rows[0]["flags"] = ""
    rows[4]["flags"] = "MISSING"
    assert analysis.estimate_p1db(rows)["status"] == "数据不足"


def test_het_stats_separate_curve_and_mark_bandwidth_limited():
    rows = []
    for path, offset in (("I-I", 0), ("Q-Q", 2)):
        for f_if, loss in ((1.0, 4 + offset), (2.0, 2 + offset), (3.0, 4 + offset)):
            rows.append({
                "mode": "HET", "path": path, "sideband": "USB",
                "f_tx_GHz": 200, "f_rx_GHz": 215, "f_if_GHz": f_if,
                "conv_loss_dB": loss, "flags": "",
            })
    summaries = analysis.het_curve_stats(rows, f_if_varies=True)
    assert len(summaries) == 2
    assert summaries[0]["bw_3db_status"] == "范围受限"
    assert summaries[0]["loss_min_dB"] == 2


def test_het_bandwidth_interpolates_crossings_and_marks_internal_gap():
    def make_row(f_if, loss, flags=""):
        return {
            "mode": "HET", "path": "I-I", "sideband": "USB",
            "f_tx_GHz": 200, "f_rx_GHz": 215, "f_if_GHz": f_if,
            "conv_loss_dB": loss, "flags": flags,
        }

    complete = analysis.het_curve_stats(
        [make_row(index, loss) for index, loss in enumerate((8, 4, 2, 4, 8))], True
    )[0]
    assert complete["bw_3db_GHz"] == pytest.approx(2.5)
    assert complete["bw_3db_status"] == "完整"

    with_gap = analysis.het_curve_stats(
        [make_row(0, 8), make_row(1, 4), make_row(2, "", "FREQ_OFF"),
         make_row(3, 4), make_row(4, 8)], True
    )[0]
    assert with_gap["bw_3db_status"] == "含缺口"


def test_iq_balance_uses_zif_sum_rows_in_sum_mode():
    rows = [
        {
            "task": "ZIF", "path": path, "mode": "ZIF", "f_tx_GHz": 200,
            "f_rx_GHz": 200.16, "f_if_GHz": 2, "sideband": sideband,
            "measurement_method": method, "conv_loss_dB": loss, "flags": "",
        }
        for path, loss in (("I-I", 10), ("Q-Q", 14))
        for sideband, method in (("ZIF_USB", "TWO_TONE_COMPONENT"), ("ZIF_LSB", "TWO_TONE_COMPONENT"),
                                 ("ZIF_SUM", "TWO_TONE_SUM"))
    ]
    for row in rows:
        if row["sideband"] == "ZIF_SUM":
            row["conv_loss_dB"] = 5 if row["path"] == "I-I" else 7
    result = analysis.iq_balance_rows(rows, ["I-I", "Q-Q"])[0]
    assert result["II_loss_dB"] == 5
    assert result["QQ_loss_dB"] == 7
    assert result["signed_diff_dB"] == -2


def test_auto_inc_dut_is_absent_from_defaults_but_old_configs_still_load(tmp_path):
    path = tmp_path / "mixer_bench_config.json"
    cfg = load_config(path)
    assert "auto_inc_dut" not in cfg["common"]
    cfg["common"].update(auto_inc_dut=True, dut_id="DUT_007")
    save_config(path, cfg)
    assert load_config(path) == cfg


def test_config_import_is_read_only_and_corruption_is_reported(tmp_path):
    old_config = tmp_path / "iq_b2b_lite_config.json"
    old_config.write_text(json.dumps({
        "tx_ip": "192.0.2.10", "tx_port": 5025, "lo_offset_mhz": -160,
        "zif_measure_mode": "HIGH", "paths": ["I-I", "Q-Q"],
    }), encoding="utf-8")
    before = old_config.read_bytes()
    config = load_config(tmp_path / "mixer_bench_config.json")
    assert config["common"]["tx_ip"] == "192.0.2.10"
    assert config["presets"]["zif_b2b"]["旧版导入"]["lo_offset_mhz"] == -160
    assert old_config.read_bytes() == before
    save_config(tmp_path / "saved.json", config)
    assert load_config(tmp_path / "saved.json") == config

    corrupt = tmp_path / "broken.json"
    corrupt.write_text("{", encoding="utf-8")
    with pytest.raises(ConfigError, match="损坏"):
        load_config(corrupt)


@pytest.mark.parametrize("key,filename", [
    ("zif_b2b", "results.csv"),
    ("het_b2b", "results.csv"),
    ("if_power_sweep", "power_sweep.csv"),
    ("lo_drive_sweep", "lo_drive_sweep.csv"),
])
def test_run_saves_test_type_and_one_primary_csv(tmp_path, key, filename):
    from mixer_bench.instruments.bench import Bench
    from mixer_bench.test_types import TEST_TYPES

    common = load_config(tmp_path / "config.json")["common"]
    common.update(simulate=True, out_root=str(tmp_path), prompt_path=False, settle_lo=0, settle_if=0)
    test_type = TEST_TYPES[key]
    result = test_type.run(Bench(common), test_type.default_params(), common, None, None)
    assert result.status == "completed", result.error
    snapshot = json.loads(Path(result.files["snapshot.json"]).read_text(encoding="utf-8"))
    assert snapshot["test_type"] == key
    assert results.find_primary_csv(result.out_dir) == Path(result.out_dir) / filename


def test_missing_primary_csv_prevents_recalculation(tmp_path):
    (tmp_path / "results_recalc.csv").touch()
    for directory in (tmp_path / "missing", tmp_path):
        with pytest.raises(FileNotFoundError):
            results.find_primary_csv(directory)
        with pytest.raises(FileNotFoundError):
            results.recalc_losses(directory, None, None)


def test_mixed_primary_csvs_prevent_recalculation(tmp_path):
    for name in ("results.csv", "power_sweep.csv"):
        (tmp_path / name).write_text("f_if_GHz\n2\n", encoding="utf-8")
    message = "目录同时包含多种结果文件.*请改选单次测试目录"
    with pytest.raises(ValueError, match=message):
        results.find_primary_csv(tmp_path)
    with pytest.raises(ValueError, match=message):
        results.recalc_losses(tmp_path, None, None)
    assert not list(tmp_path.glob("*_recalc.csv"))


def test_recalculate_losses_preserves_original_and_marks_missing_coverage(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    with open(run_dir / "results.csv", "w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(
            stream,
            fieldnames=[
                "f_if_GHz", "f_out_exp_GHz", "f_out_meas_GHz", "p_if_actual_dBm",
                "p_out_meas_dBm", "gain_dB", "conv_loss_dB", "loss_in_dB",
                "loss_out_dB", "flags",
            ],
        )
        writer.writeheader()
        writer.writerow({
            "f_if_GHz": 2, "f_out_exp_GHz": 5, "f_out_meas_GHz": 5,
            "p_if_actual_dBm": -20, "p_out_meas_dBm": -30,
            "gain_dB": "", "conv_loss_dB": "", "loss_in_dB": "",
            "loss_out_dB": "", "flags": "LOSS_OUT_OF_RANGE",
        })
        writer.writerow({
            "f_if_GHz": 2, "f_out_exp_GHz": 8, "f_out_meas_GHz": 8,
            "p_if_actual_dBm": -20, "p_out_meas_dBm": -30,
            "gain_dB": "", "conv_loss_dB": "", "loss_in_dB": "",
            "loss_out_dB": "", "flags": "",
        })
    input_bytes = (run_dir / "results.csv").read_bytes()
    loss_in = tmp_path / "loss_in.csv"
    loss_out = tmp_path / "loss_out.csv"
    loss_in.write_text("1,1\n3,3\n", encoding="utf-8")
    loss_out.write_text("4,2\n6,4\n", encoding="utf-8")

    output = results.recalc_losses(run_dir, loss_in, loss_out)
    rows = results.read_csv(output)
    assert rows[0]["flags"] == ""
    assert float(rows[0]["gain_dB"]) == -5
    assert rows[1]["loss_out_dB"] == ""
    assert rows[1]["gain_dB"] == ""
    assert rows[1]["flags"] == "LOSS_OUT_OF_RANGE"
    recalculated = output.read_bytes()
    with pytest.raises(FileExistsError):
        results.recalc_losses(run_dir, loss_in, None)
    assert output.read_bytes() == recalculated
    assert (run_dir / "results.csv").read_bytes() == input_bytes


def test_recalculate_losses_rebuilds_zif_sum_from_component_readings(tmp_path):
    run_dir = tmp_path / "sum_run"
    run_dir.mkdir()
    columns = [
        "time", "task", "mode", "path", "f_tx_GHz", "f_rx_GHz", "f_if_GHz",
        "sideband", "f_out_exp_GHz", "f_out_meas_GHz", "p_if_actual_dBm",
        "p_out_meas_dBm", "measurement_method", "gain_dB", "conv_loss_dB",
        "loss_in_dB", "loss_out_dB", "flags",
    ]
    rows = [
        {"time": "1", "task": "ZIF", "mode": "ZIF", "path": "I-I", "f_tx_GHz": 200,
         "f_rx_GHz": 200.5, "f_if_GHz": 0.16, "sideband": "ZIF_USB", "f_out_exp_GHz": 0.34,
         "f_out_meas_GHz": 0.34, "p_if_actual_dBm": -20, "p_out_meas_dBm": -30,
         "measurement_method": "TWO_TONE_COMPONENT", "flags": ""},
        {"time": "2", "task": "ZIF", "mode": "ZIF", "path": "I-I", "f_tx_GHz": 200,
         "f_rx_GHz": 200.5, "f_if_GHz": 0.16, "sideband": "ZIF_LSB", "f_out_exp_GHz": 0.66,
         "f_out_meas_GHz": 0.66, "p_if_actual_dBm": -20, "p_out_meas_dBm": -31,
         "measurement_method": "TWO_TONE_COMPONENT", "flags": ""},
        {"time": "3", "task": "ZIF", "mode": "ZIF", "path": "I-I", "f_tx_GHz": 200,
         "f_rx_GHz": 200.5, "f_if_GHz": 0.16, "sideband": "ZIF_SUM", "f_out_exp_GHz": 0.16,
         "f_out_meas_GHz": "", "p_if_actual_dBm": -20, "p_out_meas_dBm": "",
         "measurement_method": "TWO_TONE_SUM", "flags": ""},
    ]
    with open(run_dir / "results.csv", "w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    loss_in = tmp_path / "sum_loss_in.csv"
    loss_out = tmp_path / "sum_loss_out.csv"
    loss_in.write_text("0.1,1\n1,1\n", encoding="utf-8")
    loss_out.write_text("0.3,2\n0.7,2\n", encoding="utf-8")

    output = results.recalc_losses(run_dir, loss_in, loss_out)
    sum_row = results.read_csv(output)[2]
    assert sum_row["gain_dB"] != ""
    assert sum_row["conv_loss_dB"] != ""
    assert sum_row["flags"] == ""


@pytest.mark.parametrize("expression", ["200:1:202", "200~202/3", "200,201,202", "200"])
def test_early_legacy_config_migrates_without_changing_plan_or_source(tmp_path, expression):
    from engine import build_lo_pairs, parse_list

    source = tmp_path / "iq_b2b_lite_config.json"
    old = {"zif_list": expression, "zif_offset_mhz": -160, "sa_span_mhz": 2,
           "lo_fmin": 195, "lo_fmax": 225}
    source.write_text(json.dumps(old), encoding="utf-8")
    before = source.read_bytes()
    cfg = load_config(tmp_path / "new.json")
    params = cfg["presets"]["zif_b2b"]["旧版导入"]
    expected = [(tx, round(tx - 0.16, 9)) for tx in parse_list(expression)]
    assert freq.zif_pairs(params) == expected
    assert [(a, round(b, 9)) for a, b in build_lo_pairs(dict(cfg["common"], **params))] == expected
    assert source.read_bytes() == before


def test_current_legacy_fields_take_precedence_and_all_mapped_values_survive(tmp_path):
    from mixer_bench.test_types import TEST_TYPES

    params = TEST_TYPES["zif_b2b"].default_params()
    params.update(lo_tx_scan=True, lo_tx_start=201, lo_tx_stop=202, lo_tx_step=0.5,
                  lo_offset_mhz=-160, zif_measure_mode="SUM", if_expr="1,2")
    source = tmp_path / "iq_b2b_lite_config.json"
    source.write_text(json.dumps(dict(params, zif_list="bad", zif_offset_mhz=0)), encoding="utf-8")
    cfg = load_config(tmp_path / "new.json")
    imported = cfg["presets"]["zif_b2b"]["旧版导入"]
    assert imported == params
    assert freq.zif_pairs(imported) == freq.zif_pairs(params)
    assert len(TEST_TYPES["zif_b2b"].builtin_presets()) == 2


def test_invalid_early_legacy_config_is_reported_and_preserved(tmp_path):
    source = tmp_path / "iq_b2b_lite_config.json"
    source.write_text('{"zif_list":"200,201,203","zif_offset_mhz":160}', encoding="utf-8")
    before = source.read_bytes()
    with pytest.raises(ConfigError, match="迁移失败"):
        load_config(tmp_path / "new.json")
    assert source.read_bytes() == before


def test_iq_balance_rejects_flagged_finite_loss():
    rows = [dict(task="ZIF", path=path, f_tx_GHz=200, f_rx_GHz=200.16, f_if_GHz=2,
                 conv_loss_dB=10, flags="NEAR_FLOOR" if path == "Q-Q" else "")
            for path in ("I-I", "Q-Q")]
    iq = analysis.iq_balance_rows(rows, ["I-I", "Q-Q"])[0]
    assert iq["QQ_loss_dB"] == "" and iq["signed_diff_dB"] == ""


def test_limit_failure_is_preserved_when_another_point_is_abnormal():
    rows = [dict(task="ZIF", mode="ZIF", path="I-I", sideband="ZIF_LSB", f_tx_GHz=200,
                 f_rx_GHz=200.16, f_if_GHz=frequency, gain_dB=-loss, conv_loss_dB=loss,
                 flags="NEAR_FLOOR" if frequency == 2 else "")
            for frequency, loss in ((1, 40), (2, 20))]
    summary = analysis.assess_rows(rows, [analysis.point_key(row) for row in rows], limit=35)
    assert summary["verdict"] == "FAIL"
    assert summary["over_limit_points"] == 1 and summary["abnormal"] == 1


def test_p1db_accepts_leading_bad_point_followed_by_three_flat_valid_points():
    rows = [dict(device_input_dBm=-30 + i, gain_dB=gain, flags="NEAR_FLOOR" if i == 0 else "",
                 p_swept_dBm=-25 + i, p_swept_actual_dBm=-26 + i, loss_in_dB=4)
            for i, gain in enumerate((12, 10, 10, 10, 9.5, 8.5))]
    estimate = analysis.estimate_p1db(rows)
    assert estimate["status"] == "已压缩"
    assert estimate["device_input_p1db_dBm"] == -25.5
    flat = rows[1:4]
    assert analysis.estimate_p1db(flat)["status"] == "范围内未压缩"


def test_heterodyne_tx_scan_curve_groups_by_path_and_sideband():
    rows = [dict(mode="HET", path="I-I", sideband=sideband, f_tx_GHz=tx, f_rx_GHz=tx + 15,
                 f_if_GHz=2, conv_loss_dB=loss, flags="")
            for tx, loss in ((200, 8), (201, 2), (202, 8)) for sideband in ("USB", "LSB")]
    stats = analysis.het_curve_stats(rows, False)
    assert len(stats) == 2
    assert all(row["f_tx_GHz"] == "" and row["bw_3db_GHz"] == 1 for row in stats)


def test_bench_simulated_connection_lifecycle_and_rf_failure_keeps_connections():
    from mixer_bench.instruments.bench import Bench

    bench = Bench({"simulate": True}, log=lambda text: None)
    assert all(not role["connected"] for role in bench.status().values())
    bench.connect()
    assert all(role["connected"] for role in bench.status().values())
    assert bench.close()
    assert all(not role["connected"] for role in bench.status().values())
    bench.connect()
    assert all(role["connected"] for role in bench.status().values())
    bench.ifs.rf = lambda state: (_ for _ in ()).throw(RuntimeError("offline failure"))
    assert not bench.close()
    assert all(role["connected"] for role in bench.status().values())


def test_result_creation_and_recalculation_never_overwrite(tmp_path):
    from datetime import datetime, timezone

    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    first = results.create_result_dir(tmp_path, "DUT", "zif_b2b", stamp)
    second = results.create_result_dir(tmp_path, "DUT", "zif_b2b", stamp)
    assert first != second and first.exists() and second.exists()
    results.write_csv_exclusive(first / "results.csv", [{"f_if_GHz": 2}], ["f_if_GHz"])
    original = (first / "results.csv").read_bytes()
    with pytest.raises(FileExistsError):
        results.write_csv_exclusive(first / "results.csv", [], ["f_if_GHz"])
    assert (first / "results.csv").read_bytes() == original


def test_ledger_upgrades_its_own_old_header_without_modifying_legacy_ledger(tmp_path):
    new = tmp_path / "mixer_bench_ledger.csv"
    new.write_text("dut_id,verdict\nOLD,PASS\n", encoding="utf-8")
    old = tmp_path / "batch_summary.csv"
    old.write_text("original legacy ledger\n", encoding="utf-8")
    before = old.read_bytes()
    results.append_ledger(tmp_path, {"dut_id": "NEW", "status": "stopped"})
    rows = results.read_ledger(tmp_path)
    assert rows[0]["dut_id"] == "OLD" and rows[1]["status"] == "stopped"
    assert old.read_bytes() == before


def test_config_invalid_utf8_and_independent_defaults(tmp_path):
    cfg = load_config(tmp_path / "one.json")
    cfg["common"]["drive_rows"].append([200, 1, 200, 1])
    assert load_config(tmp_path / "two.json")["common"]["drive_rows"] == []
    broken = tmp_path / "broken.json"
    broken.write_bytes(b"\xff")
    with pytest.raises(ConfigError):
        load_config(broken)


class _FakeScpi:
    def __init__(self, answers):
        self.answers = answers
        self.writes = []

    def query_safe(self, cmd, default=""):
        return self.answers.get(cmd, default)

    def write(self, cmd):
        self.writes.append(cmd)


@pytest.mark.parametrize("preset, answers, avg, preamp", [
    ("Keysight N90xx", {":AVER:STAT?": "0", ":AVER:COUN?": "16", ":POW:GAIN?": "1"}, 1, "ON"),
    ("Keysight N90xx", {":AVER:STAT?": "1", ":AVER:COUN?": "16", ":POW:GAIN?": "0"}, 16, "OFF"),
    ("Keysight N90xx", {}, None, None),
    ("R&S FSW/FSV", {":SWE:COUN?": "8", ":INP:GAIN:STAT?": "1"}, 8, "ON"),
])
def test_sa_read_settings_parses_average_and_preamp(preset, answers, avg, preamp):
    from mixer_bench.instruments.drivers import N9030B
    sa = N9030B("0.0.0.0", log=lambda _t: None, preset=preset)
    base = {":FREQ:CENT?": "1e9", ":FREQ:SPAN?": "2e6", ":BAND?": "1e4", ":BAND:VID?": "1e4",
            ":DISP:WIND:TRAC:Y:RLEV?": "-10", ":POW:ATT?": "6", ":INP:ATT?": "6"}
    sa.io = _FakeScpi({**base, **answers})
    s = sa.read_settings()
    assert s["span_mhz"] == 2.0 and s["rbw_khz"] == 10.0 and s["atten_db"] == 6.0
    if avg is None:
        assert math.isnan(s["avg"])
    else:
        assert s["avg"] == avg
    assert s["preamp"] == preamp


def test_sa_single_sweep_only_during_run():
    from mixer_bench.instruments.drivers import N9030B
    sa = N9030B("0.0.0.0", log=lambda _t: None)
    sa.io = _FakeScpi({})
    sa.configure(0.0, 10, 1)
    assert sa.io.writes[0] == ":INIT:CONT OFF"
    sa.resume_continuous()
    assert sa.io.writes[-1] == ":INIT:CONT ON"
