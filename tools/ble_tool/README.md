# BLE tool

## 多板录制：`multi_exg_recorder.py`

四块 8 通道 EXG 板同时录制，并共用同一个时间锚点。

```powershell
conda activate exg_env
# 1) 扫描并生成 boards.json 模板
python tools/ble_tool/multi_exg_recorder.py --discover > tools/ble_tool/boards.json
# 2) 录制 5 分钟
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --duration 300
# 3) 需要 openBCI_GUI 时追加 --udp（board N 使用端口 6677+N，每块板一个 GUI 实例）
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --udp
```

锚点流程：先对每块板做 `CMD_TIME_SYNC (0x03)` 多轮探测，取 round-trip delay
最小的一轮；**全部板探测结束后**才取一个 `T_anchor = time.time()`，并把这同一个
值通过 `CMD_SET_TIME_AT (0x05)` 原样发给每块板，同时附上该板对应的 uptime。
因此四块板 SD 文件 header 里的 `unix_time_at_sync` 完全一致，可用
`tools/data_processing/verify_ads_anchor.py` 离线验证。

`boards.json` 以 MAC 为主键（adv-name 后缀可能重复），结构见 `boards.example.json`。
`boards.json` 和输出目录含完整 MAC，已加入 `.gitignore`，控制台只打印 MAC 后四位。

输出（每次会话一个目录）：

- `<label>_<suffix>_exg.csv`：`packet_counter, sample_index, ch1..ch8,
  timestamp_boot, timestamp_unix`。
- `sync_report.json`：锚点、每板探测统计、全部原始探测轮次、
  `blocks_dropped`、`crc16_errors` 和已知误差来源。

SD 卡是权威记录，BLE 只作实时监看；信任 BLE CSV 前请先检查 `blocks_dropped`。

## 会话状态与 SD 数据门控（`CMD_SESSION_STATE 0x07`）

固件对单板和任意数量多板使用同一组状态：

```text
QUALIFYING -> ARMED -> SETTLING -> RECORDING
                              \-> FAULT
```

- `QUALIFYING`：允许阻抗注入；ADS 继续采样并通过 BLE 返回，但不写 ADS `.bin`。
- `ARMED`：阻抗已通过，固件恢复并验证普通采集拓扑；BLE 开、ADS `.bin` 关。
- `SETTLING`：接公共参考并等待稳定；BLE 开、ADS `.bin` 仍关。
- `RECORDING`：lead-off 必须关闭；此时才创建 `A1299_XX.bin` 并写传感器记录。
- `FAULT`：撤销 lead-off 并关闭 ADS 数据文件；`meta.txt` / `log.txt` 仍工作。

所有状态改变都写入 `meta.txt`，`SESSION_STATE` 行也写入 `log.txt`。ADS 文件头保持
36 字节 ABI 不变：因为文件到 `RECORDING` 才创建，`boot_uptime_s` 和
`uptime_at_sync` 都是电脑请求的录制起点在该板本地时钟上的值；`unix_time_at_sync`
就是按 `8` 开始录制时电脑发送的 Unix 起点。

### 单板已知电阻测试

1. 烧录新固件，插入 SD 卡；启动后应只有 `meta.txt` / `log.txt`，没有新的 ADS 数据记录。
2. 在**不连接人体**的台架上用已知电阻替代一个电极路径，并保持参考和 BIAS 回路完整。
3. 运行：

```powershell
python tools/ble_tool/ble_data_provider.py --current 24uA --channels 1
```

4. 菜单按 `6` 扫阻抗。通过后仍停在 `QUALIFYING`，方便人工确认结果；确认可用后按
   `a` 进入 `ARMED`，且 SD 仍无 ADS 数据。
5. 菜单按 `7` 标记 `SETTLING`，再按 `8`。电脑会安排约 1.5 秒后的起点并查询 ACK；
   只有确认 `RECORDING` 后才开始写 ADS `.bin`。
6. 菜单按 `9` 正常退出会先回到 `ARMED`、刷新并关闭数据文件。若只想关闭电脑端查看器、
   让板子继续录 SD，则在 `RECORDING` 后按 `d` detach。
7. 检查已知电阻读数（板上默认还扣除 2.2 kΩ 串联保护电阻），并核对 `meta.txt`、
   `log.txt` 和二进制首条记录时间。

### 两板共享起点测试

`boards.json` 可以只列一块、两块或四块板；流程没有板数特例。两板测试示例：

```powershell
python tools/ble_tool/multi_exg_recorder.py `
  --boards tools/ble_tool/boards.json `
  --impedance `
  --wait-for-reference `
  --settle-seconds 5 `
  --duration 60
```

两板本地阻抗通过后均进入 `ARMED`。脚本保持 BLE 数据流，等待人工接公共参考，经过
settling 后执行原有 RTT 补偿时间锚定。随后它向两板发送同一个未来 Unix 起点和各自不同
的本地 uptime；只有两板都查询为 `RECORDING` 才放行电脑端 CSV。结束时两板回到
`ARMED` 并关闭 ADS 文件。可用以下命令检查共同锚点：

```powershell
python tools/data_processing/verify_ads_anchor.py --start-tolerance-us 1 boardA/A1299_00.bin boardB/A1299_00.bin
```

共享的计划起点以 double 写入各板未改版的 36 字节 header，理论上应逐位相同，因此新固件
文件可用 `1 us` 的严格阈值。工具还会分别显示每板 `first_sample`；由于四块 ADS1299
采样时钟不共用，首样点允许相差一个本地采样周期左右，之后的小漂移按原计划离线接受。

## 电极阻抗检查（`CMD_LEADOFF 0x06`）

正式录制前先确认每块板每个通道的电极接触情况。两个工具都支持，且共用
`tools/ble_tool/impedance.py` 的同一套实现。

```powershell
# 四块板并行检查，通过后继续锚定并录制
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --impedance --duration 300
# 只做检查然后退出（全部通道 GOOD 时退出码 0）
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --impedance-only
# 单板
python tools/ble_tool/ble_data_provider.py --impedance      # 或连上后在菜单里选 6
```

输出形如：

```text
Board A(..3A7C)   6 nA @ 31.25 Hz, 2.048 s/ch, series 2200 ohm, return via bias servo
    ch    impedance  verdict
  SRB2    8.90 kohm  GOOD    (read on ch1)
     1    12.4 kohm  GOOD
     2    87.1 kohm  WARN    high -- re-seat electrode
     3         open  OPEN    railed, no contact
  7 GOOD, 1 WARN, 1 OPEN  ->  BOARD NOT READY
```

默认 OpenBCI/servo 模式仍把参考电极放在表格最后，但它是独立的一趟：只打开一个
`LOFF_SENSP` 位，电流从 SRB2 参考电极进入并经保持上电的 BIAS 输出级回流。参考坏了不影响
八个 `LOFF_SENSN` 通道趟的读数，但正常录制仍然不可用：

```text
Board A(..3A7C)   6 nA @ 31.25 Hz, 2.048 s/ch, series 2200 ohm, return via bias servo
    ch    impedance  verdict
     1    12.4 kohm  GOOD
     ...
  SRB2   400.1 kohm  FAIL    too high -- not usable (read on ch1)
  SKIPPED: reference is 400.1 kohm (FAIL) -- every channel is measured against
  it, so all 8 channel readings above are unusable for recording. Re-seat the
  reference electrode and run again.
  8 GOOD, 1 FAIL  ->  BOARD NOT READY
```

`--continue-on-bad-reference` 只是不再把它当成阻断条件，通道照样全测。整块板的
`--ignore-impedance` 不受影响，照样能硬录。

### 验证电流回路（上板第一件事）

单侧注入时，注入电流**经 BIAS 电极回流**——这是"每个通道读数只含自己那颗电极"的
前提，也是整套刻度的基础。而它恰恰是手册**唯一没画**的一环：Figure 35 画了 BIAS
电极和两颗测量电极共接患者节点，但没有任何电流箭头；而且 TI 画的那个场景（`LOFF_SENSP`
和 `LOFF_SENSN` 同时闭合）里，回路走的是通道自己的两颗电极，BIAS 根本不参与。

与其继续推演，不如量一次：

```powershell
python tools/ble_tool/verify_bias_return.py --boards tools/ble_tool/boards.json
```

它扫两遍——第一遍全部电极贴好，第二遍**只摘掉 BIAS 电极**（其他一颗都别动，动了
阻抗就变了）——然后比较两次的音调幅度：

```text
    ch     with BIAS       no BIAS     ratio  note
     1        90.0 uV         1.5 uV      0.02
     3        90.0 uV         1.5 uV      0.02  railed without BIAS
  SRB2        80.0 uV         1.2 uV      0.01

  BIAS_IS_THE_RETURN  (9 of 9 rows collapsed or railed once BIAS was removed)
```

| 结论 | 含义 |
|---|---|
| `BIAS_IS_THE_RETURN` | 假设成立，现有刻度不用动（退出码 0） |
| `BIAS_IS_NOT_THE_RETURN` | 读数几乎没变 → 电流另有回路，**单侧测量的推导和 ohms 刻度都要重来**（退出码 2） |
| `INCONCLUSIVE` | 电极没贴稳，重贴再跑 |

比较用的是**原始音调幅度**而不是换算后的欧姆：回路一断输入就撞轨、欧姆值饱和，反而
看不出变了多少；幅度是平滑衰减的。

### 连续监视（贴电极时用）

一次性扫描适合"录之前确认一遍"；真正在调电极的时候要的是**边压边看**。加
`--impedance-monitor` 就会不停重扫，每一轮把整张表**原地重画**，Ctrl-C 退出：

```powershell
# 单板：连上就进监视，按 Ctrl-C 退出
python tools/ble_tool/ble_data_provider.py --impedance-monitor --fast-impedance
# 连上后也可以在菜单里按 m 进入 / 回车退出

# 四块板：一帧里同时显示四块板，Ctrl-C 退出
python tools/ble_tool/multi_exg_recorder.py --boards tools/ble_tool/boards.json --impedance-monitor
```

- 默认一轮约 30 秒，调电极嫌慢就配 `--fast-impedance`（约 15 秒）。
- 参考先测的规则在监视模式下同样生效，而且更好用：参考没贴好时每 6 秒就刷新一次
  SRB2 那一行，贴好了才开始扫八个通道。
- 每一轮结束都会撤销电流注入，长时间挂着不会一直往电极里灌电流。
- 监视期间 CSV/UDP 照常暂停，退出后自动恢复；这段数据带注入电流，不算测量记录，
  多板模式下也不写 `impedance_report.json`。
- 输出重定向到文件时会自动改成逐帧顺序打印，不会往日志里塞终端控制码。

任何一块板不合格时会中止会话；确实要照录可加 `--ignore-impedance`。
阈值用 `--good-kohm` / `--warn-kohm` 调整，`--fast-impedance` 把每通道的
稳定时间和测量窗口都减半，`--series-ohm` 扣除板上输入保护电阻（本板 2.2 kΩ，
已是默认值）。

原理：固件只负责打开 ADS1299 的 lead-off 电流源，注入的方波直接出现在原有
728 字节 EEG 流里，**不改动任何 wire format**，阻抗由电脑端算：

    Z = A * pi / (4 * I) - R_series

31.25 Hz 恰好是 fDR/8，与采样时钟相干，所以窗口取 8 的整数倍（默认 512 点）时
音调正好落在整数 DFT bin 上，无泄漏、不需要加窗，也天然避开 50/60 Hz 工频。

### 电流注到哪根引脚（已对照 SBAS499C 数据手册核实）

本板的接线是：头皮电极接 **INxN**，INxP 悬空，参考经 **SRB2** 进入每个通道的
P 端（`CHnSET` bit3 闭合）。数据手册 **Figure 18** 画得很清楚：SRB2 开关接在
`INxP` 线上、位于 MUX **上游**，和 `From LOFFP` 电流源是同一个节点。因此：

- `LOFF_SENSN` 的第 n 位注入 `IN(n+1)N`，也就是通道 n 的头皮电极——这是逐通道扫描。
- `LOFF_SENSP` 的第 n 位注入 `IN(n+1)P`。由于 INxP 悬空且每个通道 SRB2 都闭合，
  这个节点**就是 SRB2 总线**，电流从参考电极流出——这就是参考电极的测量方式。
  八个 P 节点是同一个节点，所以 `sensp` 任何时候只能置一位。手册 §10.2.2 也是这么
  要求的："when configured in a referential montage, only use one lead-off
  current source with the reference electrode"。

注意这**不是**手册推荐的参考montage（§10.2.2 推荐参考接 SRB1、电极接正端），
而是 OpenBCI 那种镜像接法——这既是信号反相的原因，也恰恰是参考电极可测的原因：
Figure 18 里 SRB1 接在 MUX **下游**，和任何电流源都不共节点；SRB2 在上游，和 LOFFP
共节点。

### 电流从哪里回来（这一条决定读数准不准）

注入的电流必须离开人体，而接触人体的导体只有电极。**谁承担回流，谁就进每一个读数**。
默认 `--return-path servo` 复刻 OpenBCI V2：

```text
被测 INxN → 电极 k → 人体 → BIAS 电极 → 保持上电的 BIASOUT 输出级
```

阻抗命令只改 `LOFF/CONFIG4/LOFF_SENSP/LOFF_SENSN`，不改 `CONFIG3`、
`BIAS_SENSP/N`、`CHnSET` 或 `LOFF_FLIP`。测量期间沿用正常采集的 BIAS 环路，因此要求
板上 BIASOUT↔BIASINV 外部反馈/补偿网络正确连接。通道扫描每次只开一个 `LOFF_SENSN` 位；
参考扫描只开一个 `LOFF_SENSP` 位。

`--return-path biasin` 是保留的可选实验模式，它才使用下面的改线：

```
AVDD ─(LOFFP)→ 载体通道 P 节点 ─(MUX=110)→ BIASIN ─导线─ BIASOUT ─→ BIAS 电极
    → 人体 → 电极 k → INkN ─(LOFFN)→ AVSS
```

`CHnSET` 的 MUX 置 `110` 把 BIASIN 驱到载体通道的 P 节点（手册 §9.3.2.4.1
"routing the bias signal to any electrodes"），载体的 **SRB2 位必须清零**，否则参考电极
与 BIASIN 并联分流，Z_ref 又回到读数里。参考电极全程不通电流，所以
`V(SRB2) = V(人体)`，通道读数干净地就是 `I·(Z(电极 n) + R_series)`。

**`PD_BIAS = 0` 不是可选项。** bias 放大器一旦上电，就以 1.1 mA 的短路电流能力硬驱
BIASOUT，6 nA 的注入会被整个吞掉。注意**清空 `BIAS_SENSP/BIAS_SENSN` 达不到这个效果**：
那只是断开 Figure 38 里通往 BIASINV 的 220 kΩ 开关，放大器变成开环、输出撞轨，
**依然是低阻节点**。只有 CONFIG3 bit2 能真正把输出级断电。

载体通道默认是 8（`--carrier-channel`）；测它自己那一趟会把载体角色交给
`--carrier-channel-alt`（默认 7），所以八个电极一个都不少。

默认 servo 模式无法从这些通道数据中把 BIAS 电极阻抗单独分离出来；只有可选 biasin
模式会额外输出 BIAS 行。

参考那一趟读在 `--reference-channel`（默认 1）指定的通道上，`--no-reference` 可以跳过。

**4/pi 这个系数是对的**，不存在 2 倍歧义：Figure 35 显示是**一个源（接 AVDD）+ 一个
汇（接 AVSS）**经 `FLEAD_OFF` 控制的交叉开关斩波，所以单个使能的输入上先 +I 后 −I，
是幅度为 I 的**双极性**方波，基波幅度 (4/pi)·I，不是 0..I 的单极性斩波。

一个必须知道的前提：**绝对刻度未经标定前只能当相对值用。** 原因是手册电气特性表里
lead-off 电流的精度只有 **±20%**（"Current accuracy"），不是公式的问题。先用已知电阻
（10 k / 100 k / 1 M）跨接 INxN 到参考跑一次 `--impedance-only`，确认读数线性；
比例常数偏差应记录下来，而不是去改公式。

### 量程上限与"没接上"长什么样

两个上限，先撞上的是第一个：gain 24 下输入折算满量程是 ±4.5/24 = ±187.5 mV，6 nA 方波
在约 **24.5 MΩ** 以上就撞轨——这才是 `OPEN` 判据实际检出的东西。另一个是打开 lead-off
电流源会把输入阻抗从 1 GΩ 降到约 500 MΩ（§10.2.2），并联在电极上；几 MΩ 以下可忽略。

注意**悬空的引脚并不会撞轨**：OpenBCI 文档记录 Cyton 上完全没接电极时读数约 5 MΩ，
在 gain 24 量程内（38 mV）绰绰有余。所以"没接触"的典型表现是几 MΩ 的 **FAIL**，
而不是 `OPEN`。

### 与 OpenBCI 的对照

- 接线拓扑与 OpenBCI 一致，这是他们文档的原话："the electrodes collecting EEG data are
  connected to the **Negative inputs** of the ADS1299 and the common reference is
  connected to the **Positive Input through SRB2**"——也是他们数据反相的原因。
- 逐通道轮询 + 参考单独一趟，也是 OpenBCI 自己硬件的做法：Ganglion "cycles all the
  channels, 1 to 4, and the **REF** input in series over and over"，参考有独立的
  packet ID（205 = Impedance Channel Reference）。Cyton 的 GUI 反而没有暴露参考测量。
- Cyton 的 `z (CHANNEL, PCHAN, NCHAN) Z` 同样把 P/N 两侧分开暴露，和我们的
  `sensp`/`sensn` 一一对应；GUI 的 "Check All Channels" + 可调 "Interval" 就是同一个
  轮询模型。
- 默认回流同样不由阻抗命令管理：BIAS 输出级保持上电，正常采集的 `CONFIG3`、
  `BIAS_SENS*` 和 `CHnSET` 原样保留。
- 测阻抗期间无法同时取数，OpenBCI 也是这么说的（"you won't be able to stream data on a
  channel and obtain the impedance value simultaneously"），我们在扫描期间暂停 CSV/UDP
  就是同一个理由。

检查期间 SD 卡照常记录，固件会往 `log.txt` 写 `LEADOFF_APPLIED` 标记，便于离线
识别并跳过这段被注入电流污染的数据。电脑端在检查期间会暂停写 CSV 和 UDP 推送。
若主机在检查中途断开，固件会在 `ESP_GATTS_DISCONNECT_EVT` 里自动撤销电流注入。

## 单板：`ble_data_provider.py`

```powershell
python tools/ble_tool/ble_data_provider.py
# 对已被 multi_exg_recorder.py 锚定的板卡，必须加 --no-set-time，
# 否则会用较差的 0x04 到达时刻锚点覆盖掉 0x05 锚点。
python tools/ble_tool/ble_data_provider.py --no-set-time
```

`exg_ble_protocol.py` 保存共用的 UUID、命令码、CRC16、分片重组、同步数学以及
lead-off 寄存器打包和 Goertzel/阻抗计算，供两个客户端和测试使用；
`impedance.py` 是扫描流程和 CLI 渲染。硬件验收脚本集中在 `validation/`。

测试（纯单元测试，不需要硬件，也不依赖 bleak）：

```powershell
python -m unittest discover -s tools/ble_tool/tests -v
python -m unittest discover -s tools/data_processing/tests -v
```
