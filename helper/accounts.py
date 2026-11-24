"""File-login handoff. The caller holds the shared client lock for one whole operation."""
import hashlib
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path

from storage import PulseError, profile, read_json, sync_directory, write_json


class Accounts:
    def __init__(self, home, support):
        self.home = home
        self.auth = home / "auth.json"
        scope = hashlib.sha256(str(home.resolve()).encode()).hexdigest()[:24]
        self.root = support / "local-accounts" / scope
        self.library = self.root / "accounts.json"
        self.handoff = self.root / "handoff.json"

    def config_check(self, *, switching=True):
        if self.home.is_symlink() or self.auth.is_symlink():
            raise PulseError("登录目录或文件使用符号链接，无法切换。")
        try:
            with (self.home / "config.toml").open("rb") as f:
                config = tomllib.load(f)
        except FileNotFoundError:
            config = {}
        except ValueError:
            raise PulseError("Codex 的 config.toml 格式异常，请检查后刷新。") from None
        if config.get("cli_auth_credentials_store", "file") != "file":
            raise PulseError("当前凭证保存在系统钥匙串或其他存储中，请在 Codex 使用 file 登录。")
        restricted = config.get("forced_login_method") not in (None, "chatgpt") or config.get("forced_chatgpt_workspace_id")
        if switching and restricted:
            raise PulseError("Codex 配置限制了登录方式或工作区。")

    def rows(self):
        value = read_json(self.library)
        if value is None:
            return {}
        if not isinstance(value, dict) or value.get("version") != 1 or not isinstance(value.get("accounts"), dict):
            raise PulseError("无法读取本机账号库，请检查 accounts.json 或恢复备份。")
        return value["accounts"]

    def save(self, auth):
        user = profile(auth)
        rows = self.rows()
        old = rows.get(user["id"], {})
        if old.get("auth") == auth:
            return
        rows[user["id"]] = {**user, "auth": auth, "plan": user["plan"] or old.get("plan", ""),
                            "error": "", "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        write_json(self.library, {"version": 1, "accounts": rows})

    def status(self):
        user, issue, pending = None, None, None
        rows = {}
        try:
            self.config_check(switching=False)
            auth = read_json(self.auth)
            user = profile(auth) if auth is not None else None
        except PulseError as error:
            issue = str(error)
        try:
            pending = read_json(self.handoff)
            if user and not pending:
                self.save(auth)
            rows = self.rows()
        except PulseError as error:
            issue = str(error)
        if issue is None:
            try:
                self.config_check()
            except PulseError as error:
                issue = str(error)
        accounts = [{"id": key, "email": row["email"], "plan": row.get("plan", ""), "error": row.get("error", "")}
                    for key, row in sorted(rows.items(), key=lambda pair: pair[1]["email"].casefold())]
        return {"current": user, "accounts": accounts, "issue": issue,
                "pending": self.describe(pending, rows) if pending else None}

    @staticmethod
    def describe(job, rows):
        manual = job.get("kind") == "manual"
        target = rows.get(job["target"], {}) if not manual else {}
        return {"id": job["operation"], "stage": job["stage"], "manual": manual,
                "email": target.get("email", ""), "target": job["target"]}

    def prepare(self, target, expected):
        self.config_check()
        if read_json(self.handoff):
            raise PulseError("已有未完成的切换，请先恢复或保留当前账号。")
        live = read_json(self.auth)
        current = profile(live)["id"] if live is not None else None
        if current != expected:
            raise PulseError("当前账号已变化，请重新选择。")
        if live:
            self.save(live)
        if target is not None:
            row = self.rows().get(target)
            if target == current or not row or profile(row["auth"])["id"] != target:
                raise PulseError("目标账号已变化，请刷新后重新选择。")
            if row.get("error_code") == "needs_login":
                raise PulseError("目标账号登录已失效，请选择「登录新账号」。")
        job = {"operation": str(uuid.uuid4()), "target": target, "stage": "prepared", "source_account": current}
        if target is None:
            job["kind"] = "manual"
        write_json(self.handoff, job)
        return job

    def pending(self, operation):
        job = read_json(self.handoff)
        if not job or not operation or job["operation"] != operation:
            raise PulseError("待处理的切换已变化，请刷新后重试。")
        return job

    def finish(self):
        self.handoff.unlink()
        sync_directory(self.root)

    def keep(self, job, expected):
        live = read_json(self.auth)
        if live is None or profile(live)["id"] != expected:
            raise PulseError("当前登录已变化，请刷新后重新确认。")
        self.save(live)
        if read_json(self.auth) != live:
            raise PulseError("Codex 正在更新凭证，请稍后重试。")
        self.finish()

    def cancel(self, job):
        if job["stage"] != "prepared":
            raise PulseError("凭证已开始写入，请恢复切换或保留当前账号。")
        self.finish()

    def install(self, job, ensure_stopped):
        self.config_check()
        if job["stage"] == "prepared":
            ensure_stopped()
            live = read_json(self.auth)
            if (profile(live)["id"] if live is not None else None) != job["source_account"]:
                raise PulseError("当前登录已变化，请保留当前账号并重新选择。")
            if live:
                self.save(live)  # Codex may rotate its credentials while exiting.
            job["backup"] = live
            if job.get("kind") == "manual":
                job["stage"] = "clearing"
            else:
                target = self.rows()[job["target"]]["auth"]
                if profile(target)["id"] != job["target"]:
                    raise PulseError("目标账号凭证与所选账号不一致。")
                job.update(stage="installing", target_auth=target)
            write_json(self.handoff, job)

        if job["stage"] not in ("installing", "clearing"):
            raise PulseError("此交接来自旧版，请保留当前登录或在原版完成交接。")
        desired = job.get("target_auth") if job["stage"] == "installing" else None
        if job["stage"] == "installing" and profile(desired)["id"] != job["target"]:
            raise PulseError("交接记录中的目标凭证不一致。")
        ensure_stopped()
        live = read_json(self.auth)
        if live != desired:
            if live != job["backup"]:
                raise PulseError("登录文件已变化，请核对当前账号后再处理。")
            if desired is None:
                self.auth.unlink(missing_ok=True)
                sync_directory(self.home)
            else:
                write_json(self.auth, desired)
        job["stage"] = "committed"
        write_json(self.handoff, job)

    def launched(self, job):
        if job.get("kind") == "manual":
            # A new login may already be in progress. The observer saves it when complete.
            self.finish()
            return
        live = read_json(self.auth)
        if profile(live)["id"] != job["target"]:
            raise PulseError("Codex 已打开，当前登录与目标账号不符，请核对后保留当前账号。")
        self.save(live)
        self.finish()
