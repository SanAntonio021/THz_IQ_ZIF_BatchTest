"""界面离线测试：无界面 Qt + 后端离线仿真，不连真实仪器。"""
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

QtWidgets = pytest.importorskip("PySide6.QtWidgets")
from PySide6 import QtCore, QtGui, QtTest  # noqa: E402

from mixer_bench.core.config import load_config  # noqa: E402
from mixer_bench.test_types import TEST_TYPES  # noqa: E402
from mixer_bench.ui import main_window as mw  # noqa: E402
from mixer_bench.ui import test_page as tp  # noqa: E402
from mixer_bench.ui.forms import FORMS  # noqa: E402
from mixer_bench.ui.widgets import DictTable, LogView, RadioGroup  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from mixer_bench.ui import theme
    # Windows 的 offscreen 平台不会自动加载系统字体，缺少中文字体时字宽计算不准。
    font = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "msyh.ttc")
    if os.path.isfile(font):
        assert QtGui.QFontDatabase.addApplicationFont(font) >= 0
    theme.apply(app)
    return app


@pytest.fixture
def win(qapp, tmp_path, monkeypatch):
    # 换线提示自动确认；弹窗一律不阻塞
    monkeypatch.setattr(tp.TestPage, "_on_ask", lambda self, text: self.cb.answer(True))
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a, **k: QtWidgets.QMessageBox.Ok)
    monkeypatch.setattr(QtWidgets.QMessageBox, "critical", lambda *a, **k: QtWidgets.QMessageBox.Ok)
    w = mw.MainWindow(cfg_path=str(tmp_path / "cfg.json"))
    w.update_common(out_root=str(tmp_path / "Results"), simulate=True, settle_lo=0.0, settle_if=0.0,
                    prompt_path=True, dut_id="UT_001")
    yield w
    for p in w.pages.values():
        if p.is_running():
            p.stop()
            p.worker.join(10)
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


def test_nav_lists_pages_in_order(win):
    assert list(TEST_TYPES) == ["zif_b2b", "het_b2b", "if_power_sweep", "lo_drive_sweep"]
    keys = [k for k in win._nav_keys() if k is not None]
    assert keys == [mw.PAGE_BENCH] + list(TEST_TYPES) + [mw.PAGE_LEDGER]
    headers = [win.nav.item(i).text() for i in range(win.nav.count()) if win._nav_keys()[i] is None]
    assert headers == ["准备", "测试", "数据"]
    # 首次运行（无 last_page）进台架与线损页
    assert win.stack.currentWidget() is win.bench_page
    assert "太赫兹混频器测试平台" in win.windowTitle()


@pytest.mark.parametrize("key", list(TEST_TYPES))
def test_page_shows_only_its_own_parameters(win, qapp, key):
    win.open_test(key)
    page = win.pages[key]
    assert isinstance(page.form, FORMS[key])
    assert set(page.form.get_params()) == set(TEST_TYPES[key].default_params())
    # 其他类型独有的参数不出现在本页
    own = set(TEST_TYPES[key].default_params())
    for other, tt in TEST_TYPES.items():
        if other != key:
            for k in set(tt.default_params()) - own:
                assert k not in page.form.get_params()
    qapp.processEvents()
    page.run_check()
    assert page.btn_start.isEnabled(), page.preview.text()


def test_het_judge_sideband_only_for_both(win):
    win.open_test("zif_b2b")
    zif_form = win.pages["zif_b2b"].form
    assert not zif_form.adv_box.is_expanded()
    assert "max_loss_limit" in zif_form.get_params()

    win.open_test("het_b2b")
    form = win.pages["het_b2b"].form
    p = form.get_params()
    judge = form._fields["judge_sideband"]
    judge_lbl = form._sb_form.labelForField(judge)
    assert not form.adv_box.is_expanded()
    assert not judge.isVisibleTo(form)
    form.adv_box.set_expanded(True)
    form.set_params(dict(p, sideband="USB"))
    assert not judge.isVisibleTo(form) and not judge_lbl.isVisibleTo(form)
    form.set_params(dict(p, sideband="BOTH"))
    assert judge.isVisibleTo(form) and judge_lbl.isVisibleTo(form)


def test_preset_save_as_and_switch(win, monkeypatch, tmp_path):
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    params = page.form.get_params()
    params["p_if"] = -23.0
    page.form.set_params(params)
    monkeypatch.setattr(QtWidgets.QInputDialog, "getText", lambda *a, **k: ("单测预设", True))
    page._preset_save_as()
    assert page.preset.currentData() == "单测预设"
    saved = load_config(str(tmp_path / "cfg.json"))
    assert saved["presets"]["zif_b2b"]["单测预设"]["p_if"] == -23.0
    # 切到内置预设再切回
    builtin = next(iter(TEST_TYPES["zif_b2b"].builtin_presets()))
    page.preset.setCurrentIndex(page.preset.findData(builtin))
    page._preset_selected(0)
    assert page.form.get_params()["p_if"] != -23.0
    assert not page.btn_preset_del.isEnabled()  # 内置预设不能删
    page.preset.setCurrentIndex(page.preset.findData("单测预设"))
    page._preset_selected(0)
    assert page.form.get_params()["p_if"] == -23.0
    assert page.btn_preset_del.isEnabled()


@pytest.mark.parametrize("key", list(TEST_TYPES))
def test_run_each_type_in_simulation(win, qapp, key):
    win.open_test(key)
    page = win.pages[key]
    params = page.form.get_params()
    if key == "zif_b2b":
        params.update(paths=["I-I", "Q-Q", "I-Q", "Q-I"], if_expr="0.5,1", measure_2xlo_leakage=True)
    elif key == "het_b2b":
        params.update(sideband="BOTH", if_expr="1,2", measure_lo_leakage=True)
    elif key == "if_power_sweep":
        params.update(p_start=-25.0, p_stop=-10.0, p_step=1.0, paths=["I-I"])
    elif key == "lo_drive_sweep":
        params.update(p_start=-4.0, p_stop=3.0, p_step=1.0, paths=["I-I"], sweep_target="TX_THEN_RX")
    page.form.set_params(params)
    page.run_check()
    assert page.btn_start.isEnabled(), page.preview.text()

    page.start()
    assert page.is_running()
    # 运行中锁定导航、台架页、历史页和顶栏状态灯，但紧急关 RF 保持可用
    assert not win.nav.isEnabled() and not win.bench_page.isEnabled() and not win.ledger.isEnabled()
    assert all(not d.isEnabled() for d in win.dots.values())
    assert win.btn_rf.isEnabled()
    assert not page.form.isEnabled()
    assert pump(qapp, lambda: not page.is_running() and page.worker is None, 120), page.status.text()
    assert win.nav.isEnabled() and win.bench_page.isEnabled() and win.ledger.isEnabled()
    assert all(d.isEnabled() for d in win.dots.values())
    assert page.status.text().startswith("完成"), page.status.text()
    assert os.path.isdir(page.out_dir)
    files = os.listdir(page.out_dir)
    assert "summary.json" in files and "snapshot.json" in files
    assert any(f.endswith(".png") for f in files)
    view = page.view
    assert view.table.rowCount() > 0
    # 去掉自动 +1：测完保持原器件编号不变
    assert not hasattr(page, "auto_inc")
    assert page.dut.text() == "UT_001"
    if key == "zif_b2b":
        assert "iq_balance.csv" in files
        assert view._iq_table is not None and view._iq_table.rowCount() > 0
        assert view.iq_hint.text() == "只给数值，不作合格判定"
        assert view.leak.rowCount() > 0
    elif key == "het_b2b":
        assert view._stats_table is not None
        assert view.leak.rowCount() == len(params["paths"])
        assert "leakage.csv" in files
        first = view.leak.item(0, 3).text()
        view.reset(params)
        assert view.leak.rowCount() == 0
        assert win.open_saved_result(key, page.out_dir)
        assert view.leak.rowCount() == len(params["paths"]) and view.leak.item(0, 3).text() == first
    elif key == "if_power_sweep":
        assert view.p1.rowCount() > 0
    elif key == "lo_drive_sweep":
        assert len(view._ci) == 2  # 发端、收端各一条


def test_stop_during_run(win, qapp):
    win.open_test("lo_drive_sweep")
    page = win.pages["lo_drive_sweep"]
    page.start()
    assert pump(qapp, lambda: page.view.n > 0, 60)
    page.stop()
    assert pump(qapp, lambda: page.worker is None, 60)
    assert page.status.text().startswith(("已停止", "已取消")), page.status.text()


def test_close_blocked_when_rf_off_unconfirmed(win, qapp, monkeypatch):
    bench = win.get_bench(connect=True)
    monkeypatch.setattr(bench, "all_rf_off", lambda: False)
    ev = QtGui.QCloseEvent()
    win.closeEvent(ev)
    assert not ev.isAccepted()
    assert win.bench is bench
    monkeypatch.undo()


def test_recalc_writes_new_file_and_keeps_original(win, qapp, monkeypatch, tmp_path):
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    page.start()
    assert pump(qapp, lambda: page.worker is None, 120)
    run_dir = page.out_dir
    loss = tmp_path / "loss_out.csv"
    loss.write_text("0.1,3\n5,4\n", encoding="utf-8")
    win.update_common(loss_out_file=str(loss))
    original = open(os.path.join(run_dir, "results.csv"), encoding="utf-8-sig").read()
    shown = []
    warns = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a, **k: shown.append(a))
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a, **k: warns.append(a))

    # 在历史记录页选中该记录直接点击按钮重算
    win.show_ledger()
    win.ledger.table.selectRow(0)
    win.ledger.btn_recalc.click()
    assert shown, "重算没有完成"
    assert os.path.isfile(os.path.join(run_dir, "results_recalc.csv"))
    assert open(os.path.join(run_dir, "results.csv"), encoding="utf-8-sig").read() == original

    # 再次点击重算同一目录：拒绝覆盖已有重算文件
    shown.clear()
    win.ledger.btn_recalc.click()
    assert not shown and warns

    # 未选中行时走目录选择器
    warns.clear()
    win.ledger.table.clearSelection()
    copy_dir = tmp_path / "recalc_pick"
    copy_dir.mkdir()
    (copy_dir / "results.csv").write_text(original, encoding="utf-8-sig")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getExistingDirectory", lambda *a, **k: str(copy_dir))
    win.ledger.btn_recalc.click()
    assert shown and (copy_dir / "results_recalc.csv").is_file()


def _nav_click(win, key):
    win.nav.setCurrentRow(win._nav_keys().index(key))


def _current_nav_key(win):
    return win.nav.currentItem().data(mw.QtCore.Qt.UserRole)


def test_nav_switch_keeps_params_and_highlight(win, qapp):
    # 四类测试页（含无内置预设的三页）未存预设时切页返回都保留手填值
    edits = {
        "zif_b2b": ("p_if", -23.0),
        "het_b2b": ("lo_delta_ghz", -7.0),
        "if_power_sweep": ("p_start", -17.0),
        "lo_drive_sweep": ("p_start", -6.5),
    }
    for key, (field, val) in edits.items():
        _nav_click(win, key)
        page = win.pages[key]
        assert win.stack.currentWidget() is page
        params = page.form.get_params()
        params[field] = val
        page.form.set_params(params)  # 未保存为预设
    _nav_click(win, mw.PAGE_LEDGER)
    assert win.stack.currentWidget() is win.ledger
    for key, (field, val) in edits.items():
        _nav_click(win, key)
        assert win.pages[key].form.get_params()[field] == val
    # 代码切页时导航高亮同步
    win.show_bench()
    assert _current_nav_key(win) == mw.PAGE_BENCH
    win.open_test("het_b2b")
    assert _current_nav_key(win) == "het_b2b"


def _reopen(qapp, cfg_path):
    w = mw.MainWindow(cfg_path=str(cfg_path))
    return w


def _dispose(qapp, w):
    w._close_bench()
    w.deleteLater()
    qapp.processEvents()


def test_start_page_follows_last_page(win, qapp, tmp_path):
    import json
    cfg_path = tmp_path / "cfg.json"
    win.open_test("het_b2b")
    w2 = _reopen(qapp, cfg_path)
    try:
        assert w2.stack.currentWidget() is w2.pages["het_b2b"]
        assert _current_nav_key(w2) == "het_b2b"
    finally:
        _dispose(qapp, w2)
    for bad in (None, "no_such_page", 123):
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        if bad is None:
            data.pop("last_page", None)  # 已有有效配置但缺字段
        else:
            data["last_page"] = bad
        cfg_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        w3 = _reopen(qapp, cfg_path)
        try:
            assert w3.stack.currentWidget() is w3.bench_page, bad
        finally:
            _dispose(qapp, w3)


def test_empty_preset_placeholder(win):
    win.open_test("if_power_sweep")  # 无内置预设，新配置下也没有自定义预设
    page = win.pages["if_power_sweep"]
    assert page.preset.count() == 0 and page.preset.currentIndex() == -1
    assert "另存为" in page.preset.placeholderText()


def test_drive_empty_note(win):
    bp = win.bench_page
    bp.tabs.setCurrentIndex(1)
    bp._load_drive([])
    assert bp.drive_empty.isVisibleTo(bp)
    bp._load_drive([[200.0, 3.0, 200.0, 3.0]])
    assert not bp.drive_empty.isVisibleTo(bp)


def test_long_hints_removed(win, qapp):
    for key in TEST_TYPES:
        win.open_test(key)
    texts = " ".join(lbl.text() for lbl in win.findChildren(QtWidgets.QLabel))
    for gone in ("支持 192.168", "按中频频率查表", "插值得到", "均指发端射频边带", "高输出频点",
                 "钳位", "面板设定值", "未换算到单只", "起伏和 3 dB", "不代表单只"):
        assert gone not in texts, gone
    # 读数含义留在表头上
    zif, pw = win.pages["zif_b2b"].view, win.pages["if_power_sweep"].view
    assert "未扣线损" in zif.leak.horizontalHeaderItem(5).text()
    heads = [pw.p1.horizontalHeaderItem(i).text() for i in range(pw.p1.columnCount())]
    assert sum("链路" in h and "已扣线损" in h for h in heads) == 2


def _row(path="I-I", f_if="1", method="HIGH_SINGLE_TONE", flags=""):
    return {"path": path, "f_tx_GHz": "200", "f_rx_GHz": "200.16", "f_if_GHz": f_if, "sideband": "",
            "measurement_method": method, "flags": flags}


def test_loss_out_of_range_warning(win, qapp, tmp_path, monkeypatch):
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    page._set_loss_rows([_row(flags="")])
    assert not page.loss_warn.isVisibleTo(page)
    # 双音：两条分量 + 一条合计，同一个测点只计 1 个
    oor = "LOSS_OUT_OF_RANGE"
    page._set_loss_rows([_row(method="TWO_TONE_COMPONENT", flags=oor),
                         _row(method="TWO_TONE_COMPONENT", flags=oor),
                         _row(method="TWO_TONE_SUM", flags=oor),
                         _row(f_if="2", flags="")])
    assert page.loss_warn.isVisibleTo(page)
    assert "有 1 个点" in page.loss_warn.text()
    # 载入已有结果同样生效
    d = tmp_path / "old"
    d.mkdir()
    cols = list(_row())
    lines = [",".join(cols)] + [",".join(_row(f_if=str(i), flags=oor)[c] for c in cols) for i in (1, 2)]
    (d / "results.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    page.load_result(str(d))
    assert "有 2 个点" in page.loss_warn.text() and page.loss_warn.isVisibleTo(page)
    # 测试结束后按结果文件重新计数：只有一行时也不能出错
    d1 = tmp_path / "one"
    d1.mkdir()
    (d1 / "results.csv").write_text(lines[0] + "\n" + lines[1] + "\n", encoding="utf-8")
    page._reread_loss_rows(str(d1))
    assert "有 1 个点" in page.loss_warn.text() and page.loss_warn.isVisibleTo(page)
    page.start()
    assert not page.loss_warn.isVisibleTo(page)  # 开始新测试先清零
    assert pump(qapp, lambda: page.worker is None, 120)


def test_loss_warning_after_real_run(win, qapp, tmp_path):
    """仿真跑一次：输出线损表只覆盖 0.1~1 GHz，读数频率 2.16 GHz 的点超范围。"""
    loss = tmp_path / "loss_out_narrow.csv"
    loss.write_text("0.1,3\n1,4\n", encoding="utf-8")
    win.update_common(loss_out_file=str(loss))
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    page.form.set_params(dict(page.form.get_params(), paths=["I-I", "Q-Q"], if_expr="0.16,2"))
    page.run_check()
    page.start()
    assert pump(qapp, lambda: page.worker is None, 120), page.status.text()
    assert page.status.text().startswith("完成"), page.status.text()
    from mixer_bench.core.analysis import loss_out_of_range_count
    from mixer_bench.core.results import read_csv
    n = loss_out_of_range_count(read_csv(os.path.join(page.out_dir, "results.csv")))
    assert n > 0
    assert page.loss_warn.isVisibleTo(page) and f"有 {n} 个点" in page.loss_warn.text()


def test_iq_hint_states(win, qapp, tmp_path):
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    view = page.view
    p = page.form.get_params()
    view.reset(dict(p, paths=["I-I"]))
    assert view.iq_hint.text() == "本次未同时测 I-I 和 Q-Q，不生成此项"
    view.reset(dict(p, paths=["I-I", "Q-Q"]))
    assert view.iq_hint.text() == "测试结束后显示"
    # 载入没有 snapshot.json、没有 iq_balance.csv 的旧结果：只看数据，不看当前表单
    page.form.set_params(dict(p, paths=["I-I", "Q-Q"]))
    d = tmp_path / "old_iq"
    d.mkdir()
    cols = list(_row())
    (d / "results.csv").write_text(",".join(cols) + "\n" + ",".join(_row()[c] for c in cols) + "\n",
                                   encoding="utf-8")
    page.load_result(str(d))
    assert view.iq_hint.text() == "本结果没有 I/Q 一致性数据"


@pytest.mark.parametrize("size", [(1480, 900), (1280, 780)])
def test_pages_fit_window_sizes(win, qapp, size):
    win.resize(*size)
    win.show()
    for key in TEST_TYPES:
        win.open_test(key)
        qapp.processEvents()
        assert win.minimumSizeHint().width() <= size[0]
        assert win.minimumSizeHint().height() <= size[1]
    win.show_ledger()
    qapp.processEvents()
    assert win.minimumSizeHint().width() <= size[0]
    assert win.minimumSizeHint().height() <= size[1]
    win.show_bench()
    qapp.processEvents()
    assert win.width() == size[0] and win.height() == size[1]
    win.hide()


def test_sa_settings_shown_read_only_and_updated_by_read_back(win, qapp):
    bp = win.bench_page
    assert all(isinstance(w, QtWidgets.QLabel) for w in bp.sa_readback.values())
    assert bp.sa_readback["sa_span_mhz"].text() == f"{win.cfg['common']['sa_span_mhz']:g} MHz"
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    page.bridge.sa_settings.emit({"sa_span_mhz": 5.0, "sa_avg": 4, "sa_preamp": "ON"})
    qapp.processEvents()
    assert win.cfg["common"]["sa_span_mhz"] == 5.0
    assert bp.sa_readback["sa_span_mhz"].text() == "5 MHz"
    assert bp.sa_readback["sa_avg"].text() == "4"
    assert bp.sa_readback["sa_preamp"].text() == "ON"


@pytest.mark.parametrize("key", list(TEST_TYPES))
def test_old_preset_sa_override_dropped(win, key):
    win.open_test(key)
    form = win.pages[key].form
    form.set_params(dict(TEST_TYPES[key].default_params(), sa={"span_mhz": 9.0}))
    assert "sa" not in form.get_params()


def test_history_page_chinese_display_and_open_in_app(win, qapp, tmp_path, monkeypatch):
    # 空记录时仍显示中文表头、无内部术语，且操作按钮置灰
    win.show_ledger()
    led = win.ledger
    assert led.table.rowCount() == 0
    assert led.table.columnCount() == 9
    assert "还没有测试记录" in led.source.text()
    assert "batch_summary" not in led.source.text()
    assert not led.btn_view.isEnabled() and not led.btn_dir.isEnabled()

    # 跑一次零中频仿真（测完后器件编号保持 UT_001 不变）
    win.update_common(dut_id="UT_001")
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    page.form.set_params(dict(page.form.get_params(), paths=["I-I", "Q-Q"], if_expr="0.1,1"))
    page.run_check()
    page.start()
    assert pump(qapp, lambda: page.worker is None, 120), page.status.text()
    saved_a = page.out_dir
    assert page.dut.text() == "UT_001"

    # 手动输入下一个器件编号并改中频点数跑记录 B，方便断言读取失败后测试页仍停留在 A
    page.dut.setText("UT_002")
    page.dut.textEdited.emit("UT_002")
    page.form.set_params(dict(page.form.get_params(), paths=["I-I", "Q-Q"], if_expr="0.1,1,2,3"))
    page.run_check()
    page.start()
    assert pump(qapp, lambda: page.worker is None, 120), page.status.text()
    saved_b = page.out_dir

    # 手动改写下一次的器件编号和备注，回看历史后不应被覆盖
    page.dut.setText("MANUAL_99")
    page.dut.textEdited.emit("MANUAL_99")
    page.note.setText("人工备注")
    page.note.textEdited.emit("人工备注")

    win.show_ledger()
    assert led.table.rowCount() == 2
    row_texts = [led.table.item(1, c).text() for c in range(led.table.columnCount())]
    assert row_texts[1] == "UT_001"
    assert row_texts[2] == "零中频背靠背"
    assert row_texts[7] == "仿真"
    assert "zif_b2b" not in " ".join(row_texts) and "SIMULATION" not in " ".join(row_texts)

    # 先在仿真模式下双击载入仿真历史记录 A（UT_001）：横幅蓝色，底部保留手填的 MANUAL_99 / 人工备注
    led._on_double_click(1, 0)
    assert win.stack.currentWidget() is page
    assert page.out_dir == saved_a
    assert page.history_banner.isVisibleTo(page)
    assert "UT_001" in page.history_banner.text() and "仿真数据" in page.history_banner.text()
    assert "#fff3e0" not in page.history_banner.styleSheet()
    assert page.dut.text() == "MANUAL_99" and page.note.text() == "人工备注"
    a_table_rows = page.view.table.rowCount()
    assert a_table_rows == 4  # 2 通道 × 2 中频

    # 切到实机模式时横幅立即变橙色警示；切回仿真模式恢复蓝色
    win.update_common(simulate=False)
    assert "#fff3e0" in page.history_banner.styleSheet()
    win.update_common(simulate=True)
    assert "#fff3e0" not in page.history_banner.styleSheet()

    # 切回历史页，模拟记录 B 的主结果文件与附属统计文件读取失败：应弹错、留在历史页、测试页数据表和目录仍停留在 A
    win.show_ledger()
    warns = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a, **k: warns.append(a))
    import mixer_bench.ui.result_views as rvmod
    orig_read_csv = rvmod.read_csv

    def fail_main_b(path):
        if os.path.normcase(str(path)).startswith(os.path.normcase(saved_b)) and str(path).endswith("results.csv"):
            raise PermissionError("file locked")
        return orig_read_csv(path)

    monkeypatch.setattr(rvmod, "read_csv", fail_main_b)
    led._on_double_click(0, 0)
    assert warns and win.stack.currentWidget() is led
    assert page.out_dir == saved_a and page.view.table.rowCount() == a_table_rows

    warns.clear()

    def fail_aux_b(path):
        if os.path.normcase(str(path)).startswith(os.path.normcase(saved_b)) and str(path).endswith("iq_balance.csv"):
            raise PermissionError("aux locked")
        return orig_read_csv(path)

    monkeypatch.setattr(rvmod, "read_csv", fail_aux_b)
    led._on_double_click(0, 0)
    assert warns and win.stack.currentWidget() is led
    assert page.out_dir == saved_a and page.view.table.rowCount() == a_table_rows
    assert "UT_001" in page.history_banner.text()

    # 正常载入记录 B 时每个文件只读盘一次（不二次读盘）
    read_counts = {}

    def count_reads(path):
        key = os.path.basename(str(path))
        read_counts[key] = read_counts.get(key, 0) + 1
        return orig_read_csv(path)

    monkeypatch.setattr(rvmod, "read_csv", count_reads)
    led._on_double_click(0, 0)
    assert win.stack.currentWidget() is page and page.out_dir == saved_b
    assert page.view.table.rowCount() == 8  # 2 通道 × 4 中频
    assert all(cnt == 1 for cnt in read_counts.values()), read_counts
    monkeypatch.setattr(rvmod, "read_csv", orig_read_csv)
    win.show_ledger()

    # Ctrl 取消选中后按钮置灰，点击不再打开原记录
    led.table.selectRow(0)
    assert led.btn_view.isEnabled() and led.btn_dir.isEnabled()
    led.table.clearSelection()
    assert not led.btn_view.isEnabled() and not led.btn_dir.isEnabled()
    led.view_selected()
    assert win.stack.currentWidget() is led

    # 取消与中止在历史表中区分显示，旧版台账可只读查看并返回
    legacy_csv = tmp_path / "batch_summary.csv"
    legacy_csv.write_text(
        "time,dut_id,paths,min_loss_dB,avg_loss_dB,max_loss_dB,verdict,status,acquisition_mode,result_dir\n"
        f"2026-12-10 10:00:00,OLD_01,I-I,18.5,19.2,20.1,PASS,completed,HARDWARE,{tmp_path / 'missing_dir'}\n"
        f"2026-12-10 10:05:00,OLD_02,I-I,,,,已中止,cancelled,HARDWARE,{tmp_path / 'missing_dir'}\n"
        f"2026-12-10 10:06:00,OLD_03,I-I,,,,仿真-已中止,cancelled,SIMULATION,{tmp_path / 'missing_dir'}\n"
        f"2026-12-10 10:07:00,OLD_04,I-I,,,,已中止,stopped,HARDWARE,{tmp_path / 'missing_dir'}\n",
        encoding="utf-8-sig",
    )
    led.load_legacy(str(legacy_csv))
    assert led.btn_back.isVisibleTo(led)
    assert led.table.rowCount() == 4
    assert led.table.item(3, 6).text() == "合格" and led.table.item(3, 7).text() == "实机"
    assert led.table.item(2, 6).text() == "已取消"
    assert led.table.item(1, 6).text() == "仿真-已取消"
    assert led.table.item(0, 6).text() == "已中止"
    warns.clear()
    led._on_double_click(3, 0)
    assert warns and win.stack.currentWidget() is led
    led.refresh()
    assert not led.btn_back.isVisibleTo(led)
    assert led.table.rowCount() == 2

    # 重新开始新测试时历史横幅自动隐藏
    win.update_common(simulate=True)
    win.open_test("zif_b2b")
    page.start()
    assert not page.history_banner.isVisibleTo(page)
    assert pump(qapp, lambda: page.worker is None, 120)


def test_status_dot_jump_and_live_loss_dot(win, qapp, tmp_path):
    from mixer_bench.ui import theme
    # 初始未加载线损文件：橙灯
    assert theme.ORANGE in win.dots["loss"].text()
    f_in = tmp_path / "in.csv"
    f_out = tmp_path / "out.csv"
    f_in.write_text("0.1,1.0\n5,2.0\n", encoding="utf-8")
    f_out.write_text("0.1,1.5\n5,2.5\n", encoding="utf-8")
    win.update_common(loss_in_file=str(f_in), loss_out_file=str(f_out))
    assert theme.GREEN in win.dots["loss"].text()
    # 损坏的线损文件显示红灯，清除后回橙灯
    win.update_common(loss_in_file=str(tmp_path / "missing.csv"))
    assert theme.RED in win.dots["loss"].text()
    win.update_common(loss_in_file="")
    assert theme.ORANGE in win.dots["loss"].text()

    # 从其他页点击状态灯跳到台架页第 1 标签
    win.open_test("zif_b2b")
    win.bench_page.tabs.setCurrentIndex(1)
    win.dots["tx"].clicked.emit()
    assert win.stack.currentWidget() is win.bench_page
    assert win.bench_page.tabs.currentIndex() == 0

    # 已在台架页且正在编辑 IP（尚未按回车）：点状态灯保留并提交编辑，不被旧配置冲掉
    win.bench_page.w["tx_ip"].setFocus()
    win.bench_page.w["tx_ip"].setText("10.0.0.88")
    win.dots["loss"].clicked.emit()
    assert win.bench_page.w["tx_ip"].text() == "10.0.0.88"


def test_scan_dialog_safety_and_mode_switch(win, qapp, monkeypatch):
    bp = win.bench_page
    # 弹窗内按钮全部禁用 autoDefault，且保留真实接线的紧急关 RF 入口
    assert bp.btn_scan_rf is not None
    assert all(not b.autoDefault() for b in bp.scan_dialog.findChildren(QtWidgets.QPushButton))
    bench = win.get_bench(connect=True)
    rf_calls = []
    orig_rf_off = bench.all_rf_off
    with monkeypatch.context() as mp:
        mp.setattr(bench, "all_rf_off", lambda: (rf_calls.append(True) or orig_rf_off()))
        bp.btn_scan_rf.click()
        assert pump(qapp, lambda: bool(rf_calls), 10)

    # 仿真模式下扫描后禁止指派写入实机配置；关闭弹窗/切换模式后迟到的仿真回调被丢弃
    bp._scan()
    assert pump(qapp, lambda: bp.btn_scan.isEnabled(), 20)
    assert bp._found_items and all(not b.isEnabled() for b in bp.assign_btns.values())
    old_ip = win.common()["tx_ip"]
    bp.found.selectRow(0)
    bp._assign("tx")
    assert win.common()["tx_ip"] == old_ip

    # 扫描中关闭弹窗：重置状态文字，不遗留“正在扫描”
    bp.btn_scan.setEnabled(False)
    bp.scan_status.setText("正在扫描 192.168.1.0/24 …")
    bp._on_scan_dialog_closed()
    assert bp.scan_status.text() == "已停止扫描"
    bp.btn_scan.setEnabled(True)

    stale_token = bp._scan_token
    # 蜂鸣成功更新表格“当前状态”，过期蜂鸣成功/失败回调不覆盖新扫描状态
    bp.found.selectRow(0)
    addr0 = bp.found.item(0, 0).text()
    bp._on_scan_log(f"__BEEP__|{stale_token}|0|{addr0}|BEEP_LIVE_OK")
    assert bp.found.item(0, 3).text() == "BEEP_LIVE_OK"
    win.update_common(simulate=False)
    bp.load(win.common())
    assert bp.found.rowCount() == 0 and not bp._found_items
    assert not bp.btn_beep.isEnabled() and all(not b.isEnabled() for b in bp.assign_btns.values())
    bp.scan_status.setText("新状态")
    bp._on_scan_log(f"__BEEP__|{stale_token}|0|{addr0}|OLD_BEEP")
    bp._on_scan_log(f"__BEEP_ERR__|{stale_token}|蜂鸣失败：timeout")
    assert bp.scan_status.text() == "新状态"
    from types import SimpleNamespace
    bp._scan_found((stale_token, SimpleNamespace(ip="192.168.1.99", port=5025, model="SIM", kind="SG", summary="")))
    assert bp.found.rowCount() == 0 and not bp._found_items

    # 实机指派：update_common 失败时不误报成功，成功时更新卡片
    bp._found_items = [SimpleNamespace(ip="10.0.0.55", port=5025, mult=16, sa_preset=None)]
    bp.found.setRowCount(1)
    bp.found.selectRow(0)
    assert bp.btn_beep.isEnabled() and all(b.isEnabled() for b in bp.assign_btns.values())
    with monkeypatch.context() as mp:
        mp.setattr(win, "update_common", lambda **ch: False)
        bp._assign("tx")
        assert "未能切换" in bp.scan_status.text()
    bp._assign("tx")
    assert "已将 10.0.0.55:5025 设为发端本振" in bp.scan_status.text()
    assert bp.w["tx_ip"].text() == "10.0.0.55"

    # 解锁功率上限后关闭解锁失败回滚再关闭：界面与配置保持一致
    win.update_common(simulate=True, unlock_pmax=True, tx_pmax=10.0)
    bp.load(win.common())
    assert bp.w["tx_pmax"].value() == 10.0
    with monkeypatch.context() as mp:
        mp.setattr(win, "update_common", lambda **ch: (bp.load(win.common()) or False))
        bp.w["unlock_pmax"].setChecked(False)
        assert bp.w["unlock_pmax"].isChecked() and bp.w["tx_pmax"].value() == 10.0
    bp.w["unlock_pmax"].setChecked(False)
    assert not win.common()["unlock_pmax"] and win.common()["tx_pmax"] == 3.0

    # 断开连接后迟到的在线状态回调不能把顶栏灯染绿
    win._close_bench()
    win._on_status({"tx": {"connected": True}, "rx": {"connected": True},
                    "if": {"connected": True}, "sa": {"connected": True}})
    from mixer_bench.ui import theme
    assert theme.GREEN not in win.dots["tx"].text()


def test_external_load_mixed_and_legacy_banner(win, qapp, tmp_path, monkeypatch):
    # 跑一次功率扫描（snapshot.plan[0]["mode"] == "ZIF"），外部目录载入应准确识别为功率扫描
    win.open_test("if_power_sweep")
    pw_page = win.pages["if_power_sweep"]
    pw_page.form.set_params(dict(pw_page.form.get_params(), paths=["I-I"], p_start=-25.0, p_stop=-23.0, p_step=1.0))
    pw_page.start()
    assert pump(qapp, lambda: pw_page.worker is None, 120)
    pw_dir = pw_page.out_dir

    win.show_ledger()
    assert win.ledger.load_external_result(pw_dir)
    assert win.stack.currentWidget() is pw_page

    # 混合结果目录：即使已加载线损文件，载入和重算均按混合目录拦截且不调用 recalc_losses
    loss_f = tmp_path / "loss_ok.csv"
    loss_f.write_text("0.1,1\n5,2\n", encoding="utf-8")
    win.update_common(loss_out_file=str(loss_f))
    warns = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a, **k: warns.append(a))
    import mixer_bench.core.results as resmod
    recalc_called = []
    monkeypatch.setattr(resmod, "recalc_losses", lambda *a, **k: recalc_called.append(True))
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    (mixed / "results.csv").write_text("mode,f_if_GHz\nZIF,1\n", encoding="utf-8-sig")
    (mixed / "power_sweep.csv").write_text("f_if_GHz\n1\n", encoding="utf-8-sig")
    win.show_ledger()
    assert not win.ledger.load_external_result(str(mixed))
    assert warns and "多种结果文件" in warns[-1][2] and win.stack.currentWidget() is win.ledger
    warns.clear()
    assert win.ledger.recalc_losses_ui(str(mixed)) is None
    assert warns and "多种结果文件" in warns[-1][2] and not recalc_called

    # 无快照外差结果：按数值去重推断横轴（含 1 与 1.0 等价），不借用当前表单设置
    win.open_test("het_b2b")
    het_page = win.pages["het_b2b"]
    het_page.form.set_params(dict(het_page.form.get_params(), lo_tx_scan=True, if_expr="1"))
    het_nosnap = tmp_path / "het_nosnap"
    het_nosnap.mkdir()
    (het_nosnap / "results.csv").write_text(
        "mode,path,f_tx_GHz,f_rx_GHz,f_if_GHz,sideband,f_out_exp_GHz,p_out_meas_dBm,loss_in_dB,loss_out_dB,conv_loss_dB,flags\n"
        "HET,I-I,200,205,1,USB,4,-35,1,1,13,\n"
        "HET,I-I,200,205,2,USB,3,-35,1,1,13,\n"
        "HET,I-I,200,205,3,USB,2,-35,1,1,13,\n", encoding="utf-8-sig")
    assert win.ledger.load_external_result(str(het_nosnap))
    assert not het_page.view.x_tx

    het_tx_scan = tmp_path / "het_tx_scan"
    het_tx_scan.mkdir()
    (het_tx_scan / "results.csv").write_text(
        "mode,path,f_tx_GHz,f_rx_GHz,f_if_GHz,sideband,f_out_exp_GHz,p_out_meas_dBm,loss_in_dB,loss_out_dB,conv_loss_dB,flags\n"
        "HET,I-I,200,205,1,USB,4,-35,1,1,13,\n"
        "HET,I-I,201,206,1.0,USB,4,-35,1,1,13,\n", encoding="utf-8-sig")
    het_page.form.set_params(dict(het_page.form.get_params(), lo_tx_scan=False))
    assert win.ledger.load_external_result(str(het_tx_scan))
    assert het_page.view.x_tx

    # 旧版 run_snapshot.json 仿真模式与模式缺失在实机下均橙色警示
    legacy_sim = tmp_path / "legacy_sim"
    legacy_sim.mkdir()
    (legacy_sim / "results.csv").write_text(
        "mode,path,f_tx_GHz,f_rx_GHz,f_if_GHz,sideband,f_out_exp_GHz,p_out_meas_dBm,loss_in_dB,loss_out_dB,conv_loss_dB,flags\n"
        "ZIF,I-I,200,200.16,1,USB,1.16,-35,1,1,13,\n", encoding="utf-8-sig")
    (legacy_sim / "run_snapshot.json").write_text(
        '{"configuration":{"dut_id":"OLD_SIM"},"acquisition_mode":"SIMULATION"}', encoding="utf-8")
    win.update_common(simulate=False)
    assert win.ledger.load_external_result(str(legacy_sim))
    zif_page = win.pages["zif_b2b"]
    assert "OLD_SIM" in zif_page.history_banner.text() and "仿真数据" in zif_page.history_banner.text()
    assert "#fff3e0" in zif_page.history_banner.styleSheet()

    unknown_dir = tmp_path / "unknown_mode"
    unknown_dir.mkdir()
    (unknown_dir / "results.csv").write_text(
        "mode,path,f_tx_GHz,f_rx_GHz,f_if_GHz,sideband,f_out_exp_GHz,p_out_meas_dBm,loss_in_dB,loss_out_dB,conv_loss_dB,flags\n"
        "ZIF,I-I,200,200.16,1,USB,1.16,-35,1,1,13,\n", encoding="utf-8-sig")
    assert win.ledger.load_external_result(str(unknown_dir))
    assert "模式未知" in zif_page.history_banner.text()
    assert "#fff3e0" in zif_page.history_banner.styleSheet()


def test_corner_dir_button_and_long_preview_bounds(win, qapp, tmp_path):
    win.resize(1280, 780)
    win.show()
    # 四类测试页右上角“打开目录”按钮均不超出标签页边界
    for key in TEST_TYPES:
        win.open_test(key)
        qapp.processEvents()
        page = win.pages[key]
        geo = page.btn_dir.geometry()
        assert geo.y() >= 0 and geo.right() <= page.view.tabs.width() + 2, (key, geo)
    # 模拟大量线损缺失点与多行提示：自检框限高不挤占参数区，超长文本可滚动；出错时开始按钮悬停给原因
    narrow = tmp_path / "narrow.csv"
    narrow.write_text("0.1,1\n0.2,1\n", encoding="utf-8")
    win.update_common(loss_in_file=str(narrow), loss_out_file=str(narrow))
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    page.form.set_params(dict(page.form.get_params(), if_expr="0.5:0.05:10.0"))
    page.run_check()
    qapp.processEvents()
    assert page.preview_box.height() <= 190
    page.preview.setText("<br>".join(f"提示行 {i}" for i in range(25)))
    qapp.processEvents()
    sb = page.preview_box.verticalScrollBar()
    assert sb.maximum() > 0
    # 正常与异常长提示更新后：仍有垂直滚动条，且滚动位置置顶（避免漏检 setValue(0)）
    from types import SimpleNamespace
    orig_check = page.tt.check
    page.tt.check = lambda p, c: SimpleNamespace(
        errors=[], warnings=[f"警告 {i}" for i in range(15)], n_points=10, est_seconds=1.0, preview_lines=["概要"])
    try:
        sb.setValue(sb.maximum())
        page.run_check()
        qapp.processEvents()
        assert sb.maximum() > 0 and sb.value() == 0
        long_err = "；".join(f"参数检查异常明细第{i}项：通道与频点配置不合法" for i in range(18))
        page.tt.check = lambda p, c: (_ for _ in ()).throw(RuntimeError(long_err))
        sb.setValue(sb.maximum())
        page.run_check()
        qapp.processEvents()
        assert sb.maximum() > 0 and sb.value() == 0
    finally:
        page.tt.check = orig_check

    page.form.set_params(dict(page.form.get_params(), if_expr=""))
    page.run_check()
    qapp.processEvents()
    assert not page.btn_start.isEnabled() and "暂不能开始" in page.btn_start.toolTip()

    # 实时与 CSV 回读表精度一致：频率保留 9 位小数去尾零，功率/损耗统一两位小数
    from mixer_bench.ui.ledger_page import _fmt_loss
    from mixer_bench.ui.widgets import format_cell_value
    assert format_cell_value("f_rx_GHz", 200.16) == "200.16"
    assert format_cell_value("f_if_GHz", 1.0000001) == "1.0000001"
    assert format_cell_value("conv_loss_dB", 17.075769) == "17.08"
    assert format_cell_value("p_out_meas_dBm", "-43.078") == "-43.08"
    assert _fmt_loss({"min_loss_dB": "15.77", "max_loss_dB": "17.67", "avg_loss_dB": "17.075769230769232"}) == "15.77～17.67（均 17.08）"

    # 结束时即使结果展示出错，RF OFF 未确认仍必须弹严重告警；载入历史后悬停随之更新
    crit = []
    orig_crit = QtWidgets.QMessageBox.critical
    orig_fin = page.view.on_finished
    QtWidgets.QMessageBox.critical = lambda *a, **k: crit.append(a)
    page.view.on_finished = lambda *a, **k: (_ for _ in ()).throw(PermissionError("locked"))
    try:
        from types import SimpleNamespace
        page._on_done(SimpleNamespace(
            status="error", out_dir="", summary={"verdict": "失败"},
            error="计划功率超限 | RF OFF 未能全部确认"))
        assert crit and "RF OFF" in crit[-1][2]
        assert "RF OFF 未能全部确认" in page.status.toolTip()
    finally:
        QtWidgets.QMessageBox.critical = orig_crit
        page.view.on_finished = orig_fin
    d_ok = tmp_path / "ok_tip"
    d_ok.mkdir()
    (d_ok / "results.csv").write_text(
        "mode,path,f_tx_GHz,f_rx_GHz,f_if_GHz,sideband,f_out_exp_GHz,p_out_meas_dBm,loss_in_dB,loss_out_dB,conv_loss_dB,flags\n"
        "ZIF,I-I,200,200.16,1,USB,1.16,-35,1,1,13,\n", encoding="utf-8-sig")
    assert page.load_result(str(d_ok))
    assert "RF OFF" not in page.status.toolTip()
    win.hide()


def test_radio_groups_round_trip_and_signal_count(win):
    bp = win.bench_page
    peak = bp.w["sa_peak_mode"]
    assert isinstance(peak, RadioGroup)
    assert isinstance(bp.w["sa_preset"], QtWidgets.QComboBox)
    assert [b.text() for b in peak.buttons.values()] == ["找峰值 (PEAK)", "固定频点 (FIXED)"]
    calls = []
    bp.common_changed.connect(calls.append)
    peak.buttons["FIXED"].click()
    peak.buttons["FIXED"].click()
    assert calls == [{"sa_peak_mode": "FIXED"}]
    bp.load(dict(win.common(), sa_peak_mode="PEAK"))
    assert peak.currentData() == "PEAK" and len(calls) == 1
    modes = {"lo_mode": ["ZIF", "HET"], "sideband": ["AUTO", "USB", "LSB"]}
    cases = {"zif_b2b": {"zif_measure_mode": ["HIGH", "SUM"]},
             "het_b2b": {"sideband": ["AUTO", "USB", "LSB", "BOTH"], "judge_sideband": ["BOTH", "USB", "LSB"]},
             "if_power_sweep": modes, "lo_drive_sweep": dict(modes, sweep_target=["TX_LO", "RX_LO", "TX_THEN_RX"])}
    for key, fields in cases.items():
        win.open_test(key)
        page = win.pages[key]
        assert isinstance(page.preset, QtWidgets.QComboBox)
        assert "固定频点" in page.preview.text()
        form = page.form
        assert not form.findChildren(QtWidgets.QComboBox)
        changes = []
        form.changed.connect(lambda: changes.append(True))
        for field, options in fields.items():
            group = form._fields[field]
            assert isinstance(group, RadioGroup) and list(group.buttons) == options
            for option in options:
                changed = group.currentData() != option
                changes.clear()
                group.buttons[option].click()
                assert form.get_params()[field] == option
                assert len(changes) == int(changed)
                if field == "lo_mode":
                    assert form._fields["sideband"].isHidden() == (option == "ZIF")
        params = form.get_params()
        changes.clear()
        form.set_params(params)
        assert form.get_params() == params and len(changes) == 1
        if hasattr(form, "adv_box"):
            title = form.adv_box.toggle.text()
            assert ("双音功率和" if key == "zif_b2b" else "双边带") in title
            form._fields["max_loss_limit"].setValue(32.5)
            assert "32.5 dB" in form.adv_box.toggle.text()
            form._fields["enable_limit"].click()
            assert "未启用" in form.adv_box.toggle.text() and not form._fields["max_loss_limit"].isEnabled()
            assert not form.adv_box.is_expanded()
    assert len(win.findChildren(RadioGroup)) == 9
    assert len(win.findChildren(QtWidgets.QComboBox)) == 5


def _wheel(widget, delta=-120):
    # 从窗口派发真实滚轮事件，直接给子控件 sendEvent 不会走 Qt 的父级滚动分发。
    window = widget.window()
    pos = widget.mapTo(window, widget.rect().center())
    QtTest.QTest.wheelEvent(window.windowHandle(), pos, QtCore.QPoint(0, delta))


def test_guarded_wheels_and_preset(win, qapp):
    win.resize(1280, 780)
    win.show()
    qapp.processEvents()
    bp = win.bench_page
    for key in ("tx_port", "tx_pmax", "sa_preset"):
        w = bp.w[key]
        assert w.focusPolicy() == QtCore.Qt.StrongFocus
        get = w.currentData if isinstance(w, QtWidgets.QComboBox) else w.value
        before = get()
        bp.btn_conn.setFocus()
        _wheel(w)
        assert get() == before
        w.setFocus(QtCore.Qt.TabFocusReason)
        _wheel(w)
        assert get() == before
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    page.form.adv_box.set_expanded(True)
    qapp.processEvents()
    preset = page.preset
    preset.setFocus()
    page.form._fields["p_if"].setValue(-14)
    before = preset.currentData()
    _wheel(preset)
    assert preset.currentData() == before and page.form.get_params()["p_if"] == -14
    spin = page.form._fields["p_if"]
    scroll = page.form.parent().parent().parent().verticalScrollBar()
    assert scroll.maximum() > 0
    scroll.setValue(0)
    _wheel(spin)
    assert spin.value() == -14
    assert scroll.value() > 0
    scroll.setValue(0)
    QtTest.QTest.mouseClick(spin.lineEdit(), QtCore.Qt.LeftButton)
    _wheel(spin)
    assert spin.value() == -15
    page.note.setFocus()
    _wheel(spin)
    assert spin.value() == -15
    win.hide()


@pytest.mark.parametrize("key,field", [("zif_b2b", "if_expr"), ("lo_drive_sweep", "tx_expr")])
def test_input_rechecks_without_blur_and_requires_dut(win, qapp, key, field):
    win.show()
    win.open_test(key)
    page = win.pages[key]
    line = page.form._fields[field]
    qapp.processEvents()
    line.setFocus()
    original = line.text()
    line.setText("bad")
    assert page._check_timer.isActive() and page._check_timer.interval() == 300
    assert pump(qapp, lambda: not page.btn_start.isEnabled(), 2)
    line.setText(original)
    assert pump(qapp, lambda: page.btn_start.isEnabled(), 2) and line.hasFocus()
    page.dut.setText("   ")
    assert not page.btn_start.isEnabled() and "器件编号" in page.preview.text()
    page.start()
    assert page.worker is None and page.dut.hasFocus()
    page.dut.setText("A")
    assert page.btn_start.isEnabled() and "请填写器件编号" not in page.preview.text()
    win.hide()


def test_bad_drive_cells_survive_navigation_and_block_dependent_pages(win, qapp, tmp_path):
    bp = win.bench_page
    bp.tabs.setCurrentIndex(1)
    rows = [[200, 1, 200.16, 2], [201, -2, 201.16, -1]]
    win.update_common(drive_rows=rows)
    bp.load(win.common())
    for text in ("", "  ", "bad", "nan", "-inf", "1e400"):
        bp.drive.item(1, 2).setText(text)
        assert "第 2 行第 3 列" in bp.drive_warning.text()
        assert bp.drive.item(1, 2).background().color().red() == 255
        assert bp.drive_warning.isVisibleTo(bp)
    bp.drive.item(0, 1).setText("3")
    assert win.common()["drive_rows"] == rows
    for key in TEST_TYPES:
        win.open_test(key)
        page = win.pages[key]
        if key == "lo_drive_sweep":
            assert page.btn_start.isEnabled()
        else:
            assert not page.btn_start.isEnabled()
            assert "本振驱动表第 2 行第 3 列" in page.preview.text()
            assert page.run_check().errors
            page.start()
            assert page.worker is None
        win.show_bench()
        assert bp.drive.item(1, 2).text() == "1e400" and bp.drive.item(0, 1).text() == "3"
    bp.drive.item(1, 2).setText("201.2")
    assert bp.drive_warning.isHidden() and not bp.drive_error
    assert bp.drive.item(1, 2).background().style() == QtCore.Qt.NoBrush
    assert load_config(str(tmp_path / "cfg.json"))["common"]["drive_rows"] == [[200, 3, 200.16, 2], [201, -2, 201.2, -1]]
    assert pump(qapp, lambda: all(p.btn_start.isEnabled() for p in win.pages.values()), 2)
    bp.drive.item(0, 0).setText("200.012345678")
    win.show_ledger()
    win.show_bench()
    bp.drive.item(0, 1).setText("2")
    assert win.common()["drive_rows"][0][0] == 200.012345678


def test_drive_edit_add_paste_and_delete(win, qapp, monkeypatch):
    win.show()
    bp = win.bench_page
    bp.tabs.setCurrentIndex(1)
    table = bp.drive
    qapp.processEvents()
    assert not bp.btn_drive_del.isEnabled()
    bp._drive_add()
    qapp.processEvents()
    assert win.common()["drive_rows"] == [[200, 3, 200, 3]]
    edit = qapp.focusWidget()
    assert isinstance(edit, QtWidgets.QLineEdit) and table.isAncestorOf(edit)
    edit.setText("abc")
    assert bp.drive_error and "第 1 行第 1 列" in bp.drive_warning.text()
    QtTest.QTest.keyClick(edit, QtCore.Qt.Key_Escape)
    qapp.processEvents()
    assert not bp.drive_error and table.item(0, 0).text() == "200"
    warns, signals = [], []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *args: warns.append(args[2]))
    bp.common_changed.connect(signals.append)
    table.setFocus()
    good = "200\t-2\t200.16\t-3\r\n201\t1\t201.16\t2\r\n"
    for bad in ("", "1\t2\t3", "1\t2\t3\t4\t5", good + "2\t\t3\t4", good + "1\t2\tinf\t4",
                good + "1\t2\tnan\t4", good + "1\t2\t3\tabc"):
        warns.clear()
        qapp.clipboard().setText(bad)
        QtTest.QTest.keyClick(table, QtCore.Qt.Key_V, QtCore.Qt.ControlModifier)
        assert warns and "行" in warns[-1] and not signals
        assert table.rowCount() == 1 and table.item(0, 1).text() == "3"
    qapp.clipboard().setText(good)
    QtTest.QTest.keyClick(table, QtCore.Qt.Key_V, QtCore.Qt.ControlModifier)
    assert signals == [{"drive_rows": [[200, -2, 200.16, -3], [201, 1, 201.16, 2]]}]
    table.clearSelection()
    assert not bp.btn_drive_del.isEnabled()
    qapp.clipboard().setText("202\t1\t202.16\t1")
    QtTest.QTest.keyClick(table, QtCore.Qt.Key_V, QtCore.Qt.ControlModifier)
    assert table.rowCount() == 3 and len(signals) == 2
    bp._drive_add()
    qapp.processEvents()
    assert table.currentRow() == 3 and table.currentColumn() == 0
    assert table.item(3, 0).text() == "203"
    edit = qapp.focusWidget()
    qapp.clipboard().setText("204\t0\t204.16\t0\n205\t0\t205.16\t0")
    QtTest.QTest.keyClick(edit, QtCore.Qt.Key_V, QtCore.Qt.ControlModifier)
    qapp.processEvents()
    assert table.rowCount() == 5 and table.item(3, 0).text() == "204" and len(signals) == 4
    table.clearSelection()
    table.selectRow(1)
    sel = QtCore.QItemSelectionModel
    table.selectionModel().select(table.model().index(3, 0), sel.Select | sel.Rows)
    assert bp.btn_drive_del.isEnabled()
    confirms = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *args: confirms.append(args[2]) or QtWidgets.QMessageBox.No)
    bp.btn_drive_del.click()
    assert "2 行" in confirms[0] and table.rowCount() == 5 and len(signals) == 4
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", lambda *args: QtWidgets.QMessageBox.Yes)
    bp.btn_drive_del.click()
    assert [r[0] for r in win.common()["drive_rows"]] == [200, 202, 205]
    assert not bp.btn_drive_del.isEnabled() and len(signals) == 5
    table.selectRow(0)
    bp.btn_drive_del.click()
    assert table.rowCount() == 2 and len(signals) == 6
    table.clearSelection()
    bp._drive_paste("\n".join(f"{i}\t0\t{i}\t0" for i in range(210, 251)))
    bp._drive_add()
    qapp.processEvents()
    assert table.currentRow() == table.rowCount() - 1
    assert table.verticalScrollBar().value() == table.verticalScrollBar().maximum() > 0
    assert table.isAncestorOf(qapp.focusWidget())
    win.hide()


def test_copy_selected_result_cells(qapp):
    table = DictTable(["path", "f_out_meas_GHz", "conv_loss_dB", "flags"])
    for n in range(3):
        table.add_row(dict(path="I-I", f_out_meas_GHz=1.000000001 + n, conv_loss_dB=15.1 + n, flags=""))
    table.setRangeSelected(QtWidgets.QTableWidgetSelectionRange(0, 1, 1, 2), True)
    QtTest.QTest.keyClick(table, QtCore.Qt.Key_C, QtCore.Qt.ControlModifier)
    assert qapp.clipboard().text() == "1.000000001\t15.10\n2.000000001\t16.10"
    table.clearSelection()
    table.item(0, 0).setSelected(True)
    table.item(2, 1).setSelected(True)
    QtTest.QTest.keyClick(table, QtCore.Qt.Key_C, QtCore.Qt.ControlModifier)
    assert qapp.clipboard().text() == "I-I\t\n\t\n\t3.000000001"
    table.deleteLater()


@pytest.mark.parametrize("log", [True, False])
def test_follow_latest_only_when_near_bottom(qapp, log):
    widget = LogView() if log else DictTable(["n"])
    def append(n):
        if log:
            widget.append_line(str(n))
        else:
            widget.add_row({"n": n})

    widget.resize(360, 220)
    widget.show()
    qapp.processEvents()
    bar = widget.verticalScrollBar()
    for n in range(60):
        append(n)
    qapp.processEvents()
    assert bar.value() == bar.maximum() > 10 and not widget.btn_latest.isVisible()
    bar.setValue(3)
    for n in range(60, 80):
        append(n)
    qapp.processEvents()
    assert bar.value() == 3 and widget.btn_latest.isVisible()
    assert widget.viewport().geometry().contains(widget.btn_latest.geometry())
    assert widget.childAt(widget.btn_latest.geometry().center()) is widget.btn_latest
    widget.btn_latest.click()
    assert bar.value() == bar.maximum() and not widget.btn_latest.isVisible()
    bar.setValue(bar.maximum() - 1)
    append(80)
    qapp.processEvents()
    assert bar.value() == bar.maximum()
    widget.resize(360, 140)
    qapp.processEvents()
    assert bar.value() == bar.maximum() and not widget.btn_latest.isVisible()
    widget.close()
    widget.deleteLater()


def test_beep_double_click_and_bench_button_states(win, monkeypatch, qapp):
    from types import SimpleNamespace
    from mixer_bench.instruments import discovery
    bp = win.bench_page
    assert not bp.btn_disc.isEnabled() and win.btn_rf.isEnabled()
    bp.set_status({"tx": {"connected": True}})
    assert bp.btn_disc.isEnabled() and win.btn_rf.isEnabled()
    bp.set_status({})
    assert not bp.btn_disc.isEnabled() and win.btn_rf.isEnabled()
    for key, btn in bp.loss_clear.items():
        assert not btn.isEnabled()
        bp.w[key].setText("   ")
        assert not btn.isEnabled()
        bp.w[key].setText("missing.csv")
        assert btn.isEnabled()
        btn.click()
        assert not bp.w[key].text() and not btn.isEnabled()
    assert not bp.btn_beep.isEnabled()
    for i in range(2):
        bp._scan_found(SimpleNamespace(ip=f"sim-{i}", port=5025, kind="SG"))
    before = win.common()
    calls = []
    monkeypatch.setattr(discovery, "beep", lambda ip, port, simulate: calls.append((ip, simulate)) or "已定位")
    bp.found.selectRow(0)
    assert bp.btn_beep.isEnabled() and all(not b.isEnabled() for b in bp.assign_btns.values())
    bp.found.cellDoubleClicked.emit(1, 2)
    assert pump(qapp, lambda: bp.found.item(1, 3).text() == "已定位", 2)
    assert calls == [("sim-1", True)] and win.common() == before and bp._scan_thread is None
    bp.found.clearSelection()
    assert not bp.btn_beep.isEnabled() and all(not b.isEnabled() for b in bp.assign_btns.values())


@pytest.mark.parametrize("key", [QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter])
def test_enter_legacy_history_preserves_selection(win, qapp, tmp_path, key):
    d = tmp_path / "history"
    d.mkdir()
    (d / "results.csv").write_text("path,f_if_GHz,conv_loss_dB\nI-I,1,18\n", encoding="utf-8-sig")
    path = tmp_path / "batch_summary.csv"
    path.write_text(f"dut_id,result_dir\nold_1,{d}\nold_2,{d}\n", encoding="utf-8-sig")
    win.show()
    win.show_ledger()
    led = win.ledger
    led.load_legacy(str(path))
    led.table.setFocus()
    qapp.processEvents()
    QtTest.QTest.keyClick(led.table, key)
    assert win.stack.currentWidget() is led
    led.table.selectRow(1)
    QtTest.QTest.keyClick(led.table, key)
    assert win.current_key == "zif_b2b" and "old_1" in win.pages["zif_b2b"].history_banner.text()
    win.show_ledger()
    assert led._legacy_path == str(path) and led.table.currentRow() == 1
    assert led._selected_row()["dut_id"] == "old_1" and led.btn_back.isVisible()
    led.btn_back.click()
    assert not led._legacy_path and not led.btn_back.isVisible()
    win.hide()


def test_quick_recalc_missing_files_and_no_overwrite(win, tmp_path, monkeypatch):
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    d = tmp_path / "narrow"
    d.mkdir()
    src = d / "results.csv"
    src.write_text("path,f_if_GHz,f_out_meas_GHz,p_if_actual_dBm,p_out_meas_dBm,flags\n"
                   "I-I,1,1.16,-20,-39,LOSS_OUT_OF_RANGE\n", encoding="utf-8-sig")
    original = src.read_bytes()
    warnings, info = [], []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a: warnings.append(a[1]))
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", lambda *a: info.append(a[1]))
    assert page.load_result(str(d)) and page.btn_recalc.isVisibleTo(page)
    page._set_running(True)
    assert not page.btn_recalc.isEnabled()
    page._set_running(False)
    page.btn_recalc.click()
    assert warnings == ["没有线损文件"]
    loss = tmp_path / "loss.csv"
    loss.write_text("0.1,3\n5,4\n", encoding="utf-8")
    win.update_common(loss_out_file=str(loss))
    page.btn_recalc.click()
    assert info == ["重算完成"]
    out = d / "results_recalc.csv"
    first = out.read_bytes()
    page.btn_recalc.click()
    assert warnings[-1] == "已存在重算文件"
    assert src.read_bytes() == original and out.read_bytes() == first
    page._set_loss_rows([])
    assert page.btn_recalc.isHidden()


def test_power_cards_are_one_curve_even_when_incomplete(win):
    win.open_test("if_power_sweep")
    view = win.pages["if_power_sweep"].view
    view.reset({})
    cards = ("小信号增益", "链路输入 P1dB", "链路输出 P1dB")
    def values():
        return [view.kpis[key].val.text() for key in cards]

    view.on_curve_done("p1db", dict(path="I-I", f_if_GHz=1, g0_dB=-20, ip1db_dut_dBm=-11,
                                    op1db_dut_dBm=-32, status="已压缩"))
    assert values() == ["-20.00 dB", "-11.00 dBm", "-32.00 dBm"]
    view.on_curve_done("p1db", dict(path="Q-Q", f_if_GHz=2.125, g0_dB=-25, status="范围内未压缩"))
    assert values() == ["-25.00 dB", "--", "--"]
    assert all(s in view.p1_hint.text() for s in ("Q-Q", "2.125 GHz", "未压缩"))
    view.on_curve_done("p1db", dict(path="I-Q", f_if_GHz="3", g0_dB="nan", ip1db_dut_dBm="inf", op1db_dut_dBm="-inf"))
    assert values() == ["--", "--", "--"] and "I-Q" in view.p1_hint.text()
    assert view.p1.rowCount() == 3
    view.reset({})
    assert view.p1_hint.isHidden() and view.p1.rowCount() == 0


@pytest.mark.parametrize("key", ["zif_b2b", "het_b2b"])
def test_loss_tables_and_distinct_multi_lo_legend(win, key):
    win.open_test(key)
    view = win.pages[key].view
    view.reset(dict(if_expr="1,2", lo_tx_scan=True))
    for tx in (200, 201):
        view.on_row("results", dict(_row(), f_tx_GHz=tx, f_rx_GHz=tx+1, sideband="USB",
                                    f_out_exp_GHz="1.16", f_out_meas_GHz="1.160000002", conv_loss_dB=12))
    for field, title, expected in (("f_out_exp_GHz", "理论频率 GHz", "1.16"),
                                   ("f_out_meas_GHz", "实测频率 GHz", "1.160000002")):
        col = view.table.columns.index(field)
        assert view.table.horizontalHeaderItem(col).text() == title
        assert view.table.item(0, col).text() == expected
    items = [item for item, *_ in view.cs.curves.values()]
    assert len(items) == len(view.pw.plotItem.legend.items) == 2
    assert "200 GHz" in items[0].name() and "201 GHz" in items[1].name()
    assert items[0].opts["symbol"] != items[1].opts["symbol"]
    view.reset(dict(if_expr="1", lo_tx_scan=True))
    if key == "het_b2b":
        for tx in (200, 201):
            view.on_row("results", dict(_row(), f_tx_GHz=tx, f_rx_GHz=tx+1, sideband="USB", conv_loss_dB=12))
        assert len(view.cs.curves) == len(view.pw.plotItem.legend.items) == 1


def test_read_frequency_settings_offline_stub_and_stale_reply(win, qapp, monkeypatch):
    from types import SimpleNamespace
    import threading

    bp = win.bench_page
    assert not bp.btn_read_sa.isEnabled()
    win.update_common(simulate=False, sa_span_mhz=500)
    win.open_test("zif_b2b")
    page = win.pages["zif_b2b"]
    assert not page.btn_start.isEnabled()
    win.show_bench()
    assert not bp.btn_read_sa.isEnabled()
    ready, release = threading.Event(), threading.Event()
    calls = []
    def read():
        calls.append(True)
        ready.set()
        assert release.wait(2)
        return dict(span_mhz=1, rbw_khz=10, vbw_khz=20, ref_dbm=-15, atten_db=10, avg=4, preamp="ON")

    sa = SimpleNamespace(read_settings=read)
    bench = SimpleNamespace(sa=sa, simulation=False, needs_reconnect=lambda *args: False, close=lambda: True)
    win.bench = bench
    win._on_status({"sa": {"connected": True}})
    assert bp.btn_read_sa.isEnabled()
    bp.btn_read_sa.click()
    assert ready.wait(2) and win.reading_sa
    assert not bp.btn_read_sa.isEnabled() and not win.nav.isEnabled() and win.btn_rf.isEnabled()
    win.read_sa_settings()
    assert len(calls) == 1
    release.set()
    assert pump(qapp, lambda: not win.reading_sa and page.btn_start.isEnabled(), 3)
    assert bp.btn_read_sa.isEnabled() and win.nav.isEnabled()
    assert win.common()["sa_span_mhz"] == 1 and win.common()["sa_avg"] == 4
    assert bp.sa_readback["sa_vbw_khz"].text() == "20 kHz"
    warnings = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a: warnings.append(a[2]))
    sa.read_settings = lambda: {"span_mhz": 100, "rbw_khz": float("nan")}
    bp.btn_read_sa.click()
    assert pump(qapp, lambda: not win.reading_sa, 2)
    assert warnings and win.common()["sa_span_mhz"] == 1 and bp.btn_read_sa.isEnabled()
    win._finish_sa_read(object(), {"sa_span_mhz": 99}, "")
    assert win.common()["sa_span_mhz"] == 1
    win._close_bench()
    assert not bp.btn_read_sa.isEnabled()
    win.update_common(simulate=True)
    win.read_sa_settings()
    assert win.bench is None and len(calls) == 1


def test_expanded_pages_at_minimum_size(win, qapp):
    win.resize(1280, 780)
    win.show()

    def check_layout():
        for _ in range(4):
            qapp.processEvents()
        assert win.size() == QtCore.QSize(1280, 780)
        for scroll in win.findChildren(QtWidgets.QAbstractScrollArea):
            if scroll.isVisible():
                assert not scroll.horizontalScrollBar().isVisible()
                assert scroll.horizontalScrollBar().maximum() == 0
        for btn in win.findChildren(QtWidgets.QAbstractButton):
            if btn.isVisible() and btn.text():
                assert btn.width() >= btn.sizeHint().width(), btn.text()
                assert btn.height() >= btn.sizeHint().height(), btn.text()
        for group in win.findChildren(RadioGroup):
            if group.isVisible():
                rects = []
                for button in group.buttons.values():
                    assert group.rect().contains(button.geometry())
                    assert not any(button.geometry().intersects(r) for r in rects)
                    rects.append(button.geometry())

    for index in (0, 1):
        win.bench_page.tabs.setCurrentIndex(index)
        check_layout()
    for key in TEST_TYPES:
        win.open_test(key)
        page = win.pages[key]
        if hasattr(page.form, "adv_box"):
            page.form.adv_box.set_expanded(True)
        if key == "het_b2b":
            page.form._fields["sideband"].set_value("BOTH")
        if "lo_mode" in page.form._fields:
            page.form._fields["lo_mode"].set_value("HET")
        page.run_check()
        check_layout()
        assert not page.view.tabs.tabBar().geometry().intersects(page.btn_dir.geometry())
        assert page.preview_box.verticalScrollBar().maximum() == 0
    win.show_ledger()
    check_layout()
    win.hide()


def test_many_lo_frequencies_keep_separate_legend_entries(win, qapp):
    win.resize(1280, 780)
    win.show()
    win.open_test("zif_b2b")
    view = win.pages["zif_b2b"].view
    view.reset({})
    for tx in range(200, 217):
        for path in ("I-I", "Q-Q"):
            view.on_row("results", dict(_row(path), f_tx_GHz=tx, f_rx_GHz=tx+0.16, conv_loss_dB=17.5))
    qapp.processEvents()
    legend = view.pw.plotItem.legend
    assert len(legend.items) == len(view.cs.curves) == 34
    assert legend.geometry().height() < view.pw.height()
    assert legend.geometry().width() < view.pw.width()
    view.reset({})
    assert not legend.items and legend.columnCount == 1
    win.hide()
