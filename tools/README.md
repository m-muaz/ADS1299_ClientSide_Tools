# Host tools

电脑端工具按职责分为三个目录，根目录只保留 firmware project 文件：

- `sd_reader/`：通过 UART0 读取 SD 卡全部文件。
- `ble_tool/`：BLE 连接、时间同步、实时接收、CSV 和 UDP 转发；
  `multi_exg_recorder.py` 负责四板同时录制并共用一个时间锚点。
- `data_processing/`：BIN 解析、CRC 校验、CSV 转换、质量检查和绘图。

使用专用的 `exg_env` 环境（首次创建；`--override-channels -c conda-forge`
可以绕开 Anaconda defaults 频道的 Terms of Service）：

```powershell
conda create -n exg_env --override-channels -c conda-forge python=3.11 -y
conda activate exg_env
python -m pip install -r tools/requirements.txt
# brainflow 5.20.0 仍在用已被移除的 pkg_resources，需要把 setuptools 压回 81 以下
python -m pip install "setuptools<81"
```

之后每个新终端只需：

```powershell
conda activate exg_env
```

每个目录的 `README.md` 提供对应命令。测试保存在各工具自己的 `tests/`
子目录，不再占用仓库根目录。
