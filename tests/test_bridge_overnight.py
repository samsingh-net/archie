"""Archie Bridge, overnight fixes:
1) auto-verify a newer claude.exe: accepted only when `send.auto_verify_cli` is on, the version is not older than VERSION_MIN and
   `claude --help` lists every flag the bridge passes (headless, courier and window lanes);
2) `replace_stuck: true` on a start task: a fresh session may open beside one that is open but NOT working.
Fakes only: no real claude, wt, vault or session.
Run: python -m unittest tests.test_bridge_overnight"""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bridge import core, launch  # noqa: E402
from bridge import send as send_mod  # noqa: E402
from bridge import start as start_mod  # noqa: E402


def cfg(auto=True, ok=("2.1.332",)):
    c = core.normalise({"send": {"auto_verify_cli": auto, "cli_versions_ok": list(ok)}})
    c["claude_exe"] = "C:\\fake\\claude.exe"
    return c


class Bridge:
    def __init__(self, version="2.1.400", help_text=None, help_rc=0):
        self.calls = []
        self.version, self.help_text, self.help_rc = version, help_text, help_rc
        self.clock = lambda: 1000.0

    def launch(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[-1] == "--version":
            return SimpleNamespace(timed_out=False, returncode=0, stdout=f"{self.version} (Claude Code)\n")
        if argv[-1] == "--help":
            return SimpleNamespace(timed_out=False, returncode=self.help_rc, stdout=self.help_text or "")
        raise AssertionError(argv)


def full_help(c, drop=None):
    flags = [f for f in send_mod.required_flags(c) if f != drop]
    return "Usage: claude [options]\n" + "\n".join(f"  {f} <x>   something" for f in flags)


class AutoVerify(unittest.TestCase):
    def test_listed_version_needs_no_help(self):
        c = cfg()
        b = Bridge(version="2.1.332")
        self.assertIsNone(send_mod.version_blocked(b, c))
        self.assertFalse(any(a[-1] == "--help" for a in b.calls))

    def test_newer_version_with_every_flag_passes(self):
        c = cfg()
        b = Bridge(version="2.1.400", help_text=full_help(c))
        self.assertIsNone(send_mod.version_blocked(b, c))

    def test_missing_flag_blocks(self):
        c = cfg()
        for f in ("--safe-mode", "--permission-prompts", "--restricted", "--remote-control"):
            b = Bridge(version="2.1.400", help_text=full_help(c, drop=f))
            self.assertEqual(send_mod.version_blocked(b, c), send_mod.VERSION_REASON, f)

    def test_prefix_of_a_flag_does_not_count(self):
        c = cfg()
        text = full_help(c, drop="--name").replace("--no-session-persistence", "--no-session-persistence --names-x")
        b = Bridge(version="2.1.400", help_text=text)
        self.assertEqual(send_mod.version_blocked(b, c), send_mod.VERSION_REASON)

    def test_switch_off_blocks(self):
        c = cfg(auto=False)
        b = Bridge(version="2.1.400", help_text=full_help(c))
        self.assertEqual(send_mod.version_blocked(b, c), send_mod.VERSION_REASON)
        self.assertFalse(any(a[-1] == "--help" for a in b.calls))

    def test_code_default_is_off(self):
        self.assertIs(core.normalise({})["send"]["auto_verify_cli"], False)

    def test_older_than_min_blocks(self):
        c = cfg(ok=())
        b = Bridge(version="2.1.300", help_text=full_help(c))
        self.assertEqual(send_mod.version_blocked(b, c), send_mod.VERSION_REASON)

    def test_help_failure_blocks(self):
        c = cfg()
        b = Bridge(version="2.1.400", help_text=full_help(c), help_rc=1)
        self.assertEqual(send_mod.version_blocked(b, c), send_mod.VERSION_REASON)

    def test_help_cached_per_version(self):
        c = cfg()
        b = Bridge(version="2.1.400", help_text=full_help(c))
        send_mod.version_blocked(b, c)
        send_mod.version_blocked(b, c)
        self.assertEqual(sum(a[-1] == "--help" for a in b.calls), 1)

    def test_required_flags_cover_every_lane(self):
        f = set(send_mod.required_flags(cfg()))
        for x in ("--resume", "--safe-mode", "--tools", "--restricted", "--permission-prompts", "--remote-control", "--effort"):
            self.assertIn(x, f)


class ReplaceStuck(unittest.TestCase):
    def test_spec_carries_flag_only_when_on(self):
        p = {"folder": "D:\\x", "model": "opus", "effort": "medium", "name": "n", "claude_exe": "c", "permission_mode": "auto"}
        self.assertNotIn("replace_stuck", start_mod.spec_dict("r1", dict(p, replace_stuck=False), "pf"))
        self.assertEqual(start_mod.spec_dict("r1", dict(p, replace_stuck=True), "pf")["replace_stuck"], "true")
        self.assertEqual(set(start_mod.spec_dict("r1", dict(p, replace_stuck=True), "pf")), launch.REPLACE_KEYS)

    def test_launcher_allows_live_only_with_flag(self):
        rules = {"account_dir": "A"}
        with mock.patch.object(launch, "folder_liveness", return_value="live"):
            with self.assertRaises(launch.Blocked):
                launch.start_guards({}, "D:\\x", rules)
            launch.start_guards({"replace_stuck": "true"}, "D:\\x", rules)       # no raise
        with mock.patch.object(launch, "folder_liveness", return_value="unknown"):
            with self.assertRaises(launch.Blocked):
                launch.start_guards({"replace_stuck": "true"}, "D:\\x", rules)  # doubt still blocks

    def test_not_working_check(self):
        here = {"state": "running", "cwd": "/tmp/f", "busy": "", "report": "Type /clear"}
        with mock.patch.object(start_mod.status_mod, "collect", return_value=([here], {})):
            self.assertTrue(start_mod.folder_not_working({}, "/tmp/f"))
        with mock.patch.object(start_mod.status_mod, "collect", return_value=([dict(here, busy="busy")], {})):
            self.assertFalse(start_mod.folder_not_working({}, "/tmp/f"))
        with mock.patch.object(start_mod.status_mod, "collect", return_value=([], {})):
            self.assertFalse(start_mod.folder_not_working({}, "/tmp/f"))
        with mock.patch.object(start_mod.status_mod, "collect", side_effect=OSError):
            self.assertFalse(start_mod.folder_not_working({}, "/tmp/f"))


if __name__ == "__main__":
    unittest.main()
