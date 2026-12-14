"""后台线程与界面线程之间的桥接。

后端 run() 在后台线程里调用回调；这里把回调转成 Qt 信号，界面线程再处理。
ask() 需要等用户回答，用 threading.Event 阻塞后台线程，直到界面线程给出结果或测试被停止。
"""
import threading

from PySide6 import QtCore


class Bridge(QtCore.QObject):
    log = QtCore.Signal(str)
    progress = QtCore.Signal(int, int, str)
    row = QtCore.Signal(str, dict)
    curve_done = QtCore.Signal(str, dict)
    sa_settings = QtCore.Signal(dict)
    ask = QtCore.Signal(str)
    done = QtCore.Signal(object)
    failed = QtCore.Signal(str)
    status = QtCore.Signal(dict)
    scan_found = QtCore.Signal(object)
    scan_done = QtCore.Signal(int, str)


class RunCallbacks:
    """实现接口约定中的回调对象 cb：log / progress / row / ask / curve_done / sa_settings。"""

    def __init__(self, bridge, ctl=None):
        self.bridge = bridge
        self.ctl = ctl
        self._ask_evt = threading.Event()
        self._ask_answer = False

    def log(self, text):
        self.bridge.log.emit(str(text))

    def progress(self, done, total, text=""):
        self.bridge.progress.emit(int(done), int(total), str(text))

    def row(self, kind, row):
        self.bridge.row.emit(str(kind), dict(row))

    def curve_done(self, kind, info):
        self.bridge.curve_done.emit(str(kind), dict(info or {}))

    def sa_settings(self, values):
        self.bridge.sa_settings.emit(dict(values))

    def ask(self, text):
        self._ask_evt.clear()
        self._ask_answer = False
        self.bridge.ask.emit(str(text))
        while not self._ask_evt.wait(0.2):
            if self.ctl is not None and getattr(self.ctl, "stopped", False):
                return False
        return self._ask_answer

    def answer(self, ok):
        """界面线程调用：回答 ask()。"""
        self._ask_answer = bool(ok)
        self._ask_evt.set()
