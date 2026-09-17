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

`verify_ads_anchor.py` 是多板对齐的离线证明：host 只挑选一个 `T_anchor`
并通过 `CMD_SET_TIME_AT (0x05)` 原样发给每块板，所以每个文件 header 里的
`unix_time_at_sync` 必须完全一致。各板的 `time_offset_s` 不同属于正常现象
——每块板的开机时刻本来就不同。锚点不一致时返回 exit code 1。

测试：

```powershell
python -m unittest discover -s tools/data_processing/tests -v
```
