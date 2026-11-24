import json
import os
import plistlib
import signal
import subprocess
import sys
import threading
from pathlib import Path

import processes
from accounts import Accounts
from quota import query
from storage import PulseError, account_lock, profile, read_json


def desktop(app_path):
    app = Path(app_path).resolve()
    try:
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        name = info["CFBundleExecutable"]
        if info["CFBundleIdentifier"] == "com.openai.codex" and Path(name).name == name:
            executable = (app / "Contents/MacOS" / name).resolve()
            if executable.is_file() and os.access(executable, os.X_OK):
                return app, executable
    except (OSError, KeyError, ValueError, plistlib.InvalidFileException):
        pass
    raise PulseError("未找到可重新启动的 Codex 桌面应用。")


def switch(store, request, job, app, executable):
    def ensure_stopped():
        rows = processes.snapshot()
        if processes.roots(rows) or any(p.uid == os.getuid() and p.executable == str(executable) for p in rows.values()):
            raise PulseError("Codex 仍在运行，已暂停切换，请稍后恢复。")

    if job["stage"] != "committed":
        if job["stage"] not in ("prepared", "installing", "clearing"):
            raise PulseError("此记录来自旧版，请保留当前账号或在原版完成交接。")
        if job["stage"] == "prepared":
            live = read_json(store.auth)
            if (profile(live)["id"] if live is not None else None) != job["source_account"]:
                raise PulseError("登录账号已变化，请保留当前账号。")
        processes.stop(request.get("pids", []))
        store.install(job, ensure_stopped)
    # A crash after commit is recovered by opening the app, without another credential write.
    try:
        subprocess.run(["/usr/bin/open", "-a", str(app)], check=True, capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise PulseError("登录文件已更新，Codex 启动未确认。请从菜单恢复切换。") from None
    store.launched(job)
    return {}


def handle(store, request, stopped):
    action = request["action"]
    if action == "quota":
        return query(store, request["current"], stopped)
    with account_lock(store.root):
        if action == "status":
            return store.status()
        if action in ("switch", "resume"):
            app, executable = desktop(request["app"])
            store.config_check()
            job = (store.prepare(request.get("target"), request.get("current")) if action == "switch"
                   else store.pending(request.get("operation")))
            return switch(store, request, job, app, executable)
        job = store.pending(request.get("operation"))
        if action == "keep":
            store.keep(job, request.get("current"))
        elif action == "cancel":
            store.cancel(job)
        else:
            raise PulseError("未知账号操作。")
        return {}


def main():
    home = Path.home()
    store = Accounts(home / ".codex", home / "Library/Application Support/Codex Pulse")
    stopped = threading.Event()
    try:
        request = json.load(sys.stdin)
        if request["action"] == "quota":
            signal.signal(signal.SIGTERM, lambda *_: stopped.set())
        result = handle(store, request, stopped)
    except PulseError as error:
        result = {"error": str(error)}
    except PermissionError:
        result = {"error": "无法访问本机账号文件，请检查权限。"}
    except Exception:
        # Never print tokens, provider bodies, tracebacks or the request itself.
        result = {"error": "无法完成操作，请刷新并核对本机账号状态。"}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
