# Security

The bridge lets text written by a chat assistant reach coding sessions that can run commands on your PC. Read this page before you switch on `start` or `send`.

## What the bridge trusts

- **Anything that can write a file into the queue folder on this PC.** The origin check asks the vault's git three questions about a task file: is the path ignored, is the file untracked, and is its content absent from the repository. That stops a task file that arrived through the vault's git from another device. It does not, and cannot, tell which local program wrote the file.
- **You.** Switching an action on in `config/bridge.json` is your decision; the code defaults are all off.

## What the bridge never does

- It never approves a permission prompt and never changes a session's permission settings.
- It never treats a task as approval for anything risky. Every message it delivers starts with a fixed line telling the session that the owner did not type it and that the bridge cannot check who wrote the task file. The line says to treat the task as the owner's instruction for routine work only, and to ask the owner in its own chat before anything that sends or messages people, submits, posts, publishes, spends or moves money, deletes, creates accounts or keys, or changes accounts, security settings or sharing.
- It never runs task text: nothing from a task is executed, passed to a shell, used as a path or used to build a command line.
- It never echoes task text into a failure result, and everything it writes to the vault passes a redaction step for key-shaped strings, home paths and e-mail addresses.

## What it cannot guarantee

- The fixed line is an instruction to a model, not an enforcement mechanism. A session's own rules, permission mode and hooks decide what it actually does. Use the hooks in `safety/` and a permission mode you are comfortable with.
- A reopened session (the resume lane) runs under its own saved permission mode.
- Redaction is pattern based. A secret that a session paraphrases or re-encodes is not caught.
- `status` shows session names, folders and report text. Folders named `Private`, network (UNC) paths, drive `V:`, folders under `AppData`, and the strings in `ignore_cwd_contains` are hidden; add your own.

## Reporting a problem

Please do not put the details of a vulnerability in a public issue. If the repository's Security tab has a "Report a vulnerability" button, use it. If it does not, open an issue that says only that you have a security report, and wait for a contact.
