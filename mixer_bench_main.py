"""太赫兹混频器测试平台启动脚本（源码运行和打包入口）。

运行：  python mixer_bench_main.py
"""
import sys

from mixer_bench.app import main

if __name__ == "__main__":
    sys.exit(main())
