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
PREPARE ──预约开始──▶ RECORDING ──stop──▶ PREPARE
   ▲                     │
   └──────── FAULT ◀─────┘（文件无法创建 / 多板屏障失败）
```

- `PREPARE`（0）：ADS 继续采样并通过 BLE 返回，允许阻抗注入和设置 BIAS 掩码，但不写
  ADS `.bin`。信号检查、阻抗、BIAS 自动设置都在这里做。
- `RECORDING`（1）：只能从 `PREPARE` 以**预约开始**（flags bit0）进入，固件先恢复并验证
  普通采集拓扑，到点才创建新的 `A1299_XX.bin`。录制中拒绝 lead-off 注入和改 BIAS；
  **BLE 断开不影响录制**，重连后沿用 `RECORDING`。
- 回到 `PREPARE`：任何状态都可以，若在录制则刷新并关闭 `.bin`（不会再续写），
  `meta.txt` 记 `close <文件>`；下次录制是 `A1299_<N+1>.bin`。
- `FAULT`（2）：撤销 lead-off 并关闭 ADS 数据文件；`meta.txt` / `log.txt` 仍工作，
  发 `PREPARE` 回到正常。

多板的"同步"不是固件状态：`multi_exg_recorder.py` 在 `PREPARE` 里完成锚定，再给
所有板发同一个未来起点。预约一旦被接受，板子的前端就已锁定（等同录制中的拒绝规则）。

所有状态改变都写入 `meta.txt`，`SESSION_STATE` 行也写入 `log.txt`。ADS 文件头保持
36 字节 ABI 不变：因为文件到 `RECORDING` 才创建，`boot_uptime_s` 和
`uptime_at_sync` 都是电脑请求的录制起点在该板本地时钟上的值；`unix_time_at_sync`
就是按 `r` 开始录制时电脑发送的 Unix 起点。

### 单板已知电阻测试

1. 烧录新固件，插入 SD 卡；启动后应只有 `meta.txt` / `log.txt`，没有新的 ADS 数据记录。
2. 在**不连接人体**的台架上用已知电阻替代一个电极路径，并保持参考和 BIAS 回路完整。
3. 运行：

```powershell
python tools/ble_tool/ble_data_provider.py --current 24uA --channels 1
```

4. 连上后自动预检（见下文），菜单按 `6` 可再扫一次阻抗。每次结果都写进板上
   `meta.txt`（每个电极一行 `impedance ...`）；此时 SD 仍无 ADS 数据。
5. 菜单按 `r`。电脑会安排约 1.5 秒后的起点并查询 ACK；只有确认 `RECORDING` 后才
   开始写 ADS `.bin`。
6. 按 `q` 只断开电脑端，板子继续录 SD。要结束录制，重新连接后按 `s`：板子回到
   `PREPARE`、刷新并关闭数据文件。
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

脚本按 `PREPARE → SYNC → RECORDING` 三段打印进度。`PREPARE`：两板测本地阻抗，
结果写进各自的 `meta.txt`。`SYNC`：保持 BLE 数据流，等待人工接公共参考，经过
settling 后执行原有 RTT 补偿时间锚定，再向两板发送同一个未来 Unix 起点和各自不同
的本地 uptime（板子在此期间都停在 `PREPARE`）；只有两板都查询为 `RECORDING` 才放行
电脑端 CSV。结束时两板回到 `PREPARE` 并关闭 ADS 文件。可用以下命令检查共同锚点：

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
Board A(..3A7C)   24 nA @ 31.25 Hz, 2.048 s/ch, series 2200 ohm, return via bias servo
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
Board A(..3A7C)   24 nA @ 31.25 Hz, 2.048 s/ch, series 2200 ohm, return via bias servo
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
阈值用 `--good-kohm` / `--warn-kohm` 调整。`ble_data_provider.py` 的电流和两个阈值集中在
文件开头的调参区（`IMPEDANCE_CURRENT` = 6 nA、`IMPEDANCE_GOOD_KOHM` = 100、
`IMPEDANCE_WARN_KOHM` = 200），改那里就同时作用于连接预检、`p`、`6`、`m`；命令行参数只覆盖
当次运行。其他工具用 `impedance.ImpedanceConfig` 里的默认值。`--fast-impedance` 把每通道的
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

每次扫描开始都把 `BIAS_SENSP/N` 切到 `0xFF`（`impedance.SERVO_SWEEP_TOPOLOGY`，8 通道全
参与），`CONFIG3`、`CHnSET`、`LOFF_FLIP` 保持采集值，因此要求板上 BIASOUT↔BIASINV 外部
反馈/补偿网络正确连接。菜单 6 和 `m` 结束时只撤掉注入电流、不更新 mask：芯片停在 `0xFF`，
板子存储的采集 mask 不变，下次开始录制、进入 FAULT 或断连时固件会自动写回存储值。只有
preflight 会设新 mask（见下文"预检"）。通道扫描每次只开一个 `LOFF_SENSN` 位；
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

菜单按板子的会话状态分两段，只显示当前能用的命令：

| 状态 | 命令 |
|---|---|
| `PREPARE`（连上后默认；SD 和电脑端都不记录） | `p` 预检、`o` 放行、`6` 阻抗、`m` 连续监视、`r` 开始录制、`d` 经 USB 读卡（见下文） |
| `RECORDING` | `s` 停止（回到 `PREPARE`）、`3`/`4` 电脑端 CSV 副本开/关 |
| `PREPARE` 或 `RECORDING` | `f` 面部表情提示（见下文） |
| 任何时候 | `1`/`2` UDP 转发开/关、`5` 日志、`q` 断开 |

启动后的扫描列表默认只显示名字以 `ESP` 开头的设备（不分大小写；板子广播名是 `ESP_SPP_SERVER_XXXX`），
被过滤掉的数量会显示出来。扫描界面里按 `a` 在“全部设备”和“只看 `ESP*`”之间切换（不重新扫描），
`r` 重新扫描。`--scan-prefix` 改前缀，`--scan-prefix ""` 不过滤。

**Esc 回到主菜单**：`d` 的文件选择（一个都不拷）、`f` 的两个问题、日志视图（`5`）、连续监视（`m`），
以及每个命令结束后的 `Enter / Esc = back to the menu`，按 Esc 都直接回主菜单（不用再按回车）。
在主菜单本身按 Esc 没有作用。方向键不会被当成 Esc。

`q` 只断开电脑端：录制中按 `q`，板子继续录 SD，下次连上会显示 `RECORDING`，按 `s` 结束。
断线重连期间，需要板子应答的命令会被拒绝。

```powershell
python tools/ble_tool/ble_data_provider.py
# 对已被 multi_exg_recorder.py 锚定的板卡，必须加 --no-set-time，
# 否则会用较差的 0x04 到达时刻锚点覆盖掉 0x05 锚点。
python tools/ble_tool/ble_data_provider.py --no-set-time
```

### 读 SD 卡：菜单 `d` / `read`（`CMD_SD_EXPORT 0x0A`）

板子连着 USB 线、处于 `PREPARE` 时按 `d`。不用读卡器，也不用重烧固件：

1. 电脑打开**所有** USB-UART（CP210x / CH34x / FTDI），打开后先放 RTS 再放 DTR，避免 ESP32 自动复位电路把板子复位；
   然后经 BLE 发 `0x0A`。`RECORDING`、已预约开始或已在导出时板子拒绝。
2. 板子回 ACK 后关闭 SD 上的文件、停止采样、**断开蓝牙并停止广播**（协议栈保持运行），读卡期间 provider 不重连。
   ACK 在弱链路上丢了时，provider 仍在 USB 上等板子的帧 8 s。
3. 板子先发文件清单。清单只列 `*.txt` / `*.bin`（`log.txt`、`meta.txt`、`A1299_NN.bin`），系统文件夹
   （`.Spotlight-V100`、`.fseventsd`、`.Trashes`、`System Volume Information`）和 `._*` 不显示：

   ```text
   SD card: 12 files  (+97 system files not shown)
        1      15 KB  meta.txt
        2     225 KB  log.txt
        3     965 KB  A1299_00.bin
      ...
   Enter = all 12 · 3,5-7 = by number · q / Esc = none, back to the menu
   Copy:
   ```

   回车 = 全部列出的文件；数字按编号挑（`12` = 只要第 12 个，`3,5-7` = 第 3、5、6、7 个）；`a` = 卡上所有文件；
   `q` 或 **Esc** = 一个不要：板子把文件全部跳过、恢复采样并重新广播，蓝牙重连后直接回到主菜单，
   不会留下空的 `sd_card_*` 目录。板子最多等 5 分钟。
4. 哪个串口收到导出帧，就是这块板子的口（记住，下次直接用；macOS 上 `usbserial-130` 这类名字会变，不要写死）。
   文件拷到 `<输出目录>/<日期>/sd_card_<时-分-秒>/`（默认 `./test/<YYYYMMDD>/`，和 `3` 的 CSV 同一处，
   `OUTPUT_BASE_DIR` 可改），附 `manifest.json`（每个文件的大小和 CRC32、跳过的文件、重发帧数）。
   坏帧自动重发。实测约 250 KB/s（3 Mbps 串口）。
5. 结束后**不重启**：板子恢复日志、SD 写入和采样，回到 `PREPARE`，重新广播，provider 自动重连；
   BIAS 掩码、对时、预检结果都保留。之后每次 `r` 照常新建 `A1299_NN.bin`，编号接着卡上已有的最大号。

- **读之前关掉 `idf.py monitor`（`Ctrl+]`）或其他占着这个串口的终端**：macOS 允许多个进程同时打开同一个串口，
  它会抢走一部分数据，读卡失败（`device reports readiness to read but returned no data`）。
- 控制台本身就是 3 Mbps，导出直接沿用。串口速率两边要一致：固件 `CONFIG_ESP_CONSOLE_UART_BAUDRATE`、
  电脑端 `SD_EXPORT_BAUD`，不一致时 HELLO 会直接报错。
- 读卡期间菜单只显示警告和错误，其余日志按 `5` 查看。
- `--sd-port` 指定串口（跳过自动识别），`--sd-out-dir` 改输出目录（每次读卡建一个带时间戳的子目录）。
  协议细节见 [`tools/sd_reader/README.md`](../sd_reader/README.md)。

```powershell
python tools/ble_tool/ble_data_provider.py --sd-port COM7 --sd-out-dir D:\exg_sd
```

### 连接后的预检（`preflight.py`）

`ble_data_provider.py` 连上板子、开流之后会自动跑一次预检（约 30 秒）。**没通过会自动打开
override**（日志里留 WARNING，状态栏显示 `FAILED, override ON`），照样可以 `r` 录制；
数据照常显示，方便边看边调电极。

预检就是菜单 6 的阻抗扫描（不测 REF），外加按结果设置 BIAS 掩码，没有自检。
只要有一个电极合格（GOOD/WARN）并且掩码设上了，预检就算通过。

1. **阻抗**：和菜单 6 是同一个扫描（`impedance.sweep`、同一套参数），开头把 BIAS mask
   切到 `0xFF`（8 通道全参与），不管上次 preflight 留下的是什么，保证每次选 mask 的测量条件
   一样。**REF 既不测也不判**：测 REF 要往所有通道共用的 SRB2 总线打电流，实测之后一两分钟内
   开始的扫描全部 OPEN。需要看 REF 时用菜单 6 加 `--reference-channel N`（N 选一个接了电极的
   通道；默认 ch1，没接电极时 REF 一定显示 OPEN）。
   电流默认 6 nA（`IMPEDANCE_CURRENT`），`--current`/`--good-kohm`/`--warn-kohm`/
   `--channels` 照常可用。
2. **BIAS 掩码（每次都设）**：不管预检过没过，GOOD/WARN 的电极都写进
   `BIAS_SENSP/SENSN`（`CMD_ACQ_BIAS 0x08`）；一个合格的都没有就设 `0xFF`（全部通道，同开机
   默认）。只有板子拒绝掩码命令（或扫描本身出错）时板上掩码才保持原样。固件把掩码当作采集基准：跨断连、跨会话状态保留，重启回到
   `0xFF`；写入 `log.txt`/`meta.txt`，每次录制开始在 `meta.txt` 再记一次。菜单 6 和 `m`
   从不更新它（它们扫描时切到 `0xFF`，结束只撤电流）。

以前在阻抗和掩码之间还有一步自检（内部测试方波 + 输入短路，期间 BIAS 放大器断电），
已删除：它让人体浮空好几秒，实测自检之后的扫描读数会错（接触着的电极显示 OPEN，
还报过 ch5 引脚电压超出电源轨），而同一块板子上菜单 6 是对的。

没通过的原因会逐条列出（没有合格电极、掩码未生效、扫描出错）。
菜单 `p` 重跑预检（通过后 override 自动关掉）。还没跑过预检时，录制仍然被挡住，用 `o`
人工放行（日志里留 WARNING）。板子正在 RECORDING 时跳过预检。
重连后会查询板上的掩码，若和预检设置的不同（板子重启过），预检作废、需要重跑。
`--skip-preflight` 关掉预检和门控；`--legacy-board` 自动关掉。

`exg_ble_protocol.py` 保存共用的 UUID、命令码、CRC16、分片重组、同步数学以及
lead-off 寄存器打包和 Goertzel/阻抗计算，供两个客户端和测试使用；
`impedance.py` 是扫描流程和 CLI 渲染；`preflight.py` 是连接后的阻抗 + BIAS 掩码流程。硬件验收脚本集中在 `validation/`。

测试（纯单元测试，不需要硬件，也不依赖 bleak）：

```powershell
python -m unittest discover -s tools/ble_tool/tests -v
python -m unittest discover -s tools/data_processing/tests -v
```
