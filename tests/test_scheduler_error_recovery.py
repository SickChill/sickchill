"""A failed run must not end a scheduler thread, and a failed forced run must not repeat."""

import datetime
import unittest
from unittest.mock import MagicMock, patch

from sickchill.helper.scheduler import Scheduler


def _scheduler(cycle_time, run_delay=datetime.timedelta(0)):
    sched = Scheduler(action=MagicMock(), cycleTime=cycle_time, run_delay=run_delay, threadName="TESTER")
    sched.enable = True
    return sched


def _stop_after(sched, waits):
    """Replace the one-second pause with a counter that stops the loop after ``waits`` pauses."""
    calls = []

    def wait(timeout=None):
        calls.append(timeout)
        if len(calls) >= waits:
            sched.stop.set()
        return sched.stop.is_set()

    return patch.object(sched.stop, "wait", side_effect=wait), calls


class SchedulerErrorRecoveryTests(unittest.TestCase):
    def test_thread_keeps_running_after_a_failed_run(self):
        # Due on every pass, so the second pass runs again after the first one fails.
        sched = _scheduler(datetime.timedelta(0))
        sched.action.run.side_effect = [RuntimeError("boom"), None]
        stop_patch, waits = _stop_after(sched, 2)

        with stop_patch, patch("sickchill.helper.scheduler.logger") as log:
            sched.run()

        self.assertEqual(sched.action.run.call_count, 2)
        errors = [call.args[0] for call in log.error.call_args_list]
        self.assertEqual(len(errors), 1)
        self.assertIn("TESTER", errors[0])
        self.assertIn("boom", errors[0])
        self.assertTrue(any("Traceback" in call.args[0] for call in log.debug.call_args_list))
        # The pause uses the stop event, so stopping the thread doesn't wait out the second.
        self.assertEqual(waits, [1, 1])

    def test_failed_forced_run_is_not_repeated(self):
        # Not due for an hour, so only the forced run can start the action.
        sched = _scheduler(datetime.timedelta(hours=1), run_delay=datetime.timedelta(hours=1))
        sched.action.run.side_effect = RuntimeError("boom")
        sched.force = True
        stop_patch, _waits = _stop_after(sched, 3)

        with stop_patch, patch("sickchill.helper.scheduler.logger") as log:
            sched.run()

        sched.action.run.assert_called_once_with(True)
        self.assertFalse(sched.force)
        self.assertEqual(log.error.call_count, 1)
        # Cleared on exit, as before.
        self.assertFalse(sched.stop.is_set())


if __name__ == "__main__":
    unittest.main()
