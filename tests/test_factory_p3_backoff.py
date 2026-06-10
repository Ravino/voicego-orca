# SPDX-License-Identifier: AGPL-3.0-or-later
"""P3 back-pressure tests — pin the 502 ERR QUEUE FULL handling.

Background. Forensics 2026-06-09 found that under fast voice/lang
navigation (38 voice/lang tuples × 75 ms with no cancel) voicegod's
per-(client_id, engine, voice) triple queues saturate and the server
replies 502 ERR QUEUE FULL. speechd raises SSIPCommandError(502, …)
on any non-2xx code; pre-P3 the factory's catch-all caught that and
routed through `_session_fallback`, marking the session degraded —
owner observed this as a flip to spd even though voicego was healthy
throughout.

P3 fix: `_send` recognises code 502 specifically and runs a bounded
retry (50 / 100 / 200 ms exponential), drops THIS utterance on
exhaustion, and does NOT mark the session degraded. Other 5xx codes
keep the session-degrade semantics. Diag emission is rate-limited so
a 50-event burst produces a handful of lines + one summary, not 50.

The tests use the in-tree `_FakeSSIPClient` + `_FactoryTestBase` so
no real socket is opened. We patch `time.sleep` inside the factory
module so the exponential backoff schedule does not slow the suite.
"""
from __future__ import annotations

import unittest
from unittest import mock

import speechd

from voicego_orca import factory

from tests.test_factory import _FactoryTestBase, _FakeSSIPClient


def _make_command_error(code: int, msg: str = "ERR") -> speechd.SSIPCommandError:
    """Build an SSIPCommandError carrying the desired wire code.

    The speechd constructor signature is (code, msg, data) — `data` is
    the originating command string and is irrelevant here."""
    return speechd.SSIPCommandError(code, msg, "SPEAK")


class _P3FixtureBase(_FactoryTestBase):
    """Adds a no-sleep patch so the 50/100/200 ms backoff schedule does
    not slow the test suite. Inherits the FakeSSIPClient/probe wiring."""

    def setUp(self) -> None:
        super().setUp()
        # The retry schedule uses `time.sleep`; stubbing it lets the
        # tests run synchronously while still exercising the loop
        # bookkeeping (attempt counts, last-exception tracking).
        self._sleep_patch = mock.patch.object(factory.time, "sleep", lambda _s: None)
        self._sleep_patch.start()

    def tearDown(self) -> None:
        self._sleep_patch.stop()
        super().tearDown()


class TestSend502RetriesWithBackoff(_P3FixtureBase):
    """502 is back-pressure — bounded retry, no session degrade."""

    def test_second_attempt_succeeds(self) -> None:
        """First call hits 502; the next attempt succeeds. The session
        stays healthy (no degrade flag) and the eventual return value
        is whatever the underlying client method produced."""
        conn = factory._SharedConnection.get()
        client = _FakeSSIPClient.instances[0]

        # Make `speak` 502 once, then succeed with a sentinel.
        results = [_make_command_error(502, "QUEUE FULL"), "speak-ok"]

        def flaky_speak(*args, **kwargs):
            r = results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch.object(client, "speak", side_effect=flaky_speak):
            result = conn._send(client.speak, "<speak>hello</speak>")

        self.assertEqual(result, "speak-ok")
        self.assertFalse(
            conn._session_degraded,
            "transient 502 must NOT degrade the session",
        )

    def test_503_or_410_does_not_run_502_retry(self) -> None:
        """Only code 502 triggers the back-pressure retry. A 410
        INVALID PARAM is a real error and must reach _session_fallback
        on first occurrence (no retries)."""
        conn = factory._SharedConnection.get()
        client = _FakeSSIPClient.instances[0]

        call_count = {"n": 0}

        def fail_410(*args, **kwargs):
            call_count["n"] += 1
            raise _make_command_error(410, "INVALID PARAM")

        with mock.patch.object(client, "speak", side_effect=fail_410):
            result = conn._send(client.speak, "<speak>x</speak>")

        self.assertIsNone(result)
        self.assertEqual(
            call_count["n"], 1,
            "non-502 SSIPCommandError must NOT trigger 502 retry loop",
        )
        self.assertTrue(
            conn._session_degraded,
            "non-502 command error is a session-degrade signal",
        )


class TestSend502Exhausted(_P3FixtureBase):
    """All retries exhausted: drop this utterance, session stays clean."""

    def test_502_exhaustion_returns_none_no_degrade(self) -> None:
        conn = factory._SharedConnection.get()
        client = _FakeSSIPClient.instances[0]

        call_count = {"n": 0}

        def always_502(*args, **kwargs):
            call_count["n"] += 1
            raise _make_command_error(502, "QUEUE FULL")

        with mock.patch.object(client, "speak", side_effect=always_502):
            result = conn._send(client.speak, "<speak>x</speak>")

        self.assertIsNone(result)
        # Initial attempt + (_QUEUE_FULL_RETRY_ATTEMPTS - 1) retries.
        self.assertEqual(call_count["n"], factory._QUEUE_FULL_RETRY_ATTEMPTS)
        self.assertFalse(
            conn._session_degraded,
            "back-pressure exhaustion drops the utterance but keeps "
            "the session healthy — the next utterance retries normally",
        )


class TestOther5xxStillTriggersSessionDegrade(_P3FixtureBase):
    """Non-502 5xx (e.g. 501) keeps the existing session-degrade semantics."""

    def test_501_degrades_session(self) -> None:
        conn = factory._SharedConnection.get()
        client = _FakeSSIPClient.instances[0]

        def fail_501(*args, **kwargs):
            raise _make_command_error(501, "INVALID COMMAND")

        with mock.patch.object(client, "speak", side_effect=fail_501):
            result = conn._send(client.speak, "<speak>x</speak>")

        self.assertIsNone(result)
        self.assertTrue(
            conn._session_degraded,
            "non-502 server errors still mark the session degraded "
            "(in-process only; P1 contract keeps disk untouched)",
        )


class TestDiagRateLimited(_P3FixtureBase):
    """A 50-event 502 burst must NOT produce 50 diag lines.

    Pre-P3 forensics observed 251 diag lines for one fast-nav burst.
    P3 cap: first `_QUEUE_FULL_DIAG_BURST_LOG` events log verbatim,
    after `_QUEUE_FULL_DIAG_SUMMARY_THRESHOLD` we summarise once per
    window."""

    def test_burst_logs_first_few_then_summarises(self) -> None:
        conn = factory._SharedConnection.get()
        client = _FakeSSIPClient.instances[0]

        # Capture every diag_warn call. The factory imports diag_warn
        # by name (`from .diag import diag_warn`), so patch on factory.
        with mock.patch.object(factory, "diag_warn") as mock_diag:
            def always_502(*args, **kwargs):
                raise _make_command_error(502, "QUEUE FULL")

            with mock.patch.object(client, "speak", side_effect=always_502):
                # 50 utterances all 502. Each triggers retry loop ⇒
                # multiple _record_queue_full calls per utterance.
                for _ in range(50):
                    conn._send(client.speak, "<speak>x</speak>")

        # Total diag_warn invocations across the burst. There are two
        # diag sources: _record_queue_full (rate-limited) and the
        # "retries exhausted" line emitted once per utterance.
        recorded_msgs = [c.args[0] for c in mock_diag.call_args_list]
        rate_limited = [m for m in recorded_msgs if "queue-full back-pressure (502)" in m and "exhausted" not in m]
        # The rate-limited stream must NOT scale linearly with the
        # 50 utterances × 3 attempts = 150 raw 502 events. We allow
        # at most _QUEUE_FULL_DIAG_BURST_LOG verbatim lines per window;
        # the test runs inside one window (monotonic time is real but
        # the loop finishes in milliseconds).
        self.assertLessEqual(
            len(rate_limited),
            factory._QUEUE_FULL_DIAG_BURST_LOG,
            f"rate-limit broken: {len(rate_limited)} verbatim 502 lines "
            f"(cap={factory._QUEUE_FULL_DIAG_BURST_LOG}); messages={rate_limited}",
        )
        # And the burst-counter must have crossed the summary threshold.
        self.assertGreater(
            conn._q_full_window_count,
            factory._QUEUE_FULL_DIAG_SUMMARY_THRESHOLD,
            "burst counter never crossed summary threshold; "
            "rate-limit accounting broken",
        )

    def test_reset_clears_burst_counter(self) -> None:
        """A real reconnect (`reset()`) is a fresh session for the
        rate-limiter too — the previous burst's counter is gone."""
        conn = factory._SharedConnection.get()
        client = _FakeSSIPClient.instances[0]

        def always_502(*args, **kwargs):
            raise _make_command_error(502, "QUEUE FULL")

        with mock.patch.object(client, "speak", side_effect=always_502):
            for _ in range(5):
                conn._send(client.speak, "<speak>x</speak>")

        self.assertGreater(conn._q_full_window_count, 0)
        conn.reset()
        self.assertEqual(conn._q_full_window_count, 0)
        self.assertEqual(conn._q_full_window_start, 0.0)


class TestFooterContract(_P3FixtureBase):
    """Sanity: a normal speak (no errors) still passes through unchanged."""

    def test_happy_path_unaffected(self) -> None:
        conn = factory._SharedConnection.get()
        client = _FakeSSIPClient.instances[0]

        # Stock _FakeSSIPClient.speak just records; no exception. The
        # P3 plumbing must NOT change the happy-path return value or
        # the session-degrade flag.
        conn._send(client.speak, "<speak>hi</speak>")
        speaks = [c for c in client.calls if c[0] == "speak"]
        self.assertEqual(len(speaks), 1)
        self.assertFalse(conn._session_degraded)
        self.assertEqual(conn._q_full_window_count, 0)


if __name__ == "__main__":
    unittest.main()
