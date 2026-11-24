"""Account-switch-only process cleanup. No authentication or network operations."""
import os
import ctypes
import plistlib
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from storage import PulseError


@dataclass(frozen=True)
class Process:
    pid: int
    parent: int
    uid: int
    started: str
    executable: str

    @property
    def identity(self):
        return self.pid, self.uid, self.started, self.executable


def snapshot():
    result = subprocess.run(
        ['/bin/ps', '-axo', 'pid=,ppid=,uid=,stat=,lstart=,comm='],
        capture_output=True, text=True, check=True, env={**os.environ, 'LC_ALL': 'C'})
    rows = {}
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 9)
        if len(fields) != 10:
            raise PulseError('无法核对 Codex 进程状态，未修改登录文件')
        pid, parent, uid = map(int, fields[:3])
        # Zombies have already exited and cannot read or write login files.
        if 'Z' not in fields[3]:
            rows[pid] = Process(pid, parent, uid, ' '.join(fields[4:9]), fields[9])
    return rows


def is_cli(process):
    return Path(process.executable).name.lower() in ('codex', 'codex-cli', 'codexcli')


def executable_path(pid):
    # ps comm can be shortened/changed. Ask macOS for the executable's actual path.
    lib = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    lib.proc_pidpath.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(4096)
    if lib.proc_pidpath(pid, buffer, len(buffer)) <= 0:
        raise PulseError('无法读取 Codex 桌面进程路径，未修改登录文件')
    return Path(os.fsdecode(buffer.value)).resolve()


def desktop_matches(pid):
    executable = executable_path(pid)
    # The app may be renamed, translocated, or have a different executable name.
    # Verify bundle identity and CFBundleExecutable, not a hard-coded path suffix.
    if executable.parent.name != 'MacOS' or executable.parent.parent.name != 'Contents':
        return False
    contents = executable.parent.parent
    try:
        info = plistlib.loads((contents/'Info.plist').read_bytes())
        name = info.get('CFBundleExecutable')
        return (info.get('CFBundleIdentifier') == 'com.openai.codex'
                and isinstance(name, str) and Path(name).name == name
                and (contents/'MacOS'/name).resolve() == executable)
    except (OSError, ValueError, plistlib.InvalidFileException):
        return False


def roots(rows, desktop_pids=()):
    selected = {p.pid for p in rows.values() if p.uid == os.getuid() and is_cli(p)}
    for pid in desktop_pids:
        p = rows.get(pid)
        if p is None:
            continue
        try:
            valid = p.uid == os.getuid() and desktop_matches(pid)
        except PulseError:
            if pid not in snapshot():
                continue  # It exited between ps and proc_pidpath.
            raise
        if not valid:
            raise PulseError('Codex 桌面进程身份已变化，未修改登录文件')
        selected.add(pid)
    return selected


def descendants(rows, selected):
    selected = set(selected)
    while True:
        added = {p.pid for p in rows.values()
                 if p.uid == os.getuid() and p.parent in selected} - selected
        if not added:
            return selected
        selected.update(added)


def stop(desktop_pids=(), grace=3, timeout=12):
    """Capture descendants before exit; TERM then KILL only verified identities.

    Invoked explicitly by the switch UI, never by polling/status/reconciliation.
    Remember descendants after reparenting, and refuse to signal a recycled PID.
    """
    if not isinstance(desktop_pids, (list, tuple)) or any(type(p) is not int or p <= 1 for p in desktop_pids):
        raise PulseError('Codex 进程参数无效')
    started = time.monotonic()
    tracked, signalled, desktop_identities = {}, {}, {}
    while True:
        rows = snapshot()
        for pid in desktop_pids:
            if pid in rows:
                previous = desktop_identities.setdefault(pid, rows[pid].identity)
                if rows[pid].identity != previous:
                    raise PulseError('Codex 桌面 PID 已被复用，未修改登录文件')
        selected = roots(rows, desktop_pids)
        selected.update(pid for pid, p in tracked.items()
                        if pid in rows and rows[pid].identity == p.identity)
        selected = descendants(rows, selected)
        # A helper launched from inside Codex must not kill its own caller.
        ancestors, pid = set(), os.getpid()
        while pid in rows and pid not in ancestors:
            ancestors.add(pid)
            pid = rows[pid].parent
        if selected & ancestors:
            raise PulseError('请从 Pulse 界面切换账号，未停止当前调用进程')
        if not selected:
            return {'stopped': len(tracked)}
        if time.monotonic() - started >= timeout:
            raise PulseError('Codex 进程未能退出（PID：' + ', '.join(map(str, sorted(selected))) + '），未修改登录文件')
        tracked.update({pid: rows[pid] for pid in selected})
        for pid in sorted(selected, reverse=True):
            p = rows[pid]
            first = signalled.get(p.identity)
            sig = signal.SIGTERM if first is None else signal.SIGKILL
            if first is not None and time.monotonic() - first < grace:
                continue
            # Re-read immediately before signalling; never act on a stale PID.
            current = snapshot().get(pid)
            if current is None or current.identity != p.identity:
                continue
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                continue
            except PermissionError:
                raise PulseError(f'无法停止 Codex 进程（PID：{pid}），未修改登录文件') from None
            signalled.setdefault(p.identity, time.monotonic())
        time.sleep(.1)
