"""一键打包新平台 THz_Mixer_Bench.exe（与现场用的 THz_IQ_ZIF_BatchTest.exe 分开，互不覆盖）。

用法：  python build_mixer_bench.py [输出目录]
不给输出目录时输出到 dist\\THz_Mixer_Bench.exe。
"""
import os
import subprocess
import sys

from build_exe import EXCLUDES

HERE = os.path.dirname(os.path.abspath(__file__))
ICON_PATH = os.path.join(HERE, "app_icon.ico")
NAME = "THz_Mixer_Bench"


def build(dist_dir=None):
    dist_dir = os.path.abspath(dist_dir or os.path.join(HERE, "dist"))
    work_dir = os.path.join(os.path.dirname(dist_dir), "build_" + NAME)
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile", "--windowed", "--clean", "--noconfirm",
        "--name", NAME,
        "--distpath", dist_dir, "--workpath", work_dir, "--specpath", work_dir,
        "--collect-submodules", "mixer_bench",
    ]
    if os.path.exists(ICON_PATH):
        cmd.extend(["--icon", ICON_PATH, "--add-data", f"{ICON_PATH};."])
    for ex in EXCLUDES:
        cmd.extend(["--exclude-module", ex])
    cmd.append(os.path.join(HERE, "mixer_bench_main.py"))
    subprocess.check_call(cmd, cwd=HERE)
    out = os.path.join(dist_dir, NAME + ".exe")
    print(f"打包完成: {out}")
    return out


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else None)
