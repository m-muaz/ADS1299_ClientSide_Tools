#!/usr/bin/env python3
"""Hardware-free checks for the generalized one/many-board start barrier."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ble_data_provider as single  # noqa: E402
import exg_ble_protocol as proto  # noqa: E402
import multi_exg_recorder as multi  # noqa: E402


class FakeSession:
    def __init__(self, anchor_uptime):
        self.anchor_uptime = anchor_uptime


class FakeController:
    def __init__(self, query_result=None, query_error=None):
        self.query_result = query_result
        self.query_error = query_error
        self.set_states = []
        self.session_state = proto.SESSION_QUALIFYING

    async def query_session_state(self):
        if self.query_error is not None:
            raise self.query_error
        state, flags, unix_time, uptime_s = self.query_result
        self.session_state = state
        return state, flags, unix_time, uptime_s

    async def set_session_state(self, state):
        self.set_states.append(state)
        self.session_state = state


class SessionStateProtocolTests(unittest.TestCase):
    def test_state_values_are_stable(self):
        self.assertEqual(
            [proto.SESSION_QUALIFYING, proto.SESSION_ARMED,
             proto.SESSION_SETTLING, proto.SESSION_RECORDING,
             proto.SESSION_FAULT],
            [0, 1, 2, 3, 4])

    def test_one_board_target_preserves_elapsed_time_from_anchor(self):
        board = FakeSession(anchor_uptime=100.25)
        target = multi.recording_target_uptime(
            board, t_anchor=1_800_000_000.0,
            t_start=1_800_000_003.5)
        self.assertEqual(target, 103.75)

    def test_two_boards_share_unix_start_but_keep_independent_uptimes(self):
        anchor = 1_800_000_000.0
        start = anchor + 2.0
        board_a = FakeSession(anchor_uptime=50.125)
        board_b = FakeSession(anchor_uptime=912.875)
        target_a = multi.recording_target_uptime(board_a, anchor, start)
        target_b = multi.recording_target_uptime(board_b, anchor, start)
        self.assertEqual(target_a, 52.125)
        self.assertEqual(target_b, 914.875)
        self.assertEqual(target_a - board_a.anchor_uptime,
                         target_b - board_b.anchor_uptime)
        self.assertNotEqual(target_a, target_b)

    def test_single_board_reconnect_adopts_recording_without_resetting(self):
        controller = FakeController(
            query_result=(proto.SESSION_RECORDING, 0, 0.0, 0.0))
        import asyncio
        asyncio.run(single.BLEController.adopt_or_initialize_session_state(
            controller))
        self.assertEqual(controller.session_state, proto.SESSION_RECORDING)
        self.assertEqual(controller.set_states, [])

    def test_single_board_reconnect_initializes_when_query_fails(self):
        controller = FakeController(query_error=RuntimeError("old firmware"))
        import asyncio
        asyncio.run(single.BLEController.adopt_or_initialize_session_state(
            controller))
        self.assertEqual(controller.session_state, proto.SESSION_QUALIFYING)
        self.assertEqual(controller.set_states, [proto.SESSION_QUALIFYING])


if __name__ == "__main__":
    unittest.main()
