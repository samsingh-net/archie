"""A send that meets a full courier limit waits in the queue and is run again by the bridge itself (send.courier_wait_max_s), instead of
falling to the queue lane (which is `needs-owner` for a session without a queue row). Nothing is delivered twice, the loop guard counts the
message once, and a pause made meanwhile still stops it."""
import json
import os
import unittest
from unittest import mock

from bridge import answer as answer_mod
from bridge import core, limits
from bridge import send as send_mod
from tests.test_bridge_actions import ActionEnv, body_of, status_of
from tests.test_bridge_courier import CourierEnv
from tests.test_bridge_followup import CLI_LINES


class CourierWaitTests(CourierEnv):
    def one(self, **send):
        return self.acfg(send=dict({"max_couriers_per_hour": 1}, **send))

    def queued(self):
        return sorted(p.name for p in self.queue.iterdir() if p.is_file())

    def seen(self):
        return self.state_json().get("loop", {}).get("seen", [])

    def test_a_full_limit_waits_and_the_bridge_retries_by_itself(self):
        b = self.abridge(self.one())
        self.assertIn("Doorbell delivered to", body_of(self.csend(tid="w-1", bridge=b)))
        t = self.csend(tid="w-2", body="a second message", bridge=b)
        self.assertEqual(status_of(t), "in-progress")                      # never needs-owner, never the queue lane
        self.assertIn("Waiting: the courier limit is reached (1 per hour). Nothing was delivered yet.", t)
        self.assertIn("tries it again by itself at about ", t)
        self.assertNotIn("Courier not used", t)
        self.assertEqual(self.queued(), ["w-2.md"])                        # the task file stays in the queue
        self.assertEqual(self.qfiles(), [])                                # nothing went to the session's queue folder
        self.assertEqual(len(self.courier_calls()), 1)
        self.assertEqual(self.outbox_files(), [self.tok(1) + ".md"])       # no outbox file for the waiting task
        self.assertEqual(len(self.state_json()["couriers"]), 1)            # no slot was taken
        self.assertTrue(any("w-2 send waits for a courier slot" in x for x in self.out))
        self.assertEqual(len(self.seen()), 2)

        before = self.result("w-2")
        self.now += 60                                                     # the next polls pass it by: nothing is run or rewritten
        self.assertEqual(b.poll_once(), 0)
        self.assertEqual(self.result("w-2"), before)
        self.assertEqual(len(self.courier_calls()), 1)

        self.now += 3600                                                   # the slot left the rolling hour
        self.assertEqual(b.poll_once(), 1)
        t = self.result("w-2")
        self.assertEqual(status_of(t), "done")
        self.assertIn("Doorbell delivered to", body_of(t))
        self.assertEqual(self.queued(), [])
        self.assertEqual(len(self.courier_calls()), 2)
        self.assertEqual(self.outbox_files(), [self.tok(1) + ".md", self.tok(2) + ".md"])
        self.assertEqual([x for x in self.seen() if x[0] >= self.now - 1], [])      # the retry was not counted again by the loop guard
        self.assertEqual(b.waits, {})
        self.assertEqual(b.poll_once(), 0)                                 # and it is delivered once

    def test_the_wait_is_until_the_oldest_slot_leaves_the_hour(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        self.now += 1000
        self.csend(tid="w-2", body="another", bridge=b)
        w = b.waits["w-2.md"]
        self.assertAlmostEqual(w["next"] - self.now, 3600 - 1000 + 5, delta=1)
        self.assertEqual(w["first"], self.now)

    def test_zero_switches_waiting_off(self):
        cfg = self.one(courier_wait_max_s=0)
        b = self.abridge(cfg)
        self.csend(tid="w-1", bridge=b)
        t = self.csend(tid="w-2", body="another", bridge=b)
        self.assertEqual(status_of(t), "done")
        self.assertIn("Courier not used: courier limit reached (1 per hour).", t)
        self.assertEqual(len(self.qfiles()), 1)
        self.assertEqual(b.waits, {})

    def test_a_wait_longer_than_the_maximum_uses_the_queue_lane(self):
        b = self.abridge(self.one(courier_wait_max_s=600))                 # the slot is free in an hour: longer than 10 minutes
        self.csend(tid="w-1", bridge=b)
        t = self.csend(tid="w-2", body="another", bridge=b)
        self.assertEqual(status_of(t), "done")
        self.assertIn("Courier not used: courier limit reached (1 per hour).", t)
        self.assertEqual(self.queued(), [])

    def test_the_maximum_counts_from_the_first_wait(self):
        b = self.abridge(self.one(courier_wait_max_s=4000))
        self.csend(tid="w-1", bridge=b)
        self.csend(tid="w-2", body="another", bridge=b)                    # waits 3605 s
        self.assertIn("w-2.md", b.waits)
        self.now += 3605
        with mock.patch.object(b.gate, "take_slot", lambda kind, limit: "courier limit reached (1 per hour)"), \
                mock.patch.object(b.gate, "slot_free_in", lambda kind, limit: 1000.0):
            b.poll_once()                                                  # still full, and 3605 + 1005 is over 4000: no second wait
        t = self.result("w-2")
        self.assertEqual(status_of(t), "done")
        self.assertIn("Courier not used: courier limit reached (1 per hour).", t)
        self.assertEqual(b.waits, {})

    def test_a_restart_tries_at_once_and_waits_again(self):
        cfg = self.one()
        b = self.abridge(cfg)
        self.csend(tid="w-1", bridge=b)
        self.csend(tid="w-2", body="another", bridge=b)
        b2 = self.abridge(cfg)                                             # a new bridge process knows no waits
        self.now += 30
        self.assertEqual(b2.poll_once(), 1)
        self.assertEqual(status_of(self.result("w-2")), "in-progress")
        self.assertIn("w-2.md", b2.waits)
        self.assertEqual(len(self.courier_calls()), 1)
        self.assertEqual(self.queued(), ["w-2.md"])

    def test_a_lost_state_file_never_waits(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        with mock.patch.object(b.gate, "slot_free_in", lambda kind, limit: None):
            t = self.csend(tid="w-2", body="another", bridge=b)
        self.assertEqual(status_of(t), "done")
        self.assertIn("Courier not used: courier limit reached (1 per hour).", t)

    def test_a_rewritten_file_is_a_new_task(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        self.csend(tid="w-2", body="another", bridge=b)
        self.drop("w-2.md", "w-2", action="send", body="a different message, longer", extra=f"target: {self.live_sid}\n")
        self.now += 30
        self.assertEqual(b.poll_once(), 1)                                 # handled now, not parked until the old retry time (the bridge's
        self.assertNotIn("w-2.md", b.waits)                                # old rule then answers it: same id, other content = duplicate id)
        self.assertEqual(self.queued(), [])
        self.assertEqual(len(self.courier_calls()), 1)

    def test_a_file_that_left_the_queue_is_forgotten(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        self.csend(tid="w-2", body="another", bridge=b)
        (self.queue / "w-2.md").unlink()
        b.poll_once()
        self.assertEqual(b.waits, {})

    def test_a_pause_made_meanwhile_stops_the_retry(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        self.csend(tid="w-2", body="another", bridge=b)
        d = self.state_json()
        pid = d["loop"]["seen"][-1][1]
        d["loop"]["paused"].append({"id": pid, "sender": "chat-archie", "kind": "send", "target": "x", "since": self.now})
        self.state.write_text(json.dumps(d), encoding="utf-8")
        b.gate.marker_path.write_text("1", encoding="utf-8")
        self.now += 3700
        b.poll_once()
        t = self.result("w-2")
        self.assertEqual(status_of(t), "needs-owner")
        self.assertIn("Loop guard: this sender-and-session pair is paused", t)
        self.assertEqual(len(self.courier_calls()), 1)
        self.assertEqual(b.waits, {})
        self.assertEqual(self.queued(), [])

    def test_a_clock_set_back_never_retries_on_every_poll(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        self.csend(tid="w-2", body="another", bridge=b)
        self.now -= 1000
        handled = 0
        for _ in range(10):                                                # ten polls 20 s apart
            handled += b.poll_once()
            self.now += 20
        self.assertLessEqual(handled, 7)                                   # at most one try per 30 s, not one per poll
        self.assertLessEqual(b.waits["w-2.md"]["first"], self.now)
        self.assertEqual(len(self.courier_calls()), 1)

    def test_a_retry_that_waits_again_does_not_use_the_hourly_budget(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        self.csend(tid="w-2", body="another", bridge=b)
        n = len(b.recent)
        self.assertEqual(n, 1)                                             # the delivered send counts; the waiting one does not
        self.now += 3700
        b.poll_once()                                                      # now it is delivered: that counts
        self.assertEqual(len([t for t in b.recent if t == self.now]), 1)

    def test_several_waiters_do_not_eat_the_budget(self):
        b = self.abridge(self.one(courier_wait_max_s=86400))
        self.csend(tid="w-1", bridge=b)
        for i in range(2, 6):
            self.drop(f"w-{i}.md", f"w-{i}", action="send", body=f"message number {i}", extra=f"target: {self.live_sid}\n")
        b.poll_once()
        self.assertEqual(len(b.waits), 4)
        for _ in range(3):                                                 # three hours: one delivery an hour, the others wait again
            self.now += 3700
            for _ in range(4):
                b.poll_once()
                self.now += 20
        self.assertEqual(len(self.courier_calls()), 4)
        self.assertLessEqual(len(b.recent), 1)                             # only real deliveries of the last hour are counted

    def test_once_mode_never_waits(self):
        b = self.abridge(self.one())
        b.wait_ok = False                                                  # what `python -m bridge once` sets
        self.csend(tid="w-1", bridge=b)
        t = self.csend(tid="w-2", body="another", bridge=b)
        self.assertEqual(status_of(t), "done")
        self.assertIn("Courier not used: courier limit reached (1 per hour).", t)
        self.assertEqual(b.waits, {})

    def test_at_most_twenty_sends_wait(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        with mock.patch.object(limits, "WAIT_MAX_TASKS", 2):
            for i in range(2, 5):
                self.csend(tid=f"w-{i}", body=f"message number {i}", bridge=b)
        self.assertEqual(sorted(b.waits), ["w-2.md", "w-3.md"])
        self.assertIn("Courier not used: courier limit reached (1 per hour).", self.result("w-4"))
        self.assertEqual(limits.WAIT_MAX_TASKS, 20)

    def test_other_bytes_with_the_same_size_and_time_are_a_new_task(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        self.csend(tid="w-2", body="another", bridge=b)
        p = self.queue / "w-2.md"
        st = p.stat()
        raw = p.read_bytes()
        p.write_bytes(raw.replace(b"another", b"ANOTHER"))
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(b.waits["w-2.md"]["key"], (p.stat().st_mtime_ns, p.stat().st_size))
        self.now += 3700
        seen = []
        real = b.gate.loop_check
        with mock.patch.object(b.gate, "loop_check", lambda *a, **k: seen.append(k.get("record", True)) or real(*a, **k)):
            b.poll_once()
        self.assertNotIn(False, seen)                                      # never the "already counted" path for bytes that did not wait
        self.assertEqual(len(self.courier_calls()), 1)                     # (the bridge's old rule answers it: same id, other content)

    def test_the_wait_text_holds_nothing_from_the_task(self):
        b = self.abridge(self.one())
        self.csend(tid="w-1", bridge=b)
        t = self.csend(tid="w-2", body="SECRET-BODY-MARK please", bridge=b)
        self.assertNotIn("SECRET-BODY-MARK", t)
        self.assertRegex(t, r"at about \d\d:\d\d \(PC time\); nobody has to send it again\.")


class GateTests(ActionEnv):
    def gate(self):
        return limits.Gate(self.state, lambda: self.now)

    def test_slot_free_in(self):
        g = self.gate()
        self.assertEqual(g.slot_free_in("couriers", 2), 0)
        self.assertIsNone(g.take_slot("couriers", 2))
        self.now += 100
        self.assertEqual(g.slot_free_in("couriers", 2), 0)
        self.assertIsNone(g.take_slot("couriers", 2))
        self.now += 100
        self.assertEqual(g.slot_free_in("couriers", 2), 3400)              # the first slot leaves the hour in 3400 s
        self.assertEqual(g.slot_free_in("couriers", 1), 3500)              # with a lower limit the newest one blocks
        self.assertEqual(len(json.loads(self.state.read_text(encoding="utf-8"))["couriers"]), 2)      # nothing taken
        self.now += 3400
        self.assertEqual(g.slot_free_in("couriers", 2), 0)

    def test_slot_free_in_is_unknown_when_the_state_was_lost(self):
        g = self.gate()
        g.take_slot("couriers", 5)
        self.state.unlink()
        self.assertIsNone(g.slot_free_in("couriers", 5))

    def test_loop_check_without_recording(self):
        g = self.gate()
        for _ in range(5):
            self.assertEqual(g.loop_check("chat-archie", "sid", "send", "x", "same body", 3, 600, record=False), "ok")
        self.assertFalse(self.state.exists() and json.loads(self.state.read_text(encoding="utf-8")).get("loop", {}).get("seen"))
        for _ in range(3):
            self.assertEqual(g.loop_check("chat-archie", "sid", "send", "x", "same body", 3, 600), "ok")
        self.assertEqual(g.loop_check("chat-archie", "sid", "send", "x", "same body", 3, 600), "tripped")
        self.assertEqual(g.loop_check("chat-archie", "sid", "send", "x", "same body", 3, 600, record=False), "paused")


class ConfigTests(unittest.TestCase):
    def test_courier_wait_max_s(self):
        self.assertEqual(core.normalise({})["send"]["courier_wait_max_s"], 7200)
        for good in (0, 60, 7200, 86400):
            self.assertEqual(core.normalise({"send": {"courier_wait_max_s": good}})["send"]["courier_wait_max_s"], good)
        for bad in (-1, 1, 59, 86401, True, False, "600", 600.0, None, [600]):
            self.assertEqual(core.normalise({"send": {"courier_wait_max_s": bad}})["send"]["courier_wait_max_s"], 7200, bad)


class AnswerWaitTests(ActionEnv):
    """An `answer` is delivered through send.run: when that waits for a courier slot the answer task waits too (it is not marked answered)."""

    def setUp(self):
        super().setUp()
        self.sid = self.session(self.main, str(self.proj), name="Workbench", lines=CLI_LINES)
        d = self.logs / "bridge-parked"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{self.sid.lower()}.jsonl").write_text(json.dumps(
            {"ref": "ab12cd34", "t": self.now - 60, "kind": "question", "tool": "AskUserQuestion", "text": "Which colour? [options: Red | Blue]",
             "truncated": False, "sensitive": "", "options": [["Red", "Blue"]], "cwd": "x", "agent": ""}) + "\n", encoding="utf-8")

    def test_an_answer_waits_too(self):
        cfg = self.acfg(actions={"status": True, "send": True, "answer": True})
        b = self.abridge(cfg)
        with mock.patch.object(send_mod, "run", lambda *a, **k: (limits.WAIT, "120.0")):
            t = self.go("answer", tid="a-1", body="Red", fields={"target": "Workbench", "ref": "ab12cd34"}, bridge=b)
        self.assertEqual(status_of(t), "in-progress")
        self.assertIn("Waiting: the courier limit is reached", t)
        self.assertNotIn("NOT answered", t)
        self.assertIn("a-1.md", b.waits)
        self.assertFalse((self.logs / "bridge-parked" / f"{self.sid.lower()}.answers.jsonl").exists())
        self.assertIs(answer_mod.limits, limits)


if __name__ == "__main__":
    unittest.main()
