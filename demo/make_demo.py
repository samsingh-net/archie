"""Build a throwaway demo: a small vault, three pretend sessions and a config. Nothing here touches your real sessions or vault.

    python demo/make_demo.py <new empty folder>

It creates, inside that folder only:
  vault/            a git repo with the queue folder ignored (the bridge's origin check needs that)
  account/          a pretend Claude Code account folder with three sessions (Builder, Docs, Tests)
  projects/         the three project folders the sessions "run" in
  tasks/            two ready-made task files to copy into the queue
  demo-config.json  a bridge config that points only at the folders above

The three sessions are kept "running" by three idle helper processes. Leave this script open while you try the bridge;
press Enter (or Ctrl+C) to stop the helpers. The script deletes nothing: remove the folder yourself when you are done.
"""
import json
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

SESSIONS = [
    ("Builder", "web-shop", "busy", "ETA: about 10 minutes\nCheckout page is done. Running the test suite now."),
    ("Docs", "handbook", "idle", "ETA: 20 minutes\nREADME rewritten. Three pages are left."),
    ("Tests", "api-server", "idle", "Blocked. Waiting on the owner: which browser list should the tests target?"),
]
DIGEST_TASK = """---
id: demo-digest-1
from: chat-archie
action: status-digest
---
What is every session doing?
"""
SEND_TASK = """---
id: demo-send-1
from: chat-archie
action: send
target: Docs
---
Please add a "Troubleshooting" page to the handbook, with the three most common install errors.

Verify:
Open the page in the preview and check that every command on it runs.
"""


def encode_cwd(cwd):
    return re.sub(r"[^A-Za-z0-9]", "-", str(cwd))


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    root = Path(sys.argv[1]).resolve()
    if root.exists() and any(root.iterdir()):
        sys.exit(f"STOP: {root} is not empty. Give a new folder.")
    vault, account, projects, tasks = root / "vault", root / "account", root / "projects", root / "tasks"
    for d in (vault / "Archie" / "queue" / "pc-archie", account / "sessions", tasks):
        d.mkdir(parents=True, exist_ok=True)

    (vault / ".gitignore").write_text("Archie/queue/\n", encoding="utf-8")
    (vault / "Now.md").write_text("# Now\n\nDemo vault. Nothing in here is real.\n", encoding="utf-8")
    rows = "".join(f"| {name} | {projects / folder} | main | sonnet / medium | {name.lower()} | demo |\n" for name, folder, _, _ in SESSIONS)
    (vault / "Archie" / "sessions.md").write_text(
        "# Session registry\n\n| name | folder | account | model / effort | queue id | keywords |\n|---|---|---|---|---|---|\n" + rows, encoding="utf-8")
    git = ["git", "-C", str(vault), "-c", "user.name=demo", "-c", "user.email=demo@example.invalid"]
    subprocess.run(["git", "init", "-q", str(vault)], check=True)
    subprocess.run(git + ["add", "-A"], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "demo vault"], check=True)

    helpers = []
    for name, folder, status, report in SESSIONS:
        cwd = projects / folder
        cwd.mkdir(parents=True, exist_ok=True)
        (vault / "Archie" / "queue" / name.lower()).mkdir(parents=True, exist_ok=True)      # the session's own queue folder (queue lane)
        helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(4 * 3600)"])
        helpers.append(helper)
        sid = str(uuid.uuid4())
        now = int(time.time() * 1000)
        pid_file = {"pid": helper.pid, "sessionId": sid, "cwd": str(cwd), "startedAt": now, "kind": "interactive", "entrypoint": "cli",
                    "name": name, "updatedAt": now, "status": status, "statusUpdatedAt": now}
        (account / "sessions" / f"{helper.pid}.json").write_text(json.dumps(pid_file), encoding="utf-8")
        tdir = account / "projects" / encode_cwd(cwd)
        tdir.mkdir(parents=True, exist_ok=True)
        lines = [{"type": "last-prompt", "sessionId": sid},
                 {"type": "user", "cwd": str(cwd), "message": {"content": "hi"}},
                 {"type": "assistant", "isSidechain": False, "message": {"content": [{"type": "text", "text": report}]}},
                 {"type": "system", "cwd": str(cwd)}]
        (tdir / f"{sid}.jsonl").write_text("\n".join(json.dumps(r) for r in lines) + "\n", encoding="utf-8")

    config = {
        "enabled": True,
        "actions": {"status": True, "status-digest": True, "send": True},
        "vault": str(vault),
        "accounts": [{"name": "main", "dir": str(account)}],
        "folder_allowlist": [str(projects)],
        "poll_s": 3, "settle_s": 1,
    }
    (root / "demo-config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")
    (tasks / "01-digest.md").write_text(DIGEST_TASK, encoding="utf-8")
    (tasks / "02-send.md").write_text(SEND_TASK, encoding="utf-8")

    print(f"Demo built in {root}")
    print("Three pretend sessions are running. In another terminal, from the repo folder:")
    print(f'  python -m bridge status-digest --print --config "{root / "demo-config.json"}"')
    print(f'  python -m bridge run --config "{root / "demo-config.json"}"')
    print("Then copy a file from tasks/ into vault/Archie/queue/pc-archie/ and read vault/Archie/results/.")
    try:
        input("Press Enter here to stop the pretend sessions... ")
    except (KeyboardInterrupt, EOFError):
        pass
    for h in helpers:
        h.terminate()
    print("Stopped. The demo folder was left in place.")


if __name__ == "__main__":
    main()
