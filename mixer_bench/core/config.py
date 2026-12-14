"""Versioned configuration persistence and read-only legacy import."""

from __future__ import annotations

import json
import math
from copy import deepcopy
import os
import tempfile
from pathlib import Path

from . import engine as legacy


class ConfigError(ValueError):
    pass


COMMON_DEFAULTS = {
    "tx_ip": "192.168.1.101", "tx_port": 5025, "tx_mult": 16, "tx_pmax": 3.0,
    "rx_ip": "192.168.1.102", "rx_port": 5025, "rx_mult": 16, "rx_pmax": 3.0,
    "if_ip": "192.168.1.103", "if_port": 5025, "if_mult": 1, "if_pmax": -7.0,
    "check_mult": True, "unlock_pmax": False,
    "sa_ip": "192.168.1.104", "sa_port": 5025, "sa_preset": "Keysight N90xx",
    "sa_fmin": 0.01, "sa_fmax": 50.0, "sa_span_mhz": 2.0, "sa_rbw_khz": 10.0,
    "sa_vbw_khz": 10.0, "sa_ref": 0.0, "sa_atten": 10.0, "sa_preamp": "OFF",
    "sa_avg": 1, "sa_peak_mode": "PEAK", "noise_thr": -85.0, "simulate": True,
    "scan_subnet": "192.168.1.0/24", "scan_port": 5025, "lo_fmin": 195.0,
    "lo_fmax": 225.0, "settle_lo": 0.2, "settle_if": 0.2, "prompt_path": True,
    "rf_off_end": True, "out_root": "Results", "loss_in_file": "", "loss_out_file": "",
    "drive_rows": [], "dut_id": "P1_200", "dut_note": "",
}

ZIF_DEFAULTS = {
    "lo_tx_scan": False, "lo_tx_fixed": 200.0, "lo_tx_start": 200.0,
    "lo_tx_stop": 216.0, "lo_tx_step": 1.0, "lo_offset_mhz": 160.0,
    "lo_offset_max_mhz": 500.0, "paths": ["I-I", "Q-Q"], "if_expr": "0.16,2",
    "p_if": -20.0, "zif_measure_mode": "HIGH", "measure_2xlo_leakage": False,
    "enable_limit": True, "max_loss_limit": 35.0,
}

DEFAULT_CONFIG = {
    "schema_version": 1,
    "common": dict(COMMON_DEFAULTS),
    "presets": {"zif_b2b": {}, "het_b2b": {}, "if_power_sweep": {}, "lo_drive_sweep": {}},
    "last_preset": {},
}


def _validate(config):
    if not isinstance(config, dict) or config.get("schema_version") != 1:
        raise ConfigError("配置版本无效，预期 schema_version=1")
    if not isinstance(config.get("common"), dict):
        raise ConfigError("配置缺少 common 对象")
    if not isinstance(config.get("presets"), dict) or not isinstance(config.get("last_preset"), dict):
        raise ConfigError("配置中的 presets 或 last_preset 格式无效")
    for type_key in ("zif_b2b", "het_b2b", "if_power_sweep", "lo_drive_sweep"):
        if not isinstance(config["presets"].get(type_key, {}), dict):
            raise ConfigError(f"预设类型 {type_key} 格式无效")
    return config


def _parse_legacy_zif_list(raw):
    """将原发布版 zif_list 解析为固定单点或升序等步进扫描。"""
    text = str(raw).strip()
    if not text:
        raise ValueError("zif_list 为空")
    tokens = legacy._tokens(text, (":", "~", "/"))
    if not tokens:
        raise ValueError("zif_list 为空")
    if len(tokens) > 1 and any(ch in tok for tok in tokens for ch in (":", "~", "/")):
        raise ValueError("多段表达式不能自动转换为单一等步进扫描")
    if len(tokens) == 1 and ":" in tokens[0]:
        parts = tokens[0].split(":")
        if len(parts) != 3:
            raise ValueError(f"无法解析 “{text}”")
        try:
            start, step, stop = (float(x) for x in parts)
        except ValueError:
            raise ValueError(f"无法解析 “{text}”") from None
        count = legacy.lo_scan_count(start, stop, step)
        if count > legacy.LO_MAX_PAIRS:
            raise ValueError(f"共 {count} 组，超过上限 {legacy.LO_MAX_PAIRS}")
        if count == 1:
            return False, round(start, 9), None, None, None
        return True, None, round(start, 9), round(stop, 9), round(step, 9)
    if len(tokens) == 1 and "~" in tokens[0] and "/" in tokens[0]:
        span_part, n_part = tokens[0].split("/", 1)
        a_s, b_s = span_part.split("~", 1)
        try:
            start, stop, n = float(a_s), float(b_s), int(n_part)
        except ValueError:
            raise ValueError(f"无法解析 “{text}”") from None
        if not (math.isfinite(start) and math.isfinite(stop)) or n < 1 or start > stop:
            raise ValueError(f"范围或点数无效 “{text}”")
        if n > legacy.LO_MAX_PAIRS:
            raise ValueError(f"共 {n} 组，超过上限 {legacy.LO_MAX_PAIRS}")
        if n == 1 or start == stop:
            return False, round(start, 9), None, None, None
        step = round((stop - start) / (n - 1), 9)
        if legacy.lo_scan_count(start, stop, step) != n:
            raise ValueError(f"无法精确转换为等步进扫描 “{text}”")
        return True, None, round(start, 9), round(stop, 9), step
    pts = legacy.parse_list(text, dedup=True)
    if not pts:
        raise ValueError("zif_list 为空")
    if any(not math.isfinite(f) for f in pts):
        raise ValueError("含非有限数值")
    if len(pts) > legacy.LO_MAX_PAIRS:
        raise ValueError(f"共 {len(pts)} 组，超过上限 {legacy.LO_MAX_PAIRS}")
    if len(pts) == 1:
        return False, pts[0], None, None, None
    diffs = [pts[i + 1] - pts[i] for i in range(len(pts) - 1)]
    if any(d <= 0 for d in diffs):
        raise ValueError("非升序列表，无法转换为扫描")
    step = round(diffs[0], 9)
    if any(abs(d - step) > 1e-6 for d in diffs):
        raise ValueError("非等步进列表，无法转换为等步进扫描")
    if legacy.lo_scan_count(pts[0], pts[-1], step) != len(pts):
        raise ValueError("无法精确转换为等步进扫描")
    gen = legacy.frange(pts[0], pts[-1], step)
    if any(abs(a - b) > 1e-6 for a, b in zip(gen, pts)):
        raise ValueError("无法精确转换为等步进扫描")
    return True, None, pts[0], pts[-1], step


def import_legacy_config(legacy_path):
    try:
        old = json.loads(Path(legacy_path).read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ConfigError(f"旧配置读取失败：{exc}") from exc
    if not isinstance(old, dict):
        raise ConfigError("旧配置顶层必须是对象")

    common = deepcopy(COMMON_DEFAULTS)
    common_keys = set(COMMON_DEFAULTS)
    common.update({key: value for key, value in old.items() if key in common_keys})
    for role in ("tx", "rx", "if"):
        for suffix in ("ip", "port", "mult", "pmax"):
            old_key = f"{role}_{suffix}"
            if old_key in old:
                common[old_key] = old[old_key]
    sa_keys = {key for key in COMMON_DEFAULTS if key.startswith("sa_")}
    common.update({key: value for key, value in old.items() if key in sa_keys})

    zif = deepcopy(ZIF_DEFAULTS)
    mapped = (
        "lo_tx_scan", "lo_tx_fixed", "lo_tx_start", "lo_tx_stop", "lo_tx_step",
        "lo_offset_mhz", "lo_offset_max_mhz", "if_expr", "p_if", "paths",
        "zif_measure_mode", "measure_2xlo_leakage", "enable_limit", "max_loss_limit",
    )
    zif.update({key: old[key] for key in mapped if key in old})
    if not any(key.startswith("lo_tx_") for key in old) and (
        "zif_list" in old or "zif_offset_mhz" in old or "zif_pairs" in old
    ):
        try:
            if "zif_pairs" in old:
                raise ValueError("旧配置含未发布的 zif_pairs，请重新设置本振")
            offset = float(old["zif_offset_mhz"])
            span = float(common["sa_span_mhz"])
            maximum = float(zif["lo_offset_max_mhz"])
            if not all(math.isfinite(value) for value in (offset, span, maximum)) or offset == 0:
                raise ValueError("原频差、Span 或最大频差无效")
            if not 0 < span <= abs(offset) <= maximum:
                raise ValueError("原频差超出 Span 或最大频差限制")
            scan, fixed, start, stop, step = _parse_legacy_zif_list(old["zif_list"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ConfigError(f"旧本振配置迁移失败：{exc}") from exc
        zif.update(lo_tx_scan=scan, lo_offset_mhz=offset)
        if scan:
            zif.update(lo_tx_start=start, lo_tx_stop=stop, lo_tx_step=step)
        else:
            zif["lo_tx_fixed"] = fixed
    return {
        "schema_version": 1,
        "common": common,
        "presets": {"zif_b2b": {"旧版导入": zif}, "het_b2b": {}, "if_power_sweep": {}, "lo_drive_sweep": {}},
        "last_preset": {"zif_b2b": "旧版导入"},
    }


def load_config(path):
    config_path = Path(path)
    if config_path.exists():
        try:
            return _validate(json.loads(config_path.read_text(encoding="utf-8-sig")))
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
            raise ConfigError(f"配置文件损坏：{config_path}: {exc}") from exc
    legacy_path = config_path.with_name("iq_b2b_lite_config.json")
    if legacy_path.exists():
        return import_legacy_config(legacy_path)
    return {
        "schema_version": 1,
        "common": deepcopy(COMMON_DEFAULTS),
        "presets": {key: dict(value) for key, value in DEFAULT_CONFIG["presets"].items()},
        "last_preset": {},
    }


def save_config(path, cfg):
    _validate(cfg)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=target.parent,
            prefix=target.name + ".", suffix=".tmp", delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            json.dump(cfg, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, target)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()
