"""界面配色与通用样式。"""

APP_TITLE = "太赫兹混频器测试平台"
APP_VERSION = "1.0"
APP_FONT_FAMILY = "Microsoft YaHei"
APP_FONT_PT = 10.5

# 四台仪器的角色键和中文名
ROLE_NAMES = (("tx", "发端本振"), ("rx", "收端本振"), ("if", "中频源"), ("sa", "频谱仪"))

BLUE = "#1565c0"
GREEN = "#2e7d32"
RED = "#c62828"
ORANGE = "#ef6c00"
GREY = "#757575"
TEXT_MUTED = "#546e7a"
BORDER = "#cfd8dc"
PANEL_BG = "#f4f7fb"

# 通道和曲线配色：色盲友好、浅色背景下对比足够
CURVE_COLORS = ["#1565c0", "#e65100", "#2e7d32", "#6a1b9a", "#00838f", "#ad1457", "#5d4037", "#455a64"]
PATH_COLORS = {"I-I": "#1565c0", "Q-Q": "#e65100", "I-Q": "#2e7d32", "Q-I": "#6a1b9a"}

APP_QSS = f"""
QMainWindow {{ background: #ffffff; }}
QGroupBox {{ font-size: 11pt; font-weight: bold; color: #37474f; border: 1px solid {BORDER}; border-radius: 6px; margin-top: 14px; padding-top: 10px; }}
QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 5px; }}
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{ min-height: 28px; padding: 2px 7px; }}
QTableWidget QLineEdit {{ min-height: 0px; padding: 0px 4px; }}
QPushButton {{ min-height: 28px; padding: 4px 12px; }}
QPushButton#primary {{ background: {BLUE}; color: white; font-weight: bold; border-radius: 4px; min-height: 32px; padding: 5px 18px; }}
QPushButton#primary:disabled {{ background: #90a4ae; }}
QPushButton#danger {{ background: {RED}; color: white; font-weight: bold; border-radius: 4px; min-height: 32px; padding: 5px 14px; }}
QPushButton#flat {{ border: none; color: {BLUE}; min-height: 24px; padding: 4px 8px; }}
QPushButton#flat:hover {{ text-decoration: underline; }}
QPushButton#foldToggle {{ text-align: left; border: 1px solid {BORDER}; border-radius: 5px; background: {PANEL_BG}; min-height: 30px; padding: 5px 10px; font-weight: bold; color: #37474f; }}
QPushButton#foldToggle:hover {{ background: #e8eff7; }}
QPushButton#cornerBtn {{ min-height: 20px; padding: 1px 10px; margin: 1px 2px; font-size: 9.5pt; }}
QFrame#foldBody {{ border: 1px solid {BORDER}; border-radius: 5px; background: #ffffff; }}
QFrame#topBar {{ background: {PANEL_BG}; border-bottom: 1px solid {BORDER}; }}
QFrame#actionBar {{ background: #f8fafd; border: 1px solid {BORDER}; border-radius: 6px; }}
QLabel#statusDot {{ padding: 4px 8px; border-radius: 4px; }}
QLabel#statusDot:hover {{ background: #e3ebf5; }}
QLabel#statusDot:disabled {{ color: #9e9e9e; }}
QScrollArea#previewBox {{ background: {PANEL_BG}; border: 1px solid {BORDER}; border-radius: 6px; }}
QTabBar::tab {{ padding: 7px 14px; }}
QHeaderView::section {{ font-weight: bold; padding: 5px 8px; background: {PANEL_BG}; border: none; border-bottom: 1px solid {BORDER}; border-right: 1px solid #e0e7ee; }}
QListWidget#nav {{ background: {PANEL_BG}; border: none; border-right: 1px solid {BORDER}; outline: 0; font-size: 11pt; }}
QListWidget#nav::item {{ padding: 10px 14px; color: #263238; }}
QListWidget#nav::item:hover {{ background: #e3ebf5; }}
QListWidget#nav::item:disabled {{ background: transparent; color: {TEXT_MUTED}; }}
QListWidget#nav::item:selected {{ background: {BLUE}; color: white; font-weight: bold; }}
QListWidget#nav:disabled {{ color: #9e9e9e; }}
QFrame#kpi {{ background: {PANEL_BG}; border: 1px solid {BORDER}; border-radius: 6px; }}
QLabel#muted {{ color: {TEXT_MUTED}; font-size: 9.5pt; }}
"""


def dot(color):
    """状态灯：返回一个带颜色圆点的富文本片段。"""
    return f'<span style="color:{color}; font-size:13pt;">●</span>'


def apply(app):
    """统一用浅色外观：不跟随 Windows 深色模式，避免浅色面板上出现白字。"""
    from PySide6 import QtCore, QtGui
    try:
        app.styleHints().setColorScheme(QtCore.Qt.ColorScheme.Light)
    except AttributeError:  # 旧版 Qt 没有该接口
        pass
    app.setStyle("Fusion")
    pal = QtGui.QPalette()
    c = QtGui.QColor
    pal.setColor(QtGui.QPalette.Window, c("#ffffff"))
    pal.setColor(QtGui.QPalette.WindowText, c("#263238"))
    pal.setColor(QtGui.QPalette.Base, c("#ffffff"))
    pal.setColor(QtGui.QPalette.AlternateBase, c("#f5f7fa"))
    pal.setColor(QtGui.QPalette.Text, c("#263238"))
    pal.setColor(QtGui.QPalette.Button, c("#eef2f6"))
    pal.setColor(QtGui.QPalette.ButtonText, c("#263238"))
    pal.setColor(QtGui.QPalette.ToolTipBase, c("#fffde7"))
    pal.setColor(QtGui.QPalette.ToolTipText, c("#263238"))
    pal.setColor(QtGui.QPalette.PlaceholderText, c("#90a4ae"))
    pal.setColor(QtGui.QPalette.Highlight, c(BLUE))
    pal.setColor(QtGui.QPalette.HighlightedText, c("#ffffff"))
    pal.setColor(QtGui.QPalette.Link, c(BLUE))
    for role in (QtGui.QPalette.WindowText, QtGui.QPalette.Text, QtGui.QPalette.ButtonText):
        pal.setColor(QtGui.QPalette.Disabled, role, c("#9e9e9e"))
    app.setPalette(pal)
    font = QtGui.QFont(APP_FONT_FAMILY)
    font.setPointSizeF(APP_FONT_PT)
    app.setFont(font)
    app.setStyleSheet(APP_QSS)
