#!/usr/bin/env python3
"""line_input.read_line: ESC returns None at once, arrow keys are not ESC."""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import line_input  # noqa: E402

ESC = line_input.ESC


def edit(keys):
    echoed = []
    line = line_input.edit_line(iter(keys), echoed.append)
    return line, "".join(echoed)


class EditLineTests(unittest.TestCase):
    def test_enter_returns_the_line(self):
        self.assertEqual(edit("1,3\r")[0], "1,3")
        self.assertEqual(edit("q\n")[0], "q")
        self.assertEqual(edit("\r")[0], "")

    def test_esc_returns_none_whatever_was_typed(self):
        self.assertIsNone(edit([ESC])[0])
        self.assertIsNone(edit(["1", "2", ESC])[0])

    def test_backspace_and_ctrl_u(self):
        line, echoed = edit(["1", "2", "\x7f", "3", "\r"])
        self.assertEqual(line, "13")
        self.assertIn("\b \b", echoed)
        self.assertEqual(edit(["a", "b", "\x15", "c", "\r"])[0], "c")
        self.assertEqual(edit(["\x08", "x", "\r"])[0], "x")   # nothing to erase

    def test_wide_characters_erase_two_columns(self):
        line, echoed = edit(["中", "\x7f", "\r"])
        self.assertEqual(line, "")
        self.assertIn("\b\b  \b\b", echoed)

    def test_ctrl_d_and_ctrl_c(self):
        with self.assertRaises(EOFError):
            edit(["\x04"])
        self.assertEqual(edit(["a", "\x04", "\r"])[0], "a")   # ignored mid-line
        with self.assertRaises(KeyboardInterrupt):
            edit(["a", "\x03"])
        with self.assertRaises(EOFError):
            edit(["a"])                                       # input ran out

    def test_other_control_keys_are_ignored(self):
        self.assertEqual(edit(["\t", "a", "\x07", "\r"])[0], "a")


@unittest.skipIf(os.name == "nt", "termios key decoding")
class PosixKeyTests(unittest.TestCase):
    def keys(self, data):
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, data)
            os.close(write_fd)
            write_fd = None
            return list(line_input._posix_keys(read_fd))
        finally:
            os.close(read_fd)
            if write_fd is not None:
                os.close(write_fd)

    def test_lone_escape_is_esc(self):
        self.assertEqual(self.keys(b"\x1b"), [ESC, "\x04"])

    def test_arrow_keys_and_sequences_are_dropped(self):
        # up, F5 (CSI with parameters), SS3 Home, then "1" Enter
        self.assertEqual(self.keys(b"\x1b[A\x1b[15~\x1bOH1\r"),
                         ["1", "\r", "\x04"])
        self.assertEqual(self.keys(b"1\x1b[D\r"), ["1", "\r", "\x04"])

    def test_double_escape_is_one_esc(self):
        self.assertEqual(self.keys(b"\x1b\x1b"), [ESC, "\x04"])

    def test_utf8_characters_come_whole(self):
        self.assertEqual(self.keys("中a".encode()), ["中", "a", "\x04"])


class FallbackTests(unittest.TestCase):
    def test_without_a_terminal_it_uses_input(self):
        with mock.patch.object(line_input, "_is_terminal", return_value=False):
            with mock.patch("builtins.input", return_value="2"):
                self.assertEqual(line_input.read_line("> "), "2")
            with mock.patch("builtins.input", return_value="\x1b"):
                self.assertIsNone(line_input.read_line("> "))   # "^[" + Enter


if __name__ == "__main__":
    unittest.main()
