"""Archie Bridge CLI.

    python -m bridge check                 validate config and paths, print what would be watched, the origin rule (read only), limits, tools; write nothing
    python -m bridge status --print        print the session status report to stdout, write nothing (works while disabled)
    python -m bridge status-digest --print print the short session table (name, state, last result line), write nothing (works while disabled)
    python -m bridge once                 one poll (needs enabled: true)
    python -m bridge run                   poll until Ctrl+C (needs enabled: true; one instance only)
    python -m bridge notify-test           show the fixed TEST notification through the real launcher (a message box and a toast; run by hand)
    python -m bridge start-dry --folder F --model M --effort E --name N   validate like a start task, print the argv, launch nothing
    python -m bridge send-dry --target T [--lane headless]   resolve the target, print the lane that would be used (--lane headless: the task's own
                                           lane field), send nothing
    python -m bridge unpause --list        list the sender-and-target pairs the loop guard paused (the owner runs this by hand; no task can)
    python -m bridge unpause <n|all>       clear one paused pair (its number from --list) or all of them

Exit codes: 0 ok, 2 problem (bad paths, lock held, refused input), 3 the bridge is switched off, or the gateway mailbox is on (same folders).
`--config <path>` on every command."""
import argparse
import json
import os
import sys
import time

from bridge.mailbox import PathProblem

from . import core, limits, procs
from . import autopilot as autopilot_mod
from . import away as away_mod
from . import followup as followup_mod
from . import job as job_mod
from . import notify as notify_mod
from . import send as send_mod
from . import start as start_mod
from . import status as status_mod


def _say(text):
    print(text, flush=True)


class _QuietParser(argparse.ArgumentParser):
    """An argument error never echoes the arguments (something secret typed on the command line by mistake must not be printed back)."""

    def error(self, message):
        self.print_usage(sys.stderr)
        sys.stderr.write("bridge: bad command line (the arguments are not echoed).\n")
        sys.exit(2)


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--config", help="path to a bridge config JSON file (default: config/bridge.json)")
    p = _QuietParser(prog="python -m bridge", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", parents=[common], help="poll until Ctrl+C")
    sub.add_parser("once", parents=[common], help="one poll")
    sub.add_parser("check", parents=[common], help="validate config and paths, write nothing")
    st = sub.add_parser("status", parents=[common], help="print the status report")
    st.add_argument("--print", dest="print_", action="store_true", help="print to stdout (required; nothing is written anywhere)")
    st.add_argument("--target", help="only sessions whose name equals this (case-insensitive)")
    sg = sub.add_parser("status-digest", parents=[common], help="print the short session table")
    sg.add_argument("--print", dest="print_", action="store_true", help="print to stdout (required; nothing is written anywhere)")
    sg.add_argument("--target", help="only sessions whose name equals this (case-insensitive)")
    sub.add_parser("notify-test", parents=[common], help="show the fixed test notification (message box and toast); the owner runs this by hand")
    sd = sub.add_parser("start-dry", parents=[common], help="validate like a start task and print the argv; launches nothing")
    sd.add_argument("--folder", required=True)
    sd.add_argument("--model")
    sd.add_argument("--effort")
    sd.add_argument("--name", required=True)
    sd.add_argument("--mode", help="the task's own mode field: auto, default or manual")
    nd = sub.add_parser("send-dry", parents=[common], help="resolve the target and print the lane; sends nothing")
    nd.add_argument("--target", required=True)
    nd.add_argument("--lane", choices=["headless"], help="the task's own lane field: print what a `lane: headless` send would do (default: the other lanes)")
    up = sub.add_parser("unpause", parents=[common], help="list or clear the pairs the loop guard paused (run by hand by the owner)")
    up.add_argument("which", nargs="?", help="the number from --list, or all")
    up.add_argument("--list", dest="list_", action="store_true", help="list the paused pairs")
    aw = sub.add_parser("away", parents=[common], help="away mode on, off or status: while on, the park hook parks on-screen questions instead of blocking")
    aw.add_argument("state", choices=["on", "off", "status"])
    aw.add_argument("--hours", type=float, help="how long away mode stays on (default 10, at most 24)")
    ap = sub.add_parser("autopilot", parents=[common], help="autopilot (dry run) on, off or status: logs what it would nudge; sends nothing")
    ap.add_argument("state", choices=["on", "off", "status"])
    ap.add_argument("--hours", type=float, help="how long it stays on (default 12, at most 12)")
    sub.add_parser("jobs", parents=[common], help="list the headless jobs")
    js = sub.add_parser("job-stop", parents=[common], help="stop a headless job")
    js.add_argument("id")
    return p


def _found(path):
    return "found" if path and os.path.exists(path) else "MISSING"


class Probe:
    """`check` only: the two read-only git questions of the origin rule, asked about a probe path inside the queue folder (a file that need not
    exist). Nothing is written. Uses the Bridge's own git resolution and fixed argv, through the launcher."""

    def __init__(self, cfg, env=None, launch=None):
        self.bridge = core.Bridge(cfg, env=env, launch=launch, log=lambda text: None)

    def line(self, paths):
        vault = os.path.realpath(self.bridge.cfg["vault"])
        git = self.bridge._git_path()
        if not git:
            return "git was not found where the config says or on the safe PATH entries: start and send would be REFUSED (needs-owner)"
        probe = os.path.join(paths["queue"], "origin-probe.md")
        ignored = self.bridge._ignored(vault, probe)
        if ignored is None:
            return (f"git ({git}) gave no answer for the queue folder (an error, a timeout, or the vault is not a git repository): "
                    "start and send would be REFUSED (needs-owner)")
        if not ignored:
            return ("the queue folder is NOT ignored by the vault's git (.gitignore needs Archie/queue/): start and send would be REFUSED (needs-owner) "
                    "until the owner fixes it")
        return f"the queue folder is ignored by the vault's git (git: {git}): a task file there that is not tracked is accepted"


def cmd_check(cfg, note, gateway_config=None, state_path=None, env=None, logs_dir=None, launch=None):
    _say(note)
    mb_on, mb_note = core.mailbox_enabled(gateway_config)
    _say(mb_note + ("  (the bridge refuses to run: both would use the same queue and results folders)" if mb_on else ""))
    _say(f"enabled: {cfg['enabled']}   actions: " + ", ".join(f"{k}={'on' if v else 'off'}" for k, v in cfg["actions"].items()))
    try:
        p = core.resolve_paths(cfg)
    except PathProblem as e:
        _say(f"PATH PROBLEM: {e}")
        return 2
    _say(f"vault: {p['vault']}")
    for k in ("queue", "done", "results", "log"):
        _say(f"{k}: {p[k]}" + ("" if os.path.isdir(p[k]) else "  (will be created)"))
    _say(f"poll every {cfg['poll_s']:g} s; settle {cfg['settle_s']:g} s; at most {cfg['max_per_poll']} per poll and {cfg['max_per_hour']} per hour")
    for a in cfg["accounts"]:
        _say(f"account {a['name']}: {a['dir']}" + ("" if os.path.isdir(a["dir"]) else "  (not found)"))
    _say("allowlist: " + "; ".join(cfg["folder_allowlist"]))
    _say("hidden when the folder contains: Private, drive V:, " + ", ".join(cfg["ignore_cwd_contains"]))
    _say("origin: start and send need no passphrase; status never did. Tasks from the allowed senders (the task file's `from`) count as the owner's own "
         "instructions for routine work, so the bridge asks one question instead: was this task file written on this PC? It asks the vault's git, "
         "once per task, before anything is launched, queued or resumed: the file's path must be IGNORED by the vault repo (git check-ignore) and the "
         "file must NOT be tracked (git ls-files). Anything else is refused as needs-owner: git missing, an error or timeout, the vault is not a git "
         "repository, the path is not ignored, the file is tracked. The wrapper line tells the session that the bridge cannot check who wrote the file.")
    _say(f"origin: git: {cfg['origin']['git']} (an absolute path, or found on the absolute PATH entries outside the repo, vault and current folder)")
    probe = Probe(cfg, env, launch)
    _say("origin: " + probe.line(p))
    s, n = cfg["start"], cfg["send"]
    _say(f"start limits: {s['max_per_hour']} per hour; models {', '.join(s['models'])} (default {s['default_model']}); efforts {', '.join(s['efforts'])} "
         f"(default {s['default_effort']}); permission mode {s['permission_mode']}"
         + (" (passed as manual)" if s["permission_mode"] == "default" else "")
         + "; a start task may set mode: auto | default | manual, never above the config's mode")
    _say("start refuses: " + "; ".join(s["deny_exact"]) + " itself; inside " + "; ".join(s["deny_inside"] + [str(start_mod.REPO)])
         + "; any folder with a part named " + ", ".join(start_mod.FORBIDDEN_PARTS))
    lg = cfg["loop_guard"]
    _say(f"send has no per-hour or per-session limit; the loop guard (send and start): the same message more than {lg['repeats']} times in {lg['window_s']} s "
         f"to the same sender-and-target pair pauses that pair until the owner runs `python -m bridge unpause`")
    try:
        paused = len(limits.Gate(state_path or core.STATE_PATH).loop_pauses())
    except limits.StateError:
        paused = None
    _say("loop guard pauses now: " + (str(paused) if paused is not None else "unknown (the state file cannot be read)"))
    _say(f"send timeout {n['timeout_s']} s; reply cut at {n['reply_chars']} characters; queue registry {n['registry']} (queue ids for the queue lane only); "
         f"send reaches a session in any folder that is not hidden; headless turns (lane A, only for a task with `lane: headless`) {'ON' if n['headless'] else 'off'}")
    _say(f"send resume lane (the default for a closed command-line session; reopens it in a visible window): {'ON' if n['resume'] else 'off'}; "
         f"at most {n['max_resumes_per_hour']} resumes per hour")
    mode = send_mod.resume_mode(cfg)
    _say(f"send resume mode (send.resume_mode): {mode}" + (" (adds --permission-mode manual)" if mode == "manual" else " (no mode flag: the session's saved mode applies)"))
    if mode == "restore":
        _say("warning: " + send_mod.RESTORE_WARNING)
    _say(f"send courier lane, a doorbell (the default for an OPEN session; a Haiku turn with the SendMessage tool only sends a fixed text "
         f"that points at a local file holding the message): "
         f"{'ON' if n['courier'] else 'off'}; model {n['courier_model']}; at most {n['max_couriers_per_hour']} couriers per hour; courier turn "
         f"timeout {n['courier_timeout_s']} s; the doorbell is confirmed in the target's transcript for up to {n['courier_confirm_s']} s")
    outbox = os.path.join(str(logs_dir or core.LOGS_DIR), send_mod.OUTBOX_DIRNAME)
    try:
        held = len([x for x in os.listdir(outbox) if os.path.isfile(os.path.join(outbox, x))]) if os.path.isdir(outbox) else 0
        files = f"{held} file(s) in it; the bridge never deletes them"
    except OSError:
        files = "it could not be listed"
    _say(f"send courier outbox (local, not in the vault): {outbox} ({files})")
    _say(f"send courier folder (a neutral working folder, send.courier_dir; created when first needed): {send_mod.courier_dir_path(cfg, env) or '(none: LOCALAPPDATA is not set)'}")
    secs = followup_mod.window(cfg)
    pend = followup_mod.pending_count(limits.Gate(state_path or core.STATE_PATH))          # read only: the state file's list
    _say("send follow-ups (the session's first answer is read from its transcript and added to the result): "
         + (f"window {secs} s ({followup_mod.minutes(secs)} minutes; send.followup_s); {pend} pending" if secs else "off (send.followup_s is 0)"))
    _say("send headless turns run only on these Claude Code versions (checked with `claude --version` before a turn, not now): "
         + (", ".join(n["cli_versions_ok"]) or "none (every headless turn goes to the queue)"))
    _say(f"wt.exe: {s['wt']} ({_found(s['wt'])})")
    _say(f"claude.exe: {cfg['claude_exe']} ({_found(cfg['claude_exe'])})")
    _say(f"launcher: {start_mod.LAUNCH_PY} ({_found(str(start_mod.LAUNCH_PY))})")
    return 0


def cmd_status(cfg, args):
    if not args.print_:
        _say("status needs --print (it prints the report and writes nothing)")
        return 2
    report, counts = status_mod.build_report(cfg, target=args.target, final=True)      # printed, not written: cleaned here, once
    sys.stdout.write(report)
    sys.stdout.flush()
    return 0


def cmd_status_digest(cfg, args):
    if not args.print_:
        _say("status-digest needs --print (it prints the table and writes nothing)")
        return 2
    digest, counts = status_mod.build_digest(cfg, target=args.target, final=True)
    sys.stdout.write(digest)
    sys.stdout.flush()
    return 0


def cmd_notify_test(launch=None):
    """Show the FIXED test notification through the launcher (the real one unless a test gives another): a topmost message box (detached) and
    a toast. Nothing else: no config, no state."""
    ok = notify_mod.notify(launch or procs.real_launch, notify_mod.TITLE, notify_mod.TEST_TEXT, log=_say)
    _say("notify-test: the test notification was started (a message box and a toast). If you saw neither, notifications do not work on this PC."
         if ok else "notify-test: the notification could not be started.")
    return 0 if ok else 2


def cmd_start_dry(cfg, args, alive=None):
    meta = {"target": args.name, "folder": args.folder}
    if args.model:
        meta["model"] = args.model
    if args.effort:
        meta["effort"] = args.effort
    if getattr(args, "mode", None) is not None:
        meta["mode"] = args.mode
    try:
        p = start_mod.parse(cfg, meta, "<dry run>")
        wt = start_mod.build_argv(p, os.path.join(str(core.REPO), "logs", "bridge-starts", "<id>.json"))
    except start_mod.ActionError as e:
        _say(f"start-dry: refused: {e}.")
        return 2
    _say("start-dry: valid. Nothing was launched.")
    _say(f"session name: {p['name']}   folder (real path): {p['folder']}   model: {p['model']}   effort: {p['effort']}")
    _say("wt argv: " + json.dumps(wt))
    _say("then launch.py (python -I) runs: " + json.dumps([p["claude_exe"], "--model", p["model"], "--effort", p["effort"],
                                                           "--permission-mode", "manual" if p["permission_mode"] == "default" else p["permission_mode"],
                                                           "--name", p["name"],
                                                           "--remote-control", p["name"], "<prompt>"]))
    state, text = start_mod.folder_conflict(cfg, p["folder"], alive)                  # one session per folder (read only)
    if text:
        _say(f"one session per folder: a start would be REFUSED (needs-owner): {text}")
        return 2
    _say("one session per folder: no session is running in that folder; a start would not be refused for that")
    return 0


def cmd_unpause(args, state_path=None):
    """The owner's hand: list or clear the pairs the loop guard paused. Reads and writes only the state file (atomic). No bridge task reaches this."""
    from . import loopguard
    gate = limits.Gate(state_path or core.STATE_PATH)
    try:
        if args.list_ or args.which is None:
            lines = loopguard.list_lines(gate)
            _say("\n".join(lines) if lines else "no pairs are paused")
            if gate._marker_count() > len(lines):
                _say("WARNING: the loop guard's state lost pauses it held: every send and start is refused until you run `python -m bridge unpause all`")
            return 0
        which = args.which.strip().lower()
        if which != "all":
            if not which.isdigit():
                _say("unpause: give the number from --list, or all")
                return 2
            which = int(which)
        before = gate.loop_pauses()
        gone = {p["id"] for p in before} if which == "all" else {before[which - 1]["id"]} if 1 <= which <= len(before) else set()
        cleared = 0
        for _ in range(3):                      # (the state file is locked while it is written; this is a second check) is the pause really gone?
            cleared = max(cleared, gate.loop_clear(which))
            if not gone & {p["id"] for p in gate.loop_pauses()}:
                break
        _say(f"cleared {cleared} paused pair(s)" if cleared else "nothing was cleared (no such number, or nothing is paused)")
        return 0
    except limits.StateBusy:
        _say("unpause: the state file is busy (the bridge is writing it); nothing was changed. Run the command again.")
        return 1
    except limits.StateError:
        _say("unpause: the state file cannot be read or written; nothing was changed")
        return 2


def cmd_send_dry(cfg, args, alive=None):
    try:
        paths = core.resolve_paths(cfg)
    except PathProblem as e:
        _say(f"PATH PROBLEM: {e}")
        return 2
    lines, ok = send_mod.describe(cfg, args.target, time.time(), alive or status_mod.pid_alive, paths, lane=args.lane)
    for ln in lines:
        _say(("send-dry: " if not ok else "") + ln)
    return 0 if ok else 2


def main(argv=None, *, alive=None, sleep=None, lock_path=None, should_stop=None, gateway_config=None, state_path=None,
         launch=None, logs_dir=None, env=None, notify=None, origin=None):
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    if extra:
        parser.error("unrecognized arguments")                  # fixed text: never echoes what was typed
    if args.cmd == "notify-test":
        return cmd_notify_test(launch)
    if args.cmd == "unpause":
        core.load_config(args.config)           # --config is honoured as for `run` (the state file is the bridge's fixed logs/bridge-state.json)
        return cmd_unpause(args, state_path)
    cfg, note = core.load_config(args.config)
    if args.cmd == "check":
        return cmd_check(cfg, note, gateway_config, state_path, env, logs_dir, launch)
    if args.cmd == "away":
        return away_mod.cli(args, logs_dir=logs_dir)
    if args.cmd == "autopilot":
        return autopilot_mod.cli(args, logs_dir=logs_dir)
    if args.cmd == "jobs":
        return job_mod.cli_list(cfg, logs_dir=logs_dir)
    if args.cmd == "job-stop":
        return job_mod.cli_stop(cfg, args.id, logs_dir=logs_dir)
    if args.cmd == "status":
        return cmd_status(cfg, args)
    if args.cmd == "status-digest":
        return cmd_status_digest(cfg, args)
    if args.cmd == "start-dry":
        return cmd_start_dry(cfg, args, alive)
    if args.cmd == "send-dry":
        return cmd_send_dry(cfg, args, alive)
    if not cfg["enabled"]:
        _say("The bridge is switched off (enabled is false in the config). Nothing was started. It is turned on by the owner after review: docs/bridge.md.")
        return 3
    mb_on, mb_note = core.mailbox_enabled(gateway_config)
    if mb_on:
        _say("The bridge will not run: mailbox.enabled is true in config/gateway.json, and the gateway mailbox uses the same queue and results "
             "folders. Switch one of the two off. Nothing was started.")
        return 3
    kw = {"alive": alive, "state_path": state_path, "launch": launch, "logs_dir": logs_dir, "notify": notify, "env": env, "origin": origin}
    try:
        lock = core.InstanceLock(lock_path, alive=alive).acquire()        # `once` and `run` share one lock: never two at the same time
    except core.LockError as e:
        _say(str(e))
        return 2
    try:
        bridge = core.Bridge(cfg, **kw)
        autopilot_mod.off_at_start(logs_dir)             # `once` and `run` alike: every start of the bridge begins with autopilot off
        if args.cmd == "once":
            bridge.wait_ok = False                       # one poll and the process ends: nothing would remember a waiting send (it uses the queue lane)
            try:
                bridge.poll_once()
            except core.BridgeDisabled as e:
                _say(str(e))
                return 3
            return 0
        _say("bridge running; Ctrl+C stops it")
        run_kw = {}
        if sleep:
            run_kw["sleep"] = sleep
        if should_stop:
            run_kw["should_stop"] = should_stop
        bridge.run(**run_kw)
    except core.BridgeDisabled as e:
        _say(str(e))
        return 3
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
