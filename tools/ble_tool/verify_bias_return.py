#!/usr/bin/env python3
"""Settle, on hardware, where the injected lead-off current actually returns.

Every channel pass assumes the current returns to the chip through the BIAS
electrode. That assumption is load-bearing -- it is why a channel reading is
Z(electrode) alone rather than a sum of two electrodes -- and it is the one part
of the chain the ADS1299 datasheet never draws. SBAS499C Figure 35 shows the
BIAS electrode sharing the patient node with the channel electrodes but puts no
current arrows on it, and in the configuration TI draws (both LOFF_SENSP and
LOFF_SENSN closed) the loop runs between the channel's own two electrodes with
BIAS uninvolved.

Under the default OpenBCI-style RETURN_SERVO path, the return is supposed to
close through the powered bias amplifier's output stage while the impedance
command leaves the acquisition topology untouched. This check confirms that
physical return path. Under the optional RETURN_BIASIN path the assumption is
more explicit in the registers: a P-side source is routed to BIASIN through a
carrier channel whose SRB2 switch is open.

So measure it. Sweep once with everything attached, once with only the BIAS
electrode removed, and compare the tone amplitudes:

    python verify_bias_return.py --boards boards.json
    python verify_bias_return.py --boards boards.json --label board1

  BIAS_IS_THE_RETURN      readings collapsed without BIAS -- the assumption
                          holds and nothing needs changing
  BIAS_IS_NOT_THE_RETURN  readings barely moved -- the current has another path
                          and the ohms scale needs re-deriving before it means
                          anything

Nothing is written to disk and no session is anchored; this is a bench check.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import impedance as impedance_mod                      # noqa: E402
from multi_exg_recorder import (                       # noqa: E402
    BoardSession, load_boards, log,
)


async def _sweep_phase(session, config, headline):
    """One full sweep with the stream running, recording suspended."""
    log(headline)
    session.suspend_recording = True
    await session.start_stream()
    try:
        return await impedance_mod.sweep(session, config)
    finally:
        await session.stop_stream()
        session.suspend_recording = False


async def _prompt(message):
    """Block on the operator without stalling the event loop."""
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, input, message)


async def run(board, sync, config, assume_yes=False):
    session = BoardSession(board, sync, out_dir=None)
    await session.connect()
    try:
        log("")
        log("Phase 1 of 2 - every electrode attached, BIAS included.")
        if not assume_yes:
            await _prompt("  Press Enter when the montage is fully seated ")
        attached = await _sweep_phase(session, config, "  sweeping ...")
        log("")
        log(impedance_mod.render_table(attached))

        if attached.error:
            raise SystemExit(
                "Phase 1 failed, so there is nothing to compare against: %s"
                % attached.error)

        log("")
        log("Phase 2 of 2 - remove ONLY the BIAS electrode.")
        log("  Leave every other electrode exactly where it is; moving one")
        log("  would change its impedance and muddy the comparison.")
        if not assume_yes:
            await _prompt("  Press Enter once BIAS is disconnected ")
        removed = await _sweep_phase(session, config, "  sweeping ...")
        log("")
        log(impedance_mod.render_table(removed))
    finally:
        await session.disconnect()

    return impedance_mod.compare_bias_return(attached, removed)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--boards", required=True,
                    help="boards.json, same file multi_exg_recorder.py uses")
    ap.add_argument("--label",
                    help="which board to test (default: the first one listed)")
    ap.add_argument("--yes", action="store_true",
                    help="skip the operator prompts (for a rig that switches "
                         "BIAS under program control)")
    impedance_mod.add_cli_arguments(ap)
    args = ap.parse_args()

    boards, sync = load_boards(args.boards)
    if args.label:
        matches = [b for b in boards if b.label == args.label]
        if not matches:
            raise SystemExit("no board labelled %r in %s"
                             % (args.label, args.boards))
        board = matches[0]
    else:
        board = boards[0]

    config = impedance_mod.config_from_args(args)
    # The whole point is to watch the channel rows change, so a failing
    # reference must not mark the run unusable: with BIAS removed the reference
    # row is expected to fail. (The sweep measures every channel either way --
    # the reference is reported last, after the passes this check reads.)
    config = dataclasses.replace(config, fail_on_bad_reference=False)

    log(f"BIAS return-path check on {board.label} ({board.address})")
    log(f"  {config.describe()}")

    comparison = asyncio.run(run(board, sync, config, assume_yes=args.yes))
    print()
    print(impedance_mod.render_bias_return(comparison, board.label))
    print()
    return 0 if comparison["verdict"] == impedance_mod.BIAS_RETURN_CONFIRMED else 2


if __name__ == "__main__":
    sys.exit(main())
