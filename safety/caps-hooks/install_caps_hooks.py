"""Add (or remove) the caps hook entries in a Claude Code settings file. Run by the owner, by hand.

  python install_caps_hooks.py dry                 show what would change, write nothing
  python install_caps_hooks.py apply               write it (a dated backup copy is made first)
  python install_caps_hooks.py remove              take the entries out again (backup first)
  ... [--settings <file>]                          default: ~/.claude/settings.json
  ... [--hooks-dir <folder>]                       where the hook scripts live; default: the main checkout (DEFAULT_HOOKS_DIR)

It adds SubagentStop -> subagent_cap_hook.py and UserPromptSubmit + PostToolUse -> turn_budget_hook.py. It only touches those three
events, only adds its own entries (an entry counts as ours only when its command is exactly the one written here), never adds one twice,
and leaves every other hook alone. The command paths point at --hooks-dir, never at the folder this file happens to run from. `apply`
refuses (exit 1, nothing written) when that folder is inside a `.claude\\worktrees\\` folder (a temporary checkout) or when a hook script is
missing there: a hook command whose script is gone makes python exit 2, which would block every subagent stop. `dry` only warns.
"""
import json
import os
import shutil
import sys
import time
from pathlib import Path

DEFAULT_HOOKS_DIR = r"D:\Agents\archie-bridge\safety\caps-hooks"
STATE = r"D:\Agents\archie-bridge\logs\turn-budget"
ALLOW = r"D:\Agents"
SCRIPTS = ("subagent_cap_hook.py", "turn_budget_hook.py")


def entries(hooks_dir):
    """[(event, script, exact command)] for a hooks folder (written with backslashes, as on the PC)."""
    d = str(hooks_dir).rstrip("\\/")
    sub, tb = f'python "{d}\\subagent_cap_hook.py"', f'python "{d}\\turn_budget_hook.py" "{STATE}" --allow "{ALLOW}"'
    return [("SubagentStop", SCRIPTS[0], sub), ("UserPromptSubmit", SCRIPTS[1], tb), ("PostToolUse", SCRIPTS[1], tb)]


def problems(hooks_dir):
    """Reasons `apply` must refuse for this hooks folder (a list of fixed texts)."""
    out = []
    norm = "\\" + str(hooks_dir).replace("/", "\\").strip("\\").lower() + "\\"
    if "\\.claude\\worktrees\\" in norm:
        out.append("the hooks folder is inside a .claude\\worktrees\\ folder (a temporary checkout); use the main checkout")
    for s in SCRIPTS:
        if not os.path.isfile(os.path.join(str(hooks_dir), s)):
            out.append(f"{s} does not exist in the hooks folder")
    return out


def _is_ours(h, command):
    return isinstance(h, dict) and h.get("command") == command


def has_entry(groups, command):
    return any(_is_ours(h, command) for g in groups if isinstance(g, dict) and isinstance(g.get("hooks"), list) for h in g["hooks"])


def change(data, mode, hooks_dir):
    """Returns the list of events changed. Raises ValueError on a shape it does not understand."""
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("'hooks' is not an object")
    data["hooks"] = hooks
    changed = []
    for ev, _, command in entries(hooks_dir):
        groups = hooks.get(ev, [])
        if not isinstance(groups, list):
            raise ValueError(f"hooks.{ev} is not a list")
        if mode == "remove":
            kept = []
            for g in groups:
                if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                    rest = [h for h in g["hooks"] if not _is_ours(h, command)]
                    if len(rest) != len(g["hooks"]):
                        if rest:
                            kept.append({**g, "hooks": rest})
                        continue
                kept.append(g)
            if kept != groups:
                changed.append(ev)
                if kept:
                    hooks[ev] = kept
                else:
                    hooks.pop(ev, None)
        elif not has_entry(groups, command):
            hooks[ev] = groups + [{"hooks": [{"type": "command", "command": command}]}]
            changed.append(ev)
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


def main(argv):
    if not argv or argv[0] not in ("dry", "apply", "remove"):
        print(__doc__)
        return 2
    mode = argv[0]
    path = Path.home() / ".claude" / "settings.json"
    hooks_dir = DEFAULT_HOOKS_DIR
    for name in ("--settings", "--hooks-dir"):
        found, val = _option(argv, name)
        if found and not val:
            print(f"Stopped, nothing written: {name} needs a value.")
            return 1
        if found and name == "--settings":
            path = Path(val)
        elif found:
            hooks_dir = val
    if not path.is_file():
        print(f"No settings file at {path}; nothing written.")
        return 1
    bad = problems(hooks_dir) if mode != "remove" else []
    if bad and mode == "apply":
        print("Stopped, nothing written: " + "; ".join(bad) + ".")
        return 1
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("the file is not a JSON object")
        changed = change(data, "remove" if mode == "remove" else "add", hooks_dir)
    except (ValueError, OSError, TypeError, AttributeError) as e:
        print(f"Stopped, nothing written: {e}")
        return 1
    print(f"Settings file: {path}")
    for ev, _, command in entries(hooks_dir):
        print(f"  {ev}: {command}")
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
    shutil.copy2(path, backup)
    write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    print(f"Written. Backup: {backup}")
    print("Sessions pick the hooks up at their next start.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
