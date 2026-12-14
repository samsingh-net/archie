# Park hook

Nothing installs this by itself: the owner runs `install_park_hook.py` after reading this page.

## What it does

A Claude Code session freezes when it shows a dialog (an on-screen question, or a permission prompt) and nobody is at the screen.
The park hook stops that, but only while **away mode** is on (`python -m bridge away on`).

While away mode is on, for each of these two events the hook:

1. writes one line to `<repo>\logs\bridge-parked\<session id>.jsonl` (ref, time, kind, tool, a short text, folder, subagent type), and
2. prints a **deny** decision with a fixed message and the 8-character ref.

The session reads the message, carries on with other work, and ends its turn with "Waiting on the owner: <ref>". The Archie Bridge status report
lists the parked item. Chat Archie can answer a routine question with an `answer` task (see `docs\bridge.md`).

While away mode is off (or expired, or its flag is unreadable) the hook still writes the record, with `"shown": true`, and prints nothing,
so the normal dialog appears. The status report then shows the exact prompt (text redacted, capped at 600 characters) for a session that
is waiting on it. Without the hook, a permission prompt usually shows only as "waiting for: permission prompt". Whether a question asked with `AskUserQuestion` is in the transcript while its dialog is open is not verified. A record
without `shown` counts as parked.

Events:

- `PreToolUse` with the tool `AskUserQuestion` (matcher `AskUserQuestion`): a question.
- `PermissionRequest` for any tool: a permission prompt (or, if the question tool asks through a permission request, a question).

## What it never does

- It **never approves anything.** There is no code path that prints an approval. A test greps the source for it.
- It stores the question's option labels per question (each cut to 120 characters, at most 8 per question) so the bridge can accept an
  answer that names exactly one option and nothing else. A record without them is never answered through the bridge.
- It prints no text the session wrote, no command, no secret. Only the fixed message and the ref.
- It uses no network and starts no process. Standard library only. It imports nothing from the repo.
- When away mode is off or expired, or on any error (bad input, bad session id, unreadable flag, a full or unwritable record file, an
  unknown event or tool), it prints nothing and exits 0, so the normal dialog appears. (Away off still records a `shown` item; a
  recording error stays silent.)
- A parked **permission** item is never answered by the bridge. Only the owner approves a permission prompt, on screen.
- Secret-shaped text (keys, tokens, `Bearer ...`, `NAME=value` for names with KEY, TOKEN, SECRET or PASSWORD) is withheld before the
  text is stored. This is a small pattern list, not a guarantee.
- When a parked file passes 200 KB the hook rewrites it atomically with only the records of the last 7 days (at most 200). If that
  fails, or the file is still too big, the normal dialog appears instead.
- Input is read as bytes and decoded as UTF-8 (the hook runs under `python -I`, where the locale encoding may be cp1252); records are
  written as UTF-8. When the file is pruned and is still over the cap, the older half of the records is dropped until it fits.
- A flag file set in the future, or ending more than 24 hours from now, is ignored.
- If the decision cannot be printed after the record was written, the hook appends a `void` line so the item is not listed.

## Install

```
python safety\park-hook\install_park_hook.py dry       # show what would change, writes nothing
python safety\park-hook\install_park_hook.py apply     # backs up ~\.claude\settings.json, then adds the two entries
python safety\park-hook\install_park_hook.py remove    # takes them out again (backup first)
```

Run it from the **main checkout** (`D:\Agents\archie-bridge`), not from a worktree: `apply` refuses a `.claude\worktrees\` folder
and a missing script. Options: `--settings <file>` (default `~\.claude\settings.json`), `--hooks-dir <folder>` (where `park_hook.py` lives),
`--logs-dir <folder>` (the bridge's logs folder; default `D:\Agents\archie-bridge\logs`). All three must be absolute paths.

`remove` needs the **same flags** as `apply` (it finds its entries by their exact command, which holds both folders). It also removes
the older command form. The installer rewrites the **whole** `settings.json`: a setting that a running Claude Code changes between the
read and the write is lost, so close Claude Code sessions first. A failed backup copy stops it before the file is touched.

The entries (both with `timeout: 10`):

```
python -I -c "import os,runpy,sys; p=sys.argv[1]; os.path.isfile(p) and runpy.run_path(p, run_name='__main__')" "D:\Agents\archie-bridge\safety\park-hook\park_hook.py" "D:\Agents\archie-bridge\logs"
```

The wrapper makes a missing script a silent no-op (exit 0) instead of a block. The hook uses its last argument (the logs folder), never
the current folder. Sessions pick the hook up at their next start.

## Test by hand

1. `python -m bridge away on --hours 1`
2. Feed the hook one event on stdin (use a made-up session id in UUID form):

```
echo {"hook_event_name":"PreToolUse","tool_name":"AskUserQuestion","session_id":"fafbabd9-f28e-3a90-476c-dddbafc950fd","cwd":"C:\\x","tool_input":{"questions":[{"question":"Red or blue?","options":[{"label":"Red"},{"label":"Blue"}]}]}} | python park_hook.py "D:\Agents\archie-bridge\logs"
```

   Expected: one JSON line with `"permissionDecision":"deny"`, and a new line in `logs\bridge-parked\fafbabd9-f28e-3a90-476c-dddbafc950fd.jsonl`.
3. `python -m bridge away off`, run the same command: nothing printed, and a new line with `"shown":true` in the same file.
4. Delete the test file in `logs\bridge-parked\`.

## Limits

- The classifier is a keyword list: it cannot catch every wording, and about half of ordinary questions that contain words like remove,
  merge, format, apply, order, reply, share or allow wait for the owner by design.

## What is not verified

- **Not run on a live session.** Everything above was tested with fake input only.
- The official hooks docs list the `PermissionRequest` fields (`decision.behavior`, `decision.message`) but give no full deny sample.
  The deny shape used here is **not verified on a live session**. If Claude Code ignores it, the normal dialog appears (the safe outcome).
- Whether the `AskUserQuestion` tool triggers `PreToolUse` before its dialog, or only a permission request, is not verified. The hook handles both.
- Whether a deny message reaches the model as written is not verified.
- The park hook cannot be detected by the bridge: `away on` says so in its result.
