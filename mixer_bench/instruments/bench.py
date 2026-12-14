"""Own the four instrument connections and their RF-safe lifecycle."""

from __future__ import annotations

from .drivers import E8257D, N9030B, SimBench, SimSA, SimSG


class Bench:
    ROLES = ("tx", "rx", "if")

    def __init__(self, common, log=print):
        self.common = dict(common)
        self.log = log
        self.simulation = bool(self.common.get("simulate", False))
        self.model = None
        self.tx = self.rx = self.ifs = self.sa = None
        self._connected_roles = set()
        self._unopened_roles = set()  # 连接时连套接字都没打开的仪器：本程序不可能打开过它的 RF

    def _build(self):
        cfg = self.common
        if self.simulation:
            self.model = SimBench()
            sources = {}
            for role in self.ROLES:
                sources[role] = SimSG(
                    self.model,
                    role,
                    role.upper(),
                    cfg.get(f"{role}_ip", f"sim-{role}"),
                    cfg.get(f"{role}_mult", 1),
                    cfg.get(f"{role}_pmax", 3),
                    log=self.log,
                    port=cfg.get(f"{role}_port", 5025),
                    check_mult=False,
                )
                sources[role].pow_offset = float(cfg.get(f"{role}_pow_offset", 0.0))
            self.tx, self.rx, self.ifs = (sources[key] for key in self.ROLES)
            self.sa = SimSA(
                self.model,
                cfg.get("sa_ip", "sim-sa"),
                log=self.log,
                port=cfg.get("sa_port", 5025),
                preset=cfg.get("sa_preset", "Keysight N90xx"),
            )
            return

        for key in ("tx_ip", "rx_ip", "if_ip", "sa_ip"):
            if not cfg.get(key):
                raise ValueError(f"缺少仪器地址 {key}")
        addresses = [cfg[key] for key in ("tx_ip", "rx_ip", "if_ip", "sa_ip")]
        if len(set(addresses)) != len(addresses):
            raise ValueError("四台仪器不能使用重复的 IP 地址")
        self.tx, self.rx, self.ifs = (
            E8257D(
                role.upper(),
                cfg[f"{role}_ip"],
                cfg.get(f"{role}_mult", 1),
                cfg.get(f"{role}_pmax", 3),
                log=self.log,
                port=cfg.get(f"{role}_port", 5025),
                check_mult=cfg.get("check_mult", True),
            )
            for role in self.ROLES
        )
        self.sa = N9030B(
            cfg["sa_ip"],
            log=self.log,
            port=cfg.get("sa_port", 5025),
            preset=cfg.get("sa_preset", "Keysight N90xx"),
        )

    def connect(self):
        if len(self._connected_roles) == 4:
            return self.status()
        if self.tx is not None:
            # 上次连接没有完成（RF OFF 当时未确认而保留了连接），先按正常流程关闭再重建
            if not self.close():
                raise RuntimeError("上次连接失败后 RF OFF 仍未确认，请检查仪器后再连接")
        self._build()
        # 还没打开套接字的信号源不可能被本程序打开 RF，关 RF 时跳过；连上或套接字已打开后移出
        self._unopened_roles = set(self.ROLES)
        try:
            for role, device in zip((*self.ROLES, "sa"), (self.tx, self.rx, self.ifs, self.sa)):
                try:
                    device.connect()
                except Exception:
                    io = getattr(device, "io", None)
                    if io is None or getattr(io, "sock", None):
                        self._unopened_roles.discard(role)
                    raise
                self._unopened_roles.discard(role)
                self._connected_roles.add(role)
        except Exception:
            if not self.all_rf_off():
                # RF 未确认关闭时保留已打开的连接，便于重试关闭；不能静默断开
                self.log("连接失败，且 RF OFF 未能全部确认：已保留已打开的连接，请检查仪器后点“断开”重试")
                raise
            self._close_devices()
            raise
        return self.status()

    def all_rf_off(self):
        failures = []
        for role, device in zip(self.ROLES, (self.tx, self.rx, self.ifs)):
            if device is None or role in self._unopened_roles:
                continue
            try:
                device.rf(False)
                device.verify_rf_state(False)
            except Exception as exc:
                failures.append(str(exc))
        if failures:
            self.log("RF OFF 未能全部确认：" + " | ".join(failures))
            return False
        return True

    def _close_devices(self):
        for device in (self.sa, self.ifs, self.rx, self.tx):
            if device is not None:
                try:
                    device.close()
                except Exception as exc:
                    self.log(f"仪器断开失败：{exc}")
        self._connected_roles.clear()
        self._unopened_roles.clear()
        self.tx = self.rx = self.ifs = self.sa = None
        self.model = None

    def close(self):
        if not self.all_rf_off():
            return False
        self._close_devices()
        return True

    def status(self):
        result = {}
        for role, device in zip((*self.ROLES, "sa"), (self.tx, self.rx, self.ifs, self.sa)):
            if device is None:
                result[role] = {"connected": False, "model": "", "mult": None, "pow_offset": None, "rf_on": False}
                continue
            result[role] = {
                "connected": role in self._connected_roles or bool(getattr(getattr(device, "io", None), "sock", None)),
                "model": getattr(device, "idn", ""),
                "mult": getattr(device, "mult_expected", None),
                "pow_offset": getattr(device, "pow_offset", None),
                "rf_on": getattr(device, "rf_on", False),
                "rf": getattr(device, "rf_on", False),
                "idn": getattr(device, "idn", ""),
                "p_max": getattr(device, "p_max", None),
                "ip": getattr(device, "ip", ""),
                "port": self.common.get(f"{role}_port", 5025),
            }
        return result

    @staticmethod
    def needs_reconnect(old_common, new_common):
        keys = (
            "tx_ip", "tx_port", "tx_mult", "tx_pmax", "rx_ip", "rx_port", "rx_mult", "rx_pmax",
            "if_ip", "if_port", "if_mult", "if_pmax", "sa_ip", "sa_port", "sa_preset", "simulate",
            "check_mult", "unlock_pmax",
        )
        return any(old_common.get(key) != new_common.get(key) for key in keys)
