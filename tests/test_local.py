import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "helper"))
import processes
import quota
import worker
from accounts import Accounts
from storage import PulseError, account_lock, profile, read_json, write_json


def login(user, rotation=1):
    claims = {"email": user + "@example.test", "https://api.openai.com/auth": {
        "chatgpt_account_id": "shared", "chatgpt_user_id": user, "chatgpt_plan_type": "team"}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    tokens = {k: "header." + payload + ".signature" for k in ("access_token", "id_token")}
    return {"tokens": dict(tokens, account_id="shared", refresh_token=f"fixture-{rotation}"),
            "last_refresh": rotation, "auth_mode": "chatgpt", "metadata": {"fixture": True}}


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        base = Path(self.temp.name)
        home = base / ".codex"
        home.mkdir()
        self.store = Accounts(home, base / "support")
        self.a = login("first")
        self.b = login("second")
        self.aid = profile(self.a)["id"]
        self.bid = profile(self.b)["id"]
        self.put(self.b)
        self.put(self.a)

    def put(self, auth):
        write_json(self.store.auth, auth)
        with account_lock(self.store.root):
            return self.store.status()

    def prepare(self, target=True):
        return self.store.prepare(self.bid if target else None, self.aid)

    def test_compatible_library_no_secrets_in_status(self):
        self.assertNotEqual(self.aid, self.bid)
        result = self.store.status()
        self.assertEqual(len(result["accounts"]), 2)
        self.assertEqual(result["current"]["id"], self.aid)
        self.assertNotIn("fixture-1", json.dumps(result))
        self.assertNotIn("tokens", json.dumps(result))
        self.assertEqual(self.store.library.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.store.root.stat().st_mode & 0o777, 0o700)

    def test_switch_preserves_rotation_and_complete_target(self):
        job = self.prepare()
        rotated = login("first", 2)
        write_json(self.store.auth, rotated)
        self.store.install(job, lambda: None)
        self.assertEqual(self.store.rows()[self.aid]["auth"], rotated)
        self.assertEqual(read_json(self.store.auth), self.b)
        self.store.launched(job)
        self.assertIsNone(read_json(self.store.handoff))
        self.assertEqual(self.store.status()["current"]["id"], self.bid)

    def test_switch_refuses_changed_source(self):
        self.put(self.b)
        with self.assertRaises(PulseError):
            self.prepare()
        self.assertIsNone(read_json(self.store.handoff))

    def test_guard_and_concurrent_login_preserve_new_credentials(self):
        job = self.prepare()
        with self.assertRaises(PulseError):
            self.store.install(job, lambda: (_ for _ in ()).throw(PulseError("running")))
        self.assertEqual(read_json(self.store.auth), self.a)
        self.put(self.b)
        with self.assertRaises(PulseError):
            self.store.install(job, lambda: None)
        self.store.keep(job, self.bid)
        self.assertEqual(read_json(self.store.auth), self.b)
        self.assertIsNone(read_json(self.store.handoff))

    def test_recover_crash_between_credential_write_and_commit(self):
        job = self.prepare()
        def interrupt(path, value):
            if path == self.store.handoff and value.get("stage") == "committed":
                raise OSError("disk full")
            write_json(path, value)
        with patch("accounts.write_json", side_effect=interrupt), self.assertRaises(OSError):
            self.store.install(job, lambda: None)
        self.assertEqual(read_json(self.store.auth), self.b)
        saved = self.store.pending(job["operation"])
        self.assertEqual(saved["stage"], "installing")
        self.store.install(saved, lambda: None)
        self.store.launched(saved)
        self.assertEqual(self.store.status()["current"]["id"], self.bid)

    def test_manual_login_and_cancellation(self):
        job = self.prepare(False)
        self.store.cancel(job)
        self.assertEqual(read_json(self.store.auth), self.a)
        job = self.prepare(False)
        self.store.install(job, lambda: None)
        self.assertFalse(self.store.auth.exists())
        self.assertEqual(self.store.rows()[self.aid]["auth"], self.a)
        self.store.launched(job)
        self.assertIsNone(self.store.status()["current"])
        self.assertEqual(len(self.put(login("third"))["accounts"]), 3)

    def test_keychain_api_key_and_partial_login_preserve_library(self):
        original = read_json(self.store.library)
        for contents in (b'{"auth_mode":"apikey","OPENAI_API_KEY":"test"}', b'{', b'null'):
            self.store.auth.write_bytes(contents)
            status = self.store.status()
            self.assertIsNone(status["current"])
            self.assertTrue(status["issue"])
            with self.assertRaises(PulseError):
                self.store.prepare(self.bid, None)
        write_json(self.store.auth, self.a)
        (self.store.home / "config.toml").write_text('cli_auth_credentials_store = "keyring"')
        self.assertTrue(self.store.status()["issue"])
        with self.assertRaises(PulseError):
            self.prepare()
        self.assertEqual(read_json(self.store.library), original)

    def test_switch_restriction_preserves_read_only_quota(self):
        (self.store.home / "config.toml").write_text('forced_chatgpt_workspace_id = "shared"')
        state = self.store.status()
        self.assertEqual(state["current"]["id"], self.aid)
        self.assertTrue(state["issue"])
        with self.assertRaises(PulseError):
            self.prepare()
        with patch("quota.rpc_quota", return_value=[{"remaining": 12}]):
            self.assertEqual(quota.query(self.store, self.aid, Event())["windows"][0]["remaining"], 12)

    def test_damaged_library_preserves_login_and_display_identity(self):
        self.store.library.write_bytes(b"{")
        state = self.store.status()
        self.assertTrue(state["issue"])
        self.assertEqual(state["current"]["id"], self.aid)
        self.assertEqual(self.store.library.read_bytes(), b"{")

    def test_stale_journal_cannot_cancel_new_job(self):
        first = self.prepare()
        self.store.cancel(first)
        second = self.prepare(False)
        with self.assertRaises(PulseError):
            self.store.pending(first["operation"])
        self.assertEqual(read_json(self.store.handoff)["operation"], second["operation"])

    def test_switch_entry_point_stops_before_install_recovers_launch_failure(self):
        events = []
        app, exe = Path("/fake/Codex.app"), Path("/fake/Codex.app/Contents/MacOS/Codex")
        def stopped(pids):
            self.assertEqual(read_json(self.store.auth), self.a)
            events.append("exit")
        def launch(args, **kwargs):
            self.assertEqual(read_json(self.store.auth), self.b)
            events.append("open")
            if len(events) == 2:
                raise OSError("fixture launch error")
        with patch("worker.desktop", return_value=(app, exe)), patch("processes.stop", side_effect=stopped), \
                patch("processes.snapshot", return_value={}), patch("subprocess.run", side_effect=launch):
            with self.assertRaises(PulseError):
                worker.handle(self.store, {"action":"switch", "app":str(app), "pids":[],
                                          "target":self.bid, "current":self.aid}, Event())
            job = read_json(self.store.handoff)
            self.assertEqual(job["stage"], "committed")
            worker.handle(self.store, {"action":"resume", "operation":job["operation"], "app":str(app)}, Event())
        self.assertEqual(events, ["exit", "open", "open"])
        self.assertIsNone(read_json(self.store.handoff))

    def test_quota_cannot_cross_accounts(self):
        def late(*_):
            self.put(self.b)
            return [{"minutes":10080,"remaining":27,"reset":123}]
        with patch("quota.rpc_quota", side_effect=late), self.assertRaises(PulseError):
            quota.query(self.store, self.aid, Event())

    def test_explicit_windows_and_valid_zero(self):
        result = quota.windows({"primary":{"usedPercent":100, "windowDurationMins":10080},
                                "secondary":{"usedPercent":0}})
        self.assertEqual([w["remaining"] for w in result], [0, 100])
        self.assertIsNone(result[1]["minutes"])
        self.assertEqual(quota.windows({"primary":{"usedPercent":False}}), [])
        self.assertEqual(quota.windows({"primary_window":{"used_percent":5, "limit_window_seconds":300 * 60}}, direct=True)[0]["minutes"], 300)

    def test_process_selection_excludes_other_users_and_unrelated_apps(self):
        uid = os.getuid()
        rows = {
            100: processes.Process(100, 1, uid, "start", "/bin/codex"),
            101: processes.Process(101, 100, uid, "start", "/bin/child"),
            102: processes.Process(102, 100, uid + 1, "start", "/bin/child"),
            103: processes.Process(103, 1, uid, "start", "/bin/editor"),
        }
        self.assertEqual(processes.descendants(rows, processes.roots(rows)), {100, 101})


if __name__ == "__main__":
    unittest.main()
