"""仪器驱动与局域网自动扫描：
- 信号源：Keysight E8257D/E8267D 等 SCPI 信号源（原始 TCP socket，默认端口 5025）
- 频谱仪：Keysight N9030B / R&S FSW / 通用 SCPI 频谱仪（含单次抓谱 Trace）
- 自动发现：多线程局域网 SCPI 探测、自动识别信号源/频谱仪、蜂鸣定位、倍频同步
- 仿真台架：离线调试与界面验证

安全约定：信号源功率只能通过 set_power() 设置，驱动内部对上限做硬钳位；
如果仪器开启了功率偏置(Offset)，同时保证"显示值"和"实际输出值"都不超过上限。
"""
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from functools import wraps
import ipaddress
import math
import random
import re
import socket
import threading
import time

import numpy as np

try:
    import psutil
except ImportError:
    psutil = None


def _locked(method):
    @wraps(method)
    def guarded(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return guarded


class InstrumentError(Exception):
    pass


class ScpiSocket:
    def __init__(self, host, port=5025, timeout=20.0, connect_timeout=5.0):
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self.connect_timeout = float(connect_timeout)
        self.sock = None
        self._buf = b""
        self._lock = threading.RLock()

    def open(self):
        with self._lock:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
            self.sock.settimeout(self.timeout)
            self._buf = b""

    def close(self):
        with self._lock:
            if self.sock:
                try:
                    self.sock.close()
                finally:
                    self.sock = None

    def write(self, cmd):
        with self._lock:
            if not self.sock:
                raise InstrumentError(f"{self.host}:{self.port} 未连接")
            self.sock.sendall((cmd + "\n").encode("ascii"))

    def query(self, cmd):
        with self._lock:
            self.write(cmd)
            while b"\n" not in self._buf:
                chunk = self.sock.recv(65536)
                if not chunk:
                    raise InstrumentError(f"{self.host}:{self.port} 连接断开")
                self._buf += chunk
            line, self._buf = self._buf.split(b"\n", 1)
            return line.decode("ascii", errors="replace").strip()

    def query_safe(self, cmd, default=""):
        try:
            return self.query(cmd)
        except Exception:
            return default


def _to_float(s, default=0.0):
    try:
        return float(s)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- 局域网自动扫描与识别
SA_PRESETS = ["Keysight N90xx", "R&S FSW/FSV", "通用 SCPI"]

_SG_PATTERNS = (
    "E8257", "E8267", "E8247", "E4438", "E4428",
    "N5183", "N5182", "N5181", "N5173", "N5172", "N5171", "N5166", "M938",
    "SMW", "SMA", "SMB", "SMC", "SGS", "SMBV",
    "MG369", "MG371", "1435", "1465", "1466", "PSG", "MXG", "EXG",
)

_SA_PATTERNS = (
    "N9040", "N9030", "N9020", "N9010", "N9000", "N9038", "N9041", "N9042",
    "E444", "E440", "PXA", "MXA", "UXA", "EXA", "CXA",
    "FSW", "FSV", "FSP", "FPL", "FSU", "FSL", "FPS",
    "MS283", "MS284", "MS285", "4051", "4024", "4032", "RSA", "DSA", "SSA",
)


@dataclass
class DiscoveredInstrument:
    ip: str
    port: int
    idn: str
    vendor: str = ""
    model: str = ""
    serial: str = ""
    kind: str = "OTHER"          # "SG" | "SA" | "OTHER"
    sa_preset: str = "Keysight N90xx"
    mult: float = 1.0
    freq_ghz: float = float("nan")
    power_dbm: float = float("nan")
    rf_on: bool = False
    summary: str = ""
    extra: dict = field(default_factory=dict)


def classify_idn(idn):
    """根据 *IDN? 字符串识别仪器类型（SG/SA/OTHER）及频谱仪 SCPI 预设。"""
    upper = (idn or "").upper()
    parts = [p.strip() for p in (idn or "").split(",")]
    vendor = parts[0] if len(parts) > 0 else ""
    model = parts[1] if len(parts) > 1 else ""
    serial = parts[2] if len(parts) > 2 else ""

    preset = "Keysight N90xx"
    if "ROHDE" in upper or "R&S" in upper or any(k in upper for k in ("FSW", "FSV", "FSP", "FPL")):
        preset = "R&S FSW/FSV"
    elif not any(k in upper for k in ("KEYSIGHT", "AGILENT", "HEWLETT", "N90")):
        preset = "通用 SCPI"

    if any(p in upper for p in _SA_PATTERNS):
        return "SA", vendor, model, serial, preset
    if any(p in upper for p in _SG_PATTERNS):
        return "SG", vendor, model, serial, preset
    if "SIGNAL ANALYZER" in upper or "SPECTRUM" in upper:
        return "SA", vendor, model, serial, preset
    if "SIGNAL GENERATOR" in upper or "SYNTHESIZER" in upper:
        return "SG", vendor, model, serial, preset
    return "OTHER", vendor, model, serial, preset


def get_local_subnets():
    """获取本机所有活动 IPv4 网卡的 /24 子网列表（排除回环和链路本地地址）。"""
    subnets = []
    if psutil is not None:
        try:
            stats = psutil.net_if_stats()
            for nic, addrs in psutil.net_if_addrs().items():
                st = stats.get(nic)
                if st is not None and not st.isup:
                    continue
                for a in addrs:
                    if a.family == socket.AF_INET:
                        ip = a.address
                        if ip.startswith("127.") or ip.startswith("169.254."):
                            continue
                        net = ipaddress.IPv4Interface(f"{ip}/24").network
                        s = str(net)
                        if s not in subnets:
                            subnets.append(s)
        except Exception:
            pass
    if not subnets:
        try:
            hostname = socket.gethostname()
            for ip in socket.gethostbyname_ex(hostname)[2]:
                if ip.startswith("127.") or ip.startswith("169.254."):
                    continue
                s = str(ipaddress.IPv4Interface(f"{ip}/24").network)
                if s not in subnets:
                    subnets.append(s)
        except Exception:
            pass
    return subnets or ["192.168.1.0/24"]


def expand_scan_targets(spec, default_port=5025):
    """解析网段/IP 表达式，返回去重保序的 [(ip, port), ...] 列表。

    支持格式（逗号/分号/空白分隔）：
      - CIDR：192.168.1.0/24
      - 末段范围：192.168.1.1-50
      - 完整范围：192.168.1.1-192.168.1.50
      - 单 IP 或 IP:端口：192.168.1.4, 192.168.1.20:5025
    """
    if not spec or not spec.strip():
        raise ValueError("扫描网段不能为空")
    text = spec.replace("，", ",").replace("；", ",").replace(";", ",")
    tokens = [t.strip() for t in re.split(r"[,\s]+", text) if t.strip()]
    targets = []
    seen = set()

    def _add(ip_str, port):
        key = (ip_str, int(port))
        if key not in seen:
            seen.add(key)
            targets.append(key)

    for tok in tokens:
        port = int(default_port)
        body = tok
        if ":" in tok and "/" not in tok:
            b, p = tok.rsplit(":", 1)
            port = int(p)
            body = b
        if "/" in body:
            net = ipaddress.IPv4Network(body, strict=False)
            if net.num_addresses > 4096:
                raise ValueError(f"网段 {body} 过大（>{4096} 地址），请使用 /24 或指定 IP 范围")
            hosts = list(net.hosts()) or [net.network_address]
            for h in hosts:
                _add(str(h), port)
        elif "-" in body:
            left, right = body.split("-", 1)
            start_ip = ipaddress.IPv4Address(left.strip())
            if "." in right:
                end_ip = ipaddress.IPv4Address(right.strip())
            else:
                prefix = ".".join(left.strip().split(".")[:3])
                end_ip = ipaddress.IPv4Address(f"{prefix}.{int(right.strip())}")
            if int(end_ip) < int(start_ip):
                start_ip, end_ip = end_ip, start_ip
            if int(end_ip) - int(start_ip) > 4096:
                raise ValueError(f"IP 范围 {body} 过大（>4096 地址）")
            for v in range(int(start_ip), int(end_ip) + 1):
                _add(str(ipaddress.IPv4Address(v)), port)
        else:
            ipaddress.IPv4Address(body)
            _add(body, port)
    return targets


def probe_instrument(ip, port=5025, connect_timeout=0.35, query_timeout=1.2):
    """探测单个 (ip, port) 是否为 SCPI 仪器，成功返回 DiscoveredInstrument，否则返回 None。"""
    io = ScpiSocket(ip, port=port, timeout=query_timeout, connect_timeout=connect_timeout)
    try:
        io.open()
        idn = io.query("*IDN?")
        if not idn:
            return None
        kind, vendor, model, serial, preset = classify_idn(idn)
        dev = DiscoveredInstrument(
            ip=ip, port=int(port), idn=idn, vendor=vendor, model=model,
            serial=serial, kind=kind, sa_preset=preset,
        )
        if kind == "SG":
            f_hz = _to_float(io.query_safe(":FREQ?", ""), float("nan"))
            dev.freq_ghz = f_hz / 1e9 if f_hz == f_hz else float("nan")
            dev.mult = _to_float(io.query_safe(":FREQ:MULT?", "1"), 1.0)
            dev.power_dbm = _to_float(io.query_safe(":POW?", ""), float("nan"))
            dev.rf_on = io.query_safe(":OUTP?", "0").strip().upper() in ("1", "ON")
            f_txt = f"{dev.freq_ghz:.3f} GHz" if dev.freq_ghz == dev.freq_ghz else "?"
            p_txt = f"{dev.power_dbm:.2f} dBm" if dev.power_dbm == dev.power_dbm else "?"
            dev.summary = f"×{dev.mult:g} | {f_txt} | {p_txt} | RF {'ON' if dev.rf_on else 'OFF'}"
        elif kind == "SA":
            cf = _to_float(io.query_safe(":FREQ:CENT?", ""), float("nan"))
            sp = _to_float(io.query_safe(":FREQ:SPAN?", ""), float("nan"))
            rbw = _to_float(io.query_safe(":BAND?", ""), float("nan"))
            dev.freq_ghz = cf / 1e9 if cf == cf else float("nan")
            dev.extra = {"span_mhz": sp / 1e6 if sp == sp else float("nan"),
                         "rbw_khz": rbw / 1e3 if rbw == rbw else float("nan")}
            cf_txt = f"{dev.freq_ghz:.3f} GHz" if dev.freq_ghz == dev.freq_ghz else "?"
            sp_txt = f"{sp / 1e6:.2f} MHz" if sp == sp else "?"
            dev.summary = f"CF {cf_txt} | Span {sp_txt} | {preset}"
        else:
            dev.summary = "SCPI 设备（可手动分配角色）"
        return dev
    except Exception:
        return None
    finally:
        io.close()


def discover_instruments(spec, default_port=5025, simulate=False, max_workers=64,
                         connect_timeout=0.35, query_timeout=1.2,
                         on_found=None, on_progress=None, stop_evt=None):
    """多线程扫描局域网 SCPI 仪器。"""
    if simulate:
        demo = [
            DiscoveredInstrument(
                ip="192.168.1.4", port=5025,
                idn="Keysight Technologies,E8257D,MY55100104,C.06.40",
                vendor="Keysight Technologies", model="E8257D", serial="MY55100104",
                kind="SG", mult=16.0, freq_ghz=208.0, power_dbm=-5.1, rf_on=False,
                summary="×16 | 208.000 GHz | -5.10 dBm | RF OFF (仿真)",
            ),
            DiscoveredInstrument(
                ip="192.168.1.3", port=5025,
                idn="Keysight Technologies,E8257D,MY55100103,C.06.40",
                vendor="Keysight Technologies", model="E8257D", serial="MY55100103",
                kind="SG", mult=16.0, freq_ghz=208.005, power_dbm=-6.1, rf_on=False,
                summary="×16 | 208.005 GHz | -6.10 dBm | RF OFF (仿真)",
            ),
            DiscoveredInstrument(
                ip="192.168.1.30", port=5025,
                idn="Keysight Technologies,E8267D,MY54200130,C.06.35",
                vendor="Keysight Technologies", model="E8267D", serial="MY54200130",
                kind="SG", mult=1.0, freq_ghz=10.0, power_dbm=-10.0, rf_on=False,
                summary="×1 | 10.000 GHz | -10.00 dBm | RF OFF (仿真)",
            ),
            DiscoveredInstrument(
                ip="192.168.1.20", port=5025,
                idn="Keysight Technologies,N9030B,MY57140020,A.25.05",
                vendor="Keysight Technologies", model="N9030B", serial="MY57140020",
                kind="SA", sa_preset="Keysight N90xx", freq_ghz=10.0,
                extra={"span_mhz": 2.0, "rbw_khz": 10.0},
                summary="CF 10.000 GHz | Span 2.00 MHz | Keysight N90xx (仿真)",
            ),
            DiscoveredInstrument(
                ip="192.168.1.5", port=5025,
                idn="Rohde&Schwarz,SMW200A,104512,5.0.1",
                vendor="Rohde&Schwarz", model="SMW200A", serial="104512",
                kind="SG", mult=1.0, freq_ghz=5.0, power_dbm=-20.0, rf_on=False,
                summary="×1 | 5.000 GHz | -20.00 dBm | RF OFF (仿真备用)",
            ),
        ]
        n = len(demo)
        for i, d in enumerate(demo, 1):
            if stop_evt and stop_evt.is_set():
                break
            time.sleep(0.06)
            if on_found:
                on_found(d)
            if on_progress:
                on_progress(i, n)
        return demo

    targets = expand_scan_targets(spec, default_port=default_port)
    total = len(targets)
    if total == 0:
        return []
    found = []
    done = 0
    workers = min(max_workers, max(1, total))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {}
        for ip, port in targets:
            if stop_evt and stop_evt.is_set():
                break
            futs[pool.submit(probe_instrument, ip, port, connect_timeout, query_timeout)] = (ip, port)
        for fut in as_completed(futs):
            done += 1
            if stop_evt and stop_evt.is_set():
                for pending in futs:
                    pending.cancel()
                break
            dev = None
            try:
                dev = fut.result()
            except Exception:
                dev = None
            if dev is not None:
                found.append(dev)
                if on_found:
                    on_found(dev)
            if on_progress:
                on_progress(done, total)
    found.sort(key=lambda d: (ipaddress.IPv4Address(d.ip), d.port))
    return found


def identify_instrument(ip, port=5025, simulate=False):
    """向目标仪器发送蜂鸣定位命令并返回当前实时状态文本。"""
    if simulate:
        return f"[仿真] {ip}:{port} 已发送蜂鸣提示 (:SYST:BEEP)"
    io = ScpiSocket(ip, port=port, timeout=3.0, connect_timeout=2.0)
    try:
        io.open()
        idn = io.query("*IDN?")
        try:
            io.write(":SYST:BEEP")
        except Exception:
            pass
        kind, _, model, _, _ = classify_idn(idn)
        if kind == "SG":
            f = _to_float(io.query_safe(":FREQ?", ""), float("nan")) / 1e9
            m = _to_float(io.query_safe(":FREQ:MULT?", "1"), 1.0)
            p = _to_float(io.query_safe(":POW?", ""), float("nan"))
            rf = io.query_safe(":OUTP?", "0").strip().upper() in ("1", "ON")
            return f"{ip} ({model}) 蜂鸣成功 | 倍频×{m:g}, {f:.4f} GHz, {p:.2f} dBm, RF={'ON' if rf else 'OFF'}"
        if kind == "SA":
            cf = _to_float(io.query_safe(":FREQ:CENT?", ""), float("nan")) / 1e9
            sp = _to_float(io.query_safe(":FREQ:SPAN?", ""), float("nan")) / 1e6
            return f"{ip} ({model}) 蜂鸣成功 | CF={cf:.4f} GHz, Span={sp:.3f} MHz"
        return f"{ip} 蜂鸣成功 | {idn}"
    finally:
        io.close()


def query_sg_multiplier(ip, port=5025, simulate=False):
    """只读查询信号源当前倍频数。"""
    if simulate:
        return 16.0 if ip.endswith((".3", ".4")) else 1.0
    io = ScpiSocket(ip, port=port, timeout=3.0, connect_timeout=2.0)
    try:
        io.open()
        return _to_float(io.query(":FREQ:MULT?"), 1.0)
    finally:
        io.close()


# --------------------------------------------------------------------------- 信号源
class E8257D:
    """E8257D/E8267D 及兼容 SCPI 信号源。频率按"显示频率"设置（仪器上已设置倍频，显示=倍频后频率）。"""

    def __init__(self, name, ip, mult_expected, p_max, log=print, port=5025, check_mult=True):
        self.name = name
        self.ip = ip
        self.port = int(port)
        self.mult_expected = float(mult_expected)
        self.p_max = float(p_max)
        self.check_mult = bool(check_mult)
        self.log = log
        self._lock = threading.RLock()
        self.io = ScpiSocket(ip, self.port)
        self.idn = ""
        self.pow_offset = 0.0
        self.freq_offset = 0.0
        self.f_ghz = None
        self.p_dbm = None
        self.rf_on = False
        self._rf_stop_evt = None

    @_locked
    def connect(self):
        self.io.open()
        self.idn = self.io.query("*IDN?")
        self.log(f"[{self.name}] {self.ip}:{self.port}: {self.idn}")
        self.io.write("*CLS")
        mult = _to_float(self.io.query_safe(":FREQ:MULT?", "1"), -1)
        if self.check_mult and abs(mult - self.mult_expected) > 1e-6:
            # 不在这里断开：由台架统一确认 RF OFF 后再断开
            raise InstrumentError(
                f"[{self.name}] 仪器倍频读回 {mult:g}，与配置 {self.mult_expected:g} 不一致，已拒绝连接"
                f"（可点“同步倍频”或在仪器上核对）")
        if mult > 0:
            self.mult_expected = mult
        self.freq_offset = _to_float(self.io.query_safe(":FREQ:OFFS?", "0"))
        if abs(self.freq_offset) > 0:
            self.log(f"[{self.name}] 警告：频率偏置 = {self.freq_offset:g} Hz（显示频率 ≠ 实际频率）")
        # 功率参考状态和功率偏置关系到限幅是否可靠：读不到或读回无效时拒绝连接，不按 0 处理
        ref_text = self.io.query(":POW:REF:STAT?").strip().upper()
        if ref_text not in ("0", "1", "+0", "+1", "ON", "OFF"):
            raise InstrumentError(f"[{self.name}] 无法确认功率参考状态，读回 {ref_text!r}，已拒绝连接")
        if ref_text in ("1", "+1", "ON"):
            raise InstrumentError(f"[{self.name}] 功率参考(Reference)模式开启，显示功率为相对值，请在仪器上关闭后重连")
        offset_text = self.io.query(":POW:OFFS?").strip()
        try:
            self.pow_offset = float(offset_text)
        except ValueError:
            raise InstrumentError(f"[{self.name}] 无法读取功率偏置，读回 {offset_text!r}，已拒绝连接") from None
        if not math.isfinite(self.pow_offset):
            raise InstrumentError(f"[{self.name}] 功率偏置读回非有限值 {offset_text!r}，已拒绝连接")
        if abs(self.pow_offset) > 0:
            self.log(f"[{self.name}] 注意：功率偏置 = {self.pow_offset:g} dB，限幅同时作用于显示值与实际输出")
        self.rf_on = self.io.query_safe(":OUTP?", "0").strip().upper() in ("1", "ON")
        p_now = _to_float(self.io.query_safe(":POW?", "-20"))
        f_now = _to_float(self.io.query_safe(":FREQ?", "0")) / 1e9
        self.f_ghz = f_now if f_now > 0 else self.f_ghz
        self.p_dbm = p_now
        self.log(f"[{self.name}] 倍频={mult:g}，当前频率={f_now:.4f} GHz，功率={p_now:.2f} dBm，"
                 f"RF={'ON' if self.rf_on else 'OFF'}，上限={self.p_max:g} dBm")
        if p_now > self.p_max or (p_now - self.pow_offset) > self.p_max:
            self.log(f"[{self.name}] 当前功率超过上限，立即降至上限")
            self.set_power(self.p_max)

    @_locked
    def close(self):
        self.io.close()

    def clamp(self, p):
        if not all(math.isfinite(value) for value in (p, self.p_max, self.pow_offset)):
            raise InstrumentError(f"[{self.name}] 功率及上限必须为有限数值")
        lim = min(self.p_max, self.p_max + self.pow_offset)  # 显示值 ≤ 上限 且 实际值(显示-偏置) ≤ 上限
        if p > lim:
            self.log(f"[{self.name}] 请求功率 {p:.2f} dBm 超过上限，钳位到 {lim:.2f} dBm")
            p = lim
        return p

    def set_power(self, p):
        with self._lock:
            p = self.clamp(float(p))
            self.io.write(f":POW {p:.2f}DBM")
            self.p_dbm = p
            self._raise_instrument_errors()
            return p

    def set_freq_ghz(self, f_ghz):
        with self._lock:
            if not math.isfinite(float(f_ghz)) or float(f_ghz) <= 0:
                raise InstrumentError(f"[{self.name}] 频率必须为大于 0 的有限数值")
            self.io.write(f":FREQ {float(f_ghz) * 1e9:.3f}HZ")
            self.f_ghz = float(f_ghz)
            self._raise_instrument_errors()

    def rf(self, on):
        with self._lock:
            if on and self._rf_stop_evt is not None and self._rf_stop_evt.is_set():
                raise StopIteration
            self.io.write(":OUTP ON" if on else ":OUTP OFF")
            self.rf_on = bool(on)
            if on and self._rf_stop_evt is not None and self._rf_stop_evt.is_set():
                self.io.write(":OUTP OFF")
                self.rf_on = False
                raise StopIteration
            self._raise_instrument_errors()

    def verify_rf_state(self, expected):
        with self._lock:
            response = self.io.query(":OUTP?").strip().upper()
            if response not in ("0", "1", "ON", "OFF", "+0", "+1"):
                raise InstrumentError(f"[{self.name}] 无法确认 RF 状态，读回 {response!r}")
            state = response in ("1", "ON", "+1")
            self.rf_on = state
            if state is not bool(expected):
                raise InstrumentError(f"[{self.name}] RF 状态读回为 {'ON' if state else 'OFF'}")
            return state

    @_locked
    def mod_off(self):
        try:
            self.io.write(":OUTP:MOD OFF")
        except Exception:
            pass

    @_locked
    def opc(self):
        self.io.query("*OPC?")

    @_locked
    def beep(self):
        try:
            self.io.write(":SYST:BEEP")
        except Exception:
            pass

    @_locked
    def read_status(self):
        f_now = _to_float(self.io.query_safe(":FREQ?", ""), float("nan")) / 1e9
        p_now = _to_float(self.io.query_safe(":POW?", ""), float("nan"))
        rf_now = self.io.query_safe(":OUTP?", "0").strip().upper() in ("1", "ON")
        mult = _to_float(self.io.query_safe(":FREQ:MULT?", str(self.mult_expected)), self.mult_expected)
        self.f_ghz = f_now if f_now == f_now else self.f_ghz
        self.p_dbm = p_now if p_now == p_now else self.p_dbm
        self.rf_on = rf_now
        return dict(f_ghz=self.f_ghz, p_dbm=self.p_dbm, rf_on=self.rf_on,
                    mult=mult, pow_offset=self.pow_offset, freq_offset=self.freq_offset)

    def errors(self):
        with self._lock:
            errs = []
            for _ in range(10):
                e = self.io.query(":SYST:ERR?")
                if e.startswith("+0") or e.startswith("0"):
                    break
                errs.append(e)
            return errs

    def _raise_instrument_errors(self):
        try:
            errs = self.errors()
        except Exception as exc:
            raise InstrumentError(f"[{self.name}] 错误队列查询失败：{exc}") from exc
        if errs:
            raise InstrumentError(f"[{self.name}] 仪器错误：{' | '.join(errs)}")

    def actual_power(self, displayed_dbm=None):
        """返回信号源输出端功率，面板显示值减去功率偏置。"""
        value = self.p_dbm if displayed_dbm is None else float(displayed_dbm)
        return value - float(self.pow_offset)


# --------------------------------------------------------------------------- 频谱仪
class N9030B:
    """频谱仪驱动：兼容 Keysight N90xx (PXA/MXA/UXA)、R&S FSW/FSV 与通用 SCPI。"""

    def __init__(self, ip, log=print, port=5025, preset="Keysight N90xx"):
        self.ip = ip
        self.port = int(port)
        self.preset = preset or "Keysight N90xx"
        self.log = log
        self._lock = threading.RLock()
        self.io = ScpiSocket(ip, self.port, timeout=60.0)
        self.idn = ""
        self._cache = {}
        self.last_center_ghz = 10.0
        self.last_span_hz = 2e6
        self.last_rbw_hz = 10e3

    @_locked
    def connect(self):
        self.io.open()
        self.idn = self.io.query("*IDN?")
        self.log(f"[SA] {self.ip}:{self.port}: {self.idn}")
        self.io.write("*CLS")
        if self.preset == "Keysight N90xx":
            self.io.write(":INST:SEL SA")
        elif self.preset == "R&S FSW/FSV":
            try:
                self.io.write(":INST:SEL SAN")
            except Exception:
                pass
        # 连接后切到连续扫描（上次程序中断可能留在单次扫描），方便在面板上调参数；
        # 测试开始时 configure 再切到单次扫描
        self.io.write(":INIT:CONT ON")
        if self.preset == "R&S FSW/FSV":
            self.io.write(":CALC1:MARK1:STAT ON")
        else:
            self.io.write(":CALC:MARK1:MODE POS")
        self._cache = {}

    @_locked
    def close(self):
        try:
            self.io.write(":INIT:CONT ON")
        except Exception:
            pass
        self.io.close()

    def _set(self, key, cmd):
        if self._cache.get(key) != cmd:
            self.io.write(cmd)
            self._cache[key] = cmd

    @_locked
    def resume_continuous(self):
        """测试结束后恢复连续扫描，方便在面板上调下一次测试的参数。"""
        self.io.write(":INIT:CONT ON")

    def configure(self, ref_dbm, atten_db, avg, vbw_hz=None, preamp=None):
        with self._lock:
            # 上次测试结束时恢复过连续扫描；逐点读数要求单次扫描
            self.io.write(":INIT:CONT OFF")
            self._set("ref", f":DISP:WIND:TRAC:Y:RLEV {float(ref_dbm):.1f}DBM")
            self._set("unit", ":UNIT:POW DBM")
            trace_cmd = ":TRAC1:MODE WRIT" if self.preset == "R&S FSW/FSV" else ":TRAC:TYPE WRIT"
            self._set("trace", trace_cmd)
            self._set("marker", ":CALC:MARK1:MODE POS")
            self._set("marker_trace", ":CALC:MARK1:TRAC 1")
            if atten_db is None or atten_db < 0:
                if self.preset == "R&S FSW/FSV":
                    self._set("att", ":INP:ATT:AUTO ON")
                else:
                    self._set("att", ":POW:ATT:AUTO ON")
            else:
                if self.preset == "R&S FSW/FSV":
                    self._set("att", f":INP:ATT {float(atten_db):.0f}")
                else:
                    self._set("att", f":POW:ATT {float(atten_db):.0f}")

            if vbw_hz is None or vbw_hz <= 0:
                self._set("vbw", ":BAND:VID:AUTO ON")
            else:
                self._set("vbw", f":BAND:VID {float(vbw_hz):.3f}HZ")

            if preamp in ("ON", "OFF"):
                if self.preset == "R&S FSW/FSV":
                    self._set("preamp", f":INP:GAIN:STAT {preamp}")
                else:
                    self._set("preamp", f":POW:GAIN {preamp}")

            avg_n = int(avg) if avg else 1
            if avg_n > 1:
                self._set("avgn", f":AVER:COUN {avg_n}")
                if self.preset == "R&S FSW/FSV":
                    self._set("avg", ":SWE:COUN " + str(avg_n))
                else:
                    self._set("avg", ":AVER:STAT ON")
            else:
                if self.preset == "R&S FSW/FSV":
                    self._set("avg", ":SWE:COUN 1")
                else:
                    self._set("avg", ":AVER:STAT OFF")

    @_locked
    def read_settings(self):
        cf = _to_float(self.io.query_safe(":FREQ:CENT?", ""), float("nan")) / 1e9
        sp = _to_float(self.io.query_safe(":FREQ:SPAN?", ""), float("nan")) / 1e6
        rbw = _to_float(self.io.query_safe(":BAND?", ""), float("nan")) / 1e3
        vbw = _to_float(self.io.query_safe(":BAND:VID?", ""), float("nan")) / 1e3
        ref = _to_float(self.io.query_safe(":DISP:WIND:TRAC:Y:RLEV?", ""), float("nan"))
        att_cmd = ":INP:ATT?" if self.preset == "R&S FSW/FSV" else ":POW:ATT?"
        att = _to_float(self.io.query_safe(att_cmd, ""), float("nan"))
        if self.preset == "R&S FSW/FSV":
            # 本驱动在 R&S 上用扫描次数表示平均次数
            avg = _to_float(self.io.query_safe(":SWE:COUN?", ""), float("nan"))
            gain = self.io.query_safe(":INP:GAIN:STAT?", "")
        else:
            on = self.io.query_safe(":AVER:STAT?", "").strip().upper()
            avg = (1.0 if on in ("0", "OFF") else
                   _to_float(self.io.query_safe(":AVER:COUN?", ""), float("nan")) if on in ("1", "ON") else
                   float("nan"))
            gain = self.io.query_safe(":POW:GAIN?", "")
        gain = gain.strip().upper()
        preamp = "ON" if gain in ("1", "ON") else "OFF" if gain in ("0", "OFF") else None
        avg = int(round(avg)) if math.isfinite(avg) else avg
        return dict(center_ghz=cf, span_mhz=sp, rbw_khz=rbw, vbw_khz=vbw,
                    ref_dbm=ref, atten_db=att, avg=avg, preamp=preamp)

    def measure(self, f_ghz, span_hz, rbw_hz, peak_mode="PEAK", vbw_hz=None):
        """在 f_ghz 附近 span 内测峰或定点读数，返回 (峰值频率 GHz, 峰值功率 dBm)。"""
        with self._lock:
            f_hz = float(f_ghz) * 1e9
            self.io.write(f":FREQ:CENT {f_hz:.3f}HZ")
            self._set("span", f":FREQ:SPAN {float(span_hz):.3f}HZ")
            self._set("rbw", f":BAND {float(rbw_hz):.3f}HZ")
            if vbw_hz is not None:
                if vbw_hz <= 0:
                    self._set("vbw", ":BAND:VID:AUTO ON")
                else:
                    self._set("vbw", f":BAND:VID {float(vbw_hz):.3f}HZ")
            self.last_center_ghz = float(f_ghz)
            self.last_span_hz = float(span_hz)
            self.last_rbw_hz = float(rbw_hz)
            if self._cache.get("avg", "").endswith("ON"):
                self.io.write(":AVER:CLE")
            self.io.query(":INIT:IMM;*OPC?")
            if peak_mode == "FIXED":
                self.io.write(f":CALC:MARK1:X {f_hz:.3f}HZ")
            else:
                self.io.write(":CALC:MARK1:MAX")
            x = _to_float(self.io.query(":CALC:MARK1:X?"), float("nan"))
            y = _to_float(self.io.query(":CALC:MARK1:Y?"), float("nan"))
            return x / 1e9, y

    @_locked
    def fetch_trace(self, f_ghz, span_hz, rbw_hz, vbw_hz=None):
        """抓取一帧频谱波形，返回 (freqs_ghz, amps_dbm, peak_f_ghz, peak_p_dbm)。"""
        f_hz = float(f_ghz) * 1e9
        span_hz = float(span_hz)
        self.io.write(f":FREQ:CENT {f_hz:.3f}HZ")
        self._set("span", f":FREQ:SPAN {span_hz:.3f}HZ")
        self._set("rbw", f":BAND {float(rbw_hz):.3f}HZ")
        if vbw_hz is not None:
            if vbw_hz <= 0:
                self._set("vbw", ":BAND:VID:AUTO ON")
            else:
                self._set("vbw", f":BAND:VID {float(vbw_hz):.3f}HZ")
        self._set("fmt", ":FORM:DATA ASC")
        if self._cache.get("avg", "").endswith("ON"):
            self.io.write(":AVER:CLE")
        self.io.query(":INIT:IMM;*OPC?")
        raw = self.io.query(":TRAC:DATA? TRACE1")
        vals = [float(x) for x in raw.split(",") if x.strip()]
        if not vals:
            raise InstrumentError("频谱仪未返回有效 Trace 数据")
        amps = np.asarray(vals, dtype=float)
        f_start = (f_hz - span_hz / 2.0) / 1e9
        f_stop = (f_hz + span_hz / 2.0) / 1e9
        freqs = np.linspace(f_start, f_stop, amps.size)
        idx = int(np.argmax(amps))
        return freqs, amps, float(freqs[idx]), float(amps[idx])


# --------------------------------------------------------------------------- 仿真
class SimBench:
    """离线调试用：根据三台源的状态生成频谱仪读数与频谱波形（含压缩特性、带内平坦度与纹波）。"""

    def __init__(self):
        self.sources = {}
        self.path = "I-I"
        self.zif_phase_deg = 35.0


class SimSG(E8257D):
    def __init__(self, bench, role, name, ip, mult_expected, p_max, log=print, port=5025, check_mult=True):
        super().__init__(name, ip, mult_expected, p_max, log, port=port, check_mult=check_mult)
        self.bench = bench
        bench.sources[role] = self
        self.f_ghz = 10.0 if role == "if" else 208.0
        self.p_dbm = -10.0 if role == "if" else -5.0
        self.ppm = random.uniform(-0.2, 0.2)  # 不共参考时的时基误差
        self.idn = f"Keysight Technologies,{'E8267D' if role == 'if' else 'E8257D'},SIM-{role.upper()},C.06.40"

    @property
    def f_true(self):
        return self.f_ghz * (1 + self.ppm * 1e-6)

    @_locked
    def connect(self):
        self.log(f"[{self.name}] 仿真信号源 {self.ip}:{self.port}（倍频 {self.mult_expected:g}，上限 {self.p_max:g} dBm）")

    @_locked
    def close(self):
        pass

    @_locked
    def set_power(self, p):
        self.p_dbm = self.clamp(float(p))
        return self.p_dbm

    @_locked
    def set_freq_ghz(self, f_ghz):
        if not math.isfinite(float(f_ghz)) or float(f_ghz) <= 0:
            raise InstrumentError(f"[{self.name}] 频率必须为大于 0 的有限数值")
        self.f_ghz = float(f_ghz)

    @_locked
    def rf(self, on):
        if on and self._rf_stop_evt is not None and self._rf_stop_evt.is_set():
            raise StopIteration
        self.rf_on = bool(on)

    @_locked
    def verify_rf_state(self, expected):
        if self.rf_on is not bool(expected):
            raise InstrumentError(f"[{self.name}] RF 状态读回为 {'ON' if self.rf_on else 'OFF'}")
        return self.rf_on

    def mod_off(self):
        pass

    def opc(self):
        pass

    def beep(self):
        self.log(f"[{self.name}] 仿真蜂鸣提示")

    @_locked
    def read_status(self):
        return dict(f_ghz=self.f_ghz, p_dbm=self.p_dbm, rf_on=self.rf_on,
                    mult=self.mult_expected, pow_offset=self.pow_offset, freq_offset=self.freq_offset)

    def errors(self):
        return []


class SimSA(N9030B):
    def __init__(self, bench, ip, log=print, port=5025, preset="Keysight N90xx"):
        super().__init__(ip, log, port=port, preset=preset)
        self.bench = bench
        self.idn = f"Keysight Technologies,N9030B,SIM-SA,A.25.05 ({preset})"
        self._ref = 0.0
        self._att = 10.0
        self._avg = 1
        self._vbw = 10e3

    @_locked
    def connect(self):
        self.log(f"[SA] 仿真频谱仪 {self.ip}:{self.port}（预设 {self.preset}）")

    @_locked
    def close(self):
        pass

    @_locked
    def configure(self, ref_dbm, atten_db, avg, vbw_hz=None, preamp=None):
        self._ref = float(ref_dbm)
        self._att = float(atten_db) if atten_db is not None else -1.0
        self._avg = int(avg) if avg else 1
        self._vbw = float(vbw_hz) if vbw_hz else 0.0

    @_locked
    def resume_continuous(self):
        pass

    @_locked
    def read_settings(self):
        return dict(center_ghz=self.last_center_ghz, span_mhz=self.last_span_hz / 1e6,
                    rbw_khz=self.last_rbw_hz / 1e3, vbw_khz=self._vbw / 1e3,
                    ref_dbm=self._ref, atten_db=self._att, avg=self._avg, preamp=None)

    def _active_tones(self):
        b = self.bench
        tx, rx, ifs = (b.sources.get(k) for k in ("tx", "rx", "if"))
        if not (tx and rx and tx.rf_on and rx.rf_on):
            return []

        def drive(p, f, role):
            df = (f - 210.0) / 15.0
            psat = (-5.5 + 2.2 * df + 1.8 * df ** 2) if role == "tx" else (-6.0 + 2.5 * df + 2.0 * df ** 2)
            x = psat - p
            return -2.5 * math.log1p(math.exp(x)) / math.log(2) * 0.6 - 0.15 * max(0.0, -x - 4)

        fT, fR = tx.f_true, rx.f_true
        ifs_active = ifs is not None and ifs.rf_on
        dT, dR = drive(tx.actual_power(), fT, "tx"), drive(rx.actual_power(), fR, "rx")
        # 射频带内响应随 LO 频率略有滚降（208 GHz 附近最佳）
        rf_roll = -0.025 * ((fT - 207.0) ** 2 + (fR - 207.0) ** 2) * 0.5
        # 中频输入压缩模型（仿真 P1dB 约在 -12 dBm 左右）
        prods = []
        if ifs_active:
            fI = ifs.f_true
            p_if = ifs.actual_power()
            p_comp_thr = -12.0
            comp_loss = 1.0 * math.log1p(math.exp((p_if - p_comp_thr) * 0.85))
            base = p_if - 14.0 - 0.35 * fI - 0.015 * fI ** 2 + rf_roll + dT + dR - comp_loss
            base -= 0.8 * math.sin(fI * 1.3)
        tx_port, rx_port = b.path.split("-")
        if ifs_active and abs(tx.f_ghz - rx.f_ghz) < 1e-12 and tx.ppm == rx.ppm:
            th = math.radians(b.zif_phase_deg + (0 if tx_port == "I" else 90))
            k = math.cos(th) ** 2 if rx_port == "I" else math.sin(th) ** 2
            prods.append((fI, base + 3 + 10 * math.log10(max(k, 1e-3))))
        elif ifs_active:
            for s in (+1, -1):
                prods.append((abs(fT + s * fI - fR), base - 3 - (0.5 if s < 0 else 0)))
            prods.append((abs(fT - fR), -60 + dT))
        else:
            prods.append((abs(fT - fR), -60 + dT))
        return prods

    @_locked
    def measure(self, f_ghz, span_hz, rbw_hz, peak_mode="PEAK", vbw_hz=None):
        time.sleep(0.004)
        self.last_center_ghz = float(f_ghz)
        self.last_span_hz = float(span_hz)
        self.last_rbw_hz = float(rbw_hz)
        floor = -95 + 10 * math.log10(max(rbw_hz, 1.0) / 1e4) + random.gauss(0, 0.35)
        best = (float(f_ghz), floor)
        prods = self._active_tones()
        if not prods:
            return best
        half = span_hz / 2e9
        rbw_ghz = max(rbw_hz / 1e9, 1e-9)
        for fo, p in prods:
            if peak_mode == "FIXED":
                dist = abs(fo - f_ghz)
                if dist <= max(half, rbw_ghz * 5):
                    # 定点读取按 RBW 高斯滤波衰减
                    atten = 12.0 * (dist / rbw_ghz) ** 2
                    p_here = 10 * math.log10(10 ** ((p - atten) / 10) + 10 ** (floor / 10)) + random.gauss(0, 0.05)
                    if p_here > best[1]:
                        best = (float(f_ghz), p_here)
            else:
                if abs(fo - f_ghz) <= half:
                    p_tot = 10 * math.log10(10 ** (p / 10) + 10 ** (floor / 10)) + random.gauss(0, 0.05)
                    if p_tot > best[1]:
                        best = (fo + random.gauss(0, 2e-7), p_tot)
        return best

    @_locked
    def fetch_trace(self, f_ghz, span_hz, rbw_hz, vbw_hz=None):
        time.sleep(0.015)
        self.last_center_ghz = float(f_ghz)
        self.last_span_hz = float(span_hz)
        self.last_rbw_hz = float(rbw_hz)
        npts = 501
        half = span_hz / 2e9
        freqs = np.linspace(f_ghz - half, f_ghz + half, npts)
        floor_dbm = -95.0 + 10.0 * math.log10(max(rbw_hz, 1.0) / 1e4)
        lin = 10.0 ** ((floor_dbm + np.random.normal(0, 0.8, size=npts)) / 10.0)
        sigma = max(rbw_hz / 1e9 * 0.6, span_hz / 1e9 / 120.0)
        for fo, p in self._active_tones():
            if abs(fo - f_ghz) <= half * 1.1:
                shape = np.exp(-0.5 * ((freqs - fo) / sigma) ** 2)
                lin += (10.0 ** (p / 10.0)) * shape
        amps = 10.0 * np.log10(np.maximum(lin, 1e-16))
        idx = int(np.argmax(amps))
        return freqs, amps, float(freqs[idx]), float(amps[idx])
