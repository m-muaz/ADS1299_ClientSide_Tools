#!/usr/bin/env python3
"""ADS1299 electrode-impedance sweep: orchestration, math glue, CLI rendering.

How it works
------------
The ADS1299 has a lead-off current source that injects a square wave into a
selected input. Firmware only switches the registers on (CMD_LEADOFF, 0x06);
the resulting tone rides in the ordinary 728-byte EEG stream, so nothing about
the wire format changes and all the math happens here.

With the default LOFF setting the tone is 31.25 Hz = fDR / 8, exactly coherent
with the 250 SPS sample clock. A window that is a multiple of 8 samples puts it
on an exact DFT bin, so a single Goertzel bin recovers its amplitude with no
leakage and no window function, and rejects mains interference by construction.

    Z = A * pi / (4 * I) - R_series

Which pin carries the current
-----------------------------
On this board the scalp electrodes are wired to the **INxN** pins, the INxP
pins are left floating, and SRB2 feeds the reference into every channel's P
node (CHnSET bit 3 closed). Datasheet SBAS499C Figure 18 shows the SRB2 switch
tapping the INxP line upstream of the multiplexer, on the same node the "From
LOFFP" current source feeds. So:

  * LOFF_SENSN bit n reaches the scalp electrode of channel n. This is the
    per-channel sweep.
  * LOFF_SENSP bit n reaches the IN(n+1)P node -- which, with the INxP pins
    floating and SRB2 closed on every channel, *is* the SRB2 bus. The current
    leaves through the reference electrode instead. One sensp bit therefore
    measures the reference electrode, and all eight P nodes being the same node
    is why only one bit may ever be set. Section 10.2.2 says the same thing:
    "when configured in a referential montage, only use one lead-off current
    source with the reference electrode".

Note this is *not* the referential montage the datasheet recommends (§10.2.2:
reference on SRB1, electrodes on the positive inputs). It is the mirrored,
OpenBCI-style variant -- their EEG setup guide states it outright: "the
electrodes collecting EEG data are connected to the Negative inputs of the
ADS1299 and the common reference is connected to the Positive Input through
SRB2", which is why their raw data comes out inverted. That mirroring is also
what makes the reference measurable at all: Figure 18 puts SRB1 downstream of
the multiplexer, sharing a node with no current source, while SRB2 sits upstream
alongside LOFFP.

Sweeping one electrode at a time and measuring the reference on its own pass is
what OpenBCI's own hardware does too: the Ganglion cycles "all the channels, 1
to 4, and the REF input in series over and over", reporting the reference under
its own packet ID (205, "Impedance Channel Reference").

Where the current returns, and why it decides the whole design
--------------------------------------------------------------
An injected current has to leave the body again, and the only conductors that
touch it are the electrodes. Whichever one carries the return is therefore part
of every reading, which makes the return path a measurement decision rather than
a wiring detail. Three arrangements are possible on this board:

  * **Powered BIAS output / servo** (`RETURN_SERVO`, the default):

    This reproduces the OpenBCI V2 setup. Every sweep starts by putting the
    full BIAS mask on (`SERVO_SWEEP_TOPOLOGY`, 0xFF/0xFF, all eight channels in
    the bias loop), so the preflight, the manual sweep and the monitor always
    measure under the same conditions; CONFIG3, CHnSET and LOFF_FLIP stay in
    the normal acquisition state. At the end only the injection is withdrawn:
    the manual sweep and the monitor never update the stored acquisition mask,
    and the preflight sets a new one from its results. A channel pass enables
    one N-side source, and the powered BIAS output plus the BIAS electrode
    provide the return. The reference pass enables one P-side source on the
    shared SRB2 bus. This requires the normal external BIAS feedback network.

    Sweep from a settled front end. On hardware (2026-11-11, only ch7 touched)
    every sweep started right after the (since removed) preflight self-test,
    which powered the BIAS amplifier down, read wrong -- with
    the masks cleared the untouched electrodes came out 4.5-9.6 kOhm GOOD, on
    0xFF even ch7 came out OPEN -- while the manual sweep on the same board,
    0x5E or 0xFF, read the untouched ones OPEN and ch7 at 60 kOhm.

  * **BIAS electrode, reached through BIASIN** (`RETURN_BIASIN`, optional):

        AVDD -> INkN -> electrode k -> body -> BIAS electrode
             -> BIASOUT -> BIASIN -> INcP -> AVSS

    The bias amplifier is powered down so BIASOUT is a passive wire to the body
    electrode, and BIASIN is routed onto a carrier channel's P node -- SBAS499C
    9.3.2.4.1 calls this "routing the bias signal to any electrodes", MUX = 110.
    That node reaches the body only through the BIAS electrode, so the reference
    electrode carries no current: V(SRB2) = V(body) and a channel reads
    I * (Z(electrode n) + R_series) alone. The carrier's SRB2 switch must be
    open, or the reference sits in parallel with the BIASIN return and splits
    the current.

    LOFF_FLIP is all ones so the scalp electrode sources and BIASIN sinks, as
    drawn above. In AC lead-off mode the chopper swaps the rails every half
    cycle, so this only fixes which half comes first and the magnitude-only
    Goertzel cannot see it; the registers are set that way so they read like the
    circuit rather than the other way round.

    PD_BIAS = 0 is not optional here. A live bias amplifier drives BIASOUT with
    1.1 mA of short-circuit capability and would swallow a 6 nA injection whole.
    Clearing BIAS_SENSP/BIAS_SENSN does *not* achieve the same thing: it opens
    the 220k switches into BIASINV (Figure 38), leaving the amplifier open-loop
    so its output saturates at a rail -- still a low-impedance node.

Channels are swept one at a time either way: injecting on several at once sums
their currents through the shared return and muddies every reading.

Why a zero-current probe still reads something (RETURN_BIASIN)
---------------------------------------------------------------
The SRB2 branch carries no current, which looks at first like it cannot be part
of any measurement. It is not part of the *current loop* -- that loop is closed,
and runs electrode -> body -> BIAS electrode. SRB2 is part of the *voltmeter*.

The PGA is a 500 MOhm-to-1 GOhm differential voltmeter across INxP and INxN. A
voltmeter reads a potential difference without carrying current; that is what
makes it a voltmeter rather than a load. So the reference electrode's job here is
to bring the body's potential to the P input as a sense connection, and Z_ref
produces no drop precisely because no current crosses it.

This is a Kelvin (4-terminal) arrangement on the return side: force the current
through INxN and BIASIN, sense the voltage between INxN and SRB2. The sense pair
does not include the BIAS electrode, so Z_bias -- however large -- never lands in
a channel reading. Two-terminal measurement would fold it into all eight.

What one window actually contains in RETURN_BIASIN
--------------------------------------------------
The chip digitises all eight channels every sample, so a window holds more than
the row the sweep asked for. During a channel pass:

    channel k:  V(SRB2) - V(electrode k)   = -I * (Z_k + R_series)
    carrier c:  V(BIASIN) - V(electrode c) = -I * (Z_bias + R_series)

Both N inputs are electrodes carrying no current, so both sit at the body
potential. Z_bias therefore comes out of passes that were captured for something
else, at no extra cost -- and the reference pass, which sources on the SRB2 bus
and sinks into BIASIN, gives Z_ref and Z_bias the same way.

Adding two of these gives the electrode-to-BIAS loop resistance; the separated
form is strictly more information, since the loop value is recoverable from the
parts and the parts are not recoverable from the loop.

Why the fundamental is 4/pi
---------------------------
Figure 35 shows one current source (to AVDD) and one sink (to AVSS) feeding a
crossbar switched by FLEAD_OFF. Chopping swaps which rail drives the enabled
input, so a single enabled input sees +I then -I: a *bipolar* square wave of
amplitude I, whose fundamental has amplitude (4/pi) * I. It is not a unipolar
0..I chop, so there is no factor-of-two ambiguity here.

One caveat when reading the numbers
-----------------------------------
The lead-off current itself is specified to only **±20%** (SBAS499C Electrical
Characteristics, "Current accuracy"). That, not the maths, is what makes the
absolute scale unproven: until these readings are calibrated against known
resistors they are *relative* -- good for comparing channels and spotting an
open electrode, not absolute ohms.

What limits the top of the range
--------------------------------
Two ceilings, and the first one binds. At gain 24 the input-referred full scale
is +-4.5/24 = +-187.5 mV, so a 6 nA square wave rails the channel above about
**24.5 MOhm** -- that is what the OPEN verdict actually detects. Separately,
enabling the lead-off sources drops the input impedance from 1 GOhm to about
500 MOhm (§10.2.2), which shunts the electrode; below a few MOhm that is
negligible.

Note that a *floating* pin does not rail: OpenBCI documents an unattached Cyton
electrode reading around 5 MOhm, which fits comfortably inside the gain-24 range
(38 mV). So the usual signature of no contact is a several-MOhm FAIL, not OPEN.

Every report ends with an SRB2 reference row: a bad reference makes normal EEG
recording unusable, so it blocks the board (--continue-on-bad-reference
downgrades that to a warning). The optional RETURN_BIASIN mode adds a BIAS row;
the default OpenBCI-style RETURN_SERVO mode cannot separate BIAS-electrode
impedance from its active return loop.
"""

import asyncio
import sys
import time
from dataclasses import dataclass, field, asdict

import exg_ble_protocol as proto


# Sweep windows. Both are multiples of 8 samples, so the 31.25 Hz tone lands on
# an exact bin (k = N/8): 512 -> k=64, 256 -> k=32.
WINDOW_SAMPLES = 512          # 2.048 s at 250 SPS
WINDOW_SAMPLES_FAST = 256     # 1.024 s
SETTLE_SECONDS = 1.0
SETTLE_SECONDS_FAST = 0.5

# Railed input: an open electrode drives the front end into the supply rail.
RAILED_FRACTION = 0.98

# Input protection resistance in each path on this board, subtracted from every
# reading. The SRB2 path carries the same 2.2k.
SERIES_OHM = 2200.0

# Row label for the SRB2 reference electrode measurement.
REFERENCE_LABEL = "SRB2"

# Row label for the BIAS electrode. It carries the return current for every
# other measurement, so until now it was the one electrode nothing could see --
# it stayed invisible right up to the point where it stopped working.
BIAS_LABEL = "BIAS"

# Where the injected current returns to the front end. This is a measurement
# decision, not a wiring detail -- whichever electrode carries the return is part
# of every reading. See the module docstring.
RETURN_SERVO = "servo"      # BIAS electrode, reached through a live bias
                            # amplifier's output stage. Needs a compensated bias
                            # loop; leaves the topology registers untouched.
RETURN_BIASIN = "biasin"    # Optional: power the BIAS amp down and route BIASIN
                            # to a carrier channel's P node.
RETURN_PATHS = (RETURN_SERVO, RETURN_BIASIN)

# Every RETURN_SERVO sweep starts here, whichever tool runs it (preflight,
# manual sweep, monitor): plain acquisition with all eight channels in the bias
# loop (0xFF/0xFF, the firmware's boot default). At the end only the injection
# is withdrawn; the mask is not written back. The board's stored acquisition
# mask -- which only the preflight sets -- returns on the next recording start,
# FAULT or disconnect, where the firmware restores any topology that differs.
SERVO_SWEEP_TOPOLOGY = proto.LeadoffTopology.acquisition(
    proto.BIAS_SENSP_ACQUISITION, proto.BIAS_SENSN_ACQUISITION)

# CLI-facing names for the four current magnitudes the ADS1299 lead-off source
# actually supports -- --current picks a key here, not an arbitrary value.
CURRENT_CHOICES = {
    "6nA": proto.LOFF_MAG_6NA,
    "24nA": proto.LOFF_MAG_24NA,
    "6uA": proto.LOFF_MAG_6UA,
    "24uA": proto.LOFF_MAG_24UA,
}


def current_name(current_code):
    """The CURRENT_CHOICES key for an ILEAD_OFF code, e.g. LOFF_MAG_6NA -> '6nA'."""
    for name, code in CURRENT_CHOICES.items():
        if code == current_code:
            return name
    raise ValueError("0x%02X is not an ILEAD_OFF[1:0] value" % current_code)

VERDICT_GOOD = "GOOD"
VERDICT_WARN = "WARN"
VERDICT_FAIL = "FAIL"
VERDICT_OPEN = "OPEN"

_VERDICT_NOTE = {
    VERDICT_GOOD: "",
    VERDICT_WARN: "high -- re-seat electrode",
    VERDICT_FAIL: "too high -- not usable",
    VERDICT_OPEN: "railed, no contact",
}


class ImpedanceError(RuntimeError):
    """The board refused or failed a lead-off register change."""


@dataclass
class ImpedanceConfig:
    """Sweep parameters.

    good_kohm / warn_kohm are PLACEHOLDERS for in-ear dry/hydrogel electrodes.
    They are flags precisely so the first real session can set them from
    measured data -- do not treat the defaults as a specification.
    """

    # 6 nA, the smallest source the ADS1299 has (the firmware's idle value too).
    # It was 24 nA for SNR; dropped to 6 nA so the source pushes inputs with no
    # electrode on them a quarter as hard. 24 uA (LOFF_MAG_24UA) rails gain 24
    # above ~7 kOhm and exceeds the IEC 60601-1 patient auxiliary current limit
    # (10 uA): bench known-resistor test only, passed with --current 24uA.
    #
    # These are the library defaults: the CLI flags read theirs from here, and
    # the other tools use them. ble_data_provider.py overrides current_code,
    # good_kohm and warn_kohm from its own tuning block (IMPEDANCE_*).
    current_code: int = proto.LOFF_MAG_6NA
    freq_code: int = proto.LOFF_FREQ_31p2HZ
    comp_th_code: int = proto.LOFF_COMP_TH_95_5
    enable_comparators: bool = False
    settle_s: float = SETTLE_SECONDS
    window_n: int = WINDOW_SAMPLES
    series_ohm: float = SERIES_OHM
    good_kohm: float = 100.0
    warn_kohm: float = 200.0
    channels: tuple = (1, 2, 3, 4, 5, 6, 7, 8)
    # The SRB2 reference gets its own pass, read on this channel. The carrier
    # channel's own electrode carries no injected current, so its impedance does
    # not enter the reading -- it only contributes noise. Pick a good one.
    measure_reference: bool = True
    reference_channel: int = 1
    # A bad reference makes normal EEG recording unusable because all eight
    # channels use SRB2. The sweep reports it after the channel rows for a stable
    # table order in both return modes.
    fail_on_bad_reference: bool = True

    # OpenBCI V2 behaviour: leave the acquisition topology untouched and let
    # the powered BIAS output stage provide the lead-off current return.
    return_path: str = RETURN_SERVO
    # The channel whose P node is rewired to BIASIN so the injected current can
    # reach the BIAS electrode. Its own electrode is still measured, on a pass
    # that hands the carrier role to `carrier_channel_alt`.
    carrier_channel: int = 8
    carrier_channel_alt: int = 7

    @classmethod
    def fast(cls, **kwargs):
        kwargs.setdefault("settle_s", SETTLE_SECONDS_FAST)
        kwargs.setdefault("window_n", WINDOW_SAMPLES_FAST)
        return cls(**kwargs)

    def __post_init__(self):
        if not self.channels or any(not 1 <= c <= 8 for c in self.channels):
            raise ValueError("channels must be a non-empty subset of 1..8")
        if self.window_n % 8:
            raise ValueError(
                "window_n=%d must be a multiple of 8 so the %g Hz tone stays "
                "coherent with the sample clock" % (self.window_n, self.tone_hz)
            )
        if self.warn_kohm < self.good_kohm:
            raise ValueError("warn_kohm must be >= good_kohm")
        if not 1 <= self.reference_channel <= 8:
            raise ValueError("reference_channel must be 1..8")
        if self.return_path not in RETURN_PATHS:
            raise ValueError("return_path must be one of %s" % (RETURN_PATHS,))
        if self.return_path == RETURN_BIASIN:
            for name in ("carrier_channel", "carrier_channel_alt"):
                if not 1 <= getattr(self, name) <= 8:
                    raise ValueError("%s must be 1..8" % name)
            if self.carrier_channel == self.carrier_channel_alt:
                raise ValueError(
                    "carrier_channel_alt must differ from carrier_channel: the "
                    "carrier's own electrode is measured by handing the carrier "
                    "role to another channel")

    def carrier_for(self, channel):
        """Which channel carries BIASIN while `channel` is being measured.

        A channel cannot source into its own P node and be read against the
        reference at the same time, so measuring the carrier's own electrode
        hands the role to the alternate.
        """
        return (self.carrier_channel_alt if channel == self.carrier_channel
                else self.carrier_channel)

    def topology_for(self, carrier):
        if self.return_path == RETURN_BIASIN:
            return proto.LeadoffTopology.biasin_return(carrier)
        return proto.LeadoffTopology.acquisition()

    @property
    def loff_register(self):
        return proto.loff_register(self.comp_th_code, self.current_code,
                                   self.freq_code)

    @property
    def config4(self):
        return proto.CONFIG4_PD_LOFF_COMP if self.enable_comparators else 0x00

    @property
    def current_a(self):
        return proto.LEADOFF_CURRENT_A[self.current_code]

    @property
    def tone_hz(self):
        return proto.LEADOFF_TONE_HZ[self.freq_code]

    @property
    def settle_samples(self):
        return int(round(self.settle_s * proto.ADS_SAMPLE_RATE_HZ))

    @property
    def passes(self):
        """Capture windows in a full sweep: the baseline, each scalp electrode,
        and the SRB2 reference."""
        return 1 + len(self.channels) + (1 if self.measure_reference else 0)

    @property
    def progress_steps(self):
        """Total steps reported to `on_progress` during one sweep.

        Matches `steps` in `sweep()`: every scalp channel plus the optional
        SRB2 reference pass. The baseline capture runs before the first
        `on_progress` call and is not counted here.
        """
        return len(self.channels) + (1 if self.measure_reference else 0)

    def describe(self):
        current = self.current_a
        if current < 1e-6:
            current_str = "%.0f nA" % (current * 1e9)
        else:
            current_str = "%.0f uA" % (current * 1e6)
        summary = "%s @ %g Hz, %.3f s/ch, series %g ohm" % (
            current_str,
            self.tone_hz,
            self.window_n / proto.ADS_SAMPLE_RATE_HZ,
            self.series_ohm,
        )
        if self.return_path == RETURN_BIASIN:
            summary += ", return via BIASIN/ch%d" % self.carrier_channel
        else:
            summary += ", return via bias servo"
        return summary


@dataclass
class ChannelResult:
    channel: int
    impedance_ohm: float
    amplitude_v: float
    amplitude_counts: float
    railed: bool
    verdict: str
    peak_counts: int = 0
    # None for a scalp electrode; REFERENCE_LABEL for the SRB2 pass, which is
    # read on `channel` but measures the reference electrode.
    name: str = None

    @property
    def label(self):
        return self.name or str(self.channel)

    @property
    def is_reference(self):
        return self.name == REFERENCE_LABEL

    @property
    def is_bias(self):
        return self.name == BIAS_LABEL

    @property
    def blocks_readiness(self):
        """Whether this row failing makes the session unusable.

        A scalp electrode or the reference does: they are in the signal path.
        The BIAS electrode is not -- with the bias amplifier powered down it
        only has to pass 6 nA, and the current source's compliance runs to
        hundreds of megohms, so a merely high BIAS reading is worth reporting
        but not worth blocking on. Railed is different: that means the return
        path is broken and every other reading on the board is meaningless.
        """
        if self.is_bias:
            return self.railed
        return True

    @property
    def kohm(self):
        return self.impedance_ohm / 1000.0

    def format_impedance(self):
        if self.railed:
            return "open"
        kohm = self.kohm
        if kohm >= 1000.0:
            return "%.2f Mohm" % (kohm / 1000.0)
        if kohm >= 10.0:
            return "%.1f kohm" % kohm
        return "%.2f kohm" % kohm


@dataclass
class BoardResult:
    label: str
    config_summary: str
    channels: list = field(default_factory=list)
    error: str = None
    # Set when the sweep stopped early on a bad reference; the channels that
    # were never measured are simply absent from `channels`.
    skipped: str = None

    @property
    def ready(self):
        return self.error is None and bool(self.channels) and all(
            c.verdict == VERDICT_GOOD
            for c in self.channels if c.blocks_readiness
        )

    def tally(self):
        counts = {VERDICT_GOOD: 0, VERDICT_WARN: 0,
                  VERDICT_FAIL: 0, VERDICT_OPEN: 0}
        for c in self.channels:
            counts[c.verdict] += 1
        return counts

    def to_dict(self):
        return {
            "label": self.label,
            "config": self.config_summary,
            "ready": self.ready,
            "error": self.error,
            "skipped": self.skipped,
            # Raw amplitudes are kept so a scale-factor recalibration never
            # requires re-measuring on hardware.
            "channels": [asdict(c) for c in self.channels],
        }


def classify(impedance_ohm, railed, config):
    if railed:
        return VERDICT_OPEN
    kohm = impedance_ohm / 1000.0
    if kohm <= config.good_kohm:
        return VERDICT_GOOD
    if kohm <= config.warn_kohm:
        return VERDICT_WARN
    return VERDICT_FAIL


def _column(rows, channel_index):
    return [row[channel_index] for row in rows]


def analyse_window(rows, channel, config, baseline_bin=0j, name=None,
                   subtract_ohm=None):
    """Turn one captured window into a ChannelResult.

    `rows` is a list of 8-int lists of raw ADC counts; `channel` is 1-based and
    names the channel the window was *read* on. `baseline_bin` is the same
    channel's bin measured with injection off, and is subtracted in the complex
    plane so any ambient content at the tone frequency does not inflate a
    low-impedance reading. `name` labels a row that is not a scalp electrode.

    `subtract_ohm` overrides what is taken off the raw reading; it defaults to
    the one series resistor in a scalp-electrode path. A pass whose current
    crosses two electrodes has to subtract both resistors and the already-known
    electrode, so it passes its own total.
    """
    counts = _column(rows, channel - 1)
    peak = max((abs(v) for v in counts), default=0)
    railed = peak >= RAILED_FRACTION * proto.ADS_FULL_SCALE_COUNTS

    if subtract_ohm is None:
        subtract_ohm = config.series_ohm

    bin_counts = proto.goertzel_amplitude(counts, config.tone_hz,
                                          proto.ADS_SAMPLE_RATE_HZ)
    amplitude_counts = abs(bin_counts - baseline_bin)
    amplitude_v = amplitude_counts * proto.ADS_COUNTS_TO_V
    impedance = proto.impedance_ohms(amplitude_v, config.current_a,
                                     subtract_ohm)

    return ChannelResult(
        channel=channel,
        impedance_ohm=impedance,
        amplitude_v=amplitude_v,
        amplitude_counts=amplitude_counts,
        railed=railed,
        verdict=classify(impedance, railed, config),
        peak_counts=peak,
        name=name,
    )


async def sweep(session, config=None, on_progress=None):
    """Run a full sweep against one board.

    `session` is any object providing:
        label                              -- str, for display
        async apply_leadoff(loff, sensp, sensn, config4) -> status byte
        async collect(n_samples)           -> list of 8-int rows of raw counts

    Restores the no-injection register state in a finally block, so an
    exception or a Ctrl-C cannot leave the current source running.
    """
    config = config or ImpedanceConfig()
    result = BoardResult(label=session.label, config_summary=config.describe())
    # Where a BIASIN sweep leaves the board: acquisition on the board's own BIAS
    # masks. A servo sweep writes no topology, so it needs none.
    acquisition = (await _acquisition_topology(session)
                   if config.return_path == RETURN_BIASIN else None)
    total = config.settle_samples + config.window_n

    steps = len(config.channels) + (1 if config.measure_reference else 0)

    async def apply(sensp, sensn, topology=None):
        status = await session.apply_leadoff(
            config.loff_register, sensp, sensn, config.config4,
            topology=topology)
        if status != proto.LEADOFF_STATUS_OK:
            text = proto.LEADOFF_STATUS_TEXT.get(status, "status %d" % status)
            raise ImpedanceError(
                "%s: lead-off command rejected -- %s" % (session.label, text))

    async def set_topology(topology):
        """Move the topology registers with no current flowing.

        Sent as reset-then-set because one request carries a single CHnSET value
        for its whole mask: putting the previous carrier back to its acquisition
        value needs its own write. Both requests withdraw the injection, so the
        return path is never in flux while current flows.
        """
        if config.return_path != RETURN_BIASIN:
            return
        await apply(0x00, 0x00, acquisition)
        if not topology.is_acquisition():
            await apply(0x00, 0x00, topology)

    async def capture(sensp, sensn):
        await apply(sensp, sensn)
        return (await session.collect(total))[config.settle_samples:]

    async def measure(sensp, sensn, read_on_channel, baseline_bin,
                      name=None, subtract_ohm=None):
        rows = await capture(sensp, sensn)
        return analyse_window(rows, read_on_channel, config, baseline_bin,
                              name=name, subtract_ohm=subtract_ohm)

    def bias_from(rows, carrier):
        """Z_bias, free, out of a window captured for something else.

        The ADS1299 digitises all eight channels every sample, so the carrier's
        own column is already in `rows`. Its P node is BIASIN, sitting at
        -I*(Z_bias + R_series) relative to the body, and its N input is its own
        electrode, which carries no current and so sits at the body potential.
        The difference is the BIAS electrode alone -- the same shape as a scalp
        reading, and subtracting the same single series resistor.
        """
        return analyse_window(rows, carrier, config, baseline[carrier],
                              name=BIAS_LABEL)

    # Every window is read on some channel, so a baseline is needed for each
    # channel that gets read -- the scalp channels, whichever one carries the
    # reference pass, and both carriers, whose column gives Z_bias for free.
    read_on = set(config.channels)
    if config.measure_reference:
        read_on.add(config.reference_channel)
    if config.return_path == RETURN_BIASIN:
        read_on.update({config.carrier_channel, config.carrier_channel_alt})

    bias_readings = []

    try:
        # Establish the return path before anything is injected, then take the
        # baseline through it: the topology affects what sits at the tone
        # frequency, so a baseline captured in a different configuration would
        # subtract the wrong thing.
        if config.return_path == RETURN_SERVO:
            await apply(0x00, 0x00, SERVO_SWEEP_TOPOLOGY)
        await set_topology(config.topology_for(config.carrier_channel))

        # Baseline with injection off: whatever sits at the tone frequency
        # already (amplifier noise, an interferer) gets subtracted out below.
        await apply(0x00, 0x00)
        if on_progress:
            on_progress(session.label, 0, steps)
        baseline_rows = (await session.collect(total))[config.settle_samples:]
        baseline = {
            ch: proto.goertzel_amplitude(_column(baseline_rows, ch - 1),
                                         config.tone_hz,
                                         proto.ADS_SAMPLE_RATE_HZ)
            for ch in read_on
        }

        index = 0
        active_carrier = config.carrier_channel

        for channel in config.channels:
            if config.return_path == RETURN_BIASIN:
                # The current leaves through the BIAS electrode, whose drop is
                # outside the measured differential, and enters at this channel's
                # own electrode. The reference carries none of it, so the reading
                # is I*(Z_channel + R_series) alone.
                carrier = config.carrier_for(channel)
                if carrier != active_carrier:
                    await set_topology(config.topology_for(carrier))
                    active_carrier = carrier
                rows = await capture(1 << (carrier - 1), 1 << (channel - 1))
                # Same window, two electrodes: the measured channel's column
                # gives Z_channel and the carrier's gives Z_bias. Their sum plus
                # both series resistors is the electrode-to-BIAS loop, so the
                # loop value is recoverable from these while the reverse is not.
                bias_readings.append(bias_from(rows, carrier))
            else:
                # Scalp electrodes are on the INxN pins, so the N-side source is
                # the one that reaches them; the return closes through the bias
                # amplifier's output stage, which nothing can observe.
                rows = await capture(0x00, 1 << (channel - 1))

            reading = analyse_window(rows, channel, config, baseline[channel])
            result.channels.append(reading)
            index += 1
            if on_progress:
                on_progress(session.label, index, steps)

        if config.measure_reference:
            reference, bias = await _measure_reference(
                config, capture, measure, set_topology, baseline, bias_from)
            if bias is not None:
                bias_readings.append(bias)
            result.channels.append(reference)
            index += 1
            if on_progress:
                on_progress(session.label, index, steps)

            if reference.verdict != VERDICT_GOOD and config.fail_on_bad_reference:
                result.skipped = (
                    "reference is %s (%s) -- every channel is measured against "
                    "it, so all %d channel readings above are unusable for "
                    "recording. Re-seat the reference electrode and run again."
                    % (reference.format_impedance(), reference.verdict,
                       len(config.channels)))

        if bias_readings:
            # Every pass measured the same electrode, so take the median: it
            # costs nothing and one disturbed pass cannot move it.
            result.channels.append(_median_reading(bias_readings))
    except ImpedanceError as exc:
        result.error = str(exc)
    finally:
        # Best effort: a failure here is reported, never raised over the result.
        # The topology block goes back too -- a sweep that left CONFIG3 with the
        # bias amplifier down and a channel wired to BIASIN would silently
        # corrupt every recording that followed. A servo sweep only withdraws
        # the injection and leaves the 0xFF mask on (see SERVO_SWEEP_TOPOLOGY).
        try:
            await session.apply_leadoff(
                proto.LOFF_DEFAULT, 0x00, 0x00, 0x00,
                topology=(acquisition
                          if config.return_path == RETURN_BIASIN else None))
        except Exception as exc:                            # noqa: BLE001
            if result.error is None:
                result.error = "failed to restore lead-off registers: %s" % exc

    return result


async def _acquisition_topology(session):
    """The acquisition topology on the board's own BIAS masks (CMD_ACQ_BIAS).

    Uses the masks the session already knows, asks the board when it does not
    (`acquisition_bias` is None until the first query), and falls back to the
    0xFF boot default for a session that cannot ask. A wrong guess is not
    permanent: the firmware sees a topology that differs from its baseline and
    puts the baseline back on the next disconnect or session-state change.
    """
    masks = getattr(session, "acquisition_bias", None)
    query = getattr(session, "query_acquisition_bias", None)
    if masks is None and query is not None:
        try:
            masks = await query()
        except Exception:                                   # noqa: BLE001
            masks = None
    if masks is None:
        masks = (proto.BIAS_SENSP_ACQUISITION, proto.BIAS_SENSN_ACQUISITION)
    return proto.LeadoffTopology.acquisition(*masks)


def _median_reading(readings):
    """The median of repeated measurements of one electrode."""
    ordered = sorted(readings, key=lambda r: r.impedance_ohm)
    return ordered[len(ordered) // 2]


async def _measure_reference(config, capture, measure, set_topology, baseline,
                             bias_from):
    """Measure the reference electrode. Returns (reference, bias-or-None).

    Current has to cross the reference for it to be measurable at all. Under
    RETURN_SERVO the P-side source drives the SRB2 bus and the bias amplifier
    takes the return, so the reference is alone in the loop.

    Under RETURN_BIASIN the loop runs reference -> body -> BIAS electrode: the
    source sits on the SRB2 bus (any channel whose SRB2 switch is closed) and
    the sink on the carrier's BIASIN node. That needs LOFF_FLIP set on the
    carrier alone, so its P pin goes to AVSS while the source channel's goes to
    AVDD.

    Both ends are then readable, separately, out of the one window:

        channel j:  V(SRB2) - V(electrode j) = +I * (Z_ref + R_series)
        carrier c:  V(BIASIN) - V(electrode c) = -I * (Z_bias + R_series)

    because neither channel's own electrode carries any current, so both N
    inputs sit at the body potential. Adding the two magnitudes gives the
    reference-to-BIAS loop; keeping them apart is strictly more information, and
    it costs nothing since the chip digitises all eight channels anyway.

    This replaced an earlier scheme that closed the loop through the reading
    channel's own electrode and subtracted its already-measured impedance back
    out. Sourcing into BIASIN instead removes that subtraction, and with it the
    error it propagated from the channel measurement into the reference.
    """
    read_on = config.reference_channel
    if config.return_path != RETURN_BIASIN:
        return await measure(1 << (read_on - 1), 0x00, read_on,
                             baseline[read_on], name=REFERENCE_LABEL), None

    carrier = config.carrier_channel
    if read_on == carrier:
        raise ImpedanceError(
            "reference_channel=%d is carrying BIASIN, so its P node is not on "
            "the SRB2 bus and cannot drive the reference electrode" % read_on)

    await set_topology(proto.LeadoffTopology(
        # Only the carrier is flipped: its P pin sinks to AVSS while the source
        # channel's P pin is pulled to AVDD.
        flip=1 << (carrier - 1),
        config3=proto.CONFIG3_BIAS_OFF,
        bias_sensp=0x00,
        bias_sensn=0x00,
        chn_mask=1 << (carrier - 1),
        chn_value=proto.CHNSET_BIASIN_CARRIER,
    ))
    rows = await capture((1 << (read_on - 1)) | (1 << (carrier - 1)), 0x00)
    reference = analyse_window(rows, read_on, config, baseline[read_on],
                               name=REFERENCE_LABEL)
    return reference, bias_from(rows, carrier)


def meta_impedance_frames(channels, config, source):
    """CMD_META_IMPEDANCE requests for these readings, one per electrode.

    The reference row goes out as channel 0; the BIAS row is skipped because it
    is not an input channel and is never in the recorded signal.
    """
    current_na = proto.LEADOFF_CURRENT_A[config.current_code] * 1e9
    frames = []
    for c in channels:
        if c.is_bias:
            continue
        channel = proto.META_REFERENCE_CHANNEL if c.is_reference else c.channel
        ohm = -1.0 if c.railed else c.impedance_ohm
        frames.append(proto.meta_impedance_frame(
            source, channel, c.verdict, ohm, current_na))
    return frames


def render_table(result):
    """The per-board CLI block: one line per channel, then a verdict."""
    lines = ["Board %s   %s" % (result.label, result.config_summary)]
    if result.error:
        lines.append("  ERROR: %s" % result.error)
    if not result.channels:
        lines.append("  no measurements")
        return "\n".join(lines)

    lines.append("  %4s  %11s  %s" % ("ch", "impedance", "verdict"))
    for c in result.channels:
        note = _VERDICT_NOTE[c.verdict]
        if c.is_reference:
            note = (note + " (read on ch%d)" % c.channel).strip()
        elif c.is_bias:
            note = (note + " (return path, read on ch%d" % c.channel
                    + ("" if c.blocks_readiness else "; does not block")
                    + ")").strip()
        lines.append(("  %4s  %11s  %-7s%s" % (
            c.label, c.format_impedance(), c.verdict,
            (" " + note) if note else "")).rstrip())

    if result.skipped:
        lines.append("  SKIPPED: %s" % result.skipped)

    counts = result.tally()
    summary = ", ".join(
        "%d %s" % (counts[v], v)
        for v in (VERDICT_GOOD, VERDICT_WARN, VERDICT_FAIL, VERDICT_OPEN)
        if counts[v]
    )
    state = "BOARD READY" if result.ready else "BOARD NOT READY"
    lines.append("  %s  ->  %s" % (summary, state))
    return "\n".join(lines)


def render_report(results):
    return "\n\n".join(render_table(r) for r in results)


# ── BIAS return-path check ────────────────────────────────────────────────────
# Where the injected current returns is the one part of the measurement chain
# the datasheet never draws. Figure 35 shows the BIAS electrode sharing the
# patient node with the two channel electrodes, but no current arrows; and in
# the configuration TI draws (both LOFF_SENSP and LOFF_SENSN closed) the loop is
# between the channel's own two electrodes, with BIAS uninvolved.
#
# This repo injects on one side only, which leaves BIAS as the only remaining
# low-impedance connection to the body -- the PGA inputs are 500 MOhm to 1 GOhm
# (datasheet 10.2.2). That is an inference, not a documented fact, so it is
# worth one bench measurement rather than another argument: sweep with the BIAS
# electrode attached, sweep again with it removed, and compare.

BIAS_RETURN_CONFIRMED = "BIAS_IS_THE_RETURN"
BIAS_RETURN_REFUTED = "BIAS_IS_NOT_THE_RETURN"
BIAS_RETURN_INCONCLUSIVE = "INCONCLUSIVE"

# Removing the return path should change the measured tone amplitude by far more
# than run-to-run scatter. Anything inside this band counts as "unchanged".
BIAS_RETURN_UNCHANGED_BAND = 0.25    # +-25% of the attached amplitude


def compare_bias_return(attached, removed):
    """Compare two sweeps of one board, taken with and without BIAS attached.

    Both arguments are BoardResults. Returns a dict with a per-row breakdown and
    a verdict:

      BIAS_IS_THE_RETURN     -- the readings collapsed or railed without BIAS,
                                so the injected current was returning through it
      BIAS_IS_NOT_THE_RETURN -- the readings barely moved, so the current has
                                another path and the model in this module is
                                wrong; the ohms scale needs re-deriving
      INCONCLUSIVE           -- not enough comparable rows

    The comparison is on raw tone amplitude, not on the derived ohms: if the
    return path opens, the input floats and the ohms figure saturates, which
    hides how much actually changed. Amplitude degrades gracefully.
    """
    before = {c.label: c for c in attached.channels}
    after = {c.label: c for c in removed.channels}
    shared = [label for label in before if label in after]

    rows = []
    for label in shared:
        a, b = before[label], after[label]
        ratio = (b.amplitude_v / a.amplitude_v) if a.amplitude_v else None
        rows.append({
            "label": label,
            "attached_v": a.amplitude_v,
            "removed_v": b.amplitude_v,
            "ratio": ratio,
            "attached_railed": a.railed,
            "removed_railed": b.railed,
            "attached_ohm": a.impedance_ohm,
            "removed_ohm": b.impedance_ohm,
        })
    rows.sort(key=lambda r: r["label"])

    usable = [r for r in rows if r["ratio"] is not None and not r["attached_railed"]]
    if not usable:
        return {"verdict": BIAS_RETURN_INCONCLUSIVE, "rows": rows,
                "reason": "no row had a usable amplitude with BIAS attached",
                "changed": 0, "compared": len(rows)}

    # A row "changed" if it railed once BIAS was removed, or if its amplitude
    # moved outside the unchanged band.
    changed = [r for r in usable
               if r["removed_railed"]
               or abs(r["ratio"] - 1.0) > BIAS_RETURN_UNCHANGED_BAND]

    if len(changed) >= (len(usable) + 1) // 2:
        verdict = BIAS_RETURN_CONFIRMED
        reason = ("%d of %d rows collapsed or railed once BIAS was removed"
                  % (len(changed), len(usable)))
    elif not changed:
        verdict = BIAS_RETURN_REFUTED
        reason = ("all %d rows stayed within +-%.0f%% without BIAS, so the "
                  "current is returning somewhere else"
                  % (len(usable), BIAS_RETURN_UNCHANGED_BAND * 100))
    else:
        verdict = BIAS_RETURN_INCONCLUSIVE
        reason = ("only %d of %d rows changed; re-run with every electrode "
                  "well seated" % (len(changed), len(usable)))

    return {"verdict": verdict, "rows": rows, "reason": reason,
            "changed": len(changed), "compared": len(usable)}


_BIAS_VERDICT_NOTE = {
    BIAS_RETURN_CONFIRMED:
        "The injected current returns through the BIAS electrode, as this "
        "module assumes. No change needed.",
    BIAS_RETURN_REFUTED:
        "The current is NOT returning through BIAS. The reasoning behind the "
        "single-sided measurement -- and therefore the ohms scale -- needs "
        "re-deriving before these readings mean anything.",
    BIAS_RETURN_INCONCLUSIVE:
        "Nothing was established. Re-seat the electrodes and run it again.",
}


def render_bias_return(comparison, label=""):
    head = "BIAS return-path check"
    if label:
        head += "   %s" % label
    lines = [head, ""]
    lines.append("  %4s  %12s  %12s  %8s  %s"
                 % ("ch", "with BIAS", "no BIAS", "ratio", "note"))
    for row in comparison["rows"]:
        note = ""
        if row["attached_railed"]:
            note = "railed with BIAS attached - re-seat and re-run"
        elif row["removed_railed"]:
            note = "railed without BIAS"
        ratio = "--" if row["ratio"] is None else "%.2f" % row["ratio"]
        lines.append(("  %4s  %10.1f uV  %10.1f uV  %8s  %s"
                      % (row["label"], row["attached_v"] * 1e6,
                         row["removed_v"] * 1e6, ratio, note)).rstrip())
    lines.append("")
    lines.append("  %s  (%s)" % (comparison["verdict"], comparison["reason"]))
    lines.append("  %s" % _BIAS_VERDICT_NOTE[comparison["verdict"]])
    return "\n".join(lines)


# ── Continuous monitoring ─────────────────────────────────────────────────────
class FrameWriter:
    """Repaints successive frames in place on a terminal.

    On a TTY each frame overwrites the previous one, so a long monitoring
    session stays on one screen instead of scrolling past. Anywhere else (a
    pipe, a log file, a CI capture) frames are simply printed one after another,
    because rewriting them would leave escape sequences in the file.
    """

    def __init__(self, stream=None):
        self.stream = stream if stream is not None else sys.stdout
        self.tty = bool(getattr(self.stream, "isatty", lambda: False)())
        self._prev_lines = 0

    def write(self, text):
        lines = text.splitlines()
        out = []
        if self.tty and self._prev_lines:
            out.append("\033[%dA" % self._prev_lines)
        for line in lines:
            out.append(("\033[2K" if self.tty else "") + line + "\n")
        # A shorter frame must erase whatever the taller one left behind.
        leftover = self._prev_lines - len(lines) if self.tty else 0
        for _ in range(max(leftover, 0)):
            out.append("\033[2K\n")
        if leftover > 0:
            out.append("\033[%dA" % leftover)
        self.stream.write("".join(out))
        flush = getattr(self.stream, "flush", None)
        if flush:
            flush()
        self._prev_lines = len(lines)


def render_monitor_frame(results, round_no, elapsed_s=None, status=None,
                         stop_hint="Ctrl-C to stop"):
    """One repaint of the monitor: a round header plus the usual report."""
    header = "Impedance monitor - round %d" % round_no
    if elapsed_s is not None:
        header += "  (%s elapsed)" % _format_duration(elapsed_s)
    if stop_hint:
        header += "   %s" % stop_hint
    if status:
        header += "\n%s" % status
        if not any(r.channels or r.error for r in results):
            labels = ", ".join(r.label for r in results) or "board"
            return (header + "\n\n"
                    + "Waiting for first completed sweep from %s..." % labels)
    return header + "\n\n" + render_report(results)


def _format_duration(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return "%ds" % seconds
    return "%dm%02ds" % (seconds // 60, seconds % 60)


def _refresh_bar(done, total, width=12):
    total = max(total, 1)
    done = max(0, min(done, total))
    filled = int(round(width * done / total))
    return "Refreshing [%s%s]" % ("#" * filled, "." * (width - filled))


async def monitor(sessions, config=None, on_frame=None, rounds=None,
                  should_stop=None, on_progress_frame=None):
    """Sweep repeatedly, handing each round's results to `on_frame`.

    Runs until `rounds` completes, `should_stop()` returns true, or the caller
    cancels the task. `sessions` is a list, so several boards are swept
    concurrently and land in one frame. Every round re-measures the baseline as
    well, because ambient interference is exactly the thing that drifts.

    Each round ends with the injection withdrawn: `sweep` does that in its own
    finally block, so a cancellation between rounds cannot leave current
    flowing.
    """
    config = config or ImpedanceConfig()
    started = time.monotonic()
    round_no = 0
    latest_results = [
        BoardResult(label=session.label, config_summary=config.describe())
        for session in sessions
    ]
    while True:
        if should_stop is not None and should_stop():
            break
        round_no += 1
        if on_progress_frame is not None:
            on_progress_frame(
                round_no, latest_results, time.monotonic() - started,
                _refresh_bar(0, config.progress_steps))

        def progress(label, done, total):
            if on_progress_frame is None:
                return
            on_progress_frame(
                round_no, latest_results, time.monotonic() - started,
                _refresh_bar(done, total))

        results = list(await asyncio.gather(
            *[sweep(session, config, progress) for session in sessions]))
        latest_results = results
        if on_frame is not None:
            on_frame(round_no, results, time.monotonic() - started)
        if rounds is not None and round_no >= rounds:
            break
    return round_no


def add_cli_arguments(parser):
    """Shared flags, so both host tools expose the sweep identically."""
    group = parser.add_argument_group("impedance check")
    group.add_argument("--impedance", action="store_true",
                       help="run an electrode impedance sweep before streaming")
    group.add_argument("--impedance-only", action="store_true",
                       help="run the sweep, print the report, and exit")
    group.add_argument("--impedance-monitor", action="store_true",
                       help="sweep continuously, repainting the table each "
                            "round, until Ctrl-C. Use this while seating "
                            "electrodes")
    group.add_argument("--ignore-impedance", action="store_true",
                       help="report impedance failures but continue anyway")
    # Every default below is read from ImpedanceConfig, so the dataclass is the
    # one place they live; a tool overrides them with parser.set_defaults().
    defaults = ImpedanceConfig()
    group.add_argument("--current", choices=list(CURRENT_CHOICES),
                       default=current_name(defaults.current_code),
                       help="lead-off current magnitude, one of the four the "
                            "ADS1299 supports (default: %(default)s)")
    group.add_argument("--fast-impedance", action="store_true",
                       help="halve the settle and measurement windows")
    group.add_argument("--series-ohm", type=float, default=SERIES_OHM,
                       help="input protection resistance subtracted from each "
                            "reading (default: %g, the resistor on this board)"
                            % SERIES_OHM)
    group.add_argument("--channels", type=str, default=None, metavar="N[,N...]",
                       help="comma-separated channels to sweep (default: 1-8). "
                            "e.g. '1' to watch a single electrode")
    group.add_argument("--reference-channel", type=int, default=1, metavar="N",
                       help="channel to read the SRB2 reference measurement on "
                            "(default: 1). Pick one whose own electrode is well "
                            "attached; its impedance does not enter the reading")
    group.add_argument("--no-reference", action="store_true",
                       help="skip the SRB2 reference electrode measurement")
    group.add_argument("--return-path", choices=RETURN_PATHS,
                       default=RETURN_SERVO,
                       help="where the injected current returns to the front "
                            "end (default: %s, OpenBCI V2 behaviour). '%s' "
                            "keeps the powered BIAS loop unchanged; '%s' "
                            "powers it down and routes BIASIN onto a carrier "
                            "channel"
                            % (RETURN_SERVO, RETURN_SERVO, RETURN_BIASIN))
    group.add_argument("--carrier-channel", type=int, default=8, metavar="N",
                       help="channel whose P node is rewired to BIASIN during a "
                            "'%s' sweep (default: 8). Its own electrode is still "
                            "measured, on a pass that hands the role to "
                            "--carrier-channel-alt" % RETURN_BIASIN)
    group.add_argument("--carrier-channel-alt", type=int, default=7, metavar="N",
                       help="channel that carries BIASIN while --carrier-channel "
                            "itself is measured (default: 7)")
    group.add_argument("--continue-on-bad-reference", action="store_true",
                       help="report a failing reference electrode without "
                            "marking the board unusable. Every channel is "
                            "measured either way; the reference row is reported "
                            "after the channel rows")
    group.add_argument("--good-kohm", type=float, default=defaults.good_kohm,
                       help="at or below this is GOOD (default: %(default)g). "
                            "A placeholder for in-ear dry electrodes -- tune "
                            "it from your own measurements")
    group.add_argument("--warn-kohm", type=float, default=defaults.warn_kohm,
                       help="at or below this is WARN, above it is FAIL "
                            "(default: %(default)g). Also a placeholder")
    return group


def config_from_args(args):
    factory = (ImpedanceConfig.fast if getattr(args, "fast_impedance", False)
               else ImpedanceConfig)
    kwargs = dict(
        series_ohm=args.series_ohm,
        good_kohm=args.good_kohm,
        warn_kohm=args.warn_kohm,
        measure_reference=not getattr(args, "no_reference", False),
        reference_channel=getattr(args, "reference_channel", 1),
        fail_on_bad_reference=not getattr(args, "continue_on_bad_reference", False),
        return_path=getattr(args, "return_path", RETURN_SERVO),
        carrier_channel=getattr(args, "carrier_channel", 8),
        carrier_channel_alt=getattr(args, "carrier_channel_alt", 7),
    )
    channels_arg = getattr(args, "channels", None)
    if channels_arg:
        kwargs["channels"] = tuple(int(c) for c in channels_arg.split(","))
    current_arg = getattr(args, "current", None)
    if current_arg:
        kwargs["current_code"] = CURRENT_CHOICES[current_arg]
    return factory(**kwargs)
