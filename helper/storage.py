"""Private files and the account key format used by Codex Pulse on macOS."""
import base64
import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path


class PulseError(Exception):
    """Messages safe for display in the menu."""


def read_json(path):
    if path.is_symlink():
        raise PulseError("账号文件使用了符号链接，请核对本机配置。")
    try:
        value = json.loads(path.read_bytes())
        if not isinstance(value, dict):
            raise ValueError()
        return value
    except FileNotFoundError:
        return None
    except (ValueError, UnicodeError):
        raise PulseError(f"{path.name} 格式异常，请检查文件后刷新。") from None


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, obj):
    if path.is_symlink():
        raise PulseError("无法写入符号链接指向的账号文件。")
    fd, name = tempfile.mkstemp(prefix="." + path.name, dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(obj, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def account_lock(root):
    # Same path and BSD flock as the original client's account store.
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    if root.is_symlink() or root.parent.is_symlink():
        raise PulseError("本机账号库不能使用符号链接。")
    root.chmod(0o700)
    fd = os.open(root / "client.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def profile(auth):
    if not isinstance(auth, dict) or auth.get("auth_mode", "chatgpt") != "chatgpt" or auth.get("OPENAI_API_KEY"):
        raise PulseError("仅支持 Codex 的 ChatGPT 文件登录。")
    tokens = auth.get("tokens")
    if not isinstance(tokens, dict) or not all(isinstance(tokens.get(k), str) and tokens[k] for k in
                                              ("id_token", "access_token", "refresh_token", "account_id")):
        raise PulseError("登录凭证不完整，请在 Codex 中重新登录。")
    identities = set()
    email = plan = ""
    try:
        for name in ("id_token", "access_token"):
            parts = tokens[name].split(".")
            if len(parts) != 3:
                continue
            part = parts[1]
            claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            info = claims.get("https://api.openai.com/auth", {})
            account, user = info.get("chatgpt_account_id"), info.get("chatgpt_user_id")
            if not account or not user:
                continue
            if account != tokens["account_id"] or not isinstance(user, str):
                raise ValueError()
            identities.add((account, user))
            email = email or claims.get("email") or claims.get("https://api.openai.com/profile", {}).get("email")
            plan = plan or info.get("chatgpt_plan_type")
        if len(identities) != 1 or not isinstance(email, str) or not email.strip():
            raise ValueError()
    except (ValueError, AttributeError, TypeError):
        raise PulseError("无法核对登录账号，请在 Codex 中重新登录。") from None
    encoded = json.dumps(identities.pop(), ensure_ascii=False, separators=(",", ":")).encode()
    key = "codex-" + hashlib.sha256(encoded).hexdigest()[:32]
    return {"id": key, "account_id": key, "email": email.strip(), "plan": plan if isinstance(plan, str) else ""}
