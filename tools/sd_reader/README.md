# SD reader

固件端位于 `main/sd_uart_reader.c`。将根目录 `CMakeLists.txt` 中
`APP_ENABLE_SD_UART_READER` 设为 `ON` 后重新 build/flash，固件会进入独占
reader 模式，不启动采集、BLE 或 unified writer。

电脑端默认使用 COM7、2 Mbps 和 16 KB chunk：

```powershell
python tools/sd_reader/sd_uart_download.py `
  --port COM7 `
  --baud 2000000 `
  --output-dir sd_card_export
```

中断后可对同一输出目录增加 `--resume`。每个 frame 和完整文件都会进行
CRC32 验证。完成后把 `APP_ENABLE_SD_UART_READER` 恢复为 `OFF` 并重新烧录。

测试：

```powershell
python -m unittest discover -s tools/sd_reader/tests -v
```
