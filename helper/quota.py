"""Read only the current Codex account's general rate-limit bucket."""
import json
import math
import os
import selectors
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

from storage import PulseError, profile, read_json


class RPCUnavailable(Exception):
    pass


def codex_binary():
    candidates = [
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        "/Applications/Codex.app/Contents/Resources/codex",
        str(Path.home() / "Applications/Codex.app/Contents/Resources/codex"),
        shutil.which("codex"), "/opt/homebrew/bin/codex", "/usr/local/bin/codex",
    ]
    return next((x for x in candidates if x and os.path.isfile(x) and os.access(x, os.X_OK)), None)


def windows(bucket, direct=False):
    if not isinstance(bucket, dict):
        return []
    result = []
    for slot in ("primary", "secondary"):
        data = bucket.get(slot + "_window" if direct else slot)
        if not isinstance(data, dict):
            continue
        used = data.get("used_percent" if direct else "usedPercent")
        duration = data.get("limit_window_seconds" if direct else "windowDurationMins")
        reset = data.get("reset_at" if direct else "resetsAt")
        if type(used) not in (int, float) or not math.isfinite(used) or not 0 <= used <= 100:
            continue
        minutes = None
        if type(duration) is int and duration > 0 and (not direct or duration % 60 == 0):
            minutes = duration // 60 if direct else duration
        result.append({"minutes": minutes, "remaining": 100 - used,
                       "reset": reset if type(reset) in (int, float) and math.isfinite(reset) and reset > 0 else None})
    return result


def rpc_quota(home, expected, stopped):
    binary = codex_binary()
    if not binary:
        raise RPCUnavailable()
    child = subprocess.Popen([binary, "-c", 'cli_auth_credentials_store="file"', "app-server"],
                             env={**os.environ, "CODEX_HOME": str(home)},
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 12
    buffer = bytearray()
    selector = selectors.DefaultSelector()

    def send(message):
        child.stdin.write(json.dumps(message).encode() + b"\n")
        child.stdin.flush()

    def call(serial, method, params=None):
        message = {"id": serial, "method": method}
        if params is not None:
            message["params"] = params
        send(message)
        while not stopped.is_set() and time.monotonic() < deadline:
            end = buffer.find(b"\n")
            if end < 0:
                if not selector.select(0.2):
                    continue
                data = os.read(child.stdout.fileno(), 65536)
                if not data or len(buffer) + len(data) > 2 * 1024 * 1024:
                    break
                buffer.extend(data)
            else:
                reply = json.loads(buffer[:end])
                del buffer[:end + 1]
                if reply.get("id") == serial:
                    if "error" in reply:
                        raise RPCUnavailable()
                    return reply.get("result") or {}
        raise RPCUnavailable()

    try:
        selector.register(child.stdout, selectors.EVENT_READ)
        call(1, "initialize", {"clientInfo": {"name": "codex_pulse_s", "version": "1.0.0"}})
        send({"method": "initialized"})
        account = call(2, "account/read", {"refreshToken": False}).get("account") or {}
        if account.get("type") != "chatgpt" or str(account.get("email")).casefold() != expected["email"].casefold():
            raise PulseError("Codex 当前登录与本地文件不一致，请刷新。")
        result = call(3, "account/rateLimits/read")
        by_id = result.get("rateLimitsByLimitId") or {}
        bucket = by_id.get("codex") or result.get("rateLimits") or {}
        if bucket.get("limitId") not in (None, "codex") or not (values := windows(bucket)):
            raise RPCUnavailable()
        return values
    finally:
        selector.close()
        child.terminate()
        try:
            child.wait(timeout=2)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        child.stdin.close()
        child.stdout.close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def official_quota(auth, expected):
    tokens = auth["tokens"]
    request = urllib.request.Request("https://chatgpt.com/backend-api/wham/usage", headers={
        "Authorization": "Bearer " + tokens["access_token"], "ChatGPT-Account-Id": tokens["account_id"],
        "User-Agent": "codex-cli", "Accept": "application/json",
    })
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=12) as response:
            data = response.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise ValueError()
        body = json.loads(data)
        if body.get("account_id") != tokens["account_id"] or str(body.get("email")).casefold() != expected["email"].casefold():
            raise PulseError("额度响应与当前登录不一致，请刷新。")
        result = windows(body.get("rate_limit"), direct=True)
        if not result:
            raise PulseError("官方暂未返回此账号的额度窗口。")
        return result
    except urllib.error.HTTPError as e:
        e.close()
        raise PulseError({401: "登录已失效，请在 Codex 重新登录。", 403: "当前登录无权读取额度。",
                          429: "官方额度查询受到限流，请稍后刷新。"}
                         .get(e.code, f"额度服务返回 HTTP {e.code}，请稍后刷新。")) from None
    except (OSError, urllib.error.URLError):
        raise PulseError("额度服务连接失败，请检查网络或代理。") from None
    except (ValueError, AttributeError):
        raise PulseError("无法识别官方额度响应。") from None


def query(store, expected_id, stopped):
    if stopped.is_set() or store.handoff.exists():
        raise PulseError("账号正在切换，请稍后刷新。")
    store.config_check(switching=False)
    auth = read_json(store.auth)
    user = profile(auth)
    if user["id"] != expected_id:
        raise PulseError("当前登录已变化，请刷新。")
    try:
        result = rpc_quota(store.home, user, stopped)
    except (RPCUnavailable, OSError, ValueError, AttributeError):
        if stopped.is_set():
            raise PulseError("查询已结束。")
        auth = read_json(store.auth)
        if profile(auth)["id"] != expected_id:
            raise PulseError("当前登录已变化，请刷新。")
        result = official_quota(auth, user)
    if stopped.is_set() or profile(read_json(store.auth))["id"] != expected_id:
        raise PulseError("当前登录已变化，请刷新。")
    return {"id": expected_id, "windows": result, "updated": time.time()}
