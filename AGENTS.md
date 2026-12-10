# 项目执行规则

开始工作前先读上级目录 `AGENTS.md`（若存在）与本目录 `README.md`，核对当前源码状态与已知待修复清单。

- **仪器安全**：未经用户针对本次操作明确授权，严禁连接真实信号源/频谱仪或开启射频输出；离线调试和回归验证一律使用仿真模式（`simulate=True`）或单元测试。
- **Git 卫生**：严禁将 `.exe`、PyInstaller `build/`、`dist/`、`release/`、`Results/` 实测数据及含本机 IP 的 `iq_b2b_lite_config.json` 提交到 Git。
- **改动验收**：修改 `engine.py`、`instruments.py` 或 `iq_b2b_lite_gui.py` 后，须用离线仿真模式或自动化测试验证改动，通过后才更新文档和重新打包。
- **离线回归入口**：运行 `python -X utf8 -m pytest tests -q -p no:cacheprovider`。测试以 Socket 拦截保证零真实仪器连接，Qt 使用 offscreen，配置和采集结果写入系统临时目录。
- **测量与状态**：保留 SUM/HIGH 测量方式和独立泄漏记录，功率计算使用面板值减去偏置后的输出端功率。取消、异常、缺测及仿真结果均须保留各自状态，判定检查本轮计划覆盖率和全部异常标志。
