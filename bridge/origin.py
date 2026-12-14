"""The origin rule: chat Archie's tasks need no passphrase. A task is accepted only when its file was written on this PC.

core.Bridge checks that with the vault's git, once per task, before any slot is taken or anything is launched: the task file's path must be
IGNORED by the vault repo (`git check-ignore`), the file must NOT be tracked under any letter case (`git ls-files --error-unmatch`), and
the repo must not already hold the file's content (`git cat-file --batch-check` on its blob ids). The outcome is kept in the
per-task facts `bridge.cur["origin"]` (ORIGIN_OK when it passed). start.run and every send lane look at that fact again (defence in depth):
a direct call without it is refused and launches, queues and resumes nothing. This module holds only the fixed texts and that fact."""

ORIGIN_OK = "ok"
ORIGIN_TRACKED = ("this task file is tracked by the vault's git, so it may have come from another device; only task files written on "
                  "this PC are accepted")
ORIGIN_KNOWN = ("this task file's content is already in the vault's git, so it may have come from another device; only task files written "
                "on this PC are accepted")
ORIGIN_NOT_IGNORED = ("the bridge's queue folder is not ignored by the vault's git (.gitignore needs Archie/queue/); start and send are "
                      "refused until the owner fixes it")
ORIGIN_UNKNOWN = "the bridge could not check with git that this task file was written on this PC; start and send are refused"
NOT_PASSED = "Failed: the origin check was not passed for this task."
NOTE_PASSPHRASE = "Note: the passphrase line is no longer needed; leave it out."


def passed(bridge):
    """True only when the bridge's per-task facts say the origin check passed for the task being handled."""
    cur = getattr(bridge, "cur", None)
    return isinstance(cur, dict) and cur.get("origin") == ORIGIN_OK
