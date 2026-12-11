from collections.abc import Callable


def run_single_window(title: str, url: str, size: tuple[int, int], on_closed: Callable[[], None]) -> None:
    try:
        import webview
    except ImportError as exc:
        raise RuntimeError("--ui window needs pywebview (pip install pywebview); use --ui browser to run without it") from exc

    window = webview.create_window(title, url, width=size[0], height=size[1], confirm_close=False)
    window.events.closed += on_closed
    webview.start()
