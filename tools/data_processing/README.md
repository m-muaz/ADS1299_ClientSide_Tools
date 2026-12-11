# Data processing

本目录保存所有离线解析、校验和绘图程序：

- `ads1299_binary_to_csv.py`：ADS1299 BIN 转 CSV、µV、滤波和绘图。
- `verify_ads_anchor.py`：校验多块板卡的 BIN 是否共用同一个时间锚点。
- `compare_data.py`：比较两份记录。

示例：

```powershell
python tools/data_processing/ads1299_binary_to_csv.py A1299_00.bin --plot --uv
python tools/data_processing/verify_ads_anchor.py board1/A1299_00.bin board2/A1299_00.bin `
    board3/A1299_00.bin board4/A1299_00.bin
```

### 画图：选通道、滤波、时间窗

`--plot` / `--plot-only` 之后可以加（滤波需要 scipy）：

| 参数 | 作用 |
|---|---|
| `--channels 2,6,8` / `1-4` | 只画这些通道（从 1 开始，默认 8 个全画） |
| `--band LOW HIGH` | 自定义带通；`LOW` 为 0 是低通，`HIGH` 为 0 是高通。眼动 `0.1 10`，EEG `1 40` |
| `--notch 50 [60]` | 陷波，可给多个 |
| `--zero-phase` | 正反向滤波，没有相移；和视频、事件时刻对照时必须加 |
| `--tmin S` / `--tmax S` | 只画第一个样点之后 S 秒的这段（先对整段滤波再截取，窗口开头没有滤波过冲） |
| `--filter` | 原来的固定滤波链（0.1–120 Hz → 50/60 Hz 陷波 → 5–50 Hz），和 `--band`/`--notch` 二选一 |

```bash
python tools/data_processing/ads1299_binary_to_csv.py A1299_01.bin --plot-only --uv \
    --channels 2,6,8 --band 0.1 10 --notch 50 --zero-phase --tmin 60 --tmax 90
```

窗口里直接用鼠标：拖动 = 平移时间，滚轮 = 以光标为中心缩放时间，双击 = 回到整段；工具栏的
平移/放大镜和 `h`（home）、`←`/`→`（前后视图）照常可用。每次改变时间范围都会按原始数据重画，
放大后看到的是每一个样点；整段显示时用每段的最小/最大值，单个尖峰也不会丢。

饱和的样点（码值 ±2²³，增益 24 时 ±187.5 mV）会画成红底并标出百分比。注意 `--filter`
的最后一级 5–50 Hz 会把眼动（0.1–5 Hz）滤掉；默认的单向滤波会让事件在时间上前后移动。

`verify_ads_anchor.py` 是多板对齐的离线证明：host 只挑选一个 `T_anchor`
并通过 `CMD_SET_TIME_AT (0x05)` 原样发给每块板，所以每个文件 header 里的
`unix_time_at_sync` 必须完全一致。各板的 `time_offset_s` 不同属于正常现象
——每块板的开机时刻本来就不同。锚点不一致时返回 exit code 1。

测试：

```powershell
python -m unittest discover -s tools/data_processing/tests -v
```
