"""一键打包 THz_IQ_ZIF_BatchTest.exe"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ICON_PATH = os.path.join(HERE, "app_icon.ico")

EXCLUDES = [
    "matplotlib", "scipy", "onnxruntime", "fitz", "pymupdf", "scapy",
    "pytest", "IPython", "tkinter", "unittest", "docx", "pptx", "lxml",
    "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick",
    "PySide6.QtQuick", "PySide6.QtQuickWidgets", "PySide6.QtQuick3D", "PySide6.QtQml",
    "PySide6.Qt3DCore", "PySide6.Qt3DRender", "PySide6.Qt3DInput", "PySide6.Qt3DLogic",
    "PySide6.Qt3DExtras", "PySide6.Qt3DAnimation",
    "PySide6.QtPdf", "PySide6.QtPdfWidgets",
    "PySide6.QtMultimedia", "PySide6.QtMultimediaWidgets",
    "PySide6.QtDesigner", "PySide6.QtHelp", "PySide6.QtSql", "PySide6.QtTest",
    "PySide6.QtBluetooth", "PySide6.QtNfc", "PySide6.QtSensors", "PySide6.QtPositioning",
    "PySide6.QtCharts", "PySide6.QtDataVisualization", "PySide6.QtGraphs",
    "PySide6.QtGraphsWidgets", "PySide6.QtLocation", "PySide6.QtRemoteObjects",
    "PySide6.QtScxml", "PySide6.QtStateMachine", "PySide6.QtWebSockets",
    "PySide6.QtSpatialAudio", "PySide6.QtTextToSpeech", "PySide6.QtVirtualKeyboard",
]


def build():
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile", "--windowed", "--clean", "--noconfirm",
        "--name", "THz_IQ_ZIF_BatchTest",
        "--hidden-import", "psutil",
        "--hidden-import", "openpyxl",
    ]
    if os.path.exists(ICON_PATH):
        cmd.extend(["--icon", ICON_PATH, "--add-data", f"{ICON_PATH};."])
    for ex in EXCLUDES:
        cmd.extend(["--exclude-module", ex])
    cmd.append(os.path.join(HERE, "iq_b2b_lite_gui.py"))
    subprocess.check_call(cmd, cwd=HERE)
    print(f"打包完成: {os.path.join(HERE, 'dist', 'THz_IQ_ZIF_BatchTest.exe')}")


if __name__ == "__main__":
    build()
