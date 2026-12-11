#!/usr/bin/env python3
"""ble_data_provider's preflight plumbing, against a fake BLE client.

Covers the CMD_ACQ_BIAS round trip, the recording gate and start/stop,
impedance rows sent to meta.txt, CSV/UDP suspension while the preflight runs,
and spotting a rebooted board on reconnect. The preflight
logic itself is tested in test_preflight.py.
"""

import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ble_data_provider as provider      # noqa: E402
import exg_ble_protocol as proto          # noqa: E402
import impedance                          # noqa: E402
import preflight                          # noqa: E402


class FakeClient:
    """Answers CMD_ACQ_BIAS and CMD_META_IMPEDANCE on the status
    characteristic like the firmware."""

    def __init__(self, masks=(0xFF, 0xFF), status=proto.ACQ_BIAS_STATUS_OK):
        self.masks = masks
        self.status = status
        self.handler = None
        self.frames = []

    async def start_notify(self, _uuid, handler):
        self.handler = handler

    async def stop_notify(self, _uuid):
        self.handler = None

    async def write_gatt_char(self, _uuid, frame, response=None):
        self.frames.append(bytes(frame))
        if frame[0] == proto.CMD_META_IMPEDANCE:
            self.handler(None, bytearray([proto.CMD_META_IMPEDANCE,
                                          proto.META_IMPEDANCE_STATUS_OK]))
            return
        if frame[0] != proto.CMD_ACQ_BIAS:
            return
        if len(frame) == 3 and self.status == proto.ACQ_BIAS_STATUS_OK:
            self.masks = (frame[1], frame[2])
        ack = proto.ACQ_BIAS_ACK.pack(proto.CMD_ACQ_BIAS, self.status, *self.masks)
        self.handler(None, bytearray(ack))


def controller(client=None):
    ctl = provider.BLEController()
    ctl.client = client or FakeClient()
    ctl.data_streaming = True
    ctl.is_connected = True
    return ctl


def reading(channel, kohm, verdict, railed=False, name=None):
    return impedance.ChannelResult(
        channel=channel, impedance_ohm=kohm * 1e3, amplitude_v=0.0,
        amplitude_counts=0.0, railed=railed, verdict=verdict, name=name)


def passed_result(mask=0x40):
    return preflight.PreflightResult(previous_mask=(0xFF, 0xFF),
                                     applied_mask=(mask, mask))


class AcqBiasCommandTest(unittest.TestCase):
    def test_query_and_set_round_trip(self):
        client = FakeClient()
        ctl = controller(client)
        self.assertEqual(asyncio.run(ctl.query_acquisition_bias()), (0xFF, 0xFF))
        self.assertEqual(client.frames[-1], proto.ACQ_BIAS_QUERY)
        status, sensp, sensn = asyncio.run(ctl.set_acquisition_bias(0x40, 0x40))
        self.assertEqual((status, sensp, sensn), (proto.ACQ_BIAS_STATUS_OK, 0x40, 0x40))
        self.assertEqual(client.frames[-1], bytes([0x08, 0x40, 0x40]))
        self.assertEqual(ctl.acquisition_bias, (0x40, 0x40))

    def test_refused_set_keeps_the_known_masks(self):
        ctl = controller(FakeClient(status=proto.ACQ_BIAS_STATUS_RECORDING))
        ctl.acquisition_bias = (0xFF, 0xFF)
        status, _p, _n = asyncio.run(ctl.set_acquisition_bias(0x40, 0x40))
        self.assertEqual(status, proto.ACQ_BIAS_STATUS_RECORDING)
        self.assertEqual(ctl.acquisition_bias, (0xFF, 0xFF))


class RecordingGateTest(unittest.TestCase):
    def test_blocked_until_the_preflight_passes(self):
        ctl = controller()
        self.assertIn("preflight", ctl.recording_blocked_reason())
        ctl.preflight_result = preflight.PreflightResult(error="boom")
        self.assertIn("preflight", ctl.recording_blocked_reason())
        ctl.preflight_result = passed_result()
        self.assertIsNone(ctl.recording_blocked_reason())

    def test_override_and_skip_open_the_gate(self):
        ctl = controller()
        ctl.preflight_override = True
        self.assertIsNone(ctl.recording_blocked_reason())
        ctl = controller()
        ctl.preflight_enabled = False
        self.assertIsNone(ctl.recording_blocked_reason())

    def test_needs_a_connected_board_that_is_not_recording(self):
        ctl = controller()
        ctl.preflight_override = True
        ctl.is_connected = False
        self.assertIn("not connected", ctl.recording_blocked_reason())
        ctl.is_connected = True
        ctl.session_state = proto.SESSION_RECORDING
        self.assertIn("already RECORDING", ctl.recording_blocked_reason())

    def test_start_refuses_without_touching_the_board(self):
        client = FakeClient()
        ctl = controller(client)
        with self.assertRaises(RuntimeError):
            asyncio.run(ctl.start_recording())
        self.assertEqual(client.frames, [])

    def test_start_goes_straight_from_prepare(self):
        ctl = controller()
        ctl.preflight_override = True
        with mock.patch.object(ctl, "schedule_recording_start",
                               mock.AsyncMock(return_value=12.5)) as start:
            self.assertEqual(asyncio.run(ctl.start_recording()), 12.5)
        start.assert_awaited_once()

    def test_stop_returns_to_prepare_and_closes_the_csv_copy(self):
        ctl = controller()
        ctl.session_state = proto.SESSION_RECORDING
        ctl.save_data = True
        states = []

        async def fake_state(state, *args, **kwargs):
            states.append(state)
            ctl.session_state = state

        with mock.patch.object(ctl, "set_session_state", fake_state):
            asyncio.run(ctl.stop_recording())
        self.assertEqual(states, [proto.SESSION_PREPARE])
        self.assertFalse(ctl.save_data)


class ImpedanceMetaTest(unittest.TestCase):
    def test_one_frame_per_electrode_reference_as_channel_zero(self):
        client = FakeClient()
        ctl = controller(client)
        rows = [reading(1, 12.4, impedance.VERDICT_GOOD),
                reading(2, 0.0, impedance.VERDICT_OPEN, railed=True),
                reading(8, 900.0, impedance.VERDICT_FAIL,
                        name=impedance.BIAS_LABEL),
                reading(1, 8.9, impedance.VERDICT_GOOD,
                        name=impedance.REFERENCE_LABEL)]
        # The current is pinned, not the default, so the frame provably
        # records the configured value.
        written = asyncio.run(ctl.write_impedance_meta(
            rows, proto.META_SOURCE_MANUAL,
            impedance.ImpedanceConfig(current_code=proto.LOFF_MAG_24NA)))
        self.assertEqual(written, 3)
        decoded = [proto.META_IMPEDANCE.unpack(f) for f in client.frames]
        self.assertEqual([(d[1], d[2], d[3], d[4]) for d in decoded],
                         [(1, 1, 0, 24), (1, 2, 3, 24), (1, 0, 0, 24)])
        self.assertAlmostEqual(decoded[0][5], 12400.0, places=1)
        self.assertEqual(decoded[1][5], -1.0)

    def test_failure_is_logged_not_raised(self):
        class Silent(FakeClient):
            async def write_gatt_char(self, _uuid, frame, response=None):
                raise RuntimeError("link lost")

        ctl = controller(Silent())
        rows = [reading(1, 12.4, impedance.VERDICT_GOOD)]
        self.assertEqual(asyncio.run(ctl.write_impedance_meta(
            rows, proto.META_SOURCE_MANUAL)), 0)

    def test_manual_sweep_refused_while_recording(self):
        ctl = controller()
        ctl.session_state = proto.SESSION_RECORDING
        with self.assertRaises(impedance.ImpedanceError):
            asyncio.run(ctl.run_impedance())


class MenuPhaseTest(unittest.TestCase):
    """The menu offers each command only in its board phase."""

    def run_menu(self, ctl, keys):
        provider.DataProvider.init()
        ctl.preflight_enabled = False      # no connect-time preflight
        printed = []
        # None = Esc (line_input.read_line)
        with mock.patch.object(provider, "read_line", side_effect=list(keys)), \
                mock.patch("builtins.print",
                           side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            asyncio.run(ctl.user_input_handler())
        return "\n".join(printed)

    def test_prepare_refuses_recording_commands_without_touching_the_board(self):
        client = FakeClient()
        ctl = controller(client)
        out = self.run_menu(ctl, ["s", "3", "q"])
        self.assertIn("Only while RECORDING", out)
        self.assertEqual(client.frames, [])
        self.assertFalse(ctl.save_data)

    def test_esc_at_the_main_menu_only_redraws(self):
        client = FakeClient()
        ctl = controller(client)
        out = self.run_menu(ctl, [None, "q"])
        self.assertNotIn("Unknown command", out)
        self.assertEqual(out.count("BLE Data Controller"), 2)
        self.assertEqual(client.frames, [])

    def test_recording_refuses_prepare_commands_and_quit_leaves_it_running(self):
        client = FakeClient()
        ctl = controller(client)
        ctl.session_state = proto.SESSION_RECORDING
        out = self.run_menu(ctl, ["6", "p", "r", "q"])
        self.assertIn("press s to stop", out)
        self.assertIn("keeps recording to SD", out)
        self.assertEqual(client.frames, [])

    def test_disconnected_board_refuses_board_commands(self):
        client = FakeClient()
        ctl = controller(client)
        ctl.is_connected = False
        out = self.run_menu(ctl, ["r", "6", "q"])
        self.assertIn("Not connected", out)
        self.assertEqual(client.frames, [])


class RunPreflightWrapperTest(unittest.TestCase):
    def test_suspends_csv_and_udp_and_records_the_result(self):
        ctl = controller()
        ctl.save_data = True
        provider.DataProvider.sharing_enabled = True
        seen = {}

        async def fake_preflight(session, _config, log=None, **_waits):
            seen["save"] = session.save_data
            seen["share"] = provider.DataProvider.sharing_enabled
            return passed_result()

        states = []

        async def fake_state(state, *args, **kwargs):
            states.append(state)

        with mock.patch.object(preflight, "run_preflight", fake_preflight), \
                mock.patch.object(ctl, "set_session_state", fake_state), \
                mock.patch("builtins.print"):
            result = asyncio.run(ctl.run_preflight())

        self.assertEqual(seen, {"save": False, "share": False})
        self.assertTrue(ctl.save_data)
        self.assertTrue(provider.DataProvider.sharing_enabled)
        self.assertEqual(states, [])
        self.assertTrue(result.passed)
        self.assertTrue(ctl.preflight_passed)

    def test_failed_preflight_turns_the_override_on_by_itself(self):
        ctl = controller()

        async def failing(session, _config, log=None):
            return preflight.PreflightResult(previous_mask=(0xFF, 0xFF),
                                             electrodes=impedance.BoardResult(
                                                 label="b", config_summary=""),
                                             mask=0, applied_mask=(0xFF, 0xFF))

        with mock.patch.object(preflight, "run_preflight", failing), \
                mock.patch("builtins.print"):
            result = asyncio.run(ctl.run_preflight())
        self.assertFalse(result.passed)
        self.assertTrue(ctl.preflight_override)
        self.assertIsNone(ctl.recording_blocked_reason())
        self.assertIn("override ON", ctl._preflight_status())

    def test_passing_preflight_clears_the_override(self):
        ctl = controller()
        ctl.preflight_override = True

        async def passing(session, _config, log=None):
            return passed_result()

        with mock.patch.object(preflight, "run_preflight", passing), \
                mock.patch("builtins.print"):
            asyncio.run(ctl.run_preflight())
        self.assertFalse(ctl.preflight_override)
        self.assertTrue(ctl.preflight_passed)

    def test_skipped_while_recording(self):
        ctl = controller()
        ctl.session_state = proto.SESSION_RECORDING
        with mock.patch.object(preflight, "run_preflight") as run:
            self.assertIsNone(asyncio.run(ctl.run_preflight()))
        run.assert_not_called()


class ReconnectTest(unittest.TestCase):
    def test_rebooted_board_invalidates_the_preflight(self):
        ctl = controller(FakeClient(masks=(0xFF, 0xFF)))
        ctl.preflight_result = passed_result(0x40)
        asyncio.run(ctl._check_bias_after_reconnect())
        self.assertIsNone(ctl.preflight_result)

    def test_kept_mask_keeps_the_preflight(self):
        ctl = controller(FakeClient(masks=(0x40, 0x40)))
        ctl.preflight_result = passed_result(0x40)
        asyncio.run(ctl._check_bias_after_reconnect())
        self.assertTrue(ctl.preflight_passed)


if __name__ == "__main__":
    unittest.main()
