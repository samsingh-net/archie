# Caps hooks (optional, not installed by default)

Two hook files and an installer. Nothing here runs until the owner adds the entries to a settings file. Standard library only; each hook
never raises and exits 0.

## subagent_cap_hook.py (SubagentStop)

Measures the subagent's final message (tokens estimated as characters / 4; limit 2,000 tokens = 8,000 characters, `--max-chars N`
changes it). Over the limit and `stop_hook_active` not true: blocks ONCE with a fixed reason (below). The block is JSON on
stdout (`{"decision":"block","reason":...}`), exit 0. The reason's full wording: "Your report is over 2,000 tokens. Write the full
report to a file in your scratch or temp folder (never inside a protected folder), then reply again with a summary under 2,000
tokens that keeps every pass/fail result with its real numbers and gives the absolute paths of the full report and of any evidence files.
If you cannot write files, reply with the shortened summary only and say the full report was not saved." (Read-only agents such as Explore
cannot write, hence the last sentence.) The point of the extra words: a failure cannot be summarized away, because
the short summary must still state every check's pass/fail result with its numbers and point to the evidence files.

Claude Code itself overrides a Stop-type hook after repeated blocks (the docs describe a cap of 8 consecutive continuations, which resets
when a tool is called). This hook never gets near that: it blocks at most once per stop, because it allows whenever `stop_hook_active` is
true (tested).

**Reports through `SubagentHandback`.** The docs say that on Claude Code v2.1.271 or later a subagent that uses the `SubagentHandback`
tool delivers its report as that call's `message` input, and `last_assistant_message` then holds only the closing text. So the hook also
reads the end of `agent_transcript_path` (last 1 MB), finds the LAST `SubagentHandback` tool_use, and measures its `message` (if that
field is absent, defensively, the longest string field of the input). It measures the longer of the two texts and blocks the same way.
Unsure: whether the handback call is already in the transcript file when SubagentStop fires, and whether the harness honours a block
after a handback; neither was tested on a real run.

Does NOT: shorten anything itself, read the report's content into any log, loop (a second stop is always allowed), or block when the
message cannot be found. The 4-characters-per-token estimate is rough (code and non-English text run more tokens per character). The
file the subagent writes is not checked; the hook cannot make the subagent obey, it only asks once.

## turn_budget_hook.py (UserPromptSubmit + PostToolUse)

`python turn_budget_hook.py <state-folder> [--budget N] --allow <folder> [--allow ...]`. A prompt resets the session's counter, each tool
call adds 1. At the budget (default 150) and again at twice the budget it returns `hookSpecificOutput.additionalContext`: "Turn budget
reached (N tool calls since the last prompt). Stop here: write what is done, what is not, and what you would do next, then wait."

**It never denies or blocks a tool call**, on purpose: a hard stop in the middle of an edit can leave files half written. So this is a
request to the model, not a guarantee; a model can read it and carry on. Tool calls made inside a subagent are not counted: the docs say
PostToolUse fires the same hooks for a subagent's tool calls and that the input then carries `agent_id` and `agent_type`; the hook does
nothing when `agent_id` is present. (`agent_type` alone is not used: the docs say it is also set when a main session runs with `--agent`.
Whether `agent_id` is absent in the main conversation is not stated; the hook assumes so.) State: `<state-folder>/tb-<hash of session id>.json`
(`{"n": count}`); `tb-*.json` older than 7 days and `tb-*.tmp` leftovers older than a day are removed (writes go through a per-process temp file). Sessions outside every `--allow` folder, with no `--allow` at all, or with a
`Private` path part are ignored (folder checks use the real path, case-folded, compared by whole path parts). A corrupt state file counts as 0.

## install_caps_hooks.py

`python install_caps_hooks.py dry | apply | remove [--settings <file>] [--hooks-dir <folder>]` (settings default `~/.claude/settings.json`;
hooks folder default `D:\Agents\archie-bridge\safety\caps-hooks`, the MAIN checkout, never the folder the installer runs from).
`apply` refuses (exit 1, nothing written) when the hooks folder is inside a `.claude\worktrees\` folder or a script is missing there,
because a hook command whose script is gone makes python exit 2 and that would block every subagent stop; `dry` prints a warning instead.
So run `apply` from the main checkout. Dated backup first (never overwritten), atomic write (temp file in the
same folder, then rename); adds only its own three entries (never twice); an entry counts as its own only when the command string is exactly
the one it writes; leaves other hooks alone; `remove` takes them out again. State folder
`D:\Agents\archie-bridge\logs\turn-budget`, `--allow "D:\Agents"`. Both are fixed example values in the installer (`STATE`, `ALLOW`): edit them before `apply`. Settings entries it writes (command paths are --hooks-dir):

```json
"SubagentStop":     [{"hooks": [{"type": "command", "command": "python \"<hooks-dir>\\subagent_cap_hook.py\""}]}],
"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python \"<hooks-dir>\\turn_budget_hook.py\" \"D:\\Agents\\archie-bridge\\logs\\turn-budget\" --allow \"D:\\Agents\""}]}],
"PostToolUse":      [{"hooks": [{"type": "command", "command": "python \"<hooks-dir>\\turn_budget_hook.py\" \"D:\\Agents\\archie-bridge\\logs\\turn-budget\" --allow \"D:\\Agents\""}]}]
```

## What was checked in the docs (https://code.claude.com/docs/en/hooks)

Verified there:
- SubagentStop input example has `hook_event_name`, `session_id`, `transcript_path`, `cwd`, `stop_hook_active`, `agent_id`, `agent_type`,
  `agent_transcript_path` and `last_assistant_message`.
- SubagentStop blocks with `decision: "block"` plus `reason`; the reason is delivered to the subagent as its next instruction.
- `stop_hook_active` is true when Claude Code is already continuing because of a stop hook (Stop section); the docs also describe a cap of
  8 consecutive continuations.
- PostToolUse takes `tool_name`, `tool_input`, `tool_response`, `tool_use_id`; context output is
  `{"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "..."}}`. The subagent tool is named `Agent`.
- SubagentHandback: on v2.1.271 or later the report is the call's `message` input (`tool_input.message` for a PreToolUse/PostToolUse hook
  matched on it); `last_assistant_message` is only the closing text.
- `agent_id` / `agent_type` are common input fields; subagent tool calls fire PostToolUse with them set.
- UserPromptSubmit input carries `prompt` plus the common fields; common fields are `session_id`, `transcript_path`, `cwd`, `hook_event_name`.

Unsure (the docs did not settle it): whether exit code 2 on SubagentStop is documented in its own section (only "same format as Stop"
was stated; this hook uses the JSON form, not exit 2); whether the old name `Task` still matches; whether `agent_id` is absent in the main
conversation. Neither hook uses a tool matcher, so the `Agent`/`Task` name does not matter here.
Not tested against a real Claude Code session: the tests run the scripts as subprocesses with sample JSON only.

## Known limits
- 8.3 short names and junction tricks in the turn budget folder check beyond what `realpath` resolves (effect: only whether a session counts).
- `clean_old` runs on every tool call (about 59 ms per hook call measured); a session idle for a week restarts from 0.
- `remove` re-serialises the whole settings file with indent 2 (formatting changes; a BOM is not written back; JSONC comments make the
  installer stop with nothing written).
- Counting uses exact equality at the budget and twice the budget (a lost increment under heavy parallel load could skip the message).
