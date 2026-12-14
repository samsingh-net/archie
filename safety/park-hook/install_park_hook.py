"""Add (or remove) the park hook entries in a Claude Code settings file. Run by the owner, by hand.

  python install_park_hook.py dry                 show what would change, write nothing
  python install_park_hook.py apply               write it (a dated backup copy is made first)
  python install_park_hook.py remove              take the entries out again (backup first); give it the SAME flags as `apply`
  ... [--settings <file>]                         default: ~/.claude/settings.json
  ... [--hooks-dir <folder>]                      where park_hook.py lives; default: the main checkout (DEFAULT_HOOKS_DIR)
  ... [--logs-dir <folder>]                       the bridge's logs folder, passed to the hook as its last argument; default: DEFAULT_LOGS_DIR

It adds two entries, both with a 10 second timeout: PreToolUse (matcher AskUserQuestion) and PermissionRequest (every tool). The command
starts python with a small wrapper that runs park_hook.py only when the file exists, so a missing script exits 0 (no block) instead of 2.
It only touches hooks.PreToolUse and hooks.PermissionRequest, only adds its own entries (an entry counts as ours only when its command is
exactly the one written here or the older direct form `python "<script>" "<logs>"`), never adds one twice, and leaves every other hook alone.
`remove` recognises both forms, but only for the same --hooks-dir and --logs-dir. The hook does nothing unless away mode is on
(`python -m bridge away on`), and it never approves anything.

It rewrites the WHOLE settings file (json, indented). A setting another process changes between the read and the write is lost: close
Claude Code sessions first.

Exactly what it refuses (exit 1, nothing written, no backup left): `--settings`, `--hooks-dir` or `--logs-dir` that is not an absolute path
(all modes); a settings file that is missing, not JSON or not an object; a `hooks` or hook-event value of the wrong shape; for `apply` only:
a hooks or logs folder inside a `.claude\\worktrees\\` folder (a temporary checkout) or a hooks folder without park_hook.py. `dry` only warns
about the `apply` reasons. A failed backup copy stops it before the settings file is touched; a failed write restores the original from the
backup."""
import json
import ntpath
import os
import shutil
import sys
import time
from pathlib import Path

DEFAULT_HOOKS_DIR = r"D:\Agents\archie-bridge\safety\park-hook"
DEFAULT_LOGS_DIR = r"D:\Agents\archie-bridge\logs"
SCRIPT = "park_hook.py"
TIMEOUT_S = 10
WRAPPER = "import os,runpy,sys; p=sys.argv[1]; os.path.isfile(p) and runpy.run_path(p, run_name='__main__')"
# event -> matcher (None: the entry has no matcher, so it applies to every tool)
EVENTS = {"PreToolUse": "AskUserQuestion", "PermissionRequest": None}


def _clean(p):
    return str(p).rstrip(chr(92) + "/")


def command(hooks_dir, logs_dir):
    """The exact command string (written with backslashes, as on the PC). The wrapper makes a missing script a silent no-op; the script's
    absolute path and the logs folder follow as arguments (the hook reads the logs folder as its last argument)."""
    return f'python -I -c "{WRAPPER}" "{_clean(hooks_dir)}\\{SCRIPT}" "{_clean(logs_dir)}"'


def old_command(hooks_dir, logs_dir):
    """The first version of the command (a missing script made python exit 2, which Claude Code treats as a block). `remove` still knows it."""
    return f'python "{_clean(hooks_dir)}\\{SCRIPT}" "{_clean(logs_dir)}"'


def _in_worktree(p):
    return "\\.claude\\worktrees\\" in "\\" + str(p).replace("/", "\\").strip("\\").lower() + "\\"


def not_absolute(**paths):
    """Names of the given paths that are not absolute."""
    return [k for k, v in paths.items() if not (os.path.isabs(str(v)) or ntpath.isabs(str(v)))]


def problems(hooks_dir, logs_dir):
    """Reasons `apply` must refuse for these folders (a list of fixed texts)."""
    out = []
    if _in_worktree(hooks_dir):
        out.append("the hooks folder is inside a .claude\\worktrees\\ folder (a temporary checkout); use the main checkout")
    if _in_worktree(logs_dir):
        out.append("the logs folder is inside a .claude\\worktrees\\ folder (a temporary checkout); use the main checkout")
    if not os.path.isfile(os.path.join(str(hooks_dir), SCRIPT)):
        out.append(f"{SCRIPT} does not exist in the hooks folder")
    return out


def _is_ours(h, cmds):
    return isinstance(h, dict) and h.get("command") in cmds


def has_entry(groups, cmd):
    return any(_is_ours(h, (cmd,)) for g in groups if isinstance(g, dict) and isinstance(g.get("hooks"), list) for h in g["hooks"])


def entry(matcher, cmd):
    g = {"hooks": [{"type": "command", "command": cmd, "timeout": TIMEOUT_S}]}
    return {"matcher": matcher, **g} if matcher else g


def _strip(groups, cmds):
    """`groups` without the hooks whose command is one of `cmds` (a group left empty goes too); other groups are kept as they are."""
    kept = []
    for g in groups:
        if isinstance(g, dict) and isinstance(g.get("hooks"), list):
            rest = [h for h in g["hooks"] if not _is_ours(h, cmds)]
            if len(rest) != len(g["hooks"]):
                if rest:
                    kept.append({**g, "hooks": rest})
                continue
        kept.append(g)
    return kept


def change(data, mode, hooks_dir, logs_dir=DEFAULT_LOGS_DIR):
    """Returns the list of events changed (empty, or some of EVENTS). Raises ValueError on a shape it does not understand. `add` replaces an
    entry in the older command form by the current one; `remove` takes out both forms."""
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("'hooks' is not an object")
    data["hooks"] = hooks
    cmd, old = command(hooks_dir, logs_dir), old_command(hooks_dir, logs_dir)
    changed = []
    for event, matcher in EVENTS.items():
        groups = hooks.get(event, [])
        if not isinstance(groups, list):
            raise ValueError(f"hooks.{event} is not a list")
        if mode == "remove":
            kept = _strip(groups, (cmd, old))
        else:
            kept = _strip(groups, (old,))
            if not has_entry(kept, cmd):
                kept = kept + [entry(matcher, cmd)]
        if kept != groups:
            changed.append(event)
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
    if not hooks:
        data.pop("hooks", None)
    return changed


def _option(argv, name):
    """(found, value): the value after `name`, or (True, None) when it is the last argument."""
    if name not in argv:
        return False, None
    i = argv.index(name)
    return True, (argv[i + 1] if i + 1 < len(argv) else None)


def write_atomic(path, text):
    """Write next to the target and rename over it: a crash never leaves a half-written settings file."""
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _unlink(p):
    try:
        Path(p).unlink()
    except OSError:
        pass


def main(argv):
    if not argv or argv[0] not in ("dry", "apply", "remove"):
        print(__doc__)
        return 2
    mode = argv[0]
    path = Path.home() / ".claude" / "settings.json"
    hooks_dir, logs_dir = DEFAULT_HOOKS_DIR, DEFAULT_LOGS_DIR
    for name in ("--settings", "--hooks-dir", "--logs-dir"):
        found, val = _option(argv, name)
        if found and not val:
            print(f"Stopped, nothing written: {name} needs a value.")
            return 1
        if found and name == "--settings":
            path = Path(val)
        elif found and name == "--hooks-dir":
            hooks_dir = val
        elif found:
            logs_dir = val
    rel = not_absolute(**{"--settings": path, "--hooks-dir": hooks_dir, "--logs-dir": logs_dir})
    if rel:
        print("Stopped, nothing written: " + ", ".join(rel) + " must be an absolute path.")
        return 1
    if not path.is_file():
        print(f"No settings file at {path}; nothing written.")
        return 1
    bad = problems(hooks_dir, logs_dir) if mode != "remove" else []
    if bad and mode == "apply":
        print("Stopped, nothing written: " + "; ".join(bad) + ".")
        return 1
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("the file is not a JSON object")
        changed = change(data, "remove" if mode == "remove" else "add", hooks_dir, logs_dir)
    except (ValueError, OSError, TypeError, AttributeError) as e:
        print(f"Stopped, nothing written: {e}")
        return 1
    print(f"Settings file: {path}")
    for event, matcher in EVENTS.items():
        print(f"  {event} (matcher {matcher or 'none: every tool'}, timeout {TIMEOUT_S} s): {command(hooks_dir, logs_dir)}")
    for b in bad:
        print(f"WARNING (apply would refuse): {b}.")
    if not changed:
        print("Nothing to change.")
        return 0
    verb = "remove from" if mode == "remove" else "add to"
    print(f"Would {verb}: " + ", ".join("hooks." + e for e in changed) if mode == "dry"
          else "Changing: " + ", ".join("hooks." + e for e in changed))
    if mode == "dry":
        return 0
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup, n = path.with_name(path.name + ".bak-" + stamp), 1
    while backup.exists():                                  # two runs in one second never overwrite a backup
        backup, n = path.with_name(f"{path.name}.bak-{stamp}-{n}"), n + 1
    try:
        shutil.copy2(path, backup)
    except OSError as e:                                    # no backup, no change: the settings file is never touched, a partial backup goes
        _unlink(backup)
        print(f"Stopped, the backup copy failed ({e}); the settings file was not changed.")
        return 1
    try:
        write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    except (OSError, ValueError, TypeError) as e:           # the write started and failed: put the original back from the (complete) backup
        restored = "the settings file was not changed"
        try:
            shutil.copy2(backup, path)
            restored = f"the original was restored from {backup}"
        except OSError as e2:
            restored = f"RESTORE FAILED ({e2}); the backup is {backup}"
        print(f"Stopped, the write failed ({e}); {restored}.")
        return 1
    print(f"Written. Backup: {backup}")
    print("Sessions pick the hook up at their next start.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
