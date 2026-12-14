"""太赫兹混频器测试平台入口。

运行：  python -m mixer_bench.app
"""
import sys

import pyqtgraph as pg
from PySide6 import QtGui, QtWidgets

from .ui import theme
from .ui.main_window import MainWindow


def main(argv=None):
    pg.setConfigOptions(antialias=True)
    app = QtWidgets.QApplication(sys.argv if argv is None else argv)
    theme.apply(app)
    w = MainWindow()
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
