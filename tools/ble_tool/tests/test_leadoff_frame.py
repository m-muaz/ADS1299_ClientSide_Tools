#!/usr/bin/env python3
"""CMD_LEADOFF (0x06) wire format and LOFF register packing.

These pin the host side of the contract in
components/ble_service/include/ble_module.h and
components/ads1299/include/AD1299.h. A drift on either side fails here rather
than in a session.
"""

import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import exg_ble_protocol as proto          # noqa: E402


class FrameTests(unittest.TestCase):
    def test_request_is_six_bytes(self):
        # 6 fits SPP_CMD_MAX_LEN (20) and the default 23-byte ATT MTU, so the
        # command works before MTU negotiation.
        self.assertEqual(proto.LEADOFF_SET_SIZE, 6)
        self.assertLessEqual(proto.LEADOFF_SET_SIZE, 20)

    def test_ack_is_nine_bytes(self):
        self.assertEqual(proto.LEADOFF_ACK_SIZE, 9)
        self.assertLessEqual(proto.LEADOFF_ACK_SIZE, 20)

    def test_opcode_does_not_collide(self):
        opcodes = {proto.CMD_START_STREAM, proto.CMD_STOP_STREAM,
                   proto.CMD_TIME_SYNC, proto.CMD_SET_TIME,
                   proto.CMD_SET_TIME_AT, proto.CMD_LEADOFF,
                   proto.CMD_SESSION_STATE, proto.CMD_ACQ_BIAS,
                   proto.CMD_META_IMPEDANCE}
        self.assertEqual(len(opcodes), 9)
        self.assertEqual(proto.CMD_LEADOFF, 0x06)
        self.assertEqual(proto.CMD_SESSION_STATE, 0x07)

    def test_meta_impedance_frame_fits_the_command_characteristic(self):
        frame = proto.meta_impedance_frame(
            proto.META_SOURCE_PREFLIGHT, 3, "WARN", 45_600.0, 24.0)
        self.assertEqual(len(frame), proto.META_IMPEDANCE_SIZE)
        self.assertLessEqual(len(frame), 20)
        self.assertEqual(frame[:4], bytes([0x09, 0, 3, 1]))
        _op, _src, _ch, _v, current_na, ohm = proto.META_IMPEDANCE.unpack(frame)
        self.assertEqual(current_na, 24)
        self.assertAlmostEqual(ohm, 45_600.0, places=1)

    def test_meta_impedance_frame_sends_railed_and_inf_as_minus_one(self):
        for ohm in (float("inf"), float("nan"), -5.0):
            frame = proto.meta_impedance_frame(
                proto.META_SOURCE_MANUAL, proto.META_REFERENCE_CHANNEL,
                "OPEN", ohm, 6.0)
            self.assertEqual(proto.META_IMPEDANCE.unpack(frame)[5], -1.0)

    def test_session_state_frames_fill_but_do_not_exceed_default_mtu(self):
        request = proto.SESSION_STATE_SET.pack(
            proto.CMD_SESSION_STATE, proto.SESSION_RECORDING,
            proto.SESSION_FLAG_SCHEDULED, 1_800_000_000.0, 123.5)
        ack = proto.SESSION_STATE_ACK.pack(
            proto.CMD_SESSION_STATE, proto.SESSION_STATUS_OK,
            proto.SESSION_PREPARE, proto.SESSION_FLAG_SCHEDULED,
            1_800_000_000.0, 123.5)
        self.assertEqual(len(request), 19)
        self.assertEqual(len(ack), 20)
        self.assertLessEqual(len(request), 20)
        self.assertLessEqual(len(ack), 20)
        self.assertEqual(proto.SESSION_STATE_SET.unpack(request)[4], 123.5)

    def test_request_round_trips(self):
        frame = proto.LEADOFF_SET.pack(proto.CMD_LEADOFF, 0x02, 0x01, 0x00, 0x00, 0)
        self.assertEqual(len(frame), 6)
        self.assertEqual(frame[0], proto.CMD_LEADOFF)
        opcode, loff, sensp, sensn, config4, flags = proto.LEADOFF_SET.unpack(frame)
        self.assertEqual((opcode, loff, sensp, sensn, config4, flags),
                         (0x06, 0x02, 0x01, 0x00, 0x00, 0))

    def test_ack_round_trips(self):
        ack = proto.LEADOFF_ACK.pack(proto.CMD_LEADOFF, proto.LEADOFF_STATUS_OK,
                                     0x02, 0x08, 0x00, 0x00, 0x00, 0x00, 0)
        fields = proto.LEADOFF_ACK.unpack(ack)
        self.assertEqual(fields[0], proto.CMD_LEADOFF)
        self.assertEqual(fields[1], proto.LEADOFF_STATUS_OK)
        self.assertEqual(fields[3], 0x08)      # sensp read back

    def test_the_topology_request_fits_one_write(self):
        # 12 fits SPP_CMD_MAX_LEN (20) and the default 23-byte ATT MTU, so the
        # extended form needs no MTU negotiation either.
        self.assertEqual(proto.LEADOFF_SET_TOPO_SIZE, 12)
        self.assertLessEqual(proto.LEADOFF_SET_TOPO_SIZE, 20)
        self.assertLessEqual(proto.LEADOFF_ACK_FULL_SIZE, 20)

    def test_the_topology_request_extends_the_plain_one(self):
        # The first six bytes must mean the same thing in both forms, so
        # firmware that only knows the short request still parses them.
        common = (proto.CMD_LEADOFF, 0x02, 0x80, 0x01, 0x00)
        short = proto.LEADOFF_SET.pack(*common, 0)
        long = proto.LEADOFF_SET_TOPO.pack(
            *common, proto.LEADOFF_FLAG_TOPOLOGY,
            *proto.LeadoffTopology.biasin_return(8))
        self.assertEqual(short[:5], long[:5])
        self.assertEqual(long[5] & proto.LEADOFF_FLAG_TOPOLOGY,
                         proto.LEADOFF_FLAG_TOPOLOGY)
        self.assertEqual(short[5] & proto.LEADOFF_FLAG_TOPOLOGY, 0)

    def test_the_topology_block_round_trips(self):
        topology = proto.LeadoffTopology.biasin_return(8)
        frame = proto.LEADOFF_SET_TOPO.pack(
            proto.CMD_LEADOFF, 0x02, 0x80, 0x01, 0x00,
            proto.LEADOFF_FLAG_TOPOLOGY, *topology)
        self.assertEqual(proto.LeadoffTopology(*proto.LEADOFF_SET_TOPO.unpack(frame)[6:]),
                         topology)

    def test_the_full_ack_extends_the_short_one(self):
        # Byte 8 was a reserved pad in the 9-byte ACK and now carries CONFIG3, so
        # the prefix a short parser reads is unchanged.
        full = proto.LEADOFF_ACK_FULL.pack(
            proto.CMD_LEADOFF, proto.LEADOFF_STATUS_OK,
            0x02, 0x80, 0x01, 0x00, 0x00, 0x00,
            proto.CONFIG3_BIAS_OFF, 0x00, 0x00, 0x00, proto.CHNSET_BIASIN_CARRIER)
        self.assertEqual(len(full), 13)
        prefix = proto.LEADOFF_ACK.unpack(full[:proto.LEADOFF_ACK_SIZE])
        self.assertEqual(prefix[1], proto.LEADOFF_STATUS_OK)
        self.assertEqual(prefix[3], 0x80)      # sensp read back
        self.assertEqual(full[8], proto.CONFIG3_BIAS_OFF)

    def test_acquisition_topology_matches_the_firmware_defaults(self):
        acquisition = proto.LeadoffTopology.acquisition()
        self.assertTrue(acquisition.is_acquisition())
        self.assertEqual(acquisition.config3, 0xEC)
        self.assertEqual(acquisition.flip, 0xFF)
        self.assertEqual(acquisition.bias_sensp, 0xFF)
        self.assertEqual(acquisition.chn_value, 0x68)
        self.assertEqual(acquisition.bias_sensn, 0xFF)
        self.assertEqual(acquisition.chn_mask, 0xFF)

    def test_the_biasin_carrier_powers_the_bias_amplifier_down(self):
        topology = proto.LeadoffTopology.biasin_return(3)
        self.assertFalse(topology.is_acquisition())
        # Clearing BIAS_SENS* alone would leave the amplifier open-loop and
        # railed, still low-impedance enough to swallow a 6 nA injection.
        self.assertFalse(topology.config3 & proto.CONFIG3_PD_BIAS)
        self.assertEqual(topology.chn_mask, 0x04)
        self.assertFalse(topology.chn_value & proto.CHNSET_SRB2_CLOSED)
        self.assertEqual(topology.chn_value & 0x07, proto.CHNSET_MUX_BIAS_DRP)

    def test_the_carrier_channel_is_range_checked(self):
        for bad in (0, 9, -1):
            with self.assertRaises(ValueError):
                proto.LeadoffTopology.biasin_return(bad)

    def test_short_frames_are_rejected(self):
        for length in (0, 5, 8):
            with self.assertRaises(struct.error):
                proto.LEADOFF_ACK.unpack(b"\x06" * length)

    def test_every_status_code_has_text(self):
        for status in (proto.LEADOFF_STATUS_OK, proto.LEADOFF_STATUS_BAD_LENGTH,
                       proto.LEADOFF_STATUS_TIMEOUT, proto.LEADOFF_STATUS_MISMATCH,
                       proto.LEADOFF_STATUS_ERROR):
            self.assertIn(status, proto.LEADOFF_STATUS_TEXT)
        self.assertEqual(len(set(proto.LEADOFF_STATUS_TEXT)), 5)


class LoffRegisterTests(unittest.TestCase):
    def test_default_matches_init_ads1299(self):
        # AD1299.c:350-355 writes COMP_TH_95_5 | MAG_6NA | FREQ_31p2HZ.
        self.assertEqual(
            proto.loff_register(proto.LOFF_COMP_TH_95_5, proto.LOFF_MAG_6NA,
                                proto.LOFF_FREQ_31p2HZ),
            0x02)
        self.assertEqual(proto.LOFF_DEFAULT, 0x02)

    def test_fields_occupy_their_own_bits(self):
        packed = proto.loff_register(proto.LOFF_COMP_TH_70_30,
                                     proto.LOFF_MAG_24UA,
                                     proto.LOFF_FREQ_FS_4)
        self.assertEqual(packed, 0xEF)
        self.assertEqual(packed & 0xE0, proto.LOFF_COMP_TH_70_30)
        self.assertEqual(packed & 0x0C, proto.LOFF_MAG_24UA)
        self.assertEqual(packed & 0x03, proto.LOFF_FREQ_FS_4)

    def test_bit_4_stays_clear(self):
        # LOFF bit 4 is reserved on the ADS1299 and must be written 0.
        for comp in (proto.LOFF_COMP_TH_95_5, proto.LOFF_COMP_TH_85_15,
                     proto.LOFF_COMP_TH_70_30):
            for mag in proto.LEADOFF_CURRENT_A:
                for freq in (0x00, 0x01, 0x02, 0x03):
                    self.assertEqual(proto.loff_register(comp, mag, freq) & 0x10, 0)

    def test_out_of_range_fields_are_rejected(self):
        with self.assertRaises(ValueError):
            proto.loff_register(comp_th=0x01)          # not a COMP_TH value
        with self.assertRaises(ValueError):
            proto.loff_register(current=0x03)          # not an ILEAD_OFF value
        with self.assertRaises(ValueError):
            proto.loff_register(frequency=0x04)        # not an FLEAD_OFF value

    def test_current_table_is_complete(self):
        self.assertEqual(
            proto.LEADOFF_CURRENT_A,
            {0x00: 6e-9, 0x04: 24e-9, 0x08: 6e-6, 0x0C: 24e-6})

    def test_tone_frequencies_are_derived_from_the_master_clock(self):
        # fCLK = 2.048 MHz; fDR = fCLK / 8192 = 250 SPS.
        f_clk = 2.048e6
        self.assertAlmostEqual(proto.ADS_SAMPLE_RATE_HZ, f_clk / 8192, places=9)
        self.assertAlmostEqual(proto.LEADOFF_TONE_HZ[proto.LOFF_FREQ_7p8HZ],
                               f_clk / 2 ** 18, places=9)
        self.assertAlmostEqual(proto.LEADOFF_TONE_HZ[proto.LOFF_FREQ_31p2HZ],
                               f_clk / 2 ** 16, places=9)
        # The property everything else depends on.
        self.assertAlmostEqual(proto.LEADOFF_TONE_HZ[proto.LOFF_FREQ_31p2HZ] * 8,
                               proto.ADS_SAMPLE_RATE_HZ, places=9)

    def test_config4_bit_is_bit_one(self):
        self.assertEqual(proto.CONFIG4_PD_LOFF_COMP, 0x02)


class FrozenAbiTests(unittest.TestCase):
    def test_leadoff_does_not_touch_the_data_packet(self):
        # The whole design rests on this: impedance rides in the existing
        # stream, so the openBCI_GUI wire format is untouched.
        self.assertEqual(proto.ADS_PACKET_SIZE, 728)
        self.assertEqual(proto.SAMPLES_PER_BLOCK, 20)
        self.assertEqual(proto.ADS_CHANNELS, 8)

    def test_counts_to_volts_is_input_referred(self):
        # ADS_COUNTS_TO_V already carries 1/GAIN, so the impedance math must not
        # divide by the gain a second time.
        self.assertAlmostEqual(
            proto.ADS_COUNTS_TO_V,
            (2 * proto.ADS_VREF / proto.ADS_GAIN) / 2 ** 24, places=18)


if __name__ == "__main__":
    unittest.main()
