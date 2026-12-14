"""One function, `notify(launch, title, text)`: show the owner a Windows notification. FIXED texts only: nothing derived from a task or a file name can reach it (a title or text that is not one of the constants below raises ValueError).

Two things happen EVERY time, because a toast alone is easy to miss or to lose (a toast for an app id that is not registered is dropped
silently with exit code 0):
  1. a detached `python -I -c <constant>` shows a topmost MessageBoxW through ctypes (started first, not waited for);
  2. a Windows toast through a fixed PowerShell argv (the constant script reads the title and the text from two environment variables that
     the bridge sets to the fixed strings), shown under PowerShell's own AppUserModelID, waited for at most NOTIFY_TIMEOUT_S. Best effort.
Everything goes through the injectable launcher (`procs.real_launch` in production)."""
import os
import sys

from . import procs

NOTIFY_TIMEOUT_S = 10
TITLE = "Archie Bridge"
TEST_TEXT = "This is a test of the Archie Bridge notification. Nothing is wrong."
COURIER_TEXT = ("The courier did not do exactly what it was told. A bridge doorbell may have gone out changed or to the wrong session. "
                "Check the bridge result and logs\\bridge-courier-mismatch.log.")
LOOP_TEXT = ("The loop guard paused a sender-and-target pair: the same message was repeated too often. Nothing was delivered. "
             "Run `python -m bridge unpause --list` to see it and `python -m bridge unpause <n>` to clear it.")
FIXED = frozenset({(TITLE, TEST_TEXT), (TITLE, COURIER_TEXT), (TITLE, LOOP_TEXT)})
TOAST_APP_ID = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"      # PowerShell's own AppUserModelID

ENV_TITLE, ENV_TEXT = "ARCHIE_NOTIFY_TITLE", "ARCHIE_NOTIFY_TEXT"

TOAST_SCRIPT = (
    "$t=$env:ARCHIE_NOTIFY_TITLE;$x=$env:ARCHIE_NOTIFY_TEXT;"
    "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]|Out-Null;"
    "$tpl=[Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02);"
    "$n=$tpl.GetElementsByTagName('text');"
    "$n.Item(0).AppendChild($tpl.CreateTextNode($t))|Out-Null;"
    "$n.Item(1).AppendChild($tpl.CreateTextNode($x))|Out-Null;"
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('" + TOAST_APP_ID + "').Show([Windows.UI.Notifications.ToastNotification]::new($tpl))"
)
MSGBOX_SCRIPT = (
    "import ctypes,os;"
    "ctypes.windll.user32.MessageBoxW(0,os.environ.get('ARCHIE_NOTIFY_TEXT',''),os.environ.get('ARCHIE_NOTIFY_TITLE',''),0x40|0x40000)"
)


def powershell_path(env=None):
    root = (env or os.environ).get("SystemRoot") or r"C:\Windows"
    return os.path.join(root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def toast_argv(env=None):
    return [powershell_path(env), "-NoProfile", "-NonInteractive", "-Command", TOAST_SCRIPT]


def msgbox_argv():
    return [sys.executable, "-I", "-c", MSGBOX_SCRIPT]


def notify(launch, title, text, *, log=None):
    """True when the message box or the toast was started. Never raises (except ValueError for a text that is not fixed)."""
    if (title, text) not in FIXED:
        raise ValueError("notify takes fixed texts only")
    env = procs.minimal_env()
    env[ENV_TITLE], env[ENV_TEXT] = title, text
    shown = False
    try:
        launch(msgbox_argv(), env=env, cwd=None, wait=False, no_window=True)               # always: this one cannot be dropped silently
        shown = True
    except Exception:
        pass
    try:
        res = launch(toast_argv(), env=env, cwd=None, stdin_text=None, wait=True, timeout=NOTIFY_TIMEOUT_S, no_window=True)
        if res is not None and not res.timed_out and res.returncode == 0:
            shown = True
    except Exception:
        pass
    if not shown and log:
        try:
            log("bridge: a Windows notification could not be shown")
        except Exception:
            pass
    return shown
