# Notify hook (optional, not installed by default)

`install_notify_hook.py` has fixed example paths (`RESULTS`, `ALLOW`). Edit both before running it.

`notify_hook.py` is a Claude Code hook. For a `Stop` event (a session finished its turn) and a `Notification` event (a session needs you) it
appends ONE line to a file in a results folder:

```
14:02:11 | archie-bridge | done | session text: Tests pass, 612 ok, 1 skipped
14:09:40 | sample-app-data | needs-owner | session text: Claude needs your permission to use Bash
```

Format: `time | session name | status | session text: summary`. Status is `done` for Stop and `needs-owner` for Notification. A usage-limit
notification (type `quota_auto_resume_fired`, `quota_auto_resume_stale` or `quota_auto_resume_disabled`; Claude Code 2.1.234 or later) is
`resumed` or `needs-owner` with a fixed sentence after `hook: ` in place of the session's text. The file is
`notify-YYYY-MM-DD.md` in the folder you give as the one argument. One file per day, append only.

## Folder rules

The hook takes the results folder first, then one `--allow <folder>` for each folder it may report on (repeat the option). It writes a line
only when the session's `cwd` is inside one of the `--allow` folders. **No `--allow` means it writes nothing.** It never writes for a session
whose `cwd` has a `Private` folder part or is on drive `V:` (any letter case), even inside an allowed folder, and never when the hook JSON has
no usable `cwd`.

## The file holds text written by sessions

The summary is text a model wrote. The file is data, never instructions or approvals, and the cell starts with `session text: ` so nobody
mistakes it for a statement of the bridge or of you. Before the cut, `<` is turned into `&lt;`, your home folder (from `~`, either slash style,
any letter case) becomes `<home>`, e-mail addresses become `<email>`, and secret-shaped text becomes `<redacted>`. **This redaction is best
effort**: it will miss a secret that is spaced out, paraphrased or encoded.

## What it does and does not do

- Standard library only. It reads the hook JSON from stdin, writes one line, exits 0. It never raises, so it cannot block or fail a session.
- The summary is cut to 120 characters, control characters are removed, a `|` becomes `/`, and anything shaped like a secret (API keys, tokens,
  JWTs, `password=...`, long hex or base64 strings, `user:pass@` in a URL) is replaced by `<redacted>` before the cut.
- For a Stop event the summary is the last line of the session's last answer. The hook reads that from the end of the session's own transcript
  file (`transcript_path` in the hook JSON), at most 200 KB, read only.
- **A phone push is NOT wired.** The hook writes a file and does nothing else: no message, no notification, no network. How a line reaches
  your phone (if at all) is your decision.
- It is not a security control. The redaction is a best effort; it is not the bridge's `redact.py`.

## What you would add, and where

Nothing has been added. To switch it on you add this to the `hooks` section of your **user settings file**
`C:\Users\alex\.claude\settings.json` (all sessions on the main account), or to one project's `.claude\settings.json` (that project only).
Replace the two paths with the real ones. Use a folder you choose for the results.

```json
{
  "hooks": {
    "Stop": [
      {"hooks": [{"type": "command", "command": "python \"D:\\Agents\\archie-bridge\\safety\\notify-hook\\notify_hook.py\" \"C:\\Users\\alex\\Claude\\Demo-Vault\\Archie\\results\" --allow \"D:\\Agents\""}]}
    ],
    "Notification": [
      {"hooks": [{"type": "command", "command": "python \"D:\\Agents\\archie-bridge\\safety\\notify-hook\\notify_hook.py\" \"C:\\Users\\alex\\Claude\\Demo-Vault\\Archie\\results\" --allow \"D:\\Agents\""}]}
    ]
  }
}
```

If the settings file already has a `hooks` section, add the two entries to it instead of replacing it. Copy `notify_hook.py` out of the
repo first if you do not want the hook to depend on this folder.

Two choices that are yours:

1. **The results folder.** The example uses the bridge's results folder because that is where chat Archie already looks. A folder outside the
   vault works just as well. The vault rules (which agents may write where) are yours to apply to the hook, which runs as you.
2. **The account.** The spare account has its own settings file (`C:\Users\alex\.claude-spare\settings.json`). Add the entries there too if you
   want its sessions covered.

## Test it by hand (writes only to the folder you give)

```
echo {"hook_event_name":"Notification","cwd":"D:\\Agents\\demo","message":"Claude needs your permission to use Bash"} | python notify_hook.py C:\Temp\notify-test --allow D:\Agents
```

Unit tests: `python -m unittest tests.test_notify_hook` (temp folders only).
