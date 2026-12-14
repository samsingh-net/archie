# Archie

Run the Claude Code sessions on your own PC from a chat assistant, a phone or a script, by dropping small task files into a folder.

A chat assistant that can only read and write files in your notes vault (an Obsidian vault, or any folder) cannot see or steer the Claude Code sessions on your PC. Archie's bridge is a small local program that watches one vault folder for task files and writes one result file per task:

- `status` and `status-digest`: which sessions are running, which one is waiting for you, and each one's latest report.
- `send`: pass a message to a session. It arrives wrapped in a fixed line that says who sent it, that you did not type it, and that the session must still ask you before anything that sends, spends or deletes.
- `start`: open a new session in an allowed folder.
- `answer`, `away`, `job`, `job-stop`: answer a parked question, away mode, and headless overnight jobs.

The full reference (task and result format, lanes, limits, every config key) is `docs/bridge.md`.

The bridge itself is off until you set `enabled`; the example config then allows only the two read-only actions, `status` and `status-digest`. The bridge uses the Python standard library only and makes no network calls of its own.

> **State of this code.** This is an early candidate, extracted from one person's working setup. Windows is the only platform it has run on. The safety design is described in `SECURITY.md`; read it before you switch on `start` or `send`.

## How it works

```
chat assistant ──writes──> vault/Archie/queue/pc-archie/<task>.md
                                   │
                              the bridge (this repo, on your PC)
                                   │  checks: action switched on? file written on this PC? loop guard?
                                   ├── status ──> reads the session files Claude Code keeps locally
                                   ├── send ────> the session's queue, a reopened window, or a doorbell
                                   └── start ───> a new visible terminal tab
                                   │
chat assistant <──reads─── vault/Archie/results/<task id>.md
```

A task file is plain text with a short header:

```
---
id: ask-docs-1
from: chat-archie
action: send
target: Docs
---
Please add a Troubleshooting page to the handbook.

Verify:
Open the page in the preview and check that every command on it runs.
```

`from` must be one of three built-in sender labels: `chat-archie`, `discord-archie` or `scout`. They are fixed in the code for now; use `chat-archie` unless you have a reason not to.

## Try it in 5 minutes (Windows)

You need Python 3.12 or newer and Git for Windows. You do not need Claude Code for the demo: it uses three pretend sessions and a throwaway vault.

1. Get the code and open a terminal in its folder.
2. Build the demo (leave this window open; it keeps the pretend sessions alive):
   ```powershell
   python demo\make_demo.py D:\bridge-demo
   ```
3. In a second terminal, in the repo folder, ask what the sessions are doing:
   ```powershell
   python -m bridge status-digest --print --config D:\bridge-demo\demo-config.json
   ```
4. Start the bridge on the demo vault:
   ```powershell
   python -m bridge run --config D:\bridge-demo\demo-config.json
   ```
5. In a third terminal, queue a message for the session called Docs, then read the result:
   ```powershell
   Copy-Item D:\bridge-demo\tasks\02-send.md D:\bridge-demo\vault\Archie\queue\pc-archie\
   Get-Content D:\bridge-demo\vault\Archie\results\demo-send-1.md
   Get-ChildItem D:\bridge-demo\vault\Archie\queue\docs
   ```
   The result says the message was put in the session's queue. Stop the bridge with Ctrl+C.

Pick a demo folder outside `AppData`: sessions in folders under `AppData` are hidden by default.

## Use it with your own sessions (Windows)

1. Edit `config\bridge.json`:
   - `vault`: your vault folder. It must be a git repository, and its `.gitignore` must contain `Archie/queue/` (the bridge accepts any task other than `status` and `status-digest` only when git confirms the file was written on this PC and never synced in).
   - `accounts`: your Claude Code folder, normally `C:\Users\<you>\.claude`.
   - `folder_allowlist`: the folders a `start` may open a session in.
   - `claude_exe` and `start.wt`: full paths to `claude.exe` and Windows Terminal's `wt.exe`.
   - `start.deny_exact` and `start.deny_inside`: folders a `start` must never use, such as this repo.
   - `enabled`: `true`. Leave `start` and `send` off until you have read `SECURITY.md`.
2. Check the setup. This writes nothing:
   ```powershell
   python -m bridge check
   ```
3. Run it:
   ```powershell
   python -m bridge run
   ```
   or, for a minimized window with a clean environment, `pwsh -File bridge\start-bridge.ps1`.
4. Tell your chat assistant the task format above and the two folders: tasks go into `Archie/queue/pc-archie/`, results appear in `Archie/results/`.

`python -m bridge --help` lists the other commands (`send-dry`, `start-dry`, `unpause`, `away`, `jobs`).

## macOS

Not supported yet, and not tested. What is known from the code:

- The status reader and the queue lane are plain file work and have a POSIX branch for checking live processes, so the demo above (steps 2 to 5, with `python3` and a folder such as `~/bridge-demo`) is the first thing to try. Expect path-rule differences: the hidden-folder rules are written for Windows paths.
- `start` and the resume lane open Windows Terminal (`wt.exe`) and will not work. They need a Terminal or iTerm launcher.
- Notifications use Windows message boxes and toasts.
- `bridge/start-bridge.ps1` needs a `launchd` equivalent.

If you try it on a Mac, please open an issue with what `python3 -m unittest discover -s tests` reports.

## The safety pack

`safety/` holds three optional Claude Code hooks, each with its own README and installer. Read each README before installing; an installer edits your Claude Code settings. The installers' default folders are example paths: pass your own with `--hooks-dir` where the installer has that option (caps-hooks, park-hook). The caps-hooks and notify-hook installers also have fixed example paths inside the file (`STATE`, `ALLOW`, `RESULTS`) that you must edit first.

| Folder | What it does |
| --- | --- |
| `safety/caps-hooks` | Caps the size of subagent reports and warns on long turns |
| `safety/notify-hook` | A desktop note when a session finishes or needs you |
| `safety/park-hook` | Records a session's on-screen question while you are away, so it can be answered through the bridge |

## Tests

```powershell
python -m unittest discover -s tests
```

About 1,080 tests, standard library only, around two minutes. They use temporary folders and a fake launcher: no session is started and nothing is sent.

## Known limits of this candidate

- Windows only (see macOS above). Linux is untested.
- Several code defaults are still example paths (`C:\Users\alex\...`, `D:\Agents`); set your own in `config\bridge.json`.
- The fixed texts say "the owner" where they mean you. The name is not configurable yet.
- The folder names inside the vault are defaults: `queue_dir`, `done_dir`, `results_dir` and `log_dir` can be changed in the config; the per-session queue folders under `Archie/queue/` cannot.
- `answer` also needs `actions.send` switched on.
- The three sender labels are fixed in the code.
- Some code comments and test names still refer to the history of the project this was exported from.
- Make a release from git only, never from a copy of the folder: `logs/` holds run state and is git-ignored.
- More limits are listed at the end of `docs/bridge.md`.

## Licence

Apache-2.0. See `LICENSE` and `NOTICE`.
