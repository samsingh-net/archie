"""Archie Bridge: the ORIGIN rule that replaced the passphrase, the `lane` field of a send, the removal of everything that served
the passphrase, and the bridge behaviour that lived in the old passphrase test module and does not depend on a passphrase (stray files, file
moves, poll order, state-file robustness, notifications, git lookup). Temp folders only: no real vault, no real ~/.claude, no real claude or
wt, no network. The fake launcher plays git everywhere except in RealGitTests, which runs the real git (when it is installed) against a
throwaway repo in a temp folder, with no system or global git config.
Run: python -m unittest tests.test_bridge_origin"""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from bridge import __main__ as cli  # noqa: E402
from bridge import core, limits, procs  # noqa: E402
from bridge import notify as notify_mod  # noqa: E402
from bridge import origin as origin_mod  # noqa: E402
from bridge import send as send_mod  # noqa: E402
from bridge import start as start_mod  # noqa: E402
from tests.test_bridge_actions import CLI_LINES, body_of, status_of  # noqa: E402
from tests.test_bridge_courier import CourierEnv  # noqa: E402
from tests.test_bridge_resume import BIG, ResumeEnv  # noqa: E402

SECRET = "Zq-secret-passphrase-value-77"
NOTE = "Note: the passphrase line is no longer needed; leave it out."
LANE_FAIL = "Failed: lane must be headless or left out."
GIT_ENV_KEYS = ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_TERMINAL_PROMPT", "GIT_OPTIONAL_LOCKS")


def hashlib_sha(b):
    import hashlib
    return hashlib.sha256(b).hexdigest()


class OriginEnv(ResumeEnv):
    """ResumeEnv (a closed command-line session, self.sid, in self.proj) plus a fake git that answers `check-ignore` and `ls-files` from
    self.ignore_rc / self.tracked_rc (each an int, an Exception to raise, or a procs.Result), and a Bridge that uses the REAL origin check."""

    def setUp(self):
        super().setUp()
        self.ignore_rc, self.tracked_rc = 0, 1                 # ignored by the vault repo, not tracked: a task file written on this PC
        self.format_rc = procs.Result(0, "sha1\n", "", False)  # the repo's object format
        self.known = "none"                                    # "none": the repo holds none of the asked blob ids; "all": every one; or an int / Result / Exception
        self.git_result = self.git

    def git(self, argv, kw):
        if "rev-parse" in argv:
            what = self.format_rc
        elif "cat-file" in argv:
            what = self.known
            if what in ("none", "all"):
                ids = (kw.get("stdin_text") or "").splitlines()
                return procs.Result(0, "".join(f"{i} {'blob 5' if what == 'all' else 'missing'}\n" for i in ids), "", False)
        elif "check-ignore" in argv:
            what = self.ignore_rc
        else:
            what = self.tracked_rc
        if isinstance(what, Exception):
            raise what
        return what if isinstance(what, procs.Result) else procs.Result(what, "", "", False)

    def rbridge(self, cfg=None):
        """A Bridge with the REAL origin check (the other test modules pass a fake that always passes)."""
        return core.Bridge(cfg or self.acfg(), alive=lambda pid: pid in self.live, log=self.out.append, launch=self.fake_launch, state_path=self.state,
                           logs_dir=self.logs, clock=lambda: self.now, notify=self.fake_notify)

    def rgo(self, action, **kw):
        kw.setdefault("bridge", self.rbridge())
        return self.go(action, **kw)

    def nothing_happened(self):
        self.assertEqual(self.calls, [])
        self.assertEqual(self.version_calls, [])
        self.assertFalse(self.starts_dir().exists())
        st = self.state_json() if self.state.exists() else {}
        for k in ("starts", "sends", "resumes", "couriers"):
            self.assertEqual(st.get(k, []), [], k)            # no slot was taken
        self.assertNotIn("opening", st)


# ------------------------------------------------------------------------------------------------------------------ the REAL git
def _find_git():
    import shutil
    p = shutil.which("git")
    return p if p and os.path.isabs(p) and os.path.basename(p).lower() in ("git.exe", "git") else None


@unittest.skipUnless(_find_git(), "git is not installed")
class RealGitTests(unittest.TestCase):
    """The origin check against the real git (the faked answers hid an argv git refuses, and a path that differs
    only in letter case). A throwaway repo in a temp folder; the same environment the bridge gives git (no system or global config)."""

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.vault = os.path.realpath(os.path.join(self.tmpdir.name, "vault"))
        self.q = os.path.join(self.vault, "Archie", "queue", "pc-archie")
        os.makedirs(self.q)
        self.git = _find_git()
        self.env = dict(procs.minimal_env(), **core.GIT_ENV)
        self.run_git("init", "-q", ".")
        self.run_git("config", "user.email", "t@example.invalid")
        self.run_git("config", "user.name", "t")
        self.write(os.path.join(self.vault, ".gitignore"), b"Archie/queue/\n")
        self.run_git("add", ".gitignore")
        self.run_git("commit", "-q", "-m", "init")
        cfg = core.normalise({"vault": self.vault, "origin": {"git": self.git}})
        self.out = []
        self.bridge = core.Bridge(cfg, log=self.out.append, launch=self.launch, state_path=os.path.join(self.tmpdir.name, "state.json"),
                                  logs_dir=os.path.join(self.tmpdir.name, "logs"))
        self.launched = []

    def launch(self, argv, **kw):
        self.launched.append(list(argv))
        if os.path.normcase(argv[0]) != os.path.normcase(self.git):
            raise AssertionError("only git may run here")
        return procs.real_launch(argv, **kw)

    def run_git(self, *args, stdin=None):
        import subprocess
        r = subprocess.run([self.git, "-C", self.vault, *args], env=self.env, input=stdin, capture_output=True, shell=False, timeout=30)
        self.assertEqual(r.returncode, 0, (args, r.stderr))
        return r.stdout.decode("utf-8", "replace").strip()

    @staticmethod
    def write(path, data):
        with open(path, "wb") as f:
            f.write(data)

    def task(self, name, data=b"---\nid: t-1\nfrom: chat-archie\naction: status\n---\n"):
        p = os.path.join(self.q, name)
        self.write(p, data)
        return p

    def check(self, path):
        return self.bridge._check_origin(self.vault, path)

    def test_a_file_written_here_passes_and_every_git_command_git_accepts(self):
        self.assertIsNone(self.check(self.task("local.md")))
        self.assertIsNone(self.check(self.task("[ab] -x.md", b"another local task\r\nwith crlf\r\n")))      # a glob-looking name, CRLF content
        self.assertIsNone(self.check(self.task("-dash.md", b"a name that starts with a dash\n")))
        self.assertEqual(self.out, [])                                                              # no "gave no answer" line: every question was answered
        self.assertEqual(self.bridge._ignored(self.vault, os.path.join(self.q, "local.md")), True)
        self.assertEqual(self.bridge._tracked(self.vault, os.path.join(self.q, "local.md")), False)
        self.assertEqual(self.bridge._known(self.vault, os.path.join(self.q, "local.md")), False)
        self.assertEqual(self.bridge._object_format(self.vault), "sha1")

    def test_a_tracked_file_is_refused_even_inside_the_ignored_folder(self):
        p = self.task("pulled.md", b"this one is tracked\n")
        self.run_git("add", "-f", "Archie/queue/pc-archie/pulled.md")
        self.assertEqual(self.check(p), ("needs-owner", origin_mod.ORIGIN_TRACKED))                 # staged only
        self.run_git("commit", "-q", "-m", "tracked")
        self.assertEqual(self.check(p), ("needs-owner", origin_mod.ORIGIN_TRACKED))                 # committed

    def test_a_file_tracked_under_another_letter_case_is_refused(self):
        data = b"upstream used other letter case\n"
        blob = self.run_git("hash-object", "-w", "--stdin", stdin=data)
        self.run_git("update-index", "--add", "--cacheinfo", f"100644,{blob},Archie/QUEUE/PC-ARCHIE/Evil.md")   # what a pull leaves in the index
        p = self.task("evil.md", data)                                                             # ... and on disk, in the existing folder
        self.assertEqual(self.bridge._tracked(self.vault, p), True)
        self.assertEqual(self.check(p)[1], origin_mod.ORIGIN_TRACKED)

    def test_content_the_repo_already_holds_is_refused_whatever_the_index_says(self):
        data = b"---\nid: p-1\nfrom: chat-archie\naction: start\n---\ncame through git\n"
        self.run_git("hash-object", "-w", "--stdin", stdin=data)                                   # in the object store, in no index entry (a pull still running)
        p = self.task("racing.md", data)
        self.assertEqual(self.bridge._tracked(self.vault, p), False)
        self.assertEqual(self.bridge._known(self.vault, p), True)
        self.assertEqual(self.check(p), ("needs-owner", origin_mod.ORIGIN_KNOWN))
        p2 = self.task("racing-crlf.md", data.replace(b"\n", b"\r\n"))                            # checked out with CRLF line ends: the stored blob has LF
        self.assertEqual(self.check(p2), ("needs-owner", origin_mod.ORIGIN_KNOWN))
        self.assertIsNone(self.check(self.task("fresh.md", data + b"one more line\n")))           # other content: a local task

    def test_a_queue_folder_that_is_not_ignored_is_refused(self):
        self.write(os.path.join(self.vault, ".gitignore"), b"# nothing\n")
        self.assertEqual(self.check(self.task("local.md")), ("needs-owner", origin_mod.ORIGIN_NOT_IGNORED))

    def test_a_vault_that_is_not_a_repository_is_refused(self):
        other = os.path.realpath(os.path.join(self.tmpdir.name, "plain"))
        q = os.path.join(other, "Archie", "queue", "pc-archie")
        os.makedirs(q)
        self.write(os.path.join(q, "t.md"), b"x\n")
        cfg = core.normalise({"vault": other, "origin": {"git": self.git}})
        b = core.Bridge(cfg, log=self.out.append, launch=self.launch, state_path=os.path.join(self.tmpdir.name, "s2.json"),
                        logs_dir=os.path.join(self.tmpdir.name, "logs2"))
        with mock.patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": os.path.dirname(other)}):
            self.assertEqual(b._check_origin(other, os.path.join(q, "t.md")), ("needs-owner", origin_mod.ORIGIN_UNKNOWN))

    def test_only_read_only_git_commands_run_and_nothing_is_written_to_the_repo(self):
        before = self.run_git("count-objects", "-v")
        self.assertIsNone(self.check(self.task("local.md")))
        self.assertEqual(self.run_git("count-objects", "-v"), before)                             # no object was written
        self.assertEqual(self.run_git("status", "--porcelain"), "")
        verbs = [next(a for a in argv if a in ("check-ignore", "ls-files", "rev-parse", "cat-file")) for argv in self.launched]
        self.assertEqual(verbs, ["check-ignore", "ls-files", "rev-parse", "cat-file"])


# ------------------------------------------------------------------------------------------------------------------ the real check
class OriginCheckTests(OriginEnv):
    def test_ignored_and_untracked_runs_and_git_is_asked_exactly_so(self):
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_X": "1", "ANTHROPIC_API_KEY": "k", "GH_TOKEN": "t", "CLAUDECODE": "1"}):
            t = self.rgo("start", tid="o-1", fields=self.sf())
        self.assertEqual(status_of(t), "done", t)
        self.assertEqual(len(self.git_calls), 4)
        vault = os.path.realpath(str(self.vault))
        rel = "Archie/queue/pc-archie/o-1.md"
        pre = ["-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c", "core.hooksPath=NUL", "-C", vault]
        (a1, k1), (a2, k2), (a3, k3), (a4, k4) = self.git_calls
        g = str(self.git_exe)
        self.assertEqual(a1, [g] + pre + ["check-ignore", "-q", "--", rel])                         # (1) ignored by the vault repo
        self.assertEqual(a2, [g, "--icase-pathspecs", "--noglob-pathspecs"] + pre + ["ls-files", "--error-unmatch", "--", rel])    # (2) not tracked, any case
        self.assertEqual(a3, [g] + pre + ["rev-parse", "--show-object-format"])
        self.assertEqual(a4, [g] + pre + ["cat-file", "--batch-check"])                            # (3) the repo does not hold the content
        self.assertEqual(a1, core.git_ignore_argv(g, vault, rel))
        self.assertEqual(a2, core.git_argv(g, vault, rel))
        self.assertEqual(a3, core.git_format_argv(g, vault))
        self.assertEqual(a4, core.git_known_argv(g, vault))
        for a in (a1, a2, a3, a4):
            self.assertNotIn("--literal-pathspecs", a)                                             # check-ignore refuses it (exit 128)
        done = (self.vault / "Archie" / "queue" / "done" / "o-1.md").read_bytes()               # the handled bytes, moved after the task
        self.assertEqual(k4["stdin_text"], "".join(i + "\n" for i in core.blob_ids(done, "sha1")))
        self.assertRegex(k4["stdin_text"], r"\A(?:[0-9a-f]{40}\n){1,2}\Z")
        base = procs.minimal_env()
        for k in (k1, k2, k3, k4):
            self.assertEqual((k["cwd"], k["timeout"], k["wait"], k["no_window"]), (vault, 20, True, True))
            if k is not k4:
                self.assertIsNone(k["stdin_text"])
            env = k["env"]
            self.assertEqual({x: env[x] for x in GIT_ENV_KEYS}, {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "NUL", "GIT_TERMINAL_PROMPT": "0",
                                                                  "GIT_OPTIONAL_LOCKS": "0"})
            self.assertEqual(sorted(set(env) - set(base)), sorted(GIT_ENV_KEYS))
            self.assertFalse(any(x.upper().startswith(("CLAUDE", "ANTHROPIC")) for x in env))
            self.assertNotIn("GH_TOKEN", env)

    def test_a_tracked_file_is_refused_needs_owner_and_nothing_is_launched(self):
        for label, ign, trk in (("ignored but tracked", 0, 0), ("not ignored and tracked", 1, 0)):
            with self.subTest(label):
                self.ignore_rc, self.tracked_rc = ign, trk
                for action, fields in (("start", self.sf()), ("send", {"target": self.sid})):
                    t = self.rgo(action, tid=f"t-{action}-{ign}", fields=fields)
                    self.assertEqual(status_of(t), "needs-owner", t)
                    self.assertEqual(body_of(t), origin_mod.ORIGIN_TRACKED)
        self.nothing_happened()
        self.assertEqual(list(self.qfolder("projq").iterdir()), [])
        self.assertIn("tracked by the vault's git", origin_mod.ORIGIN_TRACKED)

    def test_content_the_vault_git_already_holds_is_refused(self):
        self.known = "all"                                     # ignored and untracked, but the repo has this exact content: it came through git
        for action, fields in (("start", self.sf()), ("send", {"target": self.sid})):
            t = self.rgo(action, tid=f"k-{action}", fields=fields)
            self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_KNOWN))
        self.nothing_happened()
        self.assertEqual(list(self.qfolder("projq").iterdir()), [])

    def test_no_answer_to_the_content_question_is_a_refusal(self):
        ok = procs.Result(0, "sha1\n", "", False)
        cases = {"format rc 128": (procs.Result(128, "", "", False), "none"), "format is another word": (procs.Result(0, "md5\n", "", False), "none"),
                 "format empty": (procs.Result(0, "", "", False), "none"), "format timed out": (procs.Result(None, "", "", True), "none"),
                 "format raises": (OSError("x"), "none"), "batch rc 1": (ok, 1), "batch rc 128": (ok, 128),
                 "batch timed out": (ok, procs.Result(None, "", "", True)), "batch raises": (ok, OSError("x")),
                 "batch says nothing": (ok, procs.Result(0, "", "", False)), "batch says too much": (ok, procs.Result(0, "a missing\nb missing\nc missing\nd missing\n", "", False)),
                 "batch answers about another id": (ok, procs.Result(0, "0" * 40 + " missing\n" + "1" * 40 + " missing\n", "", False))}
        for label, (fmt, known) in cases.items():
            with self.subTest(label):
                self.format_rc, self.known = fmt, known
                t = self.rgo("start", tid=f"kn-{len(self.git_calls)}", fields=self.sf())
                self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_UNKNOWN), label)
        self.nothing_happened()

    def test_a_garbled_batch_line_for_the_right_id_is_no_answer(self):
        def garbled(argv, kw):
            return procs.Result(0, "".join(f"{i} ambiguous\n" for i in kw["stdin_text"].splitlines()), "", False)
        b = self.rbridge()
        real = self.git

        def git(argv, kw):
            return garbled(argv, kw) if "cat-file" in argv else real(argv, kw)
        self.git_result = git
        t = self.rgo("start", tid="kg-1", fields=self.sf(), bridge=b)
        self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_UNKNOWN))
        self.nothing_happened()

    def test_blob_ids_are_the_git_ids_of_the_content_as_it_is_and_with_lf_line_ends(self):
        import hashlib
        self.assertEqual(core.blob_ids(b"", "sha1"), ["e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"])              # git's well-known empty blob
        self.assertEqual(core.blob_ids(b"hello\n", "sha1"), ["ce013625030ba8dba906f756967f9e9ca394464a"])       # `echo hello | git hash-object --stdin`
        crlf = core.blob_ids(b"a\r\nb\r\n", "sha1")
        self.assertEqual(crlf, [hashlib.sha1(b"blob 6\0a\r\nb\r\n").hexdigest(), hashlib.sha1(b"blob 4\0a\nb\n").hexdigest()])
        self.assertEqual(len(core.blob_ids(b"a\r\nb\r\n", "sha256")[0]), 64)
        with self.assertRaises(KeyError):
            core.blob_ids(b"x", "md5")

    def test_the_object_format_is_asked_once_per_run(self):
        b = self.rbridge()
        for i in range(3):
            self.assertEqual(status_of(self.rgo("start", tid=f"f-{i}", fields=self.sf(f"F{i}"), bridge=b, cfg=None)), "done" if i < 1 else status_of(self.result(f"f-{i}")))
        self.assertEqual(len([c for c in self.git_calls if "rev-parse" in c[0]]), 1)
        self.assertEqual(len([c for c in self.git_calls if "cat-file" in c[0]]), 3)

    def test_a_path_that_is_not_ignored_is_refused(self):
        self.ignore_rc, self.tracked_rc = 1, 1
        for action, fields in (("start", self.sf()), ("send", {"target": self.sid})):
            t = self.rgo(action, tid=f"n-{action}", fields=fields)
            self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_NOT_IGNORED))
        self.assertIn(".gitignore needs Archie/queue/", origin_mod.ORIGIN_NOT_IGNORED)
        self.nothing_happened()

    def test_no_answer_from_git_is_a_refusal(self):
        def boom(argv, kw):
            raise OSError("no git")
        cases = {"check-ignore rc 128": (128, 1), "ls-files rc 128": (0, 128), "both rc 128": (128, 128), "rc 2": (2, 1), "rc None": (None, 1),
                 "timed out": (procs.Result(None, "", "", True), 1), "timed out later": (0, procs.Result(None, "", "", True)),
                 "launcher raises": (OSError("x"), 1), "launcher raises later": (0, OSError("x")), "not a repository": (128, 128)}
        for label, (ign, trk) in cases.items():
            with self.subTest(label):
                self.ignore_rc, self.tracked_rc = ign, trk
                for action, fields in (("start", self.sf()), ("send", {"target": self.sid})):
                    t = self.rgo(action, tid=f"u-{action}-{len(self.git_calls)}", fields=fields, bridge=self.rbridge())
                    self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_UNKNOWN), label)
        self.nothing_happened()

    def test_no_answer_is_asked_once_more_and_an_answer_is_never_re_asked(self):
        """2026-11-29: a git call that times out or cannot run is tried GIT_TRIES (2) times with GIT_TIMEOUT_S (20 s) each. The check is as
        strict as before: a second silence is still a refusal, and whatever git ANSWERS (0, 1 or 128) is taken as it is, never asked again."""
        self.assertEqual((core.GIT_TIMEOUT_S, core.GIT_TRIES), (20, 2))
        silent = {"n": 0}

        def flaky(first):
            def git(argv, kw):
                if "check-ignore" in argv:
                    silent["n"] += 1
                    if silent["n"] <= abs(first) or first == 99:
                        if first == 99 or first < 0:               # 99: raises every time; a negative count: raises that many times, then answers
                            raise OSError("x")
                        return procs.Result(None, "", "", True)
                return self.git(argv, kw)
            return git

        def asks():
            return len([c for c in self.git_calls if "check-ignore" in c[0]])
        # one silence, then an answer: the task is NOT refused for origin, and check-ignore was asked exactly twice
        refusals = {v for k, v in vars(origin_mod).items() if k.startswith("ORIGIN_") and isinstance(v, str)}   # every origin refusal text
        self.assertIn(origin_mod.ORIGIN_UNKNOWN, refusals)
        self.git_result = flaky(1)
        t = self.rgo("send", tid="retry-1", fields={"target": self.sid}, bridge=self.rbridge())
        self.assertNotIn(body_of(t), refusals)                             # the origin check passed: whatever came next was not an origin refusal
        self.assertEqual(asks(), 2)
        silent["n"] = 0
        self.git_result = flaky(-1)                                        # the launcher raises once, then git answers
        mark = asks()
        t = self.rgo("send", tid="retry-1b", fields={"target": self.sid}, bridge=self.rbridge())
        self.assertNotIn(body_of(t), refusals)
        self.assertEqual(asks() - mark, 2)
        self.assertEqual({c[1]["timeout"] for c in self.git_calls}, {20})   # every try, the retry included, gets the full 20 s
        # two silences: refused exactly as before, after exactly two tries
        before, silent["n"] = asks(), 0
        self.git_result = flaky(2)
        t = self.rgo("send", tid="retry-2", fields={"target": self.sid}, bridge=self.rbridge())
        self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_UNKNOWN))
        self.assertEqual(asks() - before, 2)
        # the launcher raising both times: the same refusal
        before, silent["n"] = asks(), 0
        self.git_result = flaky(99)
        t = self.rgo("send", tid="retry-3", fields={"target": self.sid}, bridge=self.rbridge())
        self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_UNKNOWN))
        self.assertEqual(asks() - before, 2)
        # an ANSWER that is not 0 or 1 (128) is a refusal after ONE call: it is not retried
        before = asks()
        self.git_result = self.git
        self.ignore_rc = 128
        t = self.rgo("send", tid="retry-4", fields={"target": self.sid}, bridge=self.rbridge())
        self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_UNKNOWN))
        self.assertEqual(asks() - before, 1)

    def test_git_that_cannot_be_found_is_a_refusal_and_is_logged_once(self):
        cfg = self.acfg(origin={"git": str(self.tmp / "nowhere" / "git.exe")})
        b = self.rbridge(cfg)
        for i in range(2):
            t = self.rgo("start", tid=f"g-{i}", fields=self.sf(f"A{i}"), bridge=b)
            self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_UNKNOWN))
        self.assertEqual(self.git_calls, [])
        self.assertEqual(len([x for x in self.out if "git was not found" in x]), 1)
        self.nothing_happened()

    def test_the_wording_of_the_three_refusals(self):
        self.assertEqual(origin_mod.ORIGIN_TRACKED, "this task file is tracked by the vault's git, so it may have come from another device; only task "
                                                    "files written on this PC are accepted")
        self.assertEqual(origin_mod.ORIGIN_NOT_IGNORED, "the bridge's queue folder is not ignored by the vault's git (.gitignore needs "
                                                        "Archie/queue/); start and send are refused until the owner fixes it")
        self.assertEqual(origin_mod.ORIGIN_KNOWN, "this task file's content is already in the vault's git, so it may have come from another device; "
                                                  "only task files written on this PC are accepted")
        self.assertEqual(origin_mod.ORIGIN_UNKNOWN, "the bridge could not check with git that this task file was written on this PC; start and "
                                                    "send are refused")

    def test_status_never_runs_the_check(self):
        self.ignore_rc = self.tracked_rc = OSError("git must not be asked for a status task")
        t = self.rgo("status", tid="s-1")
        self.assertEqual(status_of(t), "done", t)
        self.assertEqual(self.git_calls, [])

    def test_a_refused_task_takes_no_slot_and_the_next_one_still_runs(self):
        cfg = self.acfg(start={"max_per_hour": 1}, send=dict(BIG, max_per_hour=1))
        self.ignore_rc, self.tracked_rc = 1, 1
        b = self.rbridge(cfg)
        self.assertEqual(status_of(self.rgo("start", tid="r-1", fields=self.sf(), bridge=b)), "needs-owner")
        self.assertEqual(status_of(self.rgo("send", tid="r-2", fields={"target": self.sid}, bridge=b)), "needs-owner")
        self.nothing_happened()
        self.ignore_rc, self.tracked_rc = 0, 1
        self.assertEqual(status_of(self.rgo("start", tid="r-3", fields=self.sf(), bridge=b)), "done")        # the one start slot was still free
        self.now += 31
        self.assertEqual(status_of(self.rgo("send", tid="r-4", fields={"target": self.sid}, bridge=b)), "done")     # and the one send slot too

    def test_the_check_comes_after_validation_and_the_switch_and_runs_once_per_task(self):
        off = self.acfg(actions={"status": True, "start": False, "send": False})
        t = self.rgo("start", tid="v-1", fields=self.sf(), bridge=self.rbridge(off))
        self.assertEqual(status_of(t), "needs-owner")
        self.assertIn("switched off", t)
        t = self.rgo("start", tid="v-2", fields=self.sf(folder=self.other))                          # a refused folder: parse fails first
        self.assertEqual(status_of(t), "failed")
        self.assertEqual(self.git_calls, [])
        self.assertEqual(status_of(self.rgo("start", tid="v-3", fields=self.sf())), "done")
        self.assertEqual(len(self.git_calls), 4)                                                      # one check (three questions and the object format) for one task

    def test_the_vault_is_asked_about_the_glob_named_file_literally(self):
        self.drop("[ab].md", "g-1", action="start", extra="".join(f"{k}: {v}\n" for k, v in self.sf().items()), body="x")
        self.rbridge().poll_once()
        self.assertEqual(self.git_calls[0][0][-1], "Archie/queue/pc-archie/[ab].md")
        self.assertEqual(self.git_calls[1][0][-1], "Archie/queue/pc-archie/[ab].md")
        self.assertIn("--noglob-pathspecs", self.git_calls[1][0])                                  # `[ab]` is a name, not a pattern
        self.assertIn("--icase-pathspecs", self.git_calls[1][0])

    def test_a_bridge_without_a_task_path_refuses(self):
        b = self.rbridge()
        self.assertEqual(b._run_task("start", self.now, {"target": "A", "folder": str(self.proj), "id": "x"}, "x", "x-1"),
                         ("needs-owner", origin_mod.ORIGIN_UNKNOWN))
        self.assertEqual(self.calls, [])

    def test_an_injected_check_that_raises_refuses(self):
        def bad(vault, qpath):
            raise RuntimeError("x")
        b = core.Bridge(self.acfg(), alive=lambda pid: pid in self.live, log=self.out.append, launch=self.fake_launch, state_path=self.state,
                        logs_dir=self.logs, clock=lambda: self.now, notify=self.fake_notify, origin=bad)
        t = self.go("start", tid="b-1", fields=self.sf(), bridge=b)
        self.assertEqual((status_of(t), body_of(t)), ("needs-owner", origin_mod.ORIGIN_UNKNOWN))
        self.assertEqual(self.calls, [])

    def test_git_is_never_found_in_the_current_folder_or_the_repo_or_the_vault(self):
        want = "git.exe" if os.name == "nt" else "git"
        evil = {n: self.tmp / n for n in ("cwd", "repoish", "ok")}
        for d in evil.values():
            d.mkdir()
            (d / want).write_bytes(b"")
        path = os.pathsep.join(["relative-dir", "", str(evil["cwd"]), str(self.vault), str(evil["ok"])])
        cfg = self.acfg(origin={"git": "git"})

        def mk(env, c=cfg):
            return core.Bridge(c, env=env, logs_dir=self.logs, state_path=self.state, log=self.out.append, launch=self.fake_launch, notify=self.fake_notify)
        with mock.patch.object(core.os, "getcwd", return_value=str(evil["cwd"])):
            self.assertEqual(mk({"Path": path})._resolve_git(), os.path.join(str(evil["ok"]), want))      # the first usable ABSOLUTE entry
            (self.vault / want).write_bytes(b"")
            self.assertIsNone(mk({"PATH": os.pathsep.join(["git-here", str(evil["cwd"]), str(self.vault)])})._resolve_git())
        self.assertIsNone(mk({"PATH": str(ROOT / "docs")})._resolve_git())                              # inside the repo: barred

    def test_origin_git_must_be_an_absolute_existing_file_named_git(self):
        want = "git.exe" if os.name == "nt" else "git"
        other = self.tmp / "bin" / ("tool.exe" if os.name == "nt" else "tool")
        other.write_bytes(b"")

        def resolve(conf):
            cfg = self.acfg(origin={"git": conf})
            return core.Bridge(cfg, env={"PATH": str(self.tmp / "bin")}, logs_dir=self.logs, state_path=self.state, log=self.out.append,
                               launch=self.fake_launch, notify=self.fake_notify)._resolve_git()
        self.assertEqual(resolve(str(self.tmp / "bin" / want)), str(self.tmp / "bin" / want))
        self.assertIsNone(resolve(str(other)))                              # not named git
        self.assertIsNone(resolve(str(self.tmp / "nowhere" / want)))        # does not exist: no fallback to the search path for an absolute setting
        self.assertEqual(resolve("git"), str(self.tmp / "bin" / want))      # not absolute: git.exe is searched on the absolute PATH entries


# ------------------------------------------------------------------------------------------------------------------ the facts and the guards
class OriginFactsTests(OriginEnv):
    def test_the_fact_is_set_during_the_task_and_reset_when_it_ends(self):
        seen = {}

        def launcher(argv, kw):
            seen["during"] = dict(b.cur)
            return procs.Result(None, "", "", False)
        self.launch_result = launcher
        b = self.rbridge()
        self.assertEqual(b.cur, {})
        self.assertEqual(status_of(self.rgo("start", tid="f-1", fields=self.sf(), bridge=b)), "done")
        self.assertEqual(seen["during"], {"sender": "chat-archie", "origin": "ok"})
        self.assertEqual(b.cur, {})                                            # label the facts of a finished task describe nothing after it
        self.ignore_rc = 1
        self.assertEqual(status_of(self.rgo("start", tid="f-2", fields=self.sf("B"), bridge=b)), "needs-owner")
        self.assertEqual(b.cur, {})

    def test_a_crash_in_a_task_still_resets_the_facts(self):
        b = self.rbridge()
        with mock.patch.object(start_mod, "run", side_effect=RuntimeError("boom")):
            self.rgo("start", tid="c-1", fields=self.sf(), bridge=b)
        self.assertEqual(b.cur, {})
        self.assertEqual(status_of(self.result("c-1")), "failed")

    def test_every_lane_refuses_a_direct_call_without_the_origin_fact_and_does_nothing(self):
        self.queue_ready()
        b = self.abridge(origin_ok=False)
        sess, _ = send_mod.resolve(b.cfg, self.sid, self.now, b.alive)
        paths = core.ensure_dirs(b.cfg)
        p = start_mod.parse(b.cfg, {"target": "Alpha", "folder": str(self.proj)}, "x")
        for cur in ({}, {"state": "none"}, {"origin": "failed"}, {"origin": None}, {"origin": ("ok",)}, {"judged": None}, {"state": "verdict", "judged": None}):
            with self.subTest(cur):
                b.cur = dict(cur)
                self.assertEqual(start_mod.run(b, "d-0", self.now, {}, "x", p), ("failed", send_mod.NOT_PASSED))
                self.assertEqual(send_mod.lane_resume(b, "d-1", self.now, sess, "x", {}), ("failed", send_mod.NOT_PASSED))
                self.assertEqual(send_mod.lane_courier(b, "d-2", self.now, sess, "x", {}), ("failed", send_mod.NOT_PASSED))
                self.assertEqual(send_mod.lane_b(b, "d-3", self.now, sess, "x", paths), ("failed", send_mod.NOT_PASSED))
                self.assertEqual(send_mod.lane_a(b, "d-4", self.now, sess, "x"), ("failed", send_mod.NOT_PASSED))
        self.nothing_happened()
        self.assertEqual(list(self.qfolder("projq").iterdir()), [])
        self.assertFalse(self.outbox_dir().exists())
        self.assertEqual(origin_mod.NOT_PASSED, "Failed: the origin check was not passed for this task.")

    def outbox_dir(self):
        return self.logs / "bridge-outbox"

    def test_with_the_fact_the_lanes_run(self):
        self.queue_ready()
        b = self.abridge()
        self.assertEqual(b.cur, {"origin": "ok", "sender": "chat-archie"})
        sess, _ = send_mod.resolve(b.cfg, self.sid, self.now, b.alive)
        self.assertEqual(send_mod.lane_resume(b, "ok-1", self.now, sess, "x", {})[0], "done")
        b = self.abridge()
        self.launch_result = procs.Result(0, self.cli_json(self.sid, "the reply"), "", False)
        self.now += 31
        self.assertEqual(send_mod.lane_a(b, "ok-2", self.now, sess, "x")[0], "done")


# ------------------------------------------------------------------------------------------------------------------ the lane field
class LaneFieldTests(OriginEnv):
    def setUp(self):
        super().setUp()
        self.launch_result = procs.Result(0, self.cli_json(self.sid, "the reply"), "", False)

    def lsend(self, tid, lane=None, target=None, cfg=None, **kw):
        fields = {"target": target or self.sid}
        if lane is not None:
            fields["lane"] = lane
        return self.rgo("send", tid=tid, fields=fields, bridge=self.rbridge(cfg), **kw)

    def test_lane_headless_runs_the_answer_only_turn(self):
        t = self.lsend("l-1", "headless")
        self.assertEqual(status_of(t), "done", t)
        (argv, kw), = self.calls
        self.assertEqual(argv, self.expected_lane_a())
        self.assertIn("> the reply", t)
        self.assertEqual(self.wt_calls(), [])
        self.assertTrue(kw["stdin_text"].startswith(procs.WRAPPER_PREFIXES[0]))
        self.assertIn(send_mod.ANSWER_ONLY, kw["stdin_text"])

    def test_headless_that_is_not_possible_fails_and_never_uses_another_lane(self):
        self.queue_ready()
        open_sid = self.session(self.main, str(self.proj), name="Workbench", report="r", lines=CLI_LINES)
        unknown_dir = self.main / "sessions" / "4242.json"
        cases = {
            "session open": (dict(target="Workbench"), send_mod.WHY_OPEN),
            "headless switched off": (dict(cfg=self.acfg(send={"headless": False})), "headless turns are switched off"),
            "version not pinned": (dict(cfg=self.acfg(send={"cli_versions_ok": []})), send_mod.VERSION_REASON),
        }
        for label, (kw, why) in cases.items():
            with self.subTest(label):
                t = self.lsend(f"x-{label.replace(' ', '')}", "headless", **kw)
                self.assertEqual(status_of(t), "failed", t)
                self.assertEqual(body_of(t), send_mod.HEADLESS_NOT_POSSIBLE.format(why=why))
                self.assertIn("Leave `lane: headless` out of the task to use the other lanes.", t)
        unknown_dir.mkdir()                                                    # liveness cannot be told
        t = self.lsend("x-unknown", "headless")
        self.assertEqual((status_of(t), body_of(t)), ("failed", send_mod.HEADLESS_NOT_POSSIBLE.format(why=send_mod.UNKNOWN_WHY)))
        self.assertEqual(self.calls, [])                                       # never a turn, a reopened window or a courier
        self.assertEqual(self.wt_calls(), [])
        self.assertEqual(list(self.qfolder("projq").iterdir()), [])            # never the queue lane
        self.assertEqual(self.outbox_files_list(), [])
        self.assertEqual(open_sid, open_sid)

    def outbox_files_list(self):
        d = self.logs / "bridge-outbox"
        return list(d.iterdir()) if d.exists() else []

    def test_bad_lane_values_fail_with_the_fixed_text_and_nothing_runs(self):
        for bad in ("Headless", "HEADLESS", "headless now", "head less", "queue", "resume", "courier", "", "headless;", "true", "1"):
            with self.subTest(repr(bad)):
                t = self.lsend("b-" + str(abs(hash(bad)))[:6], bad)
                self.assertEqual((status_of(t), body_of(t)), ("failed", LANE_FAIL))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.version_calls, [])
        self.assertEqual(self.git_calls, [])                                   # parse fails before the origin check

    def test_a_lane_field_on_a_start_or_a_status_task_is_ignored(self):
        t = self.rgo("start", tid="ls-1", fields=dict(self.sf(), lane="whatever"))
        self.assertEqual(status_of(t), "done", t)
        t = self.rgo("start", tid="ls-2", fields=dict(self.sf("Beta"), lane=""))
        self.assertEqual(status_of(t), "done", t)
        t = self.rgo("status", tid="ls-3", fields={"lane": "headless"})
        self.assertEqual(status_of(t), "done", t)

    def test_the_default_lanes_need_no_key(self):
        self.queue_ready()
        t = self.lsend("d-1")                                                   # closed session: the resume lane
        self.assertEqual(status_of(t), "done", t)
        self.assertEqual(len(self.wt_calls()), 1)
        self.assertEqual([c for c in self.calls if "-p" in c[0]], [])           # not a headless turn
        self.now += 31
        t = self.lsend("d-2", cfg=self.acfg(send=dict(BIG, resume=False)))     # resume off: the queue lane with the reason
        self.assertEqual(status_of(t), "done", t)
        self.assertIn("Resume lane not used: resume is switched off.", t)
        self.assertEqual(len(list(self.qfolder("projq").iterdir())), 1)
        open_sid = self.session(self.main, str(self.proj), name="Workbench", report="r", lines=CLI_LINES)
        t = self.lsend("d-3", target="Workbench")                                # open, courier off: the queue lane
        self.assertEqual(status_of(t), "done", t)
        self.assertIn("put in its queue (projq)", t)
        self.assertEqual(len(list(self.qfolder("projq").iterdir())), 2)
        self.assertTrue(open_sid)

    def test_unknown_liveness_goes_to_the_queue_lane(self):
        self.queue_ready()
        (self.main / "sessions" / "4243.json").mkdir()
        t = self.lsend("u-1")
        self.assertEqual(status_of(t), "done", t)
        self.assertIn("the bridge could not tell whether the session is open", t)
        self.assertEqual(self.calls, [])
        self.assertEqual(len(list(self.qfolder("projq").iterdir())), 1)

    def test_is_headless_send_follows_the_lane_field(self):
        paths = core.ensure_dirs(self.acfg())
        b = self.rbridge()

        def drop(name, extra):
            self.drop(name, name[:-3], action="send", extra=f"target: {self.sid}\n{extra}", body="q")
            return b._is_headless_send(paths, name, self.now)
        self.assertTrue(drop("h-1.md", "lane: headless\n"))
        self.assertFalse(drop("h-2.md", ""))                                    # no lane field: the other lanes
        self.assertFalse(drop("h-3.md", "lane: Headless\n"))
        self.assertFalse(drop("h-4.md", "lane: queue\n"))
        b.cfg["send"]["headless"] = False
        self.assertFalse(drop("h-5.md", "lane: headless\n"))

    def test_send_dry_prints_the_lane_for_the_lane_field(self):
        cf = self.tmp / "dry.json"
        cf.write_text(json.dumps({"vault": str(self.vault), "folder_allowlist": [str(self.work)], "ignore_cwd_contains": [".claude-mem"],
                                  "claude_exe": str(self.claude), "accounts": [{"name": "main", "dir": str(self.main)}],
                                  "start": {"wt": str(self.wt)}, "send": {"headless": True, "resume": True}}), encoding="utf-8")

        def dry(*args):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.main(["send-dry", "--config", str(cf), "--target", self.sid, *args], alive=lambda pid: pid in self.live)
            return rc, buf.getvalue()
        rc, out = dry()
        self.assertEqual(rc, 0)
        self.assertIn("lane: resume", out)
        self.assertNotIn("passphrase", out)
        rc, out = dry("--lane", "headless")
        self.assertEqual(rc, 0)
        self.assertIn("lane: headless (answer-only turn)", out)
        self.assertIn(json.dumps(self.expected_lane_a()), out)
        for bad in (["--with-key"], ["--lane", "queue"], ["--lane", "Headless"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                cli.main(["send-dry", "--config", str(cf), "--target", self.sid, *bad])
            self.assertEqual(cm.exception.code, 2)
        self.assertEqual((self.calls, self.version_calls), ([], []))


class CourierWithoutAKeyTests(CourierEnv):
    def test_an_open_session_gets_the_courier_with_no_key_and_the_queue_lane_as_fallback(self):
        t = self.csend(tid="k-1")
        self.assertEqual(status_of(t), "done", t)
        self.assertIn("Doorbell delivered", t)
        self.assertEqual(len(self.courier_calls()), 1)
        self.assertEqual(self.qfiles(), [])
        t = self.csend(tid="k-2", cfg=self.acfg(send={"courier": False}))
        self.assertEqual(status_of(t), "done", t)
        self.assertIn("put in its queue (projq)", t)
        self.assertEqual(len(self.qfiles()), 1)


# ------------------------------------------------------------------------------------------------------------------ the passphrase is gone
class PassphraseLineIgnoredTests(OriginEnv):
    def lines(self, key="passphrase"):
        return f"{key}: {SECRET}\n"

    def test_a_passphrase_line_is_ignored_with_one_fixed_note_and_leaks_nowhere(self):
        self.queue_ready()
        raw_files = {}
        for tid, action, fields, key in (("p-1", "start", self.sf(), "passphrase"), ("p-2", "send", {"target": self.sid, "lane": "headless"}, "passphrase"),
                                         ("p-3", "status", {}, "code"), ("p-4", "send", {"target": self.sid}, "Passphrase")):
            self.launch_result = procs.Result(0, self.cli_json(self.sid, "the reply"), "", False)
            extra = "".join(f"{k}: {v}\n" for k, v in fields.items()) + self.lines(key)
            self.drop(f"{tid}.md", tid, action=action, body="hello there", extra=extra)
            raw_files[tid] = (self.queue / f"{tid}.md").read_bytes()
            self.now += 31
            self.rbridge().poll_once()
            t = self.result(tid)
            self.assertEqual(status_of(t), "done", t)
            self.assertEqual(t.count(NOTE), 1, t)                                   # one fixed extra line
            self.assertTrue(t.rstrip().endswith(NOTE), t)
        # nothing written or logged or launched carries the value; the task files are moved untouched (never rewritten)
        seen = self.everything_written() + self.everything_under_logs() + "\n".join(
            "\n".join(c[0]) + str(c[1].get("stdin_text")) for c in self.calls + self.git_calls)
        self.assertNotIn(SECRET, seen)
        for tid, raw in raw_files.items():
            self.assertEqual((self.done / f"{tid}.md").read_bytes(), raw)
        self.assertNotIn("a passphrase line was removed", "\n".join(self.out))

    def test_the_note_is_added_to_failures_and_refusals_too_and_only_when_a_line_is_there(self):
        t = self.go("start", tid="n-1", fields=self.sf(folder=self.other), lines=self.lines(), bridge=self.rbridge())
        self.assertEqual(status_of(t), "failed")
        self.assertIn(NOTE, t)
        self.ignore_rc = 1
        t = self.go("start", tid="n-2", fields=self.sf("B"), lines=self.lines(), bridge=self.rbridge())
        self.assertEqual(status_of(t), "needs-owner")
        self.assertIn(NOTE, t)
        self.assertNotIn(SECRET, t)
        t = self.go("start", tid="n-3", fields=self.sf("C"), bridge=self.rbridge())
        self.assertNotIn(NOTE, t)

    def test_a_wrong_or_empty_passphrase_changes_nothing_and_is_never_counted(self):
        for i, value in enumerate(("wrong passphrase here", "", "x")):
            self.now += 31
            t = self.go("start", tid=f"w-{i}", fields=self.sf(f"A{i}"), lines=f"passphrase: {value}\n",
                        bridge=self.rbridge(self.acfg(start={"max_per_hour": 100})))
            self.assertEqual(status_of(t), "done", t)
        st = self.state_json()
        self.assertNotIn("bad", st)
        self.assertNotIn("locked_until", st)


class RemovedTests(OriginEnv):
    def test_the_modules_are_gone(self):
        for name in ("passphrase", "scrub", "codes"):
            with self.assertRaises(ImportError, msg=name):
                __import__("bridge." + name)
            self.assertFalse((ROOT / "bridge" / f"{name}.py").exists())
        self.assertFalse((ROOT / "tests" / "test_bridge_passphrase.py").exists())

    def test_the_functions_and_flags_are_gone(self):
        for name in ("passphrase_verdict", "passphrase_verified", "_judge", "_auth_for", "_mem_sync", "scrub_pass", "_scrub_pass", "_scrub_file",
                     "start_scrub_thread", "stop_scrub_thread", "scrubber_stopped", "_locked_text", "_set_exposed_state", "_flag_unknown", "_rewrite",
                     "_exposure_for", "_verify_pending", "_check_done_file", "_drop_records"):
            self.assertFalse(hasattr(core.Bridge, name), name)
        for name in ("verdict_keep_s", "FAIL_START", "FAIL_SEND", "EXPOSED_REFUSAL", "UNKNOWN_SUFFIX", "SCRUBBER_TEXT", "GIT_PER_PASS", "BACKLOG_MAX"):
            self.assertFalse(hasattr(core, name), name)
        for name in ("locked_until", "record_wrong", "is_exposed", "set_exposed", "is_exposure_unknown", "set_exposure_unknown", "clear_auth",
                     "auth_summary", "exposure_unknown_flag"):
            self.assertFalse(hasattr(limits.Gate, name), name)
        for name in ("MAX_WRONG_PER_HOUR", "LOCK_S"):
            self.assertFalse(hasattr(limits, name), name)
        for name in ("LOCK_TEXT", "EXPOSED_TEXT", "UNKNOWN_TEXT"):
            self.assertFalse(hasattr(notify_mod, name), name)
        self.assertFalse(hasattr(send_mod, "pass_mod"))
        b = self.abridge()
        for name in ("store", "verdicts", "unscrubbed", "exposed_mem", "lock_mem"):
            self.assertFalse(hasattr(b, name), name)

    def test_the_passphrase_and_codes_commands_are_unknown_now(self):
        for argv in (["passphrase", "set"], ["passphrase", "status"], ["passphrase", "rotate"], ["codes"], ["codes", "list"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
                cli.main(argv)
            self.assertEqual(cm.exception.code, 2, argv)
            self.assertNotIn("set", err.getvalue().split("bad command line")[-1])           # the arguments are never echoed
        for kw in ("store_path", "getpass_fn", "isatty", "repo"):
            with self.assertRaises(TypeError):
                cli.main(["check"], **{kw: None})

    def test_an_old_config_with_an_auth_section_loads_and_is_ignored(self):
        c = core.normalise({"auth": {"mode": "codes", "store": "C:\\x\\passphrase.json", "scrub_poll_s": 99, "git": "C:\\old\\git.exe"},
                            "actions": {"status": True}})
        self.assertNotIn("auth", c)
        self.assertEqual(c["origin"], {"git": "git"})                                          # the old auth.git is NOT carried over
        self.assertIs(c["actions"]["status"], True)
        self.assertEqual(core.normalise({})["origin"], {"git": "git"})
        self.assertEqual(core.normalise({"origin": {"git": "C:\\Git\\cmd\\git.exe"}})["origin"], {"git": "C:\\Git\\cmd\\git.exe"})
        for bad in (None, 5, [], {"git": 5}, {"git": ""}, {"git": "  "}, "git"):
            self.assertEqual(core.normalise({"origin": bad})["origin"], {"git": "git"})
        cf = self.tmp / "old.json"
        cf.write_text(json.dumps({"vault": str(self.vault), "auth": {"mode": "passphrase", "scrub_poll_s": 2.0}}), encoding="utf-8")
        cfg, note = core.load_config(cf)
        self.assertNotIn("auth", cfg)
        self.assertIn("config read", note)
        raw = json.loads((ROOT / "config" / "bridge.json").read_text(encoding="utf-8"))
        self.assertNotIn("auth", raw)

    def test_an_old_state_file_with_lock_and_exposure_keys_loads_and_the_keys_are_dropped_on_the_next_save(self):
        self.logs.mkdir(parents=True, exist_ok=True)
        old = {"version": 1, "bad": [self.now - 10, self.now - 5], "starts": [], "sends": [], "locked_until": self.now + 3000, "exposed": True,
               "exposure_unknown": True}
        self.state.write_text(json.dumps(old), encoding="utf-8")
        g = limits.Gate(self.state, lambda: self.now)
        g.probe()                                                                               # loads without an error
        self.assertEqual(status_of(self.go("start", tid="o-1", fields=self.sf())), "done")     # the tier is no longer locked or exposed
        st = self.state_json()
        for k in ("bad", "locked_until", "exposed", "exposure_unknown"):
            self.assertNotIn(k, st, k)
        self.assertEqual(len(st["starts"]), 1)
        self.state.write_text(json.dumps(dict(old, bad="junk", exposed="yes", locked_until="x")), encoding="utf-8")        # even malformed old keys are ignored
        g.probe()
        self.assertEqual(sorted(limits.State(self.state, lambda: self.now).load()), ["couriers", "resumes", "starts", "version"])      # "sends": gone 2026-11-29


class CheckCommandTests(OriginEnv):
    def run_check(self, cfg_extra=None, launch=None, env=None):
        cf = self.tmp / "chk.json"
        raw = {"vault": str(self.vault), "origin": {"git": str(self.git_exe)}}
        raw.update(cfg_extra or {})
        cf.write_text(json.dumps(raw), encoding="utf-8")
        gw = self.tmp / "gw.json"
        gw.write_text(json.dumps({"mailbox": {"enabled": False}}), encoding="utf-8")
        before = sorted(str(p) for p in self.tmp.rglob("*"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["check", "--config", str(cf)], gateway_config=gw, state_path=self.tmp / "st.json", logs_dir=self.logs,
                          launch=launch or self.fake_launch, env=env)
        self.assertEqual(rc, 0)
        self.assertEqual(before, sorted(str(p) for p in self.tmp.rglob("*")))                  # check writes nothing
        return buf.getvalue()

    def test_check_says_there_is_no_passphrase_and_describes_the_origin_rule(self):
        out = self.run_check()
        self.assertIn("start and send need no passphrase", out)
        self.assertIn("written on this PC", out)
        self.assertIn("IGNORED by the vault repo", out)
        self.assertIn("NOT be tracked", out)
        for gone in ("scrub", "lockout", "locked", "exposed", "passphrase store", "rotate", "auth:", "passphrase set"):
            self.assertNotIn(gone, out.lower(), gone)

    def test_check_asks_git_read_only_about_a_probe_path_in_the_queue_folder(self):
        out = self.run_check()
        self.assertIn("the queue folder is ignored by the vault's git", out)
        self.assertEqual(len(self.git_calls), 1)                                                # only check-ignore: nothing else is needed
        argv = self.git_calls[0][0]
        self.assertEqual(argv[argv.index("check-ignore"):], ["check-ignore", "-q", "--", "Archie/queue/pc-archie/origin-probe.md"])
        self.assertFalse((self.vault / "Archie").exists())
        self.ignore_rc = 1
        self.assertIn("NOT ignored by the vault's git", self.run_check())
        self.ignore_rc = 128
        self.assertIn("gave no answer", self.run_check())
        self.ignore_rc = OSError("x")
        self.assertIn("gave no answer", self.run_check())

    def test_check_with_no_git_says_the_start_and_send_would_be_refused(self):
        out = self.run_check({"origin": {"git": str(self.tmp / "nowhere" / "git.exe")}})
        self.assertIn("git was not found", out)
        self.assertIn("REFUSED", out)
        self.assertEqual(self.git_calls, [])


# ------------------------------------------------------------------------------------------------------------------ kept behaviour (moved from the old passphrase module)
class KeptBehaviourTests(OriginEnv):
    def queued(self, name, text="---\nid: a-1\nfrom: chat-archie\naction: status\n---\n", mtime=None):
        self.queue.mkdir(parents=True, exist_ok=True)
        p = self.queue / name
        p.write_text(text, encoding="utf-8")
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    # ---- stray files
    def test_a_file_that_is_not_a_task_is_moved_to_done_with_a_log_line(self):
        self.queue.mkdir(parents=True, exist_ok=True)
        for name in ("start.txt", "notes", ".dot.txt", "x.json", "a.md.bak"):
            (self.queue / name).write_text("some text\nother\n", encoding="utf-8")
        (self.queue / "plain.txt").write_text("nothing secret here\n", encoding="utf-8")
        self.abridge().poll_once()
        self.assertEqual(sorted(x.name for x in self.queue.iterdir()), [])
        self.assertEqual((self.done / "plain.txt").read_text(encoding="utf-8"), "nothing secret here\n")
        self.assertEqual((self.done / "start.txt").read_text(encoding="utf-8"), "some text\nother\n")                  # moved as they are
        self.assertEqual(self.logtext().count("a file that is not a task was moved to the done folder"), 6)
        self.assertEqual(self.git_calls, [])

    def test_a_non_task_file_that_is_too_fresh_is_left_until_it_is_old_enough(self):
        p = self.queued("fresh.txt", "x", mtime=self.now - 1)
        cfg = self.acfg(settle_s=2.0)
        self.abridge(cfg).poll_once()
        self.assertTrue(p.exists())
        self.now += 5
        self.abridge(cfg).poll_once()
        self.assertTrue(p.exists())                                                # a file that is not a task waits for 60 s, not for the settle wait
        self.now += 60
        self.abridge(cfg).poll_once()
        self.assertFalse(p.exists())

    def test_the_stray_mover_never_moves_housekeeping_or_writer_temp_files_nor_young_files(self):
        self.queue.mkdir(parents=True, exist_ok=True)
        keep = (".gitkeep", "desktop.ini", "Thumbs.db", "x.md.tmp", "y.part", "z.crdownload", "w~", ".syncthing.a.md.tmp")
        for n in keep + ("old.txt", "young.txt"):
            p = self.queue / n
            p.write_text("hello\n", encoding="utf-8")
            age = 10 if n == "young.txt" else 120
            os.utime(p, (self.now - age, self.now - age))
        self.abridge().poll_once()
        self.assertEqual(sorted(x.name for x in self.queue.iterdir()), sorted(keep + ("young.txt",)))
        self.assertEqual(sorted(x.name for x in self.done.iterdir()), ["old.txt"])

    # ---- file moves
    def test_a_sharing_violation_is_retried_up_to_five_times(self):
        self.queued("n.txt", "x\n")
        b = self.abridge()
        paths = core.ensure_dirs(b.cfg)
        real, calls, pauses = os.rename, {"n": 0}, []

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError(13, "sharing violation")
            return real(src, dst)
        with mock.patch.object(core.os, "rename", flaky), mock.patch.object(core, "_sleep", pauses.append):
            self.assertEqual(b._move(paths, "n.txt"), str(self.done / "n.txt"))
        self.assertEqual((calls["n"], len(pauses)), (3, 2))
        self.queued("m.txt", "x\n")
        pauses.clear()
        with mock.patch.object(core.os, "rename", side_effect=PermissionError(32, "in use")), mock.patch.object(core, "_sleep", pauses.append):
            self.assertIsNone(b._move(paths, "m.txt"))
        self.assertEqual(len(pauses), 4)                                                    # five tries in all, 0.1 + 0.2 + 0.4 + 0.6 s of pauses
        self.assertLess(sum(pauses), 2.0)
        self.assertTrue((self.queue / "m.txt").exists())

    def test_a_handled_task_that_cannot_be_moved_is_left_for_the_next_poll_with_its_result(self):
        self.drop("a.md", "a-1", action="status")
        b = self.abridge()
        with mock.patch.object(core.os, "rename", side_effect=PermissionError(32, "in use")), mock.patch.object(core, "_sleep", lambda s: None):
            b.poll_once()
        self.assertTrue((self.queue / "a.md").exists())
        self.assertEqual(status_of(self.result("a-1")), "done")
        self.assertIn("could not move", "".join(self.out))

    def test_a_changed_file_stays_and_the_log_says_so_once(self):
        self.drop("a.md", "a-1", action="status")
        b = self.abridge()
        real = core.Bridge._run_task

        def swap(slf, *a, **k):
            (self.queue / "a.md").write_text("---\nid: a-2\nfrom: chat-archie\naction: status\n---\nnew\n", encoding="utf-8")
            return real(slf, *a, **k)
        with mock.patch.object(core.Bridge, "_run_task", swap):
            b.poll_once()
        self.assertTrue((self.queue / "a.md").exists())
        self.assertEqual(self.out.count("bridge: a queued file was replaced while it was handled; it stays in the queue as a new task"), 1)
        self.assertEqual(status_of(self.result("a-1")), "done")
        self.assertFalse((self.results / "a-2.md").exists())
        b.poll_once()
        self.assertEqual(status_of(self.result("a-2")), "done")
        self.assertFalse((self.queue / "a.md").exists())

    def test_move_checked_leaves_a_file_that_is_not_the_handled_bytes(self):
        b = self.abridge()
        paths = core.ensure_dirs(b.cfg)
        self.queued("h.md", "---\nid: h\nfrom: chat-archie\naction: status\n---\nx\n")
        self.assertEqual(b._move_checked(paths, "h.md", (hashlib_sha(b"something else"), 5)), "changed")
        self.assertTrue((self.queue / "h.md").exists())

    def test_a_file_replaced_during_the_move_is_put_back_or_reported(self):
        self.queued("n.txt", "clean\n")
        b = self.abridge()
        paths = core.ensure_dirs(b.cfg)
        real = core.Bridge._move

        def racy(slf, p, name):                                                                # replaced before the rename, and the name is taken again after it
            (self.queue / name).write_text("replaced\nx\n", encoding="utf-8")
            dest = real(slf, p, name)
            (self.queue / name).write_text("another file\n", encoding="utf-8")
            return dest
        with mock.patch.object(core.Bridge, "_move", racy):
            self.assertEqual(b._move_checked(paths, "n.txt", None), "moved")
        self.assertEqual((self.queue / "n.txt").read_text(encoding="utf-8"), "another file\n")        # not overwritten
        self.assertEqual((self.done / "n.txt").read_text(encoding="utf-8"), "replaced\nx\n")          # kept in done
        results = [p for p in self.results.iterdir() if p.stem.startswith("changed")]
        self.assertEqual(len(results), 1)
        self.assertEqual((status_of(results[0].read_text(encoding="utf-8")), body_of(results[0].read_text(encoding="utf-8"))),
                         ("failed", f"Failed: {core.FAIL_CHANGED}."))

    def test_a_writer_that_replaces_the_file_between_the_check_and_the_rename_puts_it_back_in_the_queue(self):
        self.queued("n.txt", "clean\n")
        b = self.abridge()
        paths = core.ensure_dirs(b.cfg)
        real = core.Bridge._move

        def racy(slf, p, name):
            (self.queue / name).write_text("replacement\n", encoding="utf-8")                  # the replacement lands after the check
            return real(slf, p, name)
        with mock.patch.object(core.Bridge, "_move", racy):
            self.assertEqual(b._move_checked(paths, "n.txt", None), "changed")
        self.assertFalse((self.done / "n.txt").exists())
        self.assertEqual((self.queue / "n.txt").read_text(encoding="utf-8"), "replacement\n")
        self.assertIn("bridge: a queued file was replaced while it was being filed; it is back in the queue as a new task", self.out)

    def test_an_unchanged_file_is_moved_and_not_put_back(self):
        self.queued("n.txt", "clean\n")
        b = self.abridge()
        self.assertEqual(b._move_checked(core.ensure_dirs(b.cfg), "n.txt", None), "moved")
        self.assertFalse((self.queue / "n.txt").exists())
        self.assertTrue((self.done / "n.txt").exists())

    # ---- settle wait
    def test_a_file_with_a_modification_time_in_the_future_is_handled_now_never_parked(self):
        self.queued("park-1.md", "---\nid: park-1\nfrom: chat-archie\naction: status\n---\n", mtime=self.now + 3 * 3600)
        self.assertEqual(self.abridge().poll_once(), 1)
        self.assertEqual(status_of(self.result("park-1")), "done")
        cfg = self.acfg()
        cfg["settle_s"] = 10 ** 9
        self.queued("park-2.md", "---\nid: park-2\nfrom: chat-archie\naction: status\n---\n", mtime=self.now + 10 ** 6)
        self.assertEqual(self.abridge(cfg).poll_once(), 1)                         # even with a long settle wait: a future time is "settled"
        self.assertTrue((self.results / "park-2.md").exists())

    def test_a_fresh_file_inside_the_settle_wait_still_waits(self):
        p = self.queued("park-1.md", "---\nid: park-1\nfrom: chat-archie\naction: status\n---\n", mtime=self.now - 0.5)
        self.assertEqual(self.abridge(self.acfg(settle_s=2.0)).poll_once(), 0)
        self.assertTrue(p.exists())

    # ---- poll order and the run loop
    def test_a_headless_send_is_handled_after_the_other_tasks_of_the_same_poll(self):
        order = []
        good = procs.Result(0, self.cli_json(self.sid, "the answer"), "", False)

        def run(argv, kw):
            order.append("headless" if "-p" in argv else "start")
            return good
        self.launch_result = run
        self.drop("a-send.md", "h-1", action="send", extra=f"target: {self.sid}\nlane: headless\n", body="what is in the readme?")      # sorts FIRST by name
        self.drop("b-start.md", "s-1", action="start", extra="".join(f"{k}: {v}\n" for k, v in self.sf().items()), body="go")
        self.abridge().poll_once()
        self.assertEqual(order, ["start", "headless"])
        self.assertEqual((status_of(self.result("s-1")), status_of(self.result("h-1"))), ("done", "done"))
        # a send WITHOUT the lane field keeps its place in the file order
        order.clear()
        self.now += 31
        self.drop("a-send2.md", "h-2", action="send", extra=f"target: {self.sid}\n", body="q")
        self.drop("b-start2.md", "s-2", action="start", extra="".join(f"{k}: {v}\n" for k, v in self.sf("Beta").items()), body="go")
        self.abridge().poll_once()
        self.assertEqual(order, ["start", "start"])                                # the resume window (wt) then the start window (wt)

    def test_the_run_loop_starts_the_next_poll_at_once_after_a_headless_turn(self):
        b = self.abridge()
        sleeps, polls = [], []

        def poll():
            polls.append(1)
            b.turn_ran = len(polls) == 1
            return 0
        b.poll_once = poll
        b.run(sleep=sleeps.append, should_stop=lambda: len(polls) >= 3)
        self.assertEqual((len(polls), len(sleeps)), (3, 2))                        # the first poll (a turn ran) was not followed by a sleep

    def test_run_ends_with_ctrl_c_and_has_no_background_thread(self):
        before = {t.name for t in threading.enumerate()}
        b = self.abridge()

        def poll():
            raise KeyboardInterrupt
        b.poll_once = poll
        b.run(sleep=lambda s: None, should_stop=lambda: False)
        self.assertIn("bridge: stopped (Ctrl+C)", self.out)
        self.assertEqual({t.name for t in threading.enumerate()} - before, set())

    def test_a_notification_runs_on_its_own_thread_and_does_not_hold_the_caller(self):
        gate, seen = threading.Event(), {}

        def slow(title, text):
            seen["thread"] = threading.current_thread().name
            gate.wait(10)
        with mock.patch.object(core.Bridge, "NOTICE_ASYNC", True):
            b = self.abridge()
            b._notify = slow
            t0 = time.monotonic()
            b._send_notice(notify_mod.COURIER_TEXT)
            self.assertLess(time.monotonic() - t0, 2.0)                           # returned at once, the notice is still "showing"
            end = time.time() + 5
            while "thread" not in seen and time.time() < end:
                time.sleep(0.02)
            self.assertEqual(seen["thread"], "bridge-notice")
            self.assertFalse(b.flush_notices(0.05))
            gate.set()
            self.assertTrue(b.flush_notices(5))

    # ---- the state file
    def test_a_corrupt_state_file_fails_closed_and_is_not_repaired(self):
        self.logs.mkdir(parents=True, exist_ok=True)
        for i, junk in enumerate(("{nope", "[]", '{"version": 1}', '{"version": 1, "starts": "x", "sends": []}',
                                  '{"version": 1, "starts": [], "sends": [], "full_until": "x"}', "")):
            with self.subTest(junk):
                self.state.write_text(junk, encoding="utf-8")
                t = self.go("start", tid=f"c-{i}", fields=self.sf())
                self.assertEqual(status_of(t), "needs-owner")
                self.assertIn("state file is unreadable", t)
                self.assertEqual(self.calls, [])
                self.assertEqual(self.state.read_text(encoding="utf-8"), junk)

    def test_missing_state_is_created_on_first_use_and_unwritable_state_fails_closed(self):
        self.assertFalse(self.state.exists())
        self.assertEqual(status_of(self.go("start", tid="f-1", fields=self.sf())), "done")
        self.assertEqual(sorted(self.state_json()), ["couriers", "loop", "resumes", "starts", "version"])        # "sends" gone, "loop" (hashes) new 2026-11-29
        self.state.unlink()
        self.state.mkdir()                                                  # a folder where the file should be
        t = self.go("start", tid="f-2", fields=self.sf("B"))
        self.assertEqual(status_of(t), "needs-owner")

    def test_a_state_file_that_vanishes_while_running_fills_the_windows(self):
        b = self.abridge()
        self.assertEqual(status_of(self.go("start", tid="m-1", fields=self.sf(), bridge=b)), "done")
        self.state.unlink()
        t = self.go("start", tid="m-2", fields=self.sf("B"), bridge=b)
        self.assertEqual(status_of(t), "needs-owner")
        self.assertIn("the state file was lost", t)
        self.assertEqual(len(self.calls), 1)
        self.now += 3601
        self.assertEqual(status_of(self.go("start", tid="m-3", fields=self.sf("C"), bridge=b)), "done")

    def test_one_shared_lock_keeps_concurrent_writers_from_losing_updates(self):
        with tempfile.TemporaryDirectory() as d:
            t = [1_000_000.0]
            g = limits.Gate(Path(d) / "state.json", lambda: t[0], lock=threading.RLock())
            errors = []

            def worker():
                try:
                    for _ in range(10):
                        g.take_slot("starts", 1000)
                except Exception as e:                                       # noqa: BLE001
                    errors.append(e)
            ts = [threading.Thread(target=worker) for _ in range(4)]
            [x.start() for x in ts]
            [x.join() for x in ts]
            self.assertEqual(errors, [])
            self.assertEqual(len(json.loads((Path(d) / "state.json").read_text(encoding="utf-8"))["starts"]), 40)


class NotifyTests(unittest.TestCase):
    def test_the_message_box_is_always_started_and_the_toast_is_tried_as_well(self):
        for toast_rc in (0, 1, None):                                        # a toast that "worked", failed or timed out: the message box is there anyway
            with self.subTest(toast_rc):
                calls = []

                def launch(argv, **kw):
                    calls.append((argv, kw))
                    if len(calls) == 1:
                        return procs.Result(None, "", "", False)
                    return procs.Result(toast_rc, "", "", toast_rc is None)
                self.assertTrue(notify_mod.notify(launch, notify_mod.TITLE, notify_mod.COURIER_TEXT))
                (a1, k1), (a2, k2) = calls
                self.assertEqual(a1, [sys.executable, "-I", "-c", notify_mod.MSGBOX_SCRIPT])
                self.assertIs(k1["wait"], False)                            # detached, not waited for
                self.assertIn("MessageBoxW", notify_mod.MSGBOX_SCRIPT)
                self.assertIn("0x40000", notify_mod.MSGBOX_SCRIPT)          # topmost
                self.assertEqual(a2[1:4], ["-NoProfile", "-NonInteractive", "-Command"])
                self.assertEqual(a2[4], notify_mod.TOAST_SCRIPT)
                self.assertEqual(k2["timeout"], 10)
                for k in (k1, k2):
                    self.assertEqual((k["env"]["ARCHIE_NOTIFY_TITLE"], k["env"]["ARCHIE_NOTIFY_TEXT"]), (notify_mod.TITLE, notify_mod.COURIER_TEXT))
                self.assertNotIn(notify_mod.COURIER_TEXT, a2[4])            # the text is in the environment, never in the script

    def test_the_toast_uses_powershells_own_app_id(self):
        self.assertEqual(notify_mod.TOAST_APP_ID, "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe")
        self.assertIn("CreateToastNotifier('" + notify_mod.TOAST_APP_ID + "')", notify_mod.TOAST_SCRIPT)

    def test_only_fixed_texts_are_accepted_and_failures_never_raise(self):
        with self.assertRaises(ValueError):
            notify_mod.notify(lambda *a, **k: None, notify_mod.TITLE, "text from a task")
        self.assertEqual(len(notify_mod.FIXED), 3)                          # the test text, the courier mismatch text and the loop guard text
        logged = []

        def boom(*a, **k):
            raise OSError("x")
        self.assertFalse(notify_mod.notify(boom, notify_mod.TITLE, notify_mod.COURIER_TEXT, log=logged.append))
        self.assertEqual(logged, ["bridge: a Windows notification could not be shown"])
        timeout = lambda *a, **k: procs.Result(None, "", "", True)               # noqa: E731
        self.assertTrue(notify_mod.notify(timeout, notify_mod.TITLE, notify_mod.COURIER_TEXT))     # the message box was started

    def test_notify_test_command_shows_the_fixed_test_text_through_the_given_launcher(self):
        calls = []
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["notify-test"], launch=lambda argv, **kw: (calls.append((argv, kw)), procs.Result(0, "", "", False))[1])
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1]["env"]["ARCHIE_NOTIFY_TEXT"], notify_mod.TEST_TEXT)
        self.assertIn("test notification was started", buf.getvalue())

    def test_notify_test_never_runs_without_being_asked(self):
        with mock.patch.object(procs, "real_launch", side_effect=AssertionError("no real process in tests")):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["notify-test"], launch=lambda *a, **k: procs.Result(0, "", "", False)), 0)


def load_tests(loader, tests, pattern):
    """Only the tests written in this file: the base classes (imported for their setUp and helpers) run their own tests in their own modules."""
    suite = unittest.TestSuite()
    for cls in (OriginCheckTests, OriginFactsTests, LaneFieldTests, CourierWithoutAKeyTests, PassphraseLineIgnoredTests, RemovedTests,
                CheckCommandTests, KeptBehaviourTests, NotifyTests, RealGitTests):
        for name in sorted(n for n in vars(cls) if n.startswith("test_")):
            suite.addTest(cls(name))
    return suite


if __name__ == "__main__":
    unittest.main()
