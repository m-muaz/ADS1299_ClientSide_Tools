#!/usr/bin/env python3
"""Shared EXG BLE protocol: framing, CRC16, packet parsing, and sync math.

Extracted so multi_exg_recorder.py and the validation tooling agree on one
implementation. ble_data_provider.py deliberately keeps its own copies -- it
is under a minimal-fix decision and is not refactored onto this module.

Everything here is pure and hardware-free, so it is directly unit-testable.
"""

import math
import struct
from typing import NamedTuple

# ── GATT ─────────────────────────────────────────────────────────────────────
DEVICE_NAME_PREFIX = "ESP_SPP_SERVER"
SERVICE_UUID = "0000abf0-0000-1000-8000-00805f9b34fb"
WRITE_CHAR_UUID = "0000abf1-0000-1000-8000-00805f9b34fb"
NOTIFY_CHAR_UUID = "0000abf2-0000-1000-8000-00805f9b34fb"
COMMAND_CHAR_UUID = "0000abf3-0000-1000-8000-00805f9b34fb"
STATUS_CHAR_UUID = "0000abf4-0000-1000-8000-00805f9b34fb"

# ── Commands (see components/ble_service/include/ble_module.h) ───────────────
CMD_START_STREAM = 0x01
CMD_STOP_STREAM = 0x02
CMD_TIME_SYNC = 0x03
CMD_SET_TIME = 0x04
CMD_SET_TIME_AT = 0x05
CMD_LEADOFF = 0x06
CMD_SESSION_STATE = 0x07
CMD_ACQ_BIAS = 0x08
CMD_META_IMPEDANCE = 0x09
CMD_SD_EXPORT = 0x0A

# CMD_TIME_SYNC reply: [0x03][uint64 recv_us LE][uint64 send_us LE]
TIME_SYNC_REPLY = struct.Struct("<BQQ")
TIME_SYNC_REPLY_SIZE = TIME_SYNC_REPLY.size            # 17

# CMD_SET_TIME_AT request and ACK: [0x05][double unix][double uptime_s]
SET_TIME_AT = struct.Struct("<Bdd")
SET_TIME_AT_SIZE = SET_TIME_AT.size                     # 17

# CMD_LEADOFF request:  [0x06][loff][sensp][sensn][config4][flags]
# CMD_LEADOFF ACK:      [0x06][status][loff][sensp][sensn][config4][statp][statn]
#                       [config3][flip][bias_sensp][bias_sensn][chnset]
LEADOFF_SET = struct.Struct("<BBBBBB")
LEADOFF_SET_SIZE = LEADOFF_SET.size                     # 6
LEADOFF_ACK = struct.Struct("<BBBBBBBBB")
LEADOFF_ACK_SIZE = LEADOFF_ACK.size                     # 9

# Optional topology block, appended to the request and gated by flags bit 0:
#   [...][flags][flip][config3][bias_sensp][bias_sensn][chn_mask][chn_value]
# It carries the registers that decide where the injected current returns. Values
# are absolute, so restoring is just another request carrying the defaults.
LEADOFF_SET_TOPO = struct.Struct("<BBBBBBBBBBBB")
LEADOFF_SET_TOPO_SIZE = LEADOFF_SET_TOPO.size           # 12
LEADOFF_ACK_FULL = struct.Struct("<BBBBBBBBBBBBB")
LEADOFF_ACK_FULL_SIZE = LEADOFF_ACK_FULL.size           # 13
LEADOFF_FLAG_TOPOLOGY = 0x01

# Both fit SPP_CMD_MAX_LEN / SPP_STATUS_MAX_LEN (20) and the 23-byte default ATT
# MTU, so neither needs MTU negotiation.
assert LEADOFF_SET_TOPO_SIZE <= 20 and LEADOFF_ACK_FULL_SIZE <= 20

LEADOFF_STATUS_OK = 0
LEADOFF_STATUS_BAD_LENGTH = 1
LEADOFF_STATUS_TIMEOUT = 2
LEADOFF_STATUS_MISMATCH = 3
LEADOFF_STATUS_ERROR = 4

LEADOFF_STATUS_TEXT = {
    LEADOFF_STATUS_OK: "applied",
    LEADOFF_STATUS_BAD_LENGTH: "bad request length",
    LEADOFF_STATUS_TIMEOUT: "board not sampling (pump timeout)",
    LEADOFF_STATUS_MISMATCH: "register readback mismatch",
    LEADOFF_STATUS_ERROR: "device error",
}

# CMD_ACQ_BIAS (0x08): the acquisition BIAS sense masks -- which inputs feed the
# bias loop in normal acquisition and every restore. Boots as 0xFF/0xFF; kept
# across disconnects and session-state changes, not across a reboot; logged to
# log.txt and meta.txt by the firmware. See ble_module.h.
#   Query: [0x08]                          Set: [0x08][bias_sensp][bias_sensn]
#   ACK:   [0x08][status][bias_sensp][bias_sensn]
ACQ_BIAS_QUERY = bytes([CMD_ACQ_BIAS])
ACQ_BIAS_SET = struct.Struct("<BBB")
ACQ_BIAS_ACK = struct.Struct("<BBBB")
ACQ_BIAS_ACK_SIZE = ACQ_BIAS_ACK.size                   # 4

ACQ_BIAS_STATUS_OK = 0
ACQ_BIAS_STATUS_BAD_LENGTH = 1
ACQ_BIAS_STATUS_TIMEOUT = 2
ACQ_BIAS_STATUS_MISMATCH = 3
ACQ_BIAS_STATUS_ERROR = 4
ACQ_BIAS_STATUS_RECORDING = 5

ACQ_BIAS_STATUS_TEXT = {
    ACQ_BIAS_STATUS_OK: "applied",
    ACQ_BIAS_STATUS_BAD_LENGTH: "bad request length",
    ACQ_BIAS_STATUS_TIMEOUT: "board not sampling (pump timeout)",
    ACQ_BIAS_STATUS_MISMATCH: "register readback mismatch",
    ACQ_BIAS_STATUS_ERROR: "device error",
    ACQ_BIAS_STATUS_RECORDING: "refused while RECORDING or a start is scheduled",
}

# CMD_META_IMPEDANCE (0x09): one electrode's impedance, written by the firmware
# to meta.txt so a recording's contact quality is on the card next to its data.
#   Request: [0x09][source][channel][verdict][uint16 current_na][float32 ohm]
#            channel 0 is the reference electrode; ohm < 0 means railed.
#   ACK:     [0x09][status]
META_IMPEDANCE = struct.Struct("<BBBBHf")
META_IMPEDANCE_SIZE = META_IMPEDANCE.size              # 10
META_IMPEDANCE_ACK_SIZE = 2
assert META_IMPEDANCE_SIZE == 10

META_SOURCE_PREFLIGHT = 0
META_SOURCE_MANUAL = 1
META_VERDICT_CODES = {"GOOD": 0, "WARN": 1, "FAIL": 2, "OPEN": 3}
META_REFERENCE_CHANNEL = 0

META_IMPEDANCE_STATUS_OK = 0
META_IMPEDANCE_STATUS_TEXT = {
    0: "ok",
    1: "bad request length",
    2: "bad value",
}

# CMD_SD_EXPORT (0x0A): send every SD file over the USB-UART (3 Mbps, the SDX1
# protocol of tools/sd_reader/sd_uart_download.py). PREPARE only. On OK the
# board closes its files, stops sampling, turns BLE off and exports, then goes
# back to PREPARE and restarts BLE without a reboot; the host reconnects.
# Open the serial port first.
#   Request: [0x0A]     ACK: [0x0A][status]
SD_EXPORT_REQUEST = bytes([CMD_SD_EXPORT])
SD_EXPORT_ACK_SIZE = 2
SD_EXPORT_STATUS_OK = 0
SD_EXPORT_STATUS_TEXT = {
    0: "ok",
    1: "refused: RECORDING, a start is scheduled, or already exporting",
    2: "no SD card",
    3: "could not start the export task",
}


def meta_impedance_frame(source, channel, verdict, impedance_ohm, current_na):
    """Pack one CMD_META_IMPEDANCE request. A railed or non-finite reading
    goes out as -1 so the firmware writes "railed"."""
    ohm = float(impedance_ohm)
    if ohm != ohm or ohm in (float("inf"), float("-inf")) or ohm < 0:
        ohm = -1.0
    return META_IMPEDANCE.pack(
        CMD_META_IMPEDANCE, source, channel, META_VERDICT_CODES[verdict],
        max(0, min(0xFFFF, int(round(current_na)))), ohm)


# General session control shared by the one-board and multi-board clients.
# PREPARE: stream live, nothing on SD. RECORDING: the ADS file is open and keeps
# recording through a BLE disconnect. A RECORDING request must be a scheduled
# start and is accepted from PREPARE only; PREPARE (stop) and FAULT are
# accepted from any state and close the ADS file.
# Request: [cmd][state][flags][double requested_unix][double target_uptime]
# ACK:     [cmd][status][current_state][flags][double unix][double uptime]
SESSION_STATE_SET = struct.Struct("<BBBdd")
SESSION_STATE_SET_SIZE = SESSION_STATE_SET.size        # 19
SESSION_STATE_ACK = struct.Struct("<BBBBdd")
SESSION_STATE_ACK_SIZE = SESSION_STATE_ACK.size        # 20
assert SESSION_STATE_SET_SIZE == 19 and SESSION_STATE_ACK_SIZE == 20

SESSION_PREPARE = 0
SESSION_RECORDING = 1
SESSION_FAULT = 2
SESSION_QUERY = 0xFF
SESSION_FLAG_SCHEDULED = 0x01

SESSION_STATUS_OK = 0
SESSION_STATUS_BAD_STATE = 1
SESSION_STATUS_BAD_TIME = 2
SESSION_STATUS_STORAGE_ERROR = 3
SESSION_STATUS_TIMEOUT = 4

SESSION_STATE_NAMES = {
    SESSION_PREPARE: "PREPARE",
    SESSION_RECORDING: "RECORDING",
    SESSION_FAULT: "FAULT",
    SESSION_QUERY: "QUERY",
}

SESSION_STATUS_TEXT = {
    SESSION_STATUS_OK: "ok",
    SESSION_STATUS_BAD_STATE: "invalid state transition",
    SESSION_STATUS_BAD_TIME: "invalid scheduled time",
    SESSION_STATUS_STORAGE_ERROR: "storage error",
    SESSION_STATUS_TIMEOUT: "firmware timeout",
}

# ── Frozen ADS1299 BLE packet ────────────────────────────────────────────────
SAMPLES_PER_BLOCK = 20
ADS_CHANNELS = 8
ADS_PACKET_HEADER = 0xAAAA
ADS_PACKET_SIZE = (
    2                                   # header  (uint16, big-endian on the wire)
    + 4                                 # counter (uint32 LE)
    + SAMPLES_PER_BLOCK * ADS_CHANNELS * 4   # ads_data     (int32 LE)
    + SAMPLES_PER_BLOCK * 4                  # ads_timestamps (float32 LE)
    + 2                                 # crc16
)
assert ADS_PACKET_SIZE == 728, "ADS1299 BLE packet ABI changed"

_ADS_BODY = struct.Struct(f"<{SAMPLES_PER_BLOCK * ADS_CHANNELS}i{SAMPLES_PER_BLOCK}f")

# Fragment framing: '#', '#', total, index, then up to 200 payload bytes.
FRAGMENT_PREFIX = b"##"
FRAGMENT_PAYLOAD_MAX = 200

# counts -> microvolts, matching DataProvider.make_packet
ADS_VREF = 4.5
ADS_GAIN = 24
ADS_COUNTS_TO_UV = (2 * ADS_VREF / ADS_GAIN) / (2 ** 24) * 1e6
ADS_COUNTS_TO_V = ADS_COUNTS_TO_UV / 1e6
ADS_FULL_SCALE_COUNTS = 2 ** 23
ADS_SAMPLE_RATE_HZ = 250.0

# ── LOFF register (0x04), mirroring components/ads1299/include/AD1299.h ──────
LOFF_COMP_TH_95_5 = 0x00
LOFF_COMP_TH_92_7 = 0x20
LOFF_COMP_TH_90_10 = 0x40
LOFF_COMP_TH_87_12 = 0x60
LOFF_COMP_TH_85_15 = 0x80
LOFF_COMP_TH_80_20 = 0xA0
LOFF_COMP_TH_75_25 = 0xC0
LOFF_COMP_TH_70_30 = 0xE0

LOFF_MAG_6NA = 0x00
LOFF_MAG_24NA = 0x04
LOFF_MAG_6UA = 0x08
LOFF_MAG_24UA = 0x0C

LOFF_FREQ_DC = 0x00
LOFF_FREQ_7p8HZ = 0x01
LOFF_FREQ_31p2HZ = 0x02
LOFF_FREQ_FS_4 = 0x03

# CONFIG4 (0x17) bit 1. Only needed to make LOFF_STATP/LOFF_STATN meaningful; the
# current source itself is gated by LOFF_SENSP/LOFF_SENSN, not by this. SBAS499C
# 9.3.2.4.3.2 confirms it: AC lead-off sensing is "done by passing the signal
# through the channel to be digitized and then measured at the output", with no
# comparator in the path.
CONFIG4_PD_LOFF_COMP = 0x02

# ── CONFIG3 (0x03), mirroring components/ads1299/include/AD1299.h ────────────
CONFIG3_BASE = 0x60                # reserved bits 6:5, always written as 11
CONFIG3_PD_REFBUF = 0x80           # bit 7: enable internal reference buffer
CONFIG3_BIAS_MEAS = 0x10           # bit 4: route BIASIN to the MUX=010 channel
CONFIG3_BIASREF_INT = 0x08         # bit 3: BIASREF = (AVDD+AVSS)/2 internally
CONFIG3_PD_BIAS = 0x04             # bit 2: 1 = bias buffer on, 0 = powered down
CONFIG3_BIAS_LOFF_SENS = 0x02      # bit 1: bias sense function
CONFIG3_BIAS_STAT = 0x01           # bit 0: read-only, 0 = BIAS is connected

CONFIG3_DEFAULT = (CONFIG3_BASE | CONFIG3_PD_REFBUF | CONFIG3_BIASREF_INT
                   | CONFIG3_PD_BIAS)
assert CONFIG3_DEFAULT == 0xEC, "CONFIG3 default drifted from init_ads1299()"

# Used only by the optional passive-BIASIN topology. The default OpenBCI-style
# path intentionally keeps the powered, closed-loop BIAS output as its return.
# In BIASIN mode the output stage must instead be off before BIASIN is routed to
# a channel input. Clearing BIAS_SENSP/BIAS_SENSN is not equivalent to powering
# it down: that only opens the 220k switches into BIASINV.
CONFIG3_BIAS_OFF = CONFIG3_DEFAULT & ~CONFIG3_PD_BIAS
assert CONFIG3_BIAS_OFF == 0xE8

# ── CHnSET (0x05..0x0C) ─────────────────────────────────────────────────────
CHNSET_GAIN_1X = 0x00
CHNSET_GAIN_24X = 0x60
CHNSET_SRB2_CLOSED = 0x08
CHNSET_MUX_NORMAL = 0x00
CHNSET_MUX_SHORTED = 0x01          # 001: both PGA inputs shorted (noise floor)
CHNSET_MUX_BIAS_MEAS = 0x02        # 010: read BIASIN w.r.t. BIASREF
CHNSET_MUX_TESTSIG = 0x05          # 101: internal test signal (CONFIG2 INT_CAL=1)
CHNSET_MUX_BIAS_DRP = 0x06         # 110: drive BIASIN onto the P node
CHNSET_MUX_BIAS_DRN = 0x07         # 111: drive BIASIN onto the N node

# What init_ads1299() writes to every channel.
CHNSET_ACQUISITION = CHNSET_GAIN_24X | CHNSET_SRB2_CLOSED | CHNSET_MUX_NORMAL
assert CHNSET_ACQUISITION == 0x68, "CHnSET default drifted from init_ads1299()"

# The carrier channel during a BIASIN-return sweep: BIASIN driven onto its P node
# and SRB2 deliberately open there. Leaving SRB2 closed would put the reference
# electrode in parallel with the BIASIN return, splitting the current between them
# and putting Z_ref straight back into every reading.
CHNSET_BIASIN_CARRIER = CHNSET_GAIN_24X | CHNSET_MUX_BIAS_DRP
assert CHNSET_BIASIN_CARRIER == 0x66

# OpenBCI V2 acquisition state for the mirrored referential montage: INxN
# carries the scalp electrodes and SRB2 connects the reference to every INxP
# node. The powered BIAS loop senses both sides.
LOFF_FLIP_ACQUISITION = 0xFF
BIAS_SENSP_ACQUISITION = 0xFF
BIAS_SENSN_ACQUISITION = 0xFF

LEADOFF_CURRENT_A = {
    LOFF_MAG_6NA: 6e-9,
    LOFF_MAG_24NA: 24e-9,
    LOFF_MAG_6UA: 6e-6,
    LOFF_MAG_24UA: 24e-6,
}

# The AC lead-off tone is derived from fCLK = 2.048 MHz:
#   7.8125 Hz = fCLK / 2**18,  31.25 Hz = fCLK / 2**16
# and fDR = fCLK / 8192 = 250 SPS, so 31.25 Hz is exactly fDR / 8. That makes it
# coherent with the sample clock: any window length that is a multiple of 8
# samples puts the tone on an exact DFT bin, with no leakage and no window
# function. It also sits clear of 50/60 Hz mains and their harmonics.
LEADOFF_TONE_HZ = {
    LOFF_FREQ_7p8HZ: 7.8125,
    LOFF_FREQ_31p2HZ: 31.25,
    LOFF_FREQ_FS_4: ADS_SAMPLE_RATE_HZ / 4.0,
}

# The lead-off source is a square wave of amplitude I, so its fundamental has
# amplitude (4/pi) * I. Everything downstream measures the fundamental only.
SQUARE_WAVE_FUNDAMENTAL = 4.0 / math.pi


def loff_register(comp_th=LOFF_COMP_TH_95_5,
                  current=LOFF_MAG_6NA,
                  frequency=LOFF_FREQ_31p2HZ):
    """Pack the LOFF register the same way ads1299_configure_leadoff() does."""
    if comp_th & ~0xE0:
        raise ValueError(f"comp_th 0x{comp_th:02X} is not a COMP_TH[2:0] value")
    if current & ~0x0C:
        raise ValueError(f"current 0x{current:02X} is not an ILEAD_OFF[1:0] value")
    if frequency & ~0x03:
        raise ValueError(f"frequency 0x{frequency:02X} is not a FLEAD_OFF[1:0] value")
    return comp_th | current | frequency


# What init_ads1299() leaves in LOFF. Sending this with sensp = sensn = 0
# restores plain acquisition with no injection.
LOFF_DEFAULT = loff_register()
assert LOFF_DEFAULT == 0x02, "LOFF default drifted from init_ads1299()"


class LeadoffTopology(NamedTuple):
    """The six registers that decide where the injected current returns.

    Absolute values, never deltas: the firmware keeps no saved state, so
    restoring is just another request carrying `acquisition()`.
    """

    flip: int = LOFF_FLIP_ACQUISITION             # LOFF_FLIP   (0x11)
    config3: int = CONFIG3_DEFAULT                # CONFIG3     (0x03)
    bias_sensp: int = BIAS_SENSP_ACQUISITION      # BIAS_SENSP  (0x0D)
    bias_sensn: int = BIAS_SENSN_ACQUISITION      # BIAS_SENSN  (0x0E)
    chn_mask: int = 0x00                          # which CHnSET to overwrite
    chn_value: int = CHNSET_ACQUISITION           # value for those CHnSET

    @classmethod
    def acquisition(cls, bias_sensp=BIAS_SENSP_ACQUISITION,
                    bias_sensn=BIAS_SENSN_ACQUISITION):
        """Every topology register back to what init_ads1299() wrote.

        Pass the board's acquisition BIAS masks (CMD_ACQ_BIAS) when a host has
        narrowed them, so a restore lands on that baseline rather than 0xFF.
        """
        return cls(bias_sensp=bias_sensp, bias_sensn=bias_sensn,
                   chn_mask=0xFF, chn_value=CHNSET_ACQUISITION)

    @classmethod
    def biasin_return(cls, carrier_channel):
        """Route the return current through the BIAS electrode.

        The bias amplifier is powered down so BIASOUT is a passive wire to the
        body electrode, and BIASIN is driven onto `carrier_channel`'s P node
        (MUX = 110, SBAS499C 9.3.2.4.1) with SRB2 open there. The reference
        electrode is left current-free, which is what keeps Z_ref out of every
        channel reading.

        LOFF_FLIP is all ones so the loop runs in the direction this board is
        drawn in -- the scalp electrode sources and BIASIN sinks:

            AVDD -> INkN -> electrode k -> body -> BIAS electrode
                 -> BIASOUT -> BIASIN -> INcP -> AVSS

        Table 22 gives FLIP = 1 as "INnP is pulled to AVSS and INnN pulled to
        AVDD", and each channel's bit governs its own two pins, so one static
        0xFF covers both roles: the measured channel uses only its N pin and the
        carrier only its P pin. In AC lead-off mode the chopper swaps the rails
        every half cycle regardless, so FLIP only fixes which half comes first
        and the magnitude-only Goertzel cannot see it. It is set anyway so the
        registers read the way the circuit is described.
        """
        if not 1 <= carrier_channel <= 8:
            raise ValueError("carrier_channel must be 1..8")
        return cls(
            flip=0xFF,
            config3=CONFIG3_BIAS_OFF,
            bias_sensp=0x00,
            bias_sensn=0x00,
            chn_mask=1 << (carrier_channel - 1),
            chn_value=CHNSET_BIASIN_CARRIER,
        )

    def is_acquisition(self):
        return self == LeadoffTopology.acquisition()


def goertzel_amplitude(samples, f0, fs):
    """Complex amplitude of the f0 component of `samples`, via one Goertzel bin.

    Returns a complex number whose magnitude is the amplitude (not RMS, not
    peak-to-peak) of that component in the same units as `samples`.

    Accurate only when f0 * len(samples) / fs is an integer -- i.e. when the
    tone is coherent with the window. That is exactly why the 31.25 Hz tone and
    a window length that is a multiple of 8 are used together; see
    LEADOFF_TONE_HZ. A non-coherent window leaks and reads low.
    """
    n = len(samples)
    if n == 0:
        raise ValueError("no samples")
    k = f0 * n / fs
    omega = 2.0 * math.pi * k / n
    cos_w = math.cos(omega)
    coeff = 2.0 * cos_w

    s_prev = 0.0
    s_prev2 = 0.0
    for value in samples:
        s = value + coeff * s_prev - s_prev2
        s_prev2 = s_prev
        s_prev = s

    real = s_prev - s_prev2 * cos_w
    imag = s_prev2 * math.sin(omega)
    # 2/n turns the one-sided bin into a real amplitude.
    return complex(real, imag) * (2.0 / n)


def impedance_ohms(amplitude_v, current_a, series_ohm=0.0):
    """Electrode impedance from the measured fundamental amplitude.

        Z = A * pi / (4 * I) - R_series

    `amplitude_v` is the amplitude of the injected tone in volts referred to the
    electrode (i.e. after the PGA gain has been divided out). Never returns a
    negative value: a reading below R_series is reported as 0.
    """
    if current_a <= 0.0:
        raise ValueError("current must be positive")
    z = abs(amplitude_v) / (SQUARE_WAVE_FUNDAMENTAL * current_a) - series_ohm
    return max(z, 0.0)


def crc16_ccitt(data: bytes) -> int:
    """CRC16-CCITT, poly 0x1021, init 0xFFFF, no reflection, no final XOR.

    Frozen: the firmware computes this over the first 726 bytes of the packet.
    """
    crc = 0xFFFF
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1
        crc &= 0xFFFF
    return crc


class PacketBuffer:
    """Sequential reassembly of the 4-byte-prefixed BLE fragments.

    The framing carries no block identifier, so fragments can only be
    reassembled sequentially: index 1 opens a block, every later fragment must
    be exactly one past what is held, and the block is emitted once full.
    Anything else abandons the block in flight rather than mixing fragments
    from two different blocks.

    Keying on total_chunks instead (which is constant at 4) makes every block
    share one slot, so a single lost fragment corrupts the following block too.

    Firmware retransmission fits this shape: on a partial send failure
    ble_transmission.c leaves ble_consumed_tail unadvanced and re-sends from
    index 1, which simply reopens the block. CRC16 is the backstop.
    """

    def __init__(self):
        self.current = []
        self.current_total = 0
        self.blocks_completed = 0
        self.blocks_dropped = 0

    def _abandon(self):
        if self.current:
            self.blocks_dropped += 1
        self.current = []
        self.current_total = 0

    def add_chunk(self, total_chunks: int, chunk_num: int, data: bytes):
        """Feed one fragment. Returns (complete, block_bytes)."""
        if total_chunks < 1 or chunk_num < 1 or chunk_num > total_chunks:
            self._abandon()
            return False, b""

        if chunk_num == 1:
            self._abandon()
            self.current_total = total_chunks
            self.current = [bytes(data)]
        else:
            in_sequence = (
                self.current
                and total_chunks == self.current_total
                and chunk_num == len(self.current) + 1
            )
            if not in_sequence:
                self._abandon()
                return False, b""
            self.current.append(bytes(data))

        if len(self.current) == self.current_total:
            block = b"".join(self.current)
            self.current = []
            self.current_total = 0
            self.blocks_completed += 1
            return True, block

        return False, b""


class AdsPacket:
    """One decoded 728-byte ADS1299 block."""

    __slots__ = ("counter", "samples", "timestamps")

    def __init__(self, counter, samples, timestamps):
        self.counter = counter
        self.samples = samples        # list of 20 lists of 8 ints (raw counts)
        self.timestamps = timestamps  # list of 20 floats, boot-relative seconds


def parse_ads_packet(data: bytes):
    """Decode a reassembled block, or return None if it is not a valid packet.

    Rejects wrong lengths, a wrong 0xAAAA header, and CRC16 mismatches.
    """
    if len(data) != ADS_PACKET_SIZE:
        return None
    if struct.unpack_from(">H", data, 0)[0] != ADS_PACKET_HEADER:
        return None
    if crc16_ccitt(data[:-2]) != struct.unpack_from("<H", data, ADS_PACKET_SIZE - 2)[0]:
        return None

    counter = struct.unpack_from("<I", data, 2)[0]
    flat = _ADS_BODY.unpack_from(data, 6)
    n = SAMPLES_PER_BLOCK * ADS_CHANNELS
    channels = flat[:n]
    timestamps = list(flat[n:])
    samples = [list(channels[s * ADS_CHANNELS:(s + 1) * ADS_CHANNELS])
               for s in range(SAMPLES_PER_BLOCK)]
    return AdsPacket(counter, samples, timestamps)


def build_ads_packet(counter, samples, timestamps):
    """Build a valid 728-byte packet. Used by the tests, not on the hot path."""
    flat = [value for sample in samples for value in sample]
    body = struct.pack(">H", ADS_PACKET_HEADER) + struct.pack("<I", counter) \
        + _ADS_BODY.pack(*flat, *timestamps)
    return body + struct.pack("<H", crc16_ccitt(body))


# ── Time-sync math ───────────────────────────────────────────────────────────
def ntp_offset_delay(t1, recv_us, send_us, t4):
    """NTP-style offset and round-trip delay for one CMD_TIME_SYNC probe.

    t1, t4    PC Unix seconds, just before the write and just after the reply.
    recv_us   board esp_timer microseconds when it handled the write.
    send_us   board esp_timer microseconds just before it notified the reply.

    Returns (offset, delay) where:
      offset = device_uptime - pc_unix, so device_uptime = pc_unix + offset
      delay  = round-trip time with the board's own processing time removed

    Both are the standard NTP estimators. The offset is exact on a symmetric
    link; on an asymmetric one it is biased by exactly (d_up - d_down) / 2.
    """
    t2 = recv_us / 1e6
    t3 = send_us / 1e6
    delay = (t4 - t1) - (t3 - t2)
    offset = ((t2 - t1) + (t3 - t4)) / 2.0
    return offset, delay


def anchor_uptime_for(t_anchor, offset):
    """Device uptime corresponding to the shared PC instant t_anchor.

    This is what goes into CMD_SET_TIME_AT alongside t_anchor. The firmware
    then stores time_offset = t_anchor - uptime, so a record's absolute time is
    record_uptime + time_offset -- which lands back on the PC clock.
    """
    return t_anchor + offset


def best_round(rounds):
    """Pick the probe round with the smallest delay.

    Minimum delay is the standard choice: the least-delayed round is the one
    least distorted by queueing, so its offset estimate is the least biased.
    `rounds` is a sequence of (offset, delay); returns the winning pair.
    """
    finite = [r for r in rounds if math.isfinite(r[1])]
    if not finite:
        raise ValueError("no usable probe rounds")
    return min(finite, key=lambda r: r[1])
