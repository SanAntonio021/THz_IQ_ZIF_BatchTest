# THz_IQ_ZIF_BatchTest（太赫兹 IQ 混频器背靠背自动测试上位机）

面向 195–225 GHz 太赫兹次谐波 I/Q 混频器背靠背测试的 Python / PySide6 批量自动采集与 LO 驱动优化上位机（基于原生 TCP SCPI 直连，无需 VISA）。

## 目录结构

- [iq_b2b_lite_gui.py](iq_b2b_lite_gui.py)：主界面与批量流程（仪器扫描、通道引导、实时绘图、台账汇总）
- [engine.py](engine.py)：频率规划、扫描引擎、LO 驱动优化、功率/P1dB 扫描与统计
- [instruments.py](instruments.py)：E8257D/E8267D 信号源、N9030B/FSW 频谱仪驱动、局域网扫描与离线仿真台架
- [build_exe.py](build_exe.py) / [build_exe.bat](build_exe.bat)：PyInstaller 单文件打包脚本
- [requirements.txt](requirements.txt)：Python 依赖清单
- [drive_table_sample.csv](drive_table_sample.csv)：LO 驱动功率表示例
- [tests/test_batch_tool.py](tests/test_batch_tool.py)：内存仪器桩、SimBench 和无头 Qt 离线回归
- [使用说明.txt](使用说明.txt)：现场操作说明
- `release/THz_IQ_ZIF_BatchTest.exe`：原包自带预编译 EXE（已加入 `.gitignore`，不入 Git）

## 运行与打包

```powershell
pip install -r requirements.txt
python iq_b2b_lite_gui.py
```

重新打包 EXE：

```powershell
python build_exe.py
```

## 测量方式与结果

主界面“第 2 步”的本振区域分左右两栏：左栏设发端本振（不勾选“扫描”填一个频率，勾选后填起点、终点、步进，均为信号源面板倍频后显示值，GHz）；右栏填频差（收端 − 发端，MHz，可为负），下方显示算出的收端频率和读数边带。一次运行只用一个频差，收发差方向不同的测试分两次运行。频差为 0、小于频谱仪 Span 或大于设置页“最大频差”（默认 500 MHz），以及任一频率超出工作范围时直接拦截，不静默跳过、不自动改用 f − Δ。驱动优化频点填发端频率列表，收端按同一频差推算，留空沿用本次测试的发端点。旧配置的“本振列表 + δ”在载入时自动转换；无法转换时保留原值并拒绝运行，直到在本振区域重新设置。设计与审查过程见 [docs/本振扫描模式改造计划_v03.md](docs/本振扫描模式改造计划_v03.md)。

工程师配置中的“零中频测量方式”提供两种选择，默认沿用双音功率和。两种方式均记录两台混频器的背靠背变频损耗。

- `SUM` 测量 ZIF_USB、ZIF_LSB，并按线性功率相加生成 `ZIF_SUM`。合成行继承两单音的全部异常标志。δ=0 时记录同频单音 `ZIF`。
- `HIGH` 仅测量 `f_IF + |δ|`。TX/RX 为 200/200.16 GHz 时记录 ZIF_LSB，216/215.84 GHz 时记录 ZIF_USB。选择该模式可以避开低输出频点的直流及低频碰撞，程序仍逐点检查 IF 直通、LO 泄漏及边带重叠。
- 勾选“同时采集 LO 差频泄漏”后，每个通道、每组 LO 频率关闭 IF 并读回确认，保持 TX/RX LO 开启，在 `|f_TX − f_RX|` 处采集 2×LO 泄漏，独立保存为 `leakage.csv`。超出频谱仪范围时保留带标志的缺测行。

`results.csv` 的 `measurement_method` 区分 `HIGH_SINGLE_TONE`、`TWO_TONE_COMPONENT`、`TWO_TONE_SUM` 和 `COINCIDENT_TONE`。KPI 使用高输出单音、同频单音或双音功率和的有效结果。台账另记测量方式，计划覆盖率同时检查所有应有的单音及合成行。

信号源频率继续使用 E8257D 面板显示频率。`p_tx_dBm`、`p_rx_dBm`、`p_if_dBm` 保存面板功率，带 `_actual_dBm` 的字段保存输出端功率，即面板值减去功率偏置。增益按 `(频谱仪功率 + 输出线损) − (IF 输出端功率 − 输入线损)` 计算，变频损耗取增益的相反数。功率扫描同时记录设定功率和输出端功率，P1dB 使用输出端功率。

每轮结果目录按时间、毫秒、器件编号命名，重名时独占创建递增后缀。目录内保存配置、完整仪器 IDN、功率上限及偏置、实际载入的线损数组、驱动表和运行日志。CSV 独占创建，已有结果会触发错误。

## 运行保护与判定

- Socket 和仪器驱动采用可重入锁。停止状态传入源驱动，开 RF 前后均检查停止请求。换线前关闭 IF、TX、RX 三台源并读回核验，Cancel 会中止整轮测试。退出等待后台结束，RF OFF 无法确认时保留窗口和连接。
- 修改任一仪器地址、端口、倍频、功率上限、倍频检查、频谱仪预设或仿真设置后，旧连接需完成安全断开，再使用新驱动。
- 运行时锁定历史载入、清空视图及驱动表编辑。本次判定使用引擎独立保存的采集结果。缺测、重复、异常、取消和执行错误各自反映到终态，图中异常点用红色叉号标出并断开曲线。
- 配置的线损文件读取失败时阻止启动并提示。IF=0、非有限数值、LO/期望输出越界和优化功率超出实际钳位上限在执行前拦截。信号源设置后查询错误队列，频谱仪明确配置 Trace、Marker、dBm 单位及平均刷新。错频或近底噪时扩大 Span 重捕一次，并重新检查碰撞。
- 自动优化按成功频点更新旧表，RX 功率按实际 RX 频率保存和插值。优化失败或不完整会中止后续扫描。3 dB 带宽取包含有效主峰的最大连续达标区间，异常或缺测行中断区间。
- 台账的 `acquisition_mode` 标明 `SIMULATION` 或 `HARDWARE`，并记录计划、有效、异常/缺测及泄漏统计。仿真通过显示“仿真通过”，实机合格显示 `PASS`。

## 离线自动化验证

安装运行依赖后，另安装 pytest 并执行以下命令。

```powershell
python -m pip install pytest
python -X utf8 -m pytest tests -q -p no:cacheprovider
python -X utf8 -m py_compile engine.py instruments.py iq_b2b_lite_gui.py build_exe.py
```

测试使用内存仪器桩、SimSG/SimSA 及 `QT_QPA_PLATFORM=offscreen`。所有测试强制拦截真实 Socket 创建，配置与结果放在系统临时目录。覆盖关断竞态、三源换线、Cancel/异常状态、配置重连、有效点与覆盖率、线损坏行、功率偏置、单音与泄漏、捕峰恢复、优化更新、带宽、旧台账兼容及目录防覆盖。

## 当前状态与待验证

- **2026-12-10 入库**：从 `THz_IQ_ZIF_BatchTest_精简批量版(1).zip` 解出源码与说明并逐文件核验 SHA-256 一致（原压缩包暂留作只读备份）；未连接真实仪器、未运行实机测试。
- **2026-12-10 源码整改与本地 Git 初始化**：已落实本轮 P0/P1/P2 清单，92 项离线测试通过，4 个应用 Python 文件通过语法检查（无头 Qt 已检查 1440×880 主窗口及设置页）；已初始化本地 Git 仓库（`main` 分支）记录首版基线，暂未绑定或推送远程仓库。
- **2026-12-10 本振输入改为“发端固定或扫描 + 频差”**：按计划 v03 实施（后端 GPT、前端 Claude、交互 Gemini Neon），209 项离线测试通过，无头 Qt 截图核对本振区域；未上实机，EXE 未重新打包。
- **2026-12-10 默认值对齐飞书测试方案并重新打包**：频谱仪、测量方式、泄漏采集、中频频点与功率、通道、损耗上限、+3 dBm 固定驱动（不做驱动优化）、器件编号 P1_200 均设为方案值；`release/THz_IQ_ZIF_BatchTest.exe` 已按提交 183c9d1 重新打包，无头启动检查通过，旧版保留为同目录 `.exe.bak`；未上实机。
- **实机验收待进行**：N9030B/其他预设的具体 SCPI 命令与平均完成时序、功率偏置读回、RF OFF 实际时延、弱信号重捕效果及 2×LO 泄漏的频谱归属，仍需依据对应固件手册和实机验证。发布目录中的 EXE 已于 2026-12-10 按当前源码重新打包。
