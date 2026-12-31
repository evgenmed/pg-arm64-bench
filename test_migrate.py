"""Offline contract simulations only. No network or privileged commands."""
import json
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import migrate as m


class Migration(unittest.TestCase):
    def setUp(self):
        env = patch.dict(m.os.environ, TELEGRAM_BOT_TOKEN="", TELEGRAM_CHAT_ID="")
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.file = Path(tmp.name) / "mig.state"
        self.config = self.file.with_suffix(".json")
        self.config.write_text(json.dumps(dict(source=1, snapshot=5, ssh_key=6,
                                                firewall=7, services=["web.service"], health="/ready")))
        self.posts = []
        self.owners = {11: 1, 12: 2}
        self.power = {1: "running", 2: "running"}
        self.slow = self.diff = self.error = False
        for name, fn in [("api", self.api), ("ssh", self.shell)]:
            p = patch.object(m, name, fn)
            p.start()
            self.addCleanup(p.stop)

    def step(self, step, confirm=None):
        m.main(SimpleNamespace(step=step, config=str(self.config), confirm=confirm), self.file)

    def api(self, path, body=None):
        if path.startswith("images/"):
            return {"image": dict(type="snapshot", architecture="arm", status="available")}
        if path.startswith("server_types?"):
            return {"server_types": [dict(name="cax21", locations=[dict(name="hel1", available=True)])]}
        if body is not None:
            self.posts.append(path)
            if path == "servers":
                return {"server": {"id": 2}}
            kind, i, _, op = path.split("/")
            if kind == "servers":
                self.power[int(i)] = {"shutdown": "off", "poweron": "running"}[op]
            else:
                self.owners[int(i)] = body.get("assignee_id")
            return {"action": {"id": 99}}
        kind, i = path.split("/")
        i = int(i)
        if kind == "actions":
            return {"action": {"status": "error" if self.error else "success"}}
        if kind == "primary_ips":
            return {"primary_ip": {"assignee_id": self.owners[i]}}
        net = dict(ipv4=dict(id=10+i, ip=f"192.0.2.{i}"), firewalls=[dict(id=7, status="applied")])
        return {"server": dict(location=dict(name="hel1"), volumes=[], image=dict(id=5),
                               server_type=dict(name=f"cax{i}1"), public_net=net, status=self.power[i])}

    def shell(self, host, cmd, timeout=180):
        subprocess.run(["bash", "-n"], input=cmd, text=True, check=True)
        if "echo stopped" in cmd:
            return "stopped"
        if "pg_control_system" in cmd:
            return "12345"
        if "END_PROBE" in cmd:
            ms = 20 if self.slow and host[0] == "cax-new" else 10
            return f"sql_ms={ms} pipe_us_med=15 loop_ms=200 sql_ram=1 nice=19 sql_rows=30000"
        if "rsync -ni" in cmd and self.diff:
            return "different"
        return ""

    def ready(self):
        self.step("create", "CREATE-1")
        self.step("prepare")

    def test_success(self):
        self.step("plan")
        self.assertFalse(self.posts)
        self.ready()
        self.step("cutover", "MOVE-1-2")
        self.assertEqual(self.owners, {11: 2, 12: None})
        self.assertEqual(self.power, {1: "off", 2: "running"})
        self.assertEqual(json.loads(self.file.read_text())["phase"], "local-health-ok")

    def test_slow(self):
        self.slow = True
        with self.assertRaisesRegex(RuntimeError, "benchmark failed"):
            self.ready()
        self.assertEqual(self.posts, ["servers"])

    def test_bad_confirmation(self):
        self.ready()
        with self.assertRaises(RuntimeError):
            self.step("cutover")
        self.assertEqual(self.posts, ["servers"])

    def test_diff_blocks_transfer(self):
        self.ready()
        self.diff = True
        with self.assertRaisesRegex(RuntimeError, "still differs"):
            self.step("cutover", "MOVE-1-2")
        self.assertEqual(self.posts, ["servers"])

    def test_action_error(self):
        self.ready()
        self.error = True
        with self.assertRaises(RuntimeError):
            self.step("cutover", "MOVE-1-2")
        self.assertEqual(self.posts[-1], "servers/1/actions/shutdown")
        self.assertEqual(self.owners[11], 1)

    def test_watch_only_local_capacity_and_transient_error(self):
        results = iter([m.TemporaryReadError("HTTP 503"), False, True])

        def availability(path, body=None):
            if path.startswith("server_types?"):
                value = next(results)
                if isinstance(value, Exception):
                    raise value
                return {"server_types": [dict(name="cax21", locations=[
                    dict(name="fsn1", available=True), dict(name="hel1", available=value)])]}
            return self.api(path, body)

        with patch.object(m, "api", availability), patch.object(m.time, "sleep") as delay:
            self.step("watch", "WATCH-1")
        self.assertEqual([c.args for c in delay.call_args_list], [(300,), (300,)])
        self.assertEqual(json.loads(self.file.read_text())["phase"], "ready")
        self.assertEqual(self.posts, ["servers"])
        self.assertEqual(self.owners, {11: 1, 12: 2})
        with self.assertRaisesRegex(RuntimeError, "existing migration"):
            self.step("watch", "WATCH-1")
        self.assertEqual(self.posts, ["servers"])

    def test_watch_requires_consent(self):
        with self.assertRaisesRegex(RuntimeError, "WATCH-"):
            self.step("watch")
        self.assertFalse(self.posts)

    def test_watch_no_retry_on_uncertain_creation(self):
        def timeout(path, body=None):
            if path == "servers":
                self.posts.append(path)
                raise TimeoutError("lost response")
            return self.api(path, body)
        with patch.object(m, "api", timeout):
            with self.assertRaises(TimeoutError):
                self.step("watch", "WATCH-1")
            with self.assertRaisesRegex(RuntimeError, "existing migration"):
                self.step("watch", "WATCH-1")
        self.assertEqual(self.posts, ["servers"])
        self.assertEqual(json.loads(self.file.read_text())["phase"], "creating")

    def test_watch_waits_for_boot(self):
        attempts = []
        def boot(host, cmd, timeout=180):
            if "cloud-init status" in cmd:
                attempts.append(host)
                if len(attempts) == 1:
                    raise subprocess.CalledProcessError(255, "ssh")
            return self.shell(host, cmd, timeout)
        with patch.object(m, "ssh", boot), patch.object(m.time, "sleep") as delay:
            self.step("watch", "WATCH-1")
        self.assertEqual(len(attempts), 2)
        delay.assert_called_once_with(3)
        self.assertEqual(self.posts, ["servers"])

    def test_notifications_in_order(self):
        with patch.object(m, "notify") as send:
            self.step("watch", "WATCH-1")
        messages = [call.args[0] for call in send.call_args_list]
        self.assertEqual(len(messages), 3)
        self.assertIn("hel1", messages[0])
        for value in ("Ping-pong", "Цикл", "SQL", "Тест пройден"):
            self.assertIn(value, messages[1])
        self.assertIn("cutover", messages[2])
        self.assertIn("UTC", messages[2])

    def test_failed_bench_no_ready(self):
        self.slow = True
        with patch.object(m, "notify") as send, self.assertRaises(m.BenchmarkFailed):
            self.ready()
        send.assert_called_once()
        self.assertIn("Тест не пройден", send.call_args.args[0])
        self.assertIn("10 → 20 (+100.0%)", send.call_args.args[0])

    @patch.dict(m.os.environ, TELEGRAM_BOT_TOKEN="123:secret", TELEGRAM_CHAT_ID="-42")
    def test_telegram_timeout_is_nonfatal(self):
        import io
        with (patch.object(m.urllib.request, "urlopen", side_effect=TimeoutError("123:secret")),
              patch.object(m.sys, "stderr", new_callable=io.StringIO) as err):
            self.ready()
            self.assertNotIn("secret", err.getvalue())
            self.assertIn("delivery failed", err.getvalue())
        self.assertEqual(json.loads(self.file.read_text())["phase"], "ready")

    def test_telegram_request(self):
        import io
        with patch.object(m.urllib.request, "urlopen") as post:
            self.assertFalse(m.notify("disabled"))
            post.assert_not_called()
            post.return_value = io.BytesIO(b'{"ok":true}')
            with patch.dict(m.os.environ, TELEGRAM_BOT_TOKEN="123:test", TELEGRAM_CHAT_ID="42"):
                self.assertTrue(m.notify("Тест"))
            req = post.call_args.args[0]
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(json.loads(req.data), {"chat_id": "42", "text": "Тест"})


    def control(self, bot, step="telegram-wait", chat="42"):
        with (patch.dict(m.os.environ, TELEGRAM_BOT_TOKEN="123:test", TELEGRAM_CHAT_ID=chat),
              patch.object(m, "telegram", bot), patch.object(m, "notify")):
            m.main(SimpleNamespace(step=step, config=str(self.config), confirm="WATCH-1",
                                   telegram_control=True), self.file)

    def test_buttons_complete(self):
        bot = Buttons(["other", "old", "wrongchat", "yes", "replay", "yes"])
        self.control(bot, "watch")
        self.assertEqual(bot.rejected, 4)
        self.assertEqual(bot.removed, [1, 2])
        self.assertEqual(self.owners[11], 2)
        self.assertEqual(json.loads(self.file.read_text())["phase"], "local-health-ok")

    def test_cancel_before_confirmation(self):
        self.ready()
        self.control(Buttons(["no"]))
        self.assertEqual(json.loads(self.file.read_text())["phase"], "cancelled")
        self.assertEqual(self.posts, ["servers"])

    def test_cancel_final_blocks_manual_cutover(self):
        self.ready()
        self.control(Buttons(["yes", "no"]))
        with self.assertRaisesRegex(RuntimeError, "not ready"):
            self.step("cutover", "MOVE-1-2")
        self.assertEqual(self.posts, ["servers"])

    def test_expired_control(self):
        self.ready()
        with patch.object(m.time, "time", return_value=m.time.time()+3601):
            with self.assertRaisesRegex(RuntimeError, "expired"):
                self.control(Buttons([]))
        self.assertEqual(self.posts, ["servers"])

    def test_no_group_control(self):
        with self.assertRaisesRegex(RuntimeError, "private chat"):
            self.control(Buttons([]), "watch", "-42")
        self.assertEqual(self.posts, [])

    def test_failure_between_buttons(self):
        self.ready()
        with self.assertRaisesRegex(RuntimeError, "offline"):
            self.control(Buttons(["yes", "offline"]))
        self.assertEqual(json.loads(self.file.read_text())["phase"], "ready")
        self.assertEqual(self.posts, ["servers"])


class Buttons:
    def __init__(self, choices):
        self.choices = iter(choices)
        self.sent = []
        self.removed = []
        self.rejected = 0

    def __call__(self, method, **data):
        if method == "getWebhookInfo":
            return {"url": ""}
        if method == "sendMessage":
            self.sent.append(data["reply_markup"]["inline_keyboard"])
            return {"message_id": len(self.sent)}
        if method == "answerCallbackQuery":
            self.rejected += data["text"] == "Кнопка недействительна."
            return True
        if method == "editMessageReplyMarkup":
            self.removed.append(data["message_id"])
            return True
        if method != "getUpdates":
            raise AssertionError(method)
        choice = next(self.choices)
        if choice == "offline":
            raise RuntimeError("offline")
        button = self.sent[-1][int(choice == "no")][0]["callback_data"]
        cb = {"from": {"id": 41 if choice == "other" else 42}, "id": "q",
              "message": {"message_id": 0 if choice == "old" else len(self.sent),
                          "chat": {"type": "private", "id": 43 if choice == "wrongchat" else 42}},
              "data": self.sent[0][0][0]["callback_data"] if choice == "replay" else button}
        return [{"update_id": data["offset"], "callback_query": cb}]
