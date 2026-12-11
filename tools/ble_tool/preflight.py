#!/usr/bin/env python3
"""Connect-time preflight for one EXG board: impedance, then the BIAS mask.

Runs on the live stream through the existing commands; the 728-byte packet and
the SD formats are untouched. The impedance step is the very sweep menu "6"
runs (impedance.sweep, same config); the preflight only adds the BIAS mask
chosen from its results.

  1. Impedance. impedance.sweep() over the electrodes, as menu 6 does it: every
     sweep starts on the full BIAS mask 0xFF (SWEEP_TOPOLOGY), so the mask is
     always chosen from readings taken under the same conditions. The
     reference electrode is neither measured nor judged here: its pass drives
     current into the SRB2 bus every channel reads against, and on hardware
     (2026-11-12) the sweeps started within a couple of minutes of one read
     every channel OPEN. Menu 6 still measures it (--reference-channel).
  2. BIAS mask, always, passed or not. Every electrode that came back GOOD or
     WARN goes into BIAS_SENSP/BIAS_SENSN through CMD_ACQ_BIAS (0x08); if none
     did, every channel (0xFF, the boot default). The firmware keeps it as
     the acquisition baseline across disconnects and session-state changes,
     logs it to log.txt and meta.txt, and repeats it in meta.txt at every
     recording start. The manual sweep and the monitor never change it.

There used to be a self-test between the two (internal test square, then
shorted inputs, with the BIAS amplifier powered down). It was dropped: it left
the body floating for seconds, and sweeps started after it read wrong on
hardware, while menu 6 on the same board read right.

`PreflightResult.blocking` lists why the preflight failed: no electrode
qualifying, or the mask not applied. The mask is set either way; only when the
board refuses it, or the sweep fails outright, does the board keep the mask it
had. (ble_data_provider.py turns its override on by itself after a failed
preflight, so a failure is reported but does not block recording.)

`session` is anything providing:
    label                                        -- str, for display
    async apply_leadoff(loff, sensp, sensn, config4, topology=None) -> status
    async collect(n_samples)                     -> list of 8-int rows (counts)
    async query_acquisition_bias()               -> (bias_sensp, bias_sensn)
    async set_acquisition_bias(sensp, sensn)     -> (status, sensp, sensn)
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass

import exg_ble_protocol as proto
import impedance as impedance_mod

ACCEPTED_VERDICTS = (impedance_mod.VERDICT_GOOD, impedance_mod.VERDICT_WARN)

# The mask the preflight sets when no electrode passed: every channel, as at boot.
NO_ELECTRODE_MASK = 0xFF

# What the impedance step measures under: plain acquisition with every channel
# in the bias loop (0xFF/0xFF), the same start every sweep makes.
SWEEP_TOPOLOGY = impedance_mod.SERVO_SWEEP_TOPOLOGY


# ── pure analysis ────────────────────────────────────────────────────────────
def _electrodes(channel_results):
    return [c for c in channel_results if not c.is_reference and not c.is_bias]


def select_bias_mask(channel_results, accepted=ACCEPTED_VERDICTS):
    """BIAS_SENSP/BIAS_SENSN bits of every electrode whose verdict is accepted."""
    mask = 0
    for c in _electrodes(channel_results):
        if c.verdict in accepted:
            mask |= 1 << (c.channel - 1)
    return mask


def mask_channels(mask):
    return [ch for ch in range(1, proto.ADS_CHANNELS + 1) if mask & (1 << (ch - 1))]


@dataclass
class PreflightResult:
    previous_mask: tuple = None      # (bias_sensp, bias_sensn) before the run
    electrodes: object = None        # impedance BoardResult of the electrode sweep
    mask: int = None                 # the mask chosen from the impedance verdicts
    applied_mask: tuple = None       # (bias_sensp, bias_sensn) read back from the chip
    error: str = None

    @property
    def blocking(self):
        reasons = []
        if self.error:
            reasons.append(self.error)
        if self.electrodes is not None and not self.error:
            if not self.mask:
                reasons.append("no electrode passed the impedance check "
                               "(GOOD or WARN): re-seat and re-gel them")
            elif self.applied_mask is None:
                reasons.append("BIAS mask was not applied")
        if not reasons and self.applied_mask is None:
            reasons.append("preflight did not complete")
        return reasons

    @property
    def passed(self):
        return not self.blocking


def render(result):
    """Plain-text report of a PreflightResult."""
    lines = []
    if result.electrodes is not None:
        lines.append("  ch   impedance       verdict  in BIAS")
        chosen = set(mask_channels(result.mask or 0))
        for c in _electrodes(result.electrodes.channels):
            lines.append(f"  {c.channel:>2}   {c.format_impedance():>14}  "
                         f"{c.verdict:<7}  {'yes' if c.channel in chosen else '-'}")
    if result.applied_mask is not None:
        sensp, sensn = result.applied_mask
        lines.append(f"BIAS mask: BIAS_SENSP=0x{sensp:02X} BIAS_SENSN=0x{sensn:02X} "
                     f"(ch{','.join(map(str, mask_channels(sensn)))}), logged "
                     "to log.txt and meta.txt")
    elif result.previous_mask is not None:
        sensp, sensn = result.previous_mask
        lines.append(f"BIAS mask unchanged: BIAS_SENSP=0x{sensp:02X} "
                     f"BIAS_SENSN=0x{sensn:02X}")
    if result.passed:
        lines.append("PREFLIGHT PASSED")
    else:
        lines.append("PREFLIGHT FAILED:")
        lines.extend("  - " + reason for reason in result.blocking)
    return "\n".join(lines)


# ── hardware ─────────────────────────────────────────────────────────────────
async def _apply(session, topology):
    status = await session.apply_leadoff(proto.LOFF_DEFAULT, 0x00, 0x00, 0x00,
                                         topology=topology)
    if status != proto.LEADOFF_STATUS_OK:
        text = proto.LEADOFF_STATUS_TEXT.get(status, f"status {status}")
        raise impedance_mod.ImpedanceError(f"topology rejected: {text}")


async def run_preflight(session, config=None, log=print):
    """Impedance sweep (as menu 6, no reference) and BIAS mask for one board.
    Never raises for a board-side failure: the result carries it. A new mask is
    always set once the sweep completes; the board keeps its previous one only
    if it refused the mask or the sweep failed outright."""
    config = config or impedance_mod.ImpedanceConfig()
    result = PreflightResult()
    try:
        result.previous_mask = tuple(await session.query_acquisition_bias())
    except Exception as exc:                                # noqa: BLE001
        result.error = (f"board did not answer CMD_ACQ_BIAS (0x08): {exc}; "
                        "the firmware predates it")
        return result

    try:
        sweep_mask = (SWEEP_TOPOLOGY.bias_sensp, SWEEP_TOPOLOGY.bias_sensn)
        log("Preflight 1/2: electrode impedance (BIAS mask 0x%02X/0x%02X, all "
            "channels)" % sweep_mask)
        # Each sweep puts the 0xFF mask on itself, whatever mask an earlier run
        # left, so the new mask is chosen from readings taken under the same
        # conditions every time; setting the mask replaces it afterwards. (The
        # optional BIASIN mode restores onto acquisition_bias between passes.)
        session.acquisition_bias = sweep_mask
        electrodes = await impedance_mod.sweep(
            session, dataclasses.replace(config, measure_reference=False))
        result.electrodes = electrodes
        if electrodes.error:
            result.error = f"impedance sweep failed: {electrodes.error}"
            return result

        # The preflight always leaves a new mask, passed or not: the electrodes
        # that came back GOOD/WARN, or every channel (0xFF, the boot default)
        # when none did. Whether recording is allowed is decided separately,
        # by `blocking`. The firmware writes the whole acquisition topology
        # with the mask.
        result.mask = select_bias_mask(electrodes.channels)
        new_mask = result.mask or NO_ELECTRODE_MASK
        log(f"Preflight 2/2: BIAS mask 0x{new_mask:02X} "
            f"(ch{','.join(map(str, mask_channels(new_mask)))})"
            + ("" if result.mask else " -- no electrode passed, all channels"))
        status, sensp, sensn = await session.set_acquisition_bias(
            new_mask, new_mask)
        if status != proto.ACQ_BIAS_STATUS_OK:
            text = proto.ACQ_BIAS_STATUS_TEXT.get(status, f"status {status}")
            result.error = f"CMD_ACQ_BIAS rejected: {text}"
        else:
            result.applied_mask = (sensp, sensn)
    except impedance_mod.ImpedanceError as exc:
        result.error = str(exc)
    finally:
        session.acquisition_bias = result.applied_mask or result.previous_mask
        if result.applied_mask is None and result.previous_mask is not None:
            # No new mask: put the chip back on the one the board still stores
            # rather than leave it on the sweep's 0xFF.
            try:
                await _apply(session, proto.LeadoffTopology.acquisition(
                    *result.previous_mask))
            except Exception as exc:                        # noqa: BLE001
                if result.error is None:
                    result.error = f"failed to restore the acquisition topology: {exc}"
    return result
