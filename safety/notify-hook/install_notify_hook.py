"""Add (or remove) the notify hook entries in a Claude Code settings file. Run by the owner, by hand.

  python install_notify_hook.py dry                 show what would change, write nothing
  python install_notify_hook.py apply               write it (a dated backup copy is made first)
  python install_notify_hook.py remove              take the entries out again (backup first)
  ... [--settings <file>]                           default: ~/.claude/settings.json

It only touches hooks.Stop and hooks.Notification, only adds its own entry, and never adds it twice.
"""
import json
import shutil
import sys
import time
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "notify_hook.py"
RESULTS = r"C:\Users\alex\Claude\Demo-Vault\Archie\results"
ALLOW = r"D:\Agents"
COMMAND = f'python "{HOOK}" "{RESULTS}" --allow "{ALLOW}"'
EVENTS = ("Stop", "Notification")
MARK = "notify_hook.py"


def has_entry(groups):
    return any(MARK in str(h.get("command", "")) for g in groups if isinstance(g, dict)
               for h in g.get("hooks", []) if isinstance(h, dict))


def change(data, mode):
    """Returns the list of events changed. Raises ValueError on a shape it does not understand."""
    hooks = data.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("'hooks' is not an object")
    changed = []
    for ev in EVENTS:
        groups = hooks.get(ev, [])
        if not isinstance(groups, list):
            raise ValueError(f"hooks.{ev} is not a list")
        if mode == "remove":
            kept = []
            for g in groups:
                if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                    rest = [h for h in g["hooks"] if not (isinstance(h, dict) and MARK in str(h.get("command", "")))]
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
        elif not has_entry(groups):
            hooks[ev] = groups + [{"hooks": [{"type": "command", "command": COMMAND}]}]
            changed.append(ev)
    if not hooks:
        data.pop("hooks", None)
    return changed


def main(argv):
    if not argv or argv[0] not in ("dry", "apply", "remove"):
        print(__doc__)
        return 2
    mode = argv[0]
    path = Path.home() / ".claude" / "settings.json"
    if "--settings" in argv:
        path = Path(argv[argv.index("--settings") + 1])
    if not path.is_file():
        print(f"No settings file at {path}; nothing written.")
        return 1
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            raise ValueError("the file is not a JSON object")
        changed = change(data, "remove" if mode == "remove" else "add")
    except (ValueError, OSError) as e:
        print(f"Stopped, nothing written: {e}")
        return 1
    print(f"Settings file: {path}")
    print(f"Hook command:  {COMMAND}")
    if not changed:
        print("Nothing to change.")
        return 0
    verb = "remove from" if mode == "remove" else "add to"
    print(f"Would {verb}: " + ", ".join("hooks." + e for e in changed) if mode == "dry"
          else f"Changing: " + ", ".join("hooks." + e for e in changed))
    if mode == "dry":
        return 0
    backup = path.with_name(path.name + ".bak-" + time.strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(path, backup)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Written. Backup: {backup}")
    print("Sessions pick the hook up at their next start.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
