import importlib.util
from pathlib import Path
import struct
import tempfile
import unittest


MODULE_PATH = Path(__file__).resolve().parents[1] / "sd_uart_download.py"
SPEC = importlib.util.spec_from_file_location("sd_uart_download", MODULE_PATH)
sd_uart_download = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sd_uart_download)


class SdUartDownloadTests(unittest.TestCase):
    def test_parse_hello(self):
        payload = struct.pack("<IIIQI", 2000000, 16384, 7, 123456, 0)
        self.assertEqual(
            sd_uart_download.parse_hello(payload),
            {
                "baud_rate": 2000000,
                "chunk_size": 16384,
                "file_count": 7,
                "total_bytes": 123456,
                "reset_reason": 0,
            },
        )

    def test_safe_output_path_preserves_subdirectories(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()   # macOS: /var -> /private/var
            target = sd_uart_download.safe_output_path(root, "logs/session.bin")
            self.assertEqual(target, root / "logs" / "session.bin")

    def test_safe_output_path_rejects_parent_traversal(self):
        with tempfile.TemporaryDirectory() as temporary:
            with self.assertRaises(ValueError):
                sd_uart_download.safe_output_path(
                    Path(temporary), "../outside.bin"
                )


if __name__ == "__main__":
    unittest.main()
