"""Cross-platform helpers: what macOS/Linux do with ps, kill, flock, caffeinate, osascript and sips,
done the Windows way here. stdlib only (ctypes, msvcrt, winreg on Windows).

Every script calls compat.setup() first. On Windows it:
- switches stdout/stderr to UTF-8 (the scripts print —, →, … and the user's text);
- makes subprocess decode text output as UTF-8 (errors="replace") instead of the ANSI code page,
  which crashes on Cyrillic and other non-Latin output;
- hides console windows of child processes when the script itself runs without a console
  (pythonw under Task Scheduler).
On macOS/Linux setup() does nothing.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
# the Python command for prompts and hints: on Windows `python3` is usually the Microsoft Store stub
PY = "python" if IS_WIN else "python3"

CREATE_NO_WINDOW = 0x08000000
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_BREAKAWAY_FROM_JOB = 0x01000000

KEEPAWAKE_MARK = "studioigor-keepawake"

_done = False


def setup() -> None:
    global _done
    if _done or not IS_WIN:
        return
    _done = True
    for s in (sys.stdout, sys.stderr):
        if s is not None and hasattr(s, "reconfigure"):
            try:
                s.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass
    os.environ.setdefault("PYTHONUTF8", "1")  # child Python scripts (studio.py → scope.py, …)
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    no_console = not _has_console()
    base = subprocess.Popen

    class Popen(base):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kw):
            if (kw.get("text") or kw.get("universal_newlines")) and not kw.get("encoding"):
                kw["encoding"] = "utf-8"
                kw.setdefault("errors", "replace")
            if no_console:
                kw["creationflags"] = kw.get("creationflags", 0) | CREATE_NO_WINDOW
            super().__init__(*args, **kw)

    subprocess.Popen = Popen  # subprocess.run looks Popen up at call time


def _has_console() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.kernel32.GetConsoleWindow())
    except (AttributeError, OSError):
        return True


def posix(p) -> str:
    """A path that works in Git Bash, PowerShell and Claude's file tools alike."""
    return Path(p).as_posix()


# ------------------------------------------------------------------ shell commands from project files

def git_bash() -> str | None:
    """Git for Windows' bash (not WSL's C:\\Windows\\System32\\bash.exe)."""
    cand = [os.environ.get("CLAUDE_CODE_GIT_BASH_PATH", "")]
    git = shutil.which("git")
    if git:
        g = Path(git).resolve()
        cand += [str(g.parent.parent / "bin/bash.exe"), str(g.parent.parent.parent / "bin/bash.exe")]
    cand += [str(Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe")]
    b = shutil.which("bash")
    if b and "system32" not in b.lower():
        cand.append(b)
    return next((c for c in cand if c and Path(c).is_file()), None)


def fix_cmd(text: str) -> str:
    """Commands and docs say `python3`; on Windows that is the Microsoft Store stub — use `python`."""
    if not IS_WIN:
        return text
    import re
    return re.sub(r"(?<![\w/.-])python3(?=[\s`])", "python", text)


def skill_str(p) -> str:
    """The skill path as it goes into commands: forward slashes on Windows (bash eats backslashes)."""
    return posix(p) if IS_WIN else str(p)


def run_shell(cmd: str, **kw) -> subprocess.CompletedProcess:
    """subprocess.run(cmd, shell=True) for the POSIX shell commands the skill writes into project files
    (grep -c, &&, pipes). Windows: through Git Bash; without it — cmd.exe."""
    if IS_WIN:
        cmd = fix_cmd(cmd)
        b = git_bash()
        if b:
            return subprocess.run([b, "-c", cmd], **kw)
    return subprocess.run(cmd, shell=True, **kw)


# ------------------------------------------------------------------ processes

def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if not IS_WIN:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    # never os.kill(pid, 0) on Windows: it TERMINATES the process
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ctypes.get_last_error() == 5  # access denied — it exists
    try:
        code = wintypes.DWORD()
        return bool(k.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        k.CloseHandle(h)


def proc_cmdline(pid) -> str:
    if not pid_alive(pid):
        return ""
    if not IS_WIN:
        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                              capture_output=True, text=True).stdout.strip()
    ps = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"
    try:
        return subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                              capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def kill_tree(pid, force: bool = False) -> None:
    """POSIX: the process group (the child was started with start_new_session). Windows: the process tree."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    if IS_WIN:
        # console programs (claude, node) don't react to a polite taskkill — always /F
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True)
        return
    import signal
    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)
    except OSError:
        pass


def new_group_kwargs() -> dict:
    """Popen kwargs for a child that must be killable as a whole and not get the parent's Ctrl+C."""
    if IS_WIN:
        return {"creationflags": CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


# ------------------------------------------------------------------ lock

def lock_nb(fh) -> bool:
    """Non-blocking exclusive lock on an open file; released when the file is closed."""
    if IS_WIN:
        import msvcrt
        try:
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    import fcntl
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def lock_wait(fh) -> None:
    """Blocking exclusive lock (flock LOCK_EX); released when the file is closed."""
    if IS_WIN:
        import msvcrt
        import time
        fh.seek(0)
        while True:
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)  # itself retries for ~10 s
                return
            except OSError:
                time.sleep(0.2)
    import fcntl
    fcntl.flock(fh, fcntl.LOCK_EX)


# ------------------------------------------------------------------ sleep

def set_awake(on: bool) -> None:
    """Windows: keep the system from sleeping while the calling thread lives (caffeinate -w)."""
    if not IS_WIN:
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0))
    except (AttributeError, OSError):
        pass


def keep_awake(secs: int) -> int | None:
    """caffeinate -i -s -t SECS: a background process that keeps the computer awake. Returns its pid."""
    if IS_MAC and shutil.which("caffeinate"):
        return subprocess.Popen(["caffeinate", "-i", "-s", "-t", str(secs)], start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid
    if not IS_WIN:
        return None
    code = (f"# {KEEPAWAKE_MARK}\nimport ctypes, time\n"
            "ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)\n"
            f"time.sleep({int(secs)})\n")
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    argv = [str(pyw if pyw.is_file() else exe), "-c", code]
    base = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    for flags in (base | CREATE_BREAKAWAY_FROM_JOB, base):  # breakaway is refused in some job objects
        try:
            return subprocess.Popen(argv, creationflags=flags, close_fds=True, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid
        except OSError:
            continue
    return None


def is_keep_awake(pid) -> bool:
    c = proc_cmdline(pid)
    return "caffeinate" in c or KEEPAWAKE_MARK in c


# ------------------------------------------------------------------ notifications

_TOAST = r"""
$t = $env:SI_TITLE; $m = $env:SI_TEXT
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
$x = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$n = $x.GetElementsByTagName('text')
$n.Item(0).AppendChild($x.CreateTextNode($t)) > $null
$n.Item(1).AppendChild($x.CreateTextNode($m)) > $null
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($x))
"""


def notify(title: str, text: str) -> None:
    try:
        if IS_WIN:
            # the text goes through environment variables, never into the script source
            env = dict(os.environ, SI_TITLE=title, SI_TEXT=text)
            subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", _TOAST],
                           env=env, capture_output=True, timeout=30)
        elif shutil.which("osascript"):
            import json
            subprocess.run(["osascript", "-e", f"display notification {json.dumps(text)} with title {json.dumps(title)}"],
                           capture_output=True)
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", title, text], capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        pass


# ------------------------------------------------------------------ environment

def user_env_has(name: str) -> bool:
    """Windows: the variable is in the user's persistent environment (HKCU\\Environment), so
    Task Scheduler tasks will see it too."""
    if not IS_WIN:
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            winreg.QueryValueEx(k, name)
            return True
    except OSError:
        return False


def open_in_browser(url: str) -> None:
    if IS_MAC:
        subprocess.run(["open", url], check=False)
    else:
        import webbrowser
        webbrowser.open(url)


# ------------------------------------------------------------------ images (sips replacement)

def image_size(p) -> tuple[int, int]:
    """Width and height from the file header: PNG, JPEG, GIF, WebP, BMP. (0, 0) if unknown."""
    import struct
    try:
        with open(p, "rb") as f:
            head = f.read(32)
            if head.startswith(b"\x89PNG\r\n\x1a\n"):
                return struct.unpack(">II", head[16:24])
            if head[:6] in (b"GIF87a", b"GIF89a"):
                return struct.unpack("<HH", head[6:10])
            if head.startswith(b"BM"):
                w, h = struct.unpack("<ii", head[18:26])
                return w, abs(h)
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                kind = head[12:16]
                f.seek(20)
                d = f.read(10)
                if kind == b"VP8 ":
                    w, h = struct.unpack("<HH", d[6:10])
                    return w & 0x3FFF, h & 0x3FFF
                if kind == b"VP8L":
                    b = d[1:5]
                    w = 1 + (((b[1] & 0x3F) << 8) | b[0])
                    h = 1 + (((b[3] & 0xF) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
                    return w, h
                if kind == b"VP8X":
                    return 1 + int.from_bytes(d[4:7], "little"), 1 + int.from_bytes(d[7:10], "little")
            if head[:2] == b"\xff\xd8":
                f.seek(2)
                while True:
                    m = f.read(2)
                    if len(m) < 2 or m[0] != 0xFF:
                        break
                    if m[1] in (0xD8, 0x01) or 0xD0 <= m[1] <= 0xD7:
                        continue
                    ln = struct.unpack(">H", f.read(2))[0]
                    if m[1] in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                        h, w = struct.unpack(">xHH", f.read(5))
                        return w, h
                    f.seek(ln - 2, 1)
    except (OSError, struct.error):
        pass
    return 0, 0
