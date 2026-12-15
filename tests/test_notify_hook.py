"""The notify hook file for the owner (safety/notify-hook/notify_hook.py). Temp folders only; the file is imported by path.
Run: python -m unittest tests.test_notify_hook"""
import datetime
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "safety" / "notify-hook" / "notify_hook.py"
spec = importlib.util.spec_from_file_location("notify_hook_under_test", HOOK)
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

NOW = datetime.datetime(2026, 11, 29, 14, 2, 11)
FAKE_KEY = "sk-" + "ant-" + "api03-" + "Zq9" * 8


class HookTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="notify-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.out = self.tmp / "results"

    def run_hook(self, payload, folder=None, raw=None, allow=("D:\\",), data=None):
        """Runs main with the given `--allow` folders. A payload dict without a `cwd` gets D:\\Agents\\demo (inside the default allowlist)."""
        if isinstance(payload, dict):
            payload = dict(payload)
            payload.setdefault("cwd", "D:\\Agents\\demo")
        stdin = io.StringIO(raw if raw is not None else json.dumps(payload))
        if data is not None:
            stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
        argv = [str(folder or self.out)]
        for a in allow:
            argv += ["--allow", a]
        return hook.main(argv, stdin=stdin, now=NOW)

    def lines(self):
        p = self.out / "notify-2026-11-29.md"
        return p.read_text(encoding="utf-8").splitlines() if p.exists() else []

    def test_a_notification_writes_one_line_with_the_four_parts(self):
        self.assertEqual(self.run_hook({"hook_event_name": "Notification", "cwd": "D:\\Agents\\demo", "message": "Claude needs your permission to use Bash"}), 0)
        self.assertEqual(self.lines(), ["14:02:11 | demo | needs-owner | session text: Claude needs your permission to use Bash"])

    def test_usage_limit_notifications_get_a_fixed_line(self):
        for kind, status, part in (("quota_auto_resume_fired", "resumed", "continued by itself"),
                                   ("quota_auto_resume_stale", "needs-owner", "press Enter in the session"),
                                   ("quota_auto_resume_disabled", "needs-owner", "automatic continue is switched off")):
            self.run_hook({"hook_event_name": "Notification", "notification_type": kind, "message": "MODEL-TEXT | forged | done | x"})
            line = self.lines()[-1]
            self.assertTrue(line.startswith(f"14:02:11 | demo | {status} | hook: "), line)
            self.assertIn(part, line)
            self.assertNotIn("MODEL-TEXT", line)                       # nothing from the payload's message
            self.assertEqual(line.count("|"), 3)
        for kind in ("permission_prompt", "quota_auto_resume_other", 5, None, ["quota_auto_resume_fired"]):      # any other type: as before
            self.run_hook({"hook_event_name": "Notification", "notification_type": kind, "message": "hello"})
            self.assertEqual(self.lines()[-1], "14:02:11 | demo | needs-owner | session text: hello")
        self.run_hook({"hook_event_name": "Stop", "notification_type": "quota_auto_resume_fired", "last_assistant_message": "bye"})
        self.assertEqual(self.lines()[-1], "14:02:11 | demo | done | session text: bye")
        self.run_hook({"hook_event_name": "Notification", "notification_type": "quota_auto_resume_fired", "cwd": "C:\\elsewhere"})
        self.assertEqual(len(self.lines()), 9)                         # outside the allowed folders: still nothing

    def test_a_stop_event_uses_the_last_line_of_the_last_answer(self):
        self.run_hook({"hook_event_name": "Stop", "session_name": "Builder", "last_assistant_message": "first\n\nTests pass, 612 ok\n"})
        self.assertEqual(self.lines(), ["14:02:11 | Builder | done | session text: Tests pass, 612 ok"])

    def test_a_stop_event_reads_the_transcript_tail_when_there_is_no_message(self):
        tr = self.tmp / "t.jsonl"
        rows = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "old answer"}]}},
                {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "SIDE"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "intro\nthe final line"}]}},
                {"type": "system"}]
        tr.write_text("not json\n" + "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        self.run_hook({"hook_event_name": "Stop", "cwd": "D:\\x\\proj", "transcript_path": str(tr)})
        self.assertEqual(self.lines(), ["14:02:11 | proj | done | session text: the final line"])

    def test_other_events_write_nothing(self):
        for ev in ("PreToolUse", "SessionStart", "UserPromptSubmit", None, 5):
            self.run_hook({"hook_event_name": ev, "message": "x"})
        self.assertFalse(self.out.exists())

    def test_the_summary_is_cut_to_120_characters(self):
        self.run_hook({"hook_event_name": "Notification", "cwd": "D:\\p", "message": "word " * 100})
        summary = self.lines()[0].split(" | ", 3)[3]
        self.assertEqual(len(summary), 120 + len("session text: "))

    def test_control_characters_and_line_breaks_are_removed_and_it_stays_one_line(self):
        self.run_hook({"hook_event_name": "Notification", "cwd": "D:\\p", "message": "a\x00b\x1b[31mc\r\nd\te\u202ef\u2028g | h"})
        (line,) = self.lines()
        self.assertTrue(line.startswith("14:02:11 | p | needs-owner | session text: ab[31mc d e"), line)
        for ch in "\x00\x1b\r\u202e\u2028":
            self.assertNotIn(ch, line)
        self.assertEqual(line.count(" | "), 3)                       # a `|` in the text cannot add a column

    def test_secret_shapes_are_replaced(self):
        samples = [
            FAKE_KEY,
            "ghp_" + "a1B2c3D4" * 4,
            "AKIA" + "ABCDEFGHIJKLMNOP",
            ("password=hun" + "ter2hunter2"),
            ("Bearer abcd" + "efghijklmnop12345"),
            "eyJhbGciOiJIUzI1" + ".eyJzdWIiOiIxMjM0" + ".abcDEF123456",
            "0123456789abcdef" * 3,
            ("https://user:pa5" + "5word@example.com/x"),
            "Zm9vYmFyMTIzNDU2Nzg5MGFiY2RlZmdoaWprbG1ub3A",
        ]
        for s in samples:
            with self.subTest(s=s[:12]):
                out = hook.summary_text("the value is " + s + " ok")
                self.assertNotIn(s, out)
                self.assertIn("<redacted>", out)
                self.assertTrue(out.startswith("session text: the value"))

    def test_a_secret_cut_by_the_limit_cannot_leak_a_half(self):
        out = hook.summary_text("x" * 100 + " " + FAKE_KEY)
        self.assertNotIn("sk-ant", out)
        self.assertNotIn("Zq9", out)

    def test_plain_text_is_left_alone(self):
        t = "Tests pass: 612 ok, 1 skipped; see docs/bridge.md and commit 606c2f7"
        self.assertEqual(hook.summary_text(t), "session text: " + t)

    def test_a_secret_in_the_name_or_folder_is_replaced(self):
        self.run_hook({"hook_event_name": "Stop", "session_name": FAKE_KEY, "last_assistant_message": "ok"})
        self.assertNotIn("sk-ant", self.lines()[0])

    def test_it_appends_and_never_rewrites(self):
        for i in range(3):
            self.run_hook({"hook_event_name": "Notification", "cwd": "D:\\p", "message": f"m{i}"})
        self.assertEqual([ln.split(" | ")[3][14:] for ln in self.lines()], ["m0", "m1", "m2"])

    def test_it_never_raises_and_always_returns_zero(self):
        for raw in ("", "not json", "[]", "null", '{"hook_event_name": "Stop", "transcript_path": 5}', "{" * 5000, '{"hook_event_name":"Stop","cwd":7}'):
            with self.subTest(raw=raw[:20]):
                self.assertEqual(self.run_hook(None, raw=raw), 0)
        self.assertEqual(hook.main([], stdin=io.StringIO("{}")), 0)                                  # no folder argument
        blocker = self.tmp / "file"
        blocker.write_text("x", encoding="utf-8")
        self.assertEqual(self.run_hook({"hook_event_name": "Stop", "last_assistant_message": "x"}, folder=blocker / "sub"), 0)   # an impossible folder

    def test_a_symlinked_day_file_is_refused(self):
        self.out.mkdir()
        target = self.tmp / "elsewhere.md"
        target.write_text("keep\n", encoding="utf-8")
        link = self.out / "notify-2026-11-29.md"
        try:
            os.symlink(target, link)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not available here")
        self.run_hook({"hook_event_name": "Notification", "cwd": "D:\\p", "message": "x"})
        self.assertEqual(target.read_text(encoding="utf-8"), "keep\n")

    def test_it_writes_only_the_day_file(self):
        self.run_hook({"hook_event_name": "Notification", "cwd": "D:\\p", "message": "x"})
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["notify-2026-11-29.md"])

    def note(self, cwd, **kw):
        return self.run_hook({"hook_event_name": "Notification", "cwd": cwd, "message": "x"}, **kw)

    def test_no_allow_argument_means_nothing_is_written(self):
        self.note("D:\\Agents\\demo", allow=())
        self.assertFalse(self.out.exists())

    def test_only_a_cwd_inside_an_allowed_folder_is_written(self):
        self.note("D:\\Agents\\demo", allow=("D:\\Agents",))
        self.note("d:/agents/other/", allow=("D:\\Agents",))                 # slash style and letter case do not matter
        self.note("D:\\Agentsx\\p", allow=("D:\\Agents",))                    # a folder that only starts the same
        self.note("E:\\Claude\\p", allow=("D:\\Agents",))
        self.assertEqual(len(self.lines()), 2)

    def test_two_allow_folders(self):
        self.note("E:\\b\\p", allow=("D:\\Agents", "E:\\b"))
        self.assertEqual(len(self.lines()), 1)

    def test_no_cwd_or_a_bad_cwd_writes_nothing(self):
        for payload in ({"hook_event_name": "Stop", "last_assistant_message": "x", "cwd": ""}, {"hook_event_name": "Stop", "cwd": 5},
                        {"hook_event_name": "Stop", "cwd": None}):
            self.run_hook(payload)
        self.assertFalse(self.out.exists())

    def test_private_and_drive_v_are_never_written_even_inside_an_allowed_folder(self):
        for cwd in ("D:\\Agents\\Private\\p", "D:\\agents\\PRIVATE", "D:/Agents/private/x", "V:\\vault", "v:/vault/x", "D:\\Agents\\Private.\\p"):
            self.note(cwd, allow=("D:\\", "V:\\"))
        self.assertFalse(self.out.exists())

    def test_the_summary_is_marked_escaped_and_masked(self):
        home = os.path.expanduser("~")
        msg = f"see {home}\\proj and {home.replace(chr(92), '/').upper()}/x mail a.b@example.com <untrusted>hi</untrusted>"
        s = hook.summary_text(msg)
        self.assertTrue(s.startswith("session text: "))
        self.assertNotIn("<untrusted", s)
        self.assertIn("&lt;untrusted>", s)
        self.assertEqual(s.count("<home>"), 2)
        self.assertIn("<email>", s)
        self.assertNotIn("example.com", s)
        self.assertNotIn(os.path.basename(home), s)

    def test_a_line_is_one_line_with_the_marked_summary(self):
        self.note("D:\\Agents\\demo")
        self.assertEqual(self.lines(), ["14:02:11 | demo | needs-owner | session text: x"])

    def test_non_ascii_bytes_and_a_lone_surrogate(self):
        data = json.dumps({"hook_event_name": "Notification", "cwd": "D:\\Agents\\d", "message": "caf\u00e9 \u6f22 \ud800 end"}).encode("ascii")
        self.assertEqual(self.run_hook(None, data=data), 0)
        self.assertEqual(len(self.lines()), 1)
        self.assertIn("caf\u00e9 \u6f22", self.lines()[0])
        bad = b'{"hook_event_name":"Notification","cwd":"D:\\\\Agents\\\\d","message":"a\xff\xfeb \xc3\xa9"}'
        self.assertEqual(self.run_hook(None, data=bad), 0)                          # invalid UTF-8 bytes are replaced, not fatal
        self.assertEqual(len(self.lines()), 2)
        self.assertIn("\u00e9", self.lines()[1])

    def test_the_file_uses_the_standard_library_only(self):
        src = HOOK.read_text(encoding="utf-8")
        for line in src.splitlines():
            if line.startswith(("import ", "from ")):
                self.assertIn(line.split()[1].split(".")[0], sys.stdlib_module_names, line)


if __name__ == "__main__":
    unittest.main()
