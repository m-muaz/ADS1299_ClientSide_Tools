# SD reader

SDX1 读卡协议的电脑端：`sd_uart_download.py`。板子把 SD 卡上的文件经 USB 串口（UART0，3 Mbps）
发过来，这里按原目录结构写盘，逐帧、逐文件校验 CRC32，并生成 `manifest.json`。
帧格式和固件端行为见根目录 [`README.md`](../../README.md#sdx1-frames)。

## 日常：菜单 `d`

不拆卡、不重烧：正常固件支持 `CMD_SD_EXPORT (0x0A)`，在 `ble_data_provider.py` 里按 `d` 即可。
菜单负责经 BLE 发命令、在所有 USB 串口里找到这块板子、列出卡上文件让你挑（默认只要 `*.txt` / `*.bin`），
读完板子自动回到 `PREPARE` 并重新连上蓝牙。见 [`tools/ble_tool/README.md`](../ble_tool/README.md)。

## 救急：独占 reader 固件

蓝牙不可用时，把根目录 `CMakeLists.txt` 的 `APP_ENABLE_SD_UART_READER` 设为 `ON` 重新编译烧录：
板子开机只做导出，不启动采集、BLE 或 SD writer，协议相同。然后：

```bash
python tools/sd_reader/sd_uart_download.py --port /dev/cu.usbserial-XXXX --output-dir sd_card_export
# Windows：--port COM7
```

- 默认 3 Mbps（`--baud`），要和固件的控制台波特率一致；不一致时 HELLO 会直接报错。
- 这个脚本默认先用 RTS 复位板子，让它从头开始导出；已经在导出时加 `--no-reset`。
- 不带选择界面，收下卡上全部文件。中断后对同一目录加 `--resume`：已经完整的文件跳过，`.part` 重下。
- 坏帧（CRC 不对、字节丢失）会请板子重发，连续 10 次才放弃；`manifest.json` 里的
  `resent_frames` 是这次重发了多少帧。

用完把开关改回 `OFF` 并重新烧录，才能恢复采集。

## 测试

```bash
python -m unittest discover -s tools/sd_reader/tests
```

菜单读卡的端到端测试（模拟导出固件：文件清单、选择、跳过、坏帧、丢 ACK、多串口识别）在
`tools/ble_tool/tests/test_sd_read.py`。
