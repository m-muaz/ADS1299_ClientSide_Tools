from collections.abc import Callable, Sequence
from typing import Protocol

from .impedance import (LOFF_DEFAULT, ElectrodeReading, ImpedanceConfig, SweepResult, analyse_window, classify, evaluate,
                        goertzel_amplitude, plan_steps, TONE_HZ, SAMPLE_RATE_HZ)

BOARD_RECORDING = 1  # protocol.SESSION_RECORDING (0 PREPARE, 1 RECORDING, 2 FAULT)


class SweepError(Exception):
    pass


class CaptureError(SweepError):
    pass


class AckLike(Protocol):
    status: int
    loff: int
    sensp: int
    sensn: int
    status_text: str


class SweepTransport(Protocol):
    def query_state(self) -> int: ...

    def query_leadoff(self) -> bool: ...

    def apply(self, loff: int, sensp: int, sensn: int, config4: int) -> AckLike: ...

    def collect(self, n_samples: int) -> list[list[int]]: ...


def _query_leadoff(transport: SweepTransport, label: str) -> dict:
    try:
        return {"label": label, "leadoff_active": transport.query_leadoff(), "error": None}
    except SweepError as exc:
        return {"label": label, "leadoff_active": None, "error": str(exc)}


def _check_ack(ack: AckLike, label: str, loff: int, sensp: int, sensn: int) -> None:
    if ack.status != 0:
        raise SweepError(f"{label}: lead-off command failed: {ack.status_text}")
    if (ack.loff, ack.sensp, ack.sensn) != (loff, sensp, sensn):
        raise SweepError(f"{label}: lead-off readback {(ack.loff, ack.sensp, ack.sensn)} != request {(loff, sensp, sensn)}")


def _capture(transport: SweepTransport, cfg: ImpedanceConfig, label: str, sensp: int, sensn: int) -> list[list[int]]:
    last: CaptureError | None = None
    for _ in range(cfg.capture_retries + 1):
        _check_ack(transport.apply(cfg.loff, sensp, sensn, 0), label, cfg.loff, sensp, sensn)
        try:
            return transport.collect(cfg.settle_samples + cfg.window_samples)[-cfg.window_samples:]
        except CaptureError as exc:
            last = exc
    raise SweepError(f"{label}: capture failed after {cfg.capture_retries + 1} attempt(s): {last}")


def run_sweep(transport: SweepTransport, cfg: ImpedanceConfig, should_stop: Callable[[], bool],
              on_progress: Callable[[str, dict], None], *, sweep_id: int, required_channels: Sequence[int],
              uv_per_count: float) -> SweepResult:
    steps = plan_steps(cfg)
    readings: list[ElectrodeReading] = []
    baseline: dict[int, complex] = {}
    error: str | None = None
    aborted = started = injected = False
    clear_ack = None
    board_state: int | None = None
    leadoff_queried = False
    try:
        board_state = transport.query_state()
        if board_state == BOARD_RECORDING:
            raise SweepError("board session state is RECORDING: impedance injection is never allowed while recording")
        started = injected = True
        on_progress("start", {"board_state": board_state, "total": len(steps)})
        for done, step in enumerate(steps, start=1):
            if should_stop():
                aborted = True
                break
            rows = _capture(transport, cfg, step.label, step.sensp, step.sensn)
            if not leadoff_queried and step.sensp | step.sensn:
                leadoff_queried = True
                on_progress("leadoff_flag", _query_leadoff(transport, step.label))
            if step.kind == "baseline":
                baseline = {ch: goertzel_amplitude([r[ch - 1] for r in rows], TONE_HZ, SAMPLE_RATE_HZ) for ch in cfg.channels}
            else:
                base = baseline[step.channel]
                kohm, amplitude, peak, railed, _ = analyse_window(rows, step.channel, cfg, uv_per_count, base)
                side = cfg.layout["reference_side"] if step.kind == "reference" else cfg.side_of(step.channel)
                readings.append(ElectrodeReading(step.label, step.kind, step.channel, side, kohm,
                                                 classify(kohm, railed, cfg.green_max_kohm, cfg.amber_max_kohm),
                                                 amplitude, peak, railed, abs(base)))
            on_progress("pass", {"done": done, "total": len(steps), "label": step.label})
    except Exception as exc:
        error = str(exc) if isinstance(exc, SweepError) else f"{type(exc).__name__}: {exc}"
    finally:
        clear_ok = True
        if injected:
            clear_ok = False
            try:
                clear_ack = transport.apply(LOFF_DEFAULT, 0, 0, 0)
                clear_ok = clear_ack.status == 0 and clear_ack.sensp == 0 and clear_ack.sensn == 0
            except Exception as exc:
                error = error or f"clear failed: {exc}"
            on_progress("cleared", {"ack": clear_ack, "clear_ok": clear_ok})
    incomplete = error is not None or aborted
    passed_rule, blocking = evaluate(readings, required_channels, cfg.pass_max, cfg.measure_reference)
    return SweepResult(sweep_id, tuple(readings), passed_rule and not incomplete, blocking, error, incomplete, clear_ok,
                       aborted, board_state, started, clear_ack)
