# Demo script (60 to 90 seconds)

Goal: show the bridge reporting on three sessions and delivering a message, with a throwaway vault and nothing personal on screen.

## Before recording (off camera)

1. Close every window that is not part of the demo. Turn on Do Not Disturb.
2. Open Windows Terminal with ONE window split into two panes, font size 16 or larger. In BOTH panes hide the user name and path:
   ```powershell
   function prompt { "demo> " }; Clear-Host
   ```
3. In a third, off-screen terminal, build a fresh demo and leave it open:
   ```powershell
   python demo\make_demo.py D:\bridge-demo
   ```
   Use a folder whose path has no user name in it, and not under `AppData`.
4. In both on-screen panes: `Set-Location` to the repo folder, then `Clear-Host`.
5. Record only the terminal window, not the whole screen.

## Shots

| Time | Pane | Type | What the viewer sees |
| --- | --- | --- | --- |
| 0:00 | title card | (caption) "Your chat assistant can't see the coding sessions on your PC. A folder can fix that." | |
| 0:06 | left | `python -m bridge status-digest --print --config D:\bridge-demo\demo-config.json` | A table: Builder working, Docs idle, Tests needs-owner with its question |
| 0:20 | left | `python -m bridge run --config D:\bridge-demo\demo-config.json` | The bridge starts polling the demo vault |
| 0:28 | right | `Get-Content D:\bridge-demo\tasks\02-send.md` | The task file: a header and a plain message for "Docs" |
| 0:40 | right | `Copy-Item D:\bridge-demo\tasks\02-send.md D:\bridge-demo\vault\Archie\queue\pc-archie\` | Within 3 seconds the left pane prints `demo-send-1 send done` |
| 0:50 | right | `Get-Content D:\bridge-demo\vault\Archie\results\demo-send-1.md` | "Message queued ... Delivered to: Docs" |
| 1:02 | right | `Get-Content (Get-ChildItem D:\bridge-demo\vault\Archie\queue\docs)[0]` | The delivered message: the fixed safety line, then the task inside an untrusted block |
| 1:15 | caption | "A task is never an approval. Sessions still ask you before anything that sends, spends or deletes." | |
| 1:22 | end card | "Archie. Apache-2.0." and one line saying the three sessions are pretend | |

## After recording

1. Press Enter in the off-screen terminal to stop the pretend sessions. Press Ctrl+C in the left pane.
2. Watch the recording once at full size and check every frame for: a user name, a real path, a notification, another window, a real session name.
3. For a GIF, keep 0:06 to 1:10 and crop to the terminal.

## What is real and what is staged

The bridge, its checks, the result file and the delivered message are real output. The three sessions are pretend: idle helper processes with hand-written reports, so no Claude Code session runs and no model is called in the demo.
