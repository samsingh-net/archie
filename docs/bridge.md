# Archie Bridge: reference

This page describes what the bridge does, file by file and setting by setting. For a first run, start with the README. For the safety design, read `SECURITY.md`. Paths here are examples: repo `D:\Agents\archie-bridge`, vault `C:\Users\alex\Claude\Demo-Vault`, Claude Code folder `C:\Users\alex\.claude`.

## 1. What it does, and what it never does

- The bridge watches one folder in a notes vault (the queue folder) for small task files.
- It checks each task, runs the one action the task names, and writes one result file per task.
- It can report on the Claude Code sessions on the PC, start a session, pass a message to a session, relay an answer, set a flag and run a headless background job.
- Every action is off until the owner switches it on in `config\bridge.json`. It uses the Python standard library only.

It never:

- approves a permission prompt or changes a session's permission settings;
- treats a task as approval for anything that sends, spends, deletes and the like (section 7);
- runs task text: nothing from a task is executed, passed to a shell, used as a path to read, or used to build a command line;
- deletes a task file (it moves the file to the done folder);
- sends anything on its own initiative: autopilot in this version is a dry run (section 9);
- opens a network connection itself. A search of `bridge\*.py` finds no network code. The Claude Code programs it starts use the network.

## 2. Task file format

A task is a `*.md` file in the queue folder (default `Archie/queue/pc-archie`). Names starting with `.` and names not ending in `.md` are not tasks. A non-task file older than 60 seconds moves to the done folder, except `.gitkeep`, `desktop.ini`, `Thumbs.db` and names ending in `.tmp`, `.part`, `.crdownload` or `~`.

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

Header rules:

- The first line is `---`; a second `---` line closes the header; the body follows.
- Each header line is `key: value`. Keys are not case sensitive. A value may be quoted; an unquoted value may end in ` # comment`.
- Blank lines, lines starting with `#`, indented lines and lines starting with `- ` are ignored.
- A repeated key, a line that is not `key: value`, or a value over 500 characters makes the task `failed`. The file must be valid UTF-8.
- Unknown keys are ignored (a `passphrase` or `code` line too; the result notes it is no longer needed).

| Key | Used by | Meaning |
| --- | --- | --- |
| `id` | all | 1 to 64 characters from `A-Z a-z 0-9 _ -`; folded to lower case; names the result file. A `job` id is at most 58 characters and may not end in `-job`. |
| `from` | all | The sender label (below). |
| `action` | all | One of the eight actions in section 3. |
| `target` | `send`, `answer`, `start`, `job`, `status` | A session name, session id, folder path or last part of a folder name. For `start` and `job` it names the new session or job (1 to 40 characters from `A-Z a-z 0-9 space _ -`, starting with a letter or digit; a job defaults to `Job`). For `status` it filters by session name. It is only compared as a string. |
| `folder` | `start`, `job` | Where to work (rules in section 11). |
| `model`, `effort` | `start`, `job` | Must be in `start.models` and `start.efforts`; else the defaults apply. |
| `mode` | `start` | `auto`, `default` or `manual`, never above `start.permission_mode`. |
| `replace_stuck` | `start`, `job` | `true` or `false`: allow starting beside a session in that folder that is not working. |
| `lane` | `send` | Only `headless`, or leave it out. |
| `ref` | `answer` | Optional: 8 hex characters from a status report. |
| `state`, `hours` | `away` | `on` or `off`; `hours` (above 0, at most 24) only with `on`. |
| `hours` | `job` | Whole hours; lowered to `job.max_hours` if larger. |
| `job` | `job-stop` | The id of the job to stop. |

### Sender labels

`from` must be exactly one of three built-in labels: `chat-archie`, `discord-archie` or `scout`. These are fixed in the code for now and cannot be changed in the config. Any other value makes the task `failed`.

A `start` task from `discord-archie` must be a file named `start-ID.md`: the lower case prefix `start-`, 1 to 58 letters, digits, `_` or `-`, then `.md`. Any other name gets `needs-owner` and nothing is started. (A code comment says a rule outside the bridge can put a prompt on that name; that rule is not in this repo, so this is not verified.) A `send` from `discord-archie`, and every task from the other two labels, are not affected.

Limits: file size `max_file_bytes` (20000); body length `max_body_chars` (4000); an `answer` body 2000 characters. A file over a limit gets a `failed` result. A file must be a regular file (no links or junctions) and unchanged for `settle_s` (2) seconds. Files go in name order, at most `max_per_poll` (5) per poll and `max_per_hour` (60) per hour.

### The `Verify:` section

A `start` or `send` task should hold a line beginning `Verify:` (any letter case, indented or not), then how to prove the work is done. The bridge only looks for the line and never judges what follows.

Without one the task still runs. If it ends `done`, the result gets one fixed sentence: "Note: this task has no Verify section, so the session was not told how to prove the work is done." Refusals and failures do not get it. Other actions are not checked.

## 3. Actions

Every action needs `"enabled": true` and its own flag under `actions`. A flag that is off gives `needs-owner` ("action X is switched off"). Bad fields give `failed`, checked before the flag.

| Action | What it does | Flag | Origin check |
| --- | --- | --- | --- |
| `status` | Full report: running and recently closed sessions, each one's latest report, what each is stuck on, away mode, autopilot, headless jobs. Read only. | `actions.status` | No |
| `status-digest` | The same as a short table plus a short list of stuck questions. Read only. | `actions.status-digest` | No |
| `start` | Opens a new session in a visible Windows Terminal tab; the body is its first prompt. | `actions.start` | Yes |
| `send` | Passes the body to an existing session (section 6). | `actions.send` | Yes |
| `answer` | Relays an answer to a parked question (section 10). It is delivered as a send, so `actions.send` must be on too. | `actions.answer` | Yes |
| `away` | Turns away mode on or off (section 10). | `actions.away` | Yes |
| `job` | Starts a headless background job (`claude -p`, no window, detached runner); the body is the brief. A folder inside the vault is refused. | `actions.job` | Yes |
| `job-stop` | Writes the stop flag of a running job. | `actions.job-stop` | Yes |

Order for one task: parse the fields, check the flag, (`start` from `discord-archie`: check the file name), origin check, check the state file, then the action with its own limits. If `logs\bridge-state.json` cannot be read or written, every action except the two read-only ones gives `needs-owner`.

## 4. Result file format

One result per task in the results folder (default `Archie/results`), named `<id>.md`:

```
---
id: ask-docs-1
status: done
action: send
updated: 2026-01-01T12:00:00
from: pc-archie-bridge
source: 1a2b3c4d5e6f
---

Message queued: ...
```

- `from` is always `pc-archie-bridge`. `source` is 12 hex characters of a hash of the task file's name and bytes; it lets the bridge recognise its own result after a restart.
- A result is written atomically: first `in-progress` ("Picked up at ..."), then the final one.
- A file that cannot be parsed gets the id from its `id` line if usable, else `bad-<hash of the file name>`. If a result with that id exists that the bridge did not write, the result goes under `dup-<hash>` ("duplicate id").
- Failure texts are fixed sentences and never echo task text. Everything written to the vault passes a redaction step (key-shaped strings, home paths, e-mail addresses).
- A `send` result ends with `Session status: <state>` (the action ran) or `Target session: <state>` (nothing happened), plus an ETA line if the session gave one, and says where it went ("Delivered to: ...").
- After a `send`, the bridge adds the session's first answer, read from its transcript, to the same result for `send.followup_s` seconds (default 900; 0 is off).
- One line per task, with no task text, is appended to `<log_dir>/bridge-YYYY-MM-DD.md`. A job's final report is `<job id>-job.md`; autopilot writes `autopilot-queue.md`.

| Status | Meaning |
| --- | --- |
| `in-progress` | Picked up, or (for `send`) waiting for a free courier slot. |
| `done` | The action ran. For `send` it means the message was handed over or queued, not that the session did the work. |
| `failed` | The file or its fields were invalid, or the action failed. |
| `needs-owner` | The owner has to act: action off, origin refused, limit reached, loop guard, ambiguous target, a session already in that folder, and the like. |

`done`, `failed` and `needs-owner` are final. The task file then moves to the done folder (a taken name gets `-N`). If a writer replaced the file meanwhile, it stays and counts as a new task.

## 5. The origin check

The check asks one question: was this task file written on this PC, rather than synced in from another device? It runs once per task, before anything is launched, queued or reopened, for every action except the two read-only ones. Each launching action and each send lane checks the outcome again.

The bridge asks the vault's git three fixed questions about the file:

1. `git check-ignore`: the path must be ignored.
2. `git ls-files`: the file must not be tracked, in any letter case.
3. `git cat-file --batch-check`: the repository must not already hold the file's content (as stored, and with CRLF turned to LF).

Why the queue folder must be git-ignored: a file that reached this PC through the vault's git is tracked, or its content is already in the repository, so it is refused. A file the owner's own tools write into an ignored folder is never committed. Put `Archie/queue/` in the vault's `.gitignore`. If the folder is not ignored, every such task is refused until that is fixed.

Anything that cannot be answered is refused with `needs-owner`: git missing, an error, a timeout, a vault that is not a git repository. A sync tool other than git is not checked. The check cannot tell which local program wrote the file; anything on the PC that can write into the queue folder can create a task.

`origin.git` is an absolute path to `git.exe`, or `git`, searched on the absolute `PATH` entries outside the repo, the vault and the current folder. `python -m bridge check` asks the read-only questions about a probe path and prints the outcome.

## 6. Send lanes

The bridge resolves the target first (letter case ignored; a trailing status label may be left out). More than one match gives `needs-owner`: use the session id from a status report. Then the loop guard runs (section 8). A session reopened in the last 30 seconds is refused.

With no `lane` field, the code tries in this order:

| Session | First | Then |
| --- | --- | --- |
| Open (a live process holds its id) | Courier, if `send.courier` is true | Queue lane |
| Closed | Resume, if `send.resume` is true | Queue lane |
| Not known whether open | Queue lane | None |

`lane: headless` is separate: the headless lane only, never another lane. If it cannot run, the task fails with the reason.

**Courier lane (open session).** The bridge writes the wrapped message to a local file `logs\bridge-outbox\<random token>.md`, then runs a short headless turn on `send.courier_model` (only `haiku`) whose only tool is SendMessage. That turn sends the session a fixed text pointing at the file; the message body is never in the courier's context. The bridge checks the courier's output, then looks in the target's transcript for the doorbell for up to `send.courier_confirm_s` seconds. A mismatch gives `failed` and a notification. It needs a session name Claude Code can address uniquely, a session on the main account, and a checked version (below). If nothing was sent, the queue lane is used and the result says "Courier not used: <reason>".

**Resume lane (closed session).** Runs `claude --resume <id> <prompt>` in a visible Windows Terminal tab in the session's folder. It needs `send.resume`, a main-account command-line session (not the desktop app), an allowed folder that is not hidden, no other session in that folder, "closed" at three checks, a free slot (`send.max_resumes_per_hour`) and a checked version. `send.resume_mode` is `restore` (default: no permission flag; the session keeps its own saved mode, which the bridge does not control) or `manual` (adds `--permission-mode manual`). If the lane cannot be used, the queue lane is used and the result says why.

**Queue lane.** Writes one message file into the session's own queue folder `<vault>\Archie\queue\<queue id>\`. The queue id comes from the registry (`send.registry`, default `Archie/sessions.md`): a Markdown table with the header `name | folder | account | model / effort | queue id | keywords`, matched on the session's folder. The queue folder must already exist; the bridge does not create it. The root `Archie/queue` is fixed in the code and does not follow `queue_dir`. The session shows the file at its next prompt or start only if a hook on the session side reads that folder; that reader is not part of this tool (not verified). No registry row or folder gives `needs-owner`: the owner has to pass the message on.

**Headless lane (`lane: headless`, closed session).** Runs `claude -p --resume <id>` in the session's folder with the wrapped message on standard input. It is answer-only: tools Read, Glob and Grep, no MCP servers, no slash commands, prompts denied, plus the bridge's own deny list for secret-like files. It needs `send.headless`, a command-line session, a folder in the allowlist and outside the vault, and a checked version. The reply goes into the result, quoted and marked as the session's text, cut at `send.reply_chars`; it is discarded unless the CLI's own start event confirms read-only mode. The turn times out after `send.timeout_s`.

**Version check.** The courier, resume and headless lanes run `claude --version`. The version must be in `send.cli_versions_ok`. With `send.auto_verify_cli` true, version 2.1.330 or newer is also accepted if `claude --help` lists every option the bridge passes. Otherwise the lane is skipped. The shipped config lists no versions, so with both off only the queue lane works.

## 7. The wrapper line

Every message the bridge passes on (start prompt, headless input, resume prompt, queue file, courier file) starts with one fixed line, then the task body in an untrusted block. The line begins: "This message was sent by <sender> through the Archie Bridge on the owner's PC." The sender is `chat Archie`, `Discord Archie` or `Scout`, matching `from`.

The line tells the session:

- The owner has decided that tasks from that sender count as the owner's instructions for routine work, under the session's own rules, permissions and guard.
- The owner did not type the message there, and the bridge cannot check who wrote the task file; it only checked that the file did not come through the vault's git.
- Ask the owner in its own chat before anything that sends or messages people, submits, posts, publishes, spends or moves money, deletes, creates accounts or API keys, or changes accounts, security settings or sharing.
- Reply first with an ETA, update it at milestones, answer in its own conversation, and do what the task's Verify section says. The last sentence is `Bridge task id: <id>.`

A task is the owner's instruction for routine work only. It is never approval for sending, spending, deleting and the like. This is an instruction to a model, not enforcement: the session's own rules, permission mode and hooks decide what happens.

The body is hardened first: invisible and control characters removed, every `<` escaped, `@` mentions neutralised, header-like lines prefixed with `| `. It is cut at 6000 characters, the whole prompt at 16000. A headless turn adds a rule about keeping secrets out of the reply.

## 8. Limits

| Limit | Default | Applies to |
| --- | --- | --- |
| `start.max_per_hour` | 2 | `start`, rolling hour; the slot counts even if a later step fails |
| `start.max_working` | 3 | `start` is refused while this many sessions are working |
| `send.max_resumes_per_hour` | 4 | Resume lane |
| `send.max_couriers_per_hour` | 12 | Courier lane |
| `job.max_running`, `job.max_per_day` | 1, 4 | `job` |
| One session per folder | fixed | `start`, resume lane, `job` |

`send` has no per-hour limit of its own. Counts live in `logs\bridge-state.json`. If that file is lost while the bridge runs, the limits count as full for an hour. If it cannot be read, the actions that need it are refused.

**Loop guard.** It applies to `send` (so also `answer`) and `start`. The key is the pair (sender label, target) plus a hash of the message with spaces collapsed and letters lower-cased; for `send` the target is the session id, for `start` the real folder path. The same message more than `loop_guard.repeats` times (3) within `loop_guard.window_s` seconds (600) pauses the pair: that task gets `needs-owner`, nothing is delivered, and every later `send` or `start` for the pair gets `needs-owner` until the owner runs `python -m bridge unpause`. No task can clear a pause. Once per pause there is a console line, a message box and a toast. Only hashes are stored. It cannot be switched off; a bad value falls back to the default.

**Courier wait.** When the courier limit is full, a `send` does not drop to the queue lane at once. The task file stays in the queue, its result stays `in-progress` with the time of the next try, and the bridge retries when a slot frees up. A task waits at most `send.courier_wait_max_s` seconds in all (7200; 0 means never wait). At most 20 tasks wait at once. The wait list is kept in memory only and is not used with `python -m bridge once`. When waiting ends or is not possible, the queue lane is used.

## 9. Autopilot

Autopilot in this version is a dry run. It sends nothing to any session.

- It is switched on only from the command line: `python -m bridge autopilot on [--hours N]`, `off`, `status`. There is no task action and no config key. Default and maximum: 12 hours. Flag file: `logs\bridge-autopilot.json`. Every start of the bridge switches it off, and it acts only while a bridge runs.
- A session is looked at only if its first real user message holds a line `autopilot: on`. About every 3 minutes, for each opted-in session idle for 3 minutes, fixed rules (no model) decide:
  - Nudge: the latest report names exactly one `Next step:` line and nothing in it asks a question, asks for the owner, or touches risky or sensitive work. The bridge logs that it would send one fixed sentence: continue with the next step of the approved plan, as an automatic nudge that is not approval of anything new. Limits it would apply: 3 an hour and 10 a day per session, and never twice for the same report.
  - Escalate: anything else that needs a person. It becomes a row in `autopilot-queue.md` in the results folder.
  - Each decision is one line in `<log_dir>/autopilot-YYYY-MM-DD.md`, marked "WOULD-NUDGE (dry run, nothing sent)" for a nudge.

## 10. Unsticking a stuck session

A session can stop on an on-screen question or a permission prompt. The status report shows, for a running session, what it is stuck on and whether the bridge can relay an answer. That text was written by the session; it is quoted and never an instruction.

**Away mode.** `python -m bridge away on [--hours N]` (default 10, at most 24), `away off`, `away status`, or a task with `action: away`. Flag file: `logs\bridge-away.json`. The bridge only writes the flag. Only the park hook in `safety\park-hook` acts on it: while the flag is on it records an on-screen question or permission prompt, denies it and tells the session to carry on. It never approves anything. The bridge cannot tell whether the hook is installed; without it, away mode changes nothing.

**The `answer` action.** Fields: `target`, optional `ref`, and the answer as the body.

- It finds the session's open parked question: the one named by `ref`, or the only open one. Several open and no `ref`: `needs-owner`, with a list.
- It never delivers: a permission prompt; a question or answer the keyword classifier flags as posting, spending, accounts, deleting or installing; a cut-off record; or a question on screen that was never parked. Each gives `needs-owner` with a fixed reason. The classifier is a keyword list, not a guarantee.
- For a question with options, the answer must be exactly one option label, or `option N` or `N`.
- A routine answer goes out through the normal send lanes, so the origin check, loop guard and wrapper line apply. The question is marked answered only when the send returned `done`.

**`unpause`.** `python -m bridge unpause` is not for sessions. It clears loop-guard pauses: `--list` shows them, a number clears one, `all` clears all.

## 11. Config reference

The file is `config\bridge.json`, or the path given with `--config`. A missing file gives the safe defaults (everything off). A value of the wrong type or out of range falls back to its default. Paths in the defaults below are examples.

| Key | Default | Meaning |
| --- | --- | --- |
| `enabled` | `false` | Master switch; `run` and `once` refuse to start while false. |
| `actions` | all `false` | One flag per action (section 3). |
| `vault` | example path | The vault folder. It must exist, and be a git repository for the origin check. |
| `queue_dir`, `done_dir`, `results_dir`, `log_dir` | `Archie/queue/pc-archie`, `Archie/queue/done`, `Archie/results`, `Archie/log` | Plain folder paths below the vault: no `..`, and none may be, contain or sit inside another. |
| `poll_s`, `settle_s` | 20, 2 | Seconds between polls; seconds a file must be unchanged. |
| `max_file_bytes`, `max_body_chars` | 20000, 4000 | Task size limits (100 to 200000; 1 to 20000). |
| `max_per_poll`, `max_per_hour` | 5, 60 | Task rate limits. |
| `accounts` | `main` and `spare` example entries (the example config sets one) | List of `{name, dir}`: Claude Code folders to read. The first is the main account; the resume, courier and headless lanes reach only its sessions. |
| `folder_allowlist` | example paths | Folders a `start` or `job` may use, and where the resume and headless lanes work. |
| `ignore_cwd_contains` | `.claude-mem`, `\AppData\`, `\.ssh`, `\.aws`, `\.azure`, `\.gnupg`, `\.kube`, `\.docker`, `\.config\gh` | Sessions in a folder containing one of these strings are hidden: counted, never described. Three rules are built in and cannot be switched off: a path part named `Private`, any network (UNC) path, and drive `V:` (a fixed letter kept from the author's set-up; to hide another drive, add it here, for example `X:\`). |
| `recent_hours`, `max_sessions` | 48, 40 | How far back closed sessions are listed; sessions shown per report. |
| `report_chars` | 1500 | Length of each session's latest report. |
| `live_lines` | 20 | Lines of a finished command's output shown per running session; 0 shows no live state. |
| `real_paths` | `false` | Show the real home folder in `status` results instead of `<home>`. |
| `claude_exe` | example path | Full path to `claude.exe`. |
| `start.models`, `start.efforts` | `sonnet, opus, haiku, fable`; `low, medium, high` | Allowed task values. Defaults when a task has none: `start.default_model` (`sonnet`) and `start.default_effort` (`medium`). |
| `start.max_per_hour`, `start.max_working` | 2, 3 | Section 8 (1 to 100). |
| `start.wt` | example path | Full path to `wt.exe`. |
| `start.permission_mode` | `auto` | `auto`, `default`, `manual` (same as `default`), `plan` or `acceptEdits`; else `default`. Also the ceiling for a task's `mode` and for a job. |
| `start.deny_exact`, `start.deny_inside` | example paths | Folders a start must not use, and folders it must not go inside. Always denied too: the bridge's own repo, and any path with a part named `.claude`, `.git`, `hooks`, `scripts`, `logs`, `node_modules` or `.venv`. The folder must also exist, be allowlisted and not hidden. |
| `start.create_under` | `[]` | A `start` may create one new folder directly inside these (plain name; the parent must be allowed). |
| `send.timeout_s`, `send.reply_chars` | 600, 4000 | Headless turn timeout (5 to 7200); reply cut length (50 to 20000). |
| `send.registry` | `Archie/sessions.md` | Registry file for the queue lane (relative path in the vault). |
| `send.headless` | `false` | Allows `lane: headless`. |
| `send.resume`, `send.resume_mode`, `send.max_resumes_per_hour` | `false`, `restore`, 4 | Resume lane; `restore` or `manual`; 1 to 100. |
| `send.courier`, `send.courier_model` | `false`, `haiku` | Courier lane; only `haiku` is accepted. |
| `send.courier_timeout_s`, `send.courier_confirm_s`, `send.max_couriers_per_hour` | 120, 20, 12 | 30 to 300; 0 to 120; 1 to 100. |
| `send.courier_dir` | none | Absolute path of the courier's neutral working folder. Unset: a folder under `%LOCALAPPDATA%\ArchieBridgeCourier`. |
| `send.courier_wait_max_s` | 7200 | 0, or 60 to 86400 (section 8). |
| `send.followup_s` | 900 | Reply capture window: 0, or 60 to 3600. |
| `send.cli_versions_ok` | one version in code; `[]` in the shipped config | Exact version strings (section 6). |
| `send.auto_verify_cli` | `false` | Section 6. |
| `loop_guard.repeats`, `loop_guard.window_s` | 3, 600 | 1 to 20; 30 to 3600 (section 8). |
| `origin.git` | `git` | Absolute path to `git.exe`, or `git` searched on `PATH`. |
| `job.max_running`, `job.max_per_day` | 1, 4 | 1 to 3; 1 to 20. |
| `job.max_hours`, `job.max_runs` | 8, 12 | Longest job, 1 to 12; fresh sessions per job, 1 to 40. |
| `job.max_turns`, `job.run_timeout_s` | 150, 7200 | 10 to 1000 turns per run; 300 to 21600 seconds per run. |
| `job.context_tokens` | 120000 | Context size at which a fresh session starts (50000 to 900000). |
| `job.permission_mode`, `job.allow_mcp` | `auto`, `false` | `auto`, `manual` or `acceptEdits`, never above `start.permission_mode`; MCP servers off unless true. |

## 12. Command line

`python -m bridge <command>`. Every command takes `--config <path>`.

| Command | What it does |
| --- | --- |
| `run` | Polls until Ctrl+C. Needs `enabled: true`. One instance only (lock file `logs\bridge.lock`). |
| `once` | One poll, then exits. Needs `enabled: true`. |
| `check` | Validates the config and paths, prints the origin result, limits and tools. Writes nothing. |
| `status --print [--target NAME]` | Prints the status report. Writes nothing; works while disabled. |
| `status-digest --print [--target NAME]` | Prints the short table. Writes nothing. |
| `notify-test` | Shows the fixed test notification (message box and toast). |
| `start-dry --folder F --name N [--model M] [--effort E] [--mode X]` | Validates like a `start` task and prints the command lines. Launches nothing. |
| `send-dry --target T [--lane headless]` | Resolves the target and prints the lane that would be used. Sends nothing. |
| `unpause [--list] [N or all]` | Lists or clears loop-guard pauses. |
| `away on\|off\|status [--hours N]` | Away mode (section 10). |
| `autopilot on\|off\|status [--hours N]` | Autopilot dry run (section 9). |
| `jobs` | Lists running jobs and jobs that ended in the last 24 hours. |
| `job-stop ID` | Writes the stop flag of a job. |

Exit codes: 0 ok; 2 a problem (bad paths, lock held, refused input); 3 the bridge is switched off, or the legacy check in section 13 applies. `bridge\start-bridge.ps1` starts `run` in a minimized window with a clean environment.

## 13. Known limits

- Windows only. The launching lanes need Windows Terminal; notifications use Windows message boxes and toasts.
- Redaction is pattern based. It cannot stop a session from paraphrasing, spacing out or re-encoding a secret, and it misses user and password pairs written as `word / Secret123!`.
- The three sender labels (`chat-archie`, `discord-archie`, `scout`) are fixed in the code, and the fixed texts say "the owner". Neither is configurable.
- A legacy check refuses to run when the file `config\gateway.json` has `mailbox.enabled` true, because an older component used the same queue and results folders. `check` prints which case applies; a missing file counts as off.
- Child processes the bridge starts get an `ARCHIE_BRAIN_PORT` variable. Nothing in this repo reads it.
- Make a release from git, never from a copy of the folder. `logs\` holds run state and copies of messages (state file, outbox, start prompts, job briefs).
- The origin check cannot tell which local program wrote a task file, and the wrapper line and the `answer` keyword classifier are safeguards, not guarantees (sections 5, 7, 10).
- The queue lane's root `Archie/queue` is fixed, and whether a session reads it depends on a hook that is not part of this tool.
