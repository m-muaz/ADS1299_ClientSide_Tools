"""One line of keyboard input where ESC means "back to the menu".

input() only sees ESC after Enter (as "^["). read_line() reads key by key
(termios cbreak mode on macOS / Linux, msvcrt on Windows), echoes what is
typed, handles Backspace, and returns None as soon as ESC is pressed on its
own. Arrow keys and other escape sequences start with ESC too; they are
swallowed, not taken for ESC. Ctrl-C still raises KeyboardInterrupt and
Ctrl-D on an empty line raises EOFError, as with input().

Without a terminal (piped stdin) it falls back to input(); a line that
contains ESC then also returns None.
"""

import codecs
import os
import sys
import unicodedata

ESC = "\x1b"
# A lone ESC is followed by nothing; an arrow key's "\x1b[A" arrives within
# microseconds. Wait this long for a follow-up byte before calling it ESC.
_SEQUENCE_WAIT_S = 0.05


def read_line(prompt=""):
    """The typed line without its newline, or None when ESC was pressed."""
    if not _is_terminal():
        line = input(prompt)
        return None if ESC in line else line
    write = _console_write
    write(prompt)
    if os.name == "nt":
        return edit_line(_windows_keys(), write)
    return _read_posix(write)


def edit_line(keys, write):
    """Minimal line editor. `keys` yields one key per item: a character, or
    ESC for a lone Escape (escape sequences already removed); `write` echoes.
    Returns the line, or None on ESC."""
    buffer = []
    for key in keys:
        if key == ESC:
            write("\n")
            return None
        if key in ("\r", "\n"):
            write("\n")
            return "".join(buffer)
        if key in ("\x7f", "\x08"):                 # Backspace
            if buffer:
                width = _width(buffer.pop())
                write("\b" * width + " " * width + "\b" * width)
            continue
        if key == "\x15":                           # Ctrl-U: clear the line
            width = sum(_width(c) for c in buffer)
            write("\b" * width + " " * width + "\b" * width)
            buffer.clear()
            continue
        if key == "\x03":                           # Ctrl-C (Windows)
            write("\n")
            raise KeyboardInterrupt
        if key == "\x04":                           # Ctrl-D / end of input
            if not buffer:
                write("\n")
                raise EOFError
            continue
        if key < " ":
            continue                                # other control keys
        buffer.append(key)
        write(key)
    write("\n")
    raise EOFError


def _width(character):
    """Terminal columns a character takes (CJK: 2)."""
    return 2 if unicodedata.east_asian_width(character) in ("W", "F") else 1


def _console_write(text):
    sys.stdout.write(text)
    sys.stdout.flush()


def _is_terminal():
    try:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            return False
    except (AttributeError, ValueError):
        return False
    if os.name == "nt":
        try:
            import msvcrt  # noqa: F401
        except ImportError:
            return False
        return True
    try:
        import termios  # noqa: F401
    except ImportError:
        return False
    return True


# ── macOS / Linux ─────────────────────────────────────────────────────────────
def _read_posix(write):
    import termios
    import tty
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        # Echo and line buffering off; Ctrl-C still raises KeyboardInterrupt.
        # TCSANOW keeps anything typed ahead.
        tty.setcbreak(fd, termios.TCSANOW)
        return edit_line(_posix_keys(fd), write)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def _ready(fd, timeout_s):
    import select
    readable, _, _ = select.select([fd], [], [], timeout_s)
    return bool(readable)


def _posix_keys(fd):
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    while True:
        byte = os.read(fd, 1)
        if not byte:
            yield "\x04"
            return
        if byte == b"\x1b":
            if not _ready(fd, _SEQUENCE_WAIT_S):
                yield ESC
                continue
            follow = os.read(fd, 1)
            if follow in (b"\x1b", b""):
                yield ESC                           # ESC twice, or ESC then EOF
                if not follow:
                    yield "\x04"
                    return
            elif follow == b"[":                    # CSI: ESC [ params final
                while _ready(fd, _SEQUENCE_WAIT_S):
                    if 0x40 <= os.read(fd, 1)[0] <= 0x7E:
                        break
            elif follow == b"O":                    # SS3: ESC O x
                if _ready(fd, _SEQUENCE_WAIT_S):
                    os.read(fd, 1)
            continue                                # Alt+key: dropped too
        character = decoder.decode(byte)
        if character:
            yield character


# ── Windows ───────────────────────────────────────────────────────────────────
def _windows_keys():
    import msvcrt
    while True:
        key = msvcrt.getwch()
        if key in ("\x00", "\xe0"):                 # arrow / function key
            msvcrt.getwch()
            continue
        yield key
