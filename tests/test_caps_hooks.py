"""The caps hook files (safety/caps-hooks/): subagent summary cap, turn budget, installer. Temp folders only; the hooks run as
subprocesses with JSON on stdin; the installer is run only against temp settings files.
Run: python -m unittest tests.test_caps_hooks"""
import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIR = ROOT / "safety" / "caps-hooks"
CAP = DIR / "subagent_cap_hook.py"
BUDGET = DIR / "turn_budget_hook.py"
REASON = ("Your report is over 2,000 tokens. Write the full report to a file in your scratch or temp folder (never inside a protected "
          "folder), then reply again with a summary under 2,000 tokens that keeps every pass/fail result with its real numbers and "
          "gives the absolute paths of the full report and of any evidence files. If you cannot write files, reply with the shortened "
          "summary only and say the full report was not saved.")


def run(script, args, stdin):
    p = subprocess.run([sys.executable, "-I", str(script), *args], input=stdin, capture_output=True, text=True, timeout=30)
    return p.returncode, p.stdout, p.stderr


class TmpCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="caps-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)


class SubagentCapTests(TmpCase):
    def go(self, payload, args=(), raw=None):
        return run(CAP, list(args), raw if raw is not None else json.dumps(payload))

    def ev(self, **kw):
        d = {"hook_event_name": "SubagentStop", "session_id": "s1", "stop_hook_active": False}
        d.update(kw)
        return d

    def test_short_message_is_allowed(self):
        self.assertEqual(self.go(self.ev(last_assistant_message="x" * 8000)), (0, "", ""))

    def test_long_message_is_blocked_with_the_fixed_reason(self):
        rc, out, err = self.go(self.ev(last_assistant_message="SECRET " + "x" * 8000))
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {"decision": "block", "reason": REASON})
        self.assertNotIn("SECRET", out + err)

    def test_reason_keeps_failures_visible(self):
        rc, out, _ = self.go(self.ev(last_assistant_message="x" * 9000))
        reason = json.loads(out)["reason"]
        self.assertIn("pass/fail", reason)
        self.assertIn("absolute path", reason)
        self.assertIn("evidence files", reason)

    def test_second_time_is_allowed(self):
        # at most one block per stop: the first stop blocks, the continued stop (stop_hook_active true) is allowed whatever its length
        self.assertTrue(self.go(self.ev(last_assistant_message="x" * 9000))[1])
        self.assertEqual(self.go(self.ev(last_assistant_message="x" * 9000, stop_hook_active=True)), (0, "", ""))
        self.assertEqual(self.go(self.ev(last_assistant_message="x" * 90000, stop_hook_active=True)), (0, "", ""))

    def test_max_chars_is_configurable(self):
        msg = self.ev(last_assistant_message="x" * 101)
        self.assertEqual(json.loads(self.go(msg, ["--max-chars", "100"])[1])["decision"], "block")
        self.assertEqual(self.go(msg, ["--max-chars", "101"])[1], "")
        self.assertEqual(self.go(msg, ["--max-chars", "junk"])[1], "")          # a bad value falls back to 8000

    def test_garbage_and_empty_stdin_are_allowed(self):
        for raw in ("", "not json", "[]", "null", '"x"', "{", "\x00\xff"):
            self.assertEqual(self.go(None, raw=raw), (0, "", ""), raw)

    def test_other_events_and_missing_message_are_allowed(self):
        self.assertEqual(self.go(self.ev(hook_event_name="Stop", last_assistant_message="x" * 9000))[1], "")
        self.assertEqual(self.go(self.ev())[1], "")
        self.assertEqual(self.go(self.ev(last_assistant_message=5))[1], "")
        self.assertEqual(self.go(self.ev(agent_transcript_path=str(self.tmp / "missing.jsonl")))[1], "")

    def transcript(self, texts):
        rows = [{"type": "user", "message": {"role": "user", "content": "go"}}]
        for t in texts:
            rows.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": t}]}})
        rows.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "Read", "input": {}}]}})
        p = self.tmp / "agent.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n", encoding="utf-8")
        return str(p)

    def test_transcript_fallback(self):
        long = self.transcript(["short", "y" * 9000])
        self.assertEqual(json.loads(self.go(self.ev(agent_transcript_path=long))[1])["decision"], "block")
        short = self.transcript(["y" * 9000, "short"])
        self.assertEqual(self.go(self.ev(agent_transcript_path=short))[1], "")
        # the message field wins over the transcript
        self.assertEqual(self.go(self.ev(last_assistant_message="ok", agent_transcript_path=long))[1], "")


    def handback_transcript(self, message, key="message", extra=None):
        inp = {key: message}
        inp.update(extra or {})
        rows = [{"type": "user", "message": {"role": "user", "content": "go"}},
                {"type": "assistant", "message": {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "h", "name": "SubagentHandback", "input": inp}]}}]
        p = self.tmp / "handback.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return str(p)

    def test_a_long_report_delivered_through_subagent_handback_is_blocked(self):
        long = self.handback_transcript("SECRET " + "r" * 9000)
        for lam in ({}, {"last_assistant_message": ""}, {"last_assistant_message": "done"}):
            rc, out, err = self.go(self.ev(agent_transcript_path=long, **lam))
            self.assertEqual(json.loads(out), {"decision": "block", "reason": REASON}, lam)
            self.assertNotIn("SECRET", out + err)
        short = self.handback_transcript("all fine")
        self.assertEqual(self.go(self.ev(agent_transcript_path=short, last_assistant_message=""))[1], "")
        # defensive: another field name (the longest string field of the input is measured)
        other = self.handback_transcript("x" * 9000, key="report", extra={"note": "hi"})
        self.assertEqual(json.loads(self.go(self.ev(agent_transcript_path=other))[1])["decision"], "block")
        # the second stop of the chain is still allowed
        self.assertEqual(self.go(self.ev(agent_transcript_path=long, stop_hook_active=True))[1], "")

    def test_only_the_last_handback_counts(self):
        rows = []
        for text in ("y" * 9000, "short"):
            rows.append({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "h", "name": "SubagentHandback", "input": {"message": text}}]}})
        p = self.tmp / "two.jsonl"
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        self.assertEqual(self.go(self.ev(agent_transcript_path=str(p)))[1], "")

    def test_the_reason_names_a_scratch_folder_and_the_cannot_write_case(self):
        self.assertIn("scratch or temp folder (never inside a protected folder)", REASON)
        self.assertIn("If you cannot write files, reply with the shortened summary only and say the full report was not saved.", REASON)


class TurnBudgetTests(TmpCase):
    def setUp(self):
        super().setUp()
        self.state = self.tmp / "state"
        self.allow = ["--allow", "D:\\Agents"]

    def hook(self, event, sid="sess-1", cwd="D:\\Agents\\demo", budget=3, allow="default", raw=None):
        args = [str(self.state), "--budget", str(budget)] + (self.allow if allow == "default" else allow)
        payload = {"hook_event_name": event, "session_id": sid, "cwd": cwd}
        return run(BUDGET, args, raw if raw is not None else json.dumps(payload))

    def files(self):
        return sorted(self.state.glob("tb-*.json")) if self.state.exists() else []

    def test_fires_exactly_at_budget_and_at_double_not_between(self):
        self.hook("UserPromptSubmit")
        outs = [self.hook("PostToolUse")[1] for _ in range(8)]
        fired = [i + 1 for i, o in enumerate(outs) if o]
        self.assertEqual(fired, [3, 6])
        got = json.loads(outs[2])
        self.assertEqual(got["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        self.assertEqual(got["hookSpecificOutput"]["additionalContext"],
                         "Turn budget reached (3 tool calls since the last prompt). Stop here: write what is done, what is not, "
                         "and what you would do next, then wait.")
        self.assertIn("(6 tool calls", json.loads(outs[5])["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("decision", got)                                      # never a deny or a block

    def test_a_prompt_resets_the_counter(self):
        for _ in range(2):
            self.hook("PostToolUse")
        self.hook("UserPromptSubmit")
        outs = [self.hook("PostToolUse")[1] for _ in range(3)]
        self.assertEqual([bool(o) for o in outs], [False, False, True])

    def test_sessions_are_counted_apart_and_the_file_name_is_a_hash(self):
        self.hook("PostToolUse", sid="secret-session-id")
        self.hook("PostToolUse", sid="other")
        names = [p.name for p in self.files()]
        self.assertEqual(len(names), 2)
        self.assertFalse(any("secret-session-id" in n for n in names))
        self.assertNotIn("secret-session-id", "".join(p.read_text(encoding="utf-8") for p in self.files()))

    def test_no_allow_means_nothing(self):
        for _ in range(4):
            self.assertEqual(self.hook("PostToolUse", allow=[]), (0, "", ""))
        self.assertEqual(self.files(), [])

    def test_folder_rules(self):
        for cwd in ("D:\\Other\\x", "D:\\Agentsx", "D:\\Agents\\Private\\x", "d:\\agents\\PRIVATE", "", None):
            for _ in range(3):
                self.assertEqual(self.hook("PostToolUse", cwd=cwd), (0, "", ""), cwd)
        self.assertEqual(self.files(), [])
        outs = [self.hook("PostToolUse", cwd="d:/agents/Demo/")[1] for _ in range(3)]
        self.assertTrue(outs[2])

    def test_bad_stdin_exits_zero_with_no_output(self):
        for raw in ("", "nope", "[]", "null", "{", '{"hook_event_name": "PostToolUse"}', '{"hook_event_name": "Stop", "session_id": "a", "cwd": "D:\\\\Agents"}'):
            self.assertEqual(self.hook("PostToolUse", raw=raw), (0, "", ""), raw)
        self.assertEqual(self.files(), [])

    def test_a_corrupt_state_file_counts_as_zero(self):
        self.hook("PostToolUse")
        (f,) = self.files()
        for bad in ("garbage", '{"n": "x"}', '{"n": -5}', "[]", '{"n": true}'):
            f.write_text(bad, encoding="utf-8")
            self.assertEqual(self.hook("PostToolUse", budget=1)[1] != "", True, bad)       # 0 + 1 == budget 1
            f.write_text(bad, encoding="utf-8")
        f.write_text("garbage", encoding="utf-8")
        self.hook("PostToolUse", budget=5)
        self.assertEqual(json.loads(f.read_text(encoding="utf-8")), {"n": 1})

    def test_old_files_of_its_own_are_removed_only(self):
        self.state.mkdir()
        old_own, old_other, new_own = self.state / "tb-old.json", self.state / "keep.json", self.state / "tb-new.json"
        for p in (old_own, old_other, new_own):
            p.write_text("{}", encoding="utf-8")
        t = time.time() - 8 * 24 * 3600
        for p in (old_own, old_other):
            os.utime(p, (t, t))
        self.hook("PostToolUse")
        self.assertFalse(old_own.exists())
        self.assertTrue(old_other.exists() and new_own.exists())

    def test_subagent_tool_calls_are_not_counted(self):
        def post(extra):
            payload = {"hook_event_name": "PostToolUse", "session_id": "s", "cwd": "D:\\Agents\\demo"}
            payload.update(extra)
            return run(BUDGET, [str(self.state), "--budget", "2", "--allow", "D:\\Agents"], json.dumps(payload))
        for _ in range(5):
            self.assertEqual(post({"agent_id": "def456", "agent_type": "Explore"}), (0, "", ""))
        self.assertEqual(self.files(), [])
        self.assertEqual(post({})[1], "")                                              # the main conversation still counts: 1
        self.assertTrue(post({"agent_type": "my-main-agent"})[1])                      # agent_type alone (a --agent session) is still the main one: 2

    def test_temp_files_are_per_process_and_old_ones_are_cleaned(self):
        self.state.mkdir()
        old, young = self.state / "tb-x.1.tmp", self.state / "tb-y.2.tmp"
        old.write_text("{}", encoding="utf-8")
        young.write_text("{}", encoding="utf-8")
        t = time.time() - 2 * 24 * 3600
        os.utime(old, (t, t))
        self.hook("PostToolUse")
        self.assertFalse(old.exists())
        self.assertTrue(young.exists())
        self.assertEqual([p for p in self.state.glob("*.tmp") if p != young], [])

    def test_a_relative_or_dotdot_cwd_does_not_sneak_in(self):
        self.assertEqual(self.hook("PostToolUse", cwd="D:\\Agents\\..\\Other\\x", budget=1), (0, "", ""))
        self.assertEqual(self.hook("PostToolUse", cwd="D:\\Agents\\Private\\..\\ok", budget=1), (0, "", ""))   # a Private part is refused even when ".." leaves it
        self.assertTrue(self.hook("PostToolUse", cwd="D:\\Agents\\x\\..\\ok", budget=1)[1])                       # ".." that stays inside is resolved

    def test_default_budget_is_150(self):
        spec = importlib.util.spec_from_file_location("tb_under_test", BUDGET)
        m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(m)
        self.assertEqual(m.parse_args(["s", "--allow", "D:\\"])[1], 150)
        self.assertEqual(m.parse_args(["s", "--budget", "0"])[1], 150)
        self.assertEqual(m.parse_args(["s", "--budget", "7", "--allow", "a", "--allow", "b"]), ("s", 7, ["a", "b"]))


class InstallerTests(TmpCase):
    def setUp(self):
        super().setUp()
        spec = importlib.util.spec_from_file_location("install_caps_under_test", DIR / "install_caps_hooks.py")
        self.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.m)
        self.settings = self.tmp / "settings.json"
        self.hooks = self.tmp / "main" / "caps-hooks"                # a stand-in for the main checkout's folder, with the two scripts in it
        self.hooks.mkdir(parents=True)
        for s in ("subagent_cap_hook.py", "turn_budget_hook.py"):
            (self.hooks / s).write_text("# stand-in\n", encoding="utf-8")

    def write(self, data):
        self.settings.write_text(json.dumps(data), encoding="utf-8")

    def read(self):
        return json.loads(self.settings.read_text(encoding="utf-8"))

    def call(self, *args, hooks=None):
        buf = io.StringIO()
        extra = ["--settings", str(self.settings)] + ([] if hooks is False else ["--hooks-dir", str(hooks or self.hooks)])
        with contextlib.redirect_stdout(buf):
            rc = self.m.main(list(args) + extra)
        return rc, buf.getvalue()

    def backups(self):
        return list(self.tmp.glob("settings.json.bak-*"))

    def test_dry_writes_nothing(self):
        self.write({"model": "x"})
        rc, out = self.call("dry")
        self.assertEqual(rc, 0)
        self.assertIn("Would add to: hooks.SubagentStop, hooks.UserPromptSubmit, hooks.PostToolUse", out)
        self.assertEqual(self.read(), {"model": "x"})
        self.assertEqual(self.backups(), [])

    def test_the_default_hooks_dir_is_the_main_checkout_not_where_the_installer_runs(self):
        self.assertEqual(self.m.DEFAULT_HOOKS_DIR, r"D:\Agents\archie-bridge\safety\caps-hooks")
        cmds = [c for _, _, c in self.m.entries(self.m.DEFAULT_HOOKS_DIR)]
        self.assertEqual(cmds[0], r'python "D:\Agents\archie-bridge\safety\caps-hooks\subagent_cap_hook.py"')
        self.assertIn(r'python "D:\Agents\archie-bridge\safety\caps-hooks\turn_budget_hook.py" ', cmds[1])
        self.assertFalse(any("worktrees" in c for c in cmds))
        self.write({"model": "x"})
        rc, out = self.call("dry", hooks=False)                                  # no --hooks-dir: the default is what dry prints
        self.assertIn(cmds[0], out)

    def test_apply_refuses_a_worktree_folder_and_a_missing_script(self):
        self.write({"model": "x"})
        wt = self.tmp / "repo" / ".claude" / "worktrees" / "agent-1" / "caps"
        wt.mkdir(parents=True)
        for s in ("subagent_cap_hook.py", "turn_budget_hook.py"):
            (wt / s).write_text("#", encoding="utf-8")
        rc, out = self.call("apply", hooks=wt)
        self.assertEqual(rc, 1)
        self.assertIn("worktrees", out)
        empty = self.tmp / "empty"
        empty.mkdir()
        rc, out = self.call("apply", hooks=empty)
        self.assertEqual(rc, 1)
        self.assertIn("subagent_cap_hook.py does not exist", out)
        (self.hooks / "turn_budget_hook.py").unlink()
        self.assertEqual(self.call("apply")[0], 1)
        self.assertEqual(self.read(), {"model": "x"})
        self.assertEqual(self.backups(), [])
        rc, out = self.call("dry", hooks=wt)                                     # dry only warns
        self.assertEqual(rc, 0)
        self.assertIn("WARNING (apply would refuse)", out)

    def test_apply_adds_the_three_entries_with_backup_and_is_idempotent(self):
        self.write({"model": "x"})
        self.assertEqual(self.call("apply")[0], 0)
        h = self.read()["hooks"]
        self.assertEqual(set(h), {"SubagentStop", "UserPromptSubmit", "PostToolUse"})
        self.assertEqual(h["SubagentStop"][0]["hooks"][0]["command"], f'python "{self.hooks}\\subagent_cap_hook.py"')
        for ev in ("UserPromptSubmit", "PostToolUse"):
            c = h[ev][0]["hooks"][0]["command"]
            self.assertIn("turn_budget_hook.py", c)
            self.assertIn(r'"D:\Agents\archie-bridge\logs\turn-budget"', c)
            self.assertIn('--allow "D:\\Agents"', c)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(list(self.tmp.glob("settings.json.tmp-*")), [])
        before = self.read()
        rc, out = self.call("apply")
        self.assertIn("Nothing to change", out)
        self.assertEqual(self.read(), before)
        self.assertEqual(len(self.backups()), 1)

    def test_other_hooks_are_kept_and_remove_restores(self):
        original = {"model": "x", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "python notify_hook.py"}]}],
                                            "PostToolUse": [{"matcher": "Edit", "hooks": [{"type": "command", "command": "lint.sh"}]}]}}
        self.write(original)
        self.call("apply")
        h = self.read()["hooks"]
        self.assertEqual(h["Stop"], original["hooks"]["Stop"])
        self.assertEqual(h["PostToolUse"][0], original["hooks"]["PostToolUse"][0])
        self.assertEqual(len(h["PostToolUse"]), 2)
        self.call("remove")
        self.assertEqual(self.read(), original)

    def test_remove_from_a_file_without_entries_changes_nothing(self):
        self.write({"model": "x"})
        rc, out = self.call("remove")
        self.assertIn("Nothing to change", out)
        self.assertEqual(self.read(), {"model": "x"})
        self.assertEqual(self.backups(), [])

    def test_remove_and_apply_match_the_exact_command_only(self):
        foreign = "python other\\turn_budget_hook.py --mine"                     # contains the script name, is not our command
        own = self.m.entries(self.hooks)[0][2]
        self.write({"hooks": {"SubagentStop": [{"hooks": [{"type": "command", "command": "other.sh"},
                                                          {"type": "command", "command": own}]}],
                              "PostToolUse": [{"hooks": [{"type": "command", "command": foreign}]}]}})
        self.call("remove")
        h = self.read()["hooks"]
        self.assertEqual(h["SubagentStop"], [{"hooks": [{"type": "command", "command": "other.sh"}]}])
        self.assertEqual(h["PostToolUse"], [{"hooks": [{"type": "command", "command": foreign}]}])     # a foreign hook is never removed
        self.call("apply")
        self.assertEqual(len(self.read()["hooks"]["PostToolUse"]), 2)                                     # and never blocks our own entry

    def test_bad_shapes_and_missing_values_stop_without_a_traceback(self):
        self.assertEqual(self.call("apply")[0], 1)                                   # no file
        for bad in ({"hooks": []}, {"hooks": None}, {"hooks": {"SubagentStop": {}}}, []):
            self.write(bad)
            rc, out = self.call("apply")
            self.assertEqual(rc, 1, bad)
            self.assertIn("nothing written", out)
            self.assertEqual(self.read(), bad)
        self.write({"hooks": {"PostToolUse": [{"hooks": None}]}})                    # a group whose "hooks" is null: left alone, no traceback
        self.assertEqual(self.call("apply")[0], 0)
        self.assertEqual(self.read()["hooks"]["PostToolUse"][0], {"hooks": None})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(self.m.main(["dry", "--settings"]), 1)
            self.assertEqual(self.m.main(["dry", "--settings", str(self.settings), "--hooks-dir"]), 1)
        self.assertIn("needs a value", buf.getvalue())

    def test_usage_only(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.m.main([]), 2)


if __name__ == "__main__":
    unittest.main()
