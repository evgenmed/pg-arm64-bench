#!/usr/bin/env python3
"""CAX11 -> CAX21. Read MIGRATION.md before use. Linux, Python 3.10+."""
import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import statistics
import subprocess
import sys
import time
import urllib.request
import urllib.error

HERE = Path(__file__).resolve().parent
PG = "/var/lib/postgresql/16/main"
UNIT = "postgresql@16-main"
SSH = ["ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
       "-oUpdateHostKeys=no", "-oConnectTimeout=8", "-oServerAliveInterval=15",
       "-oServerAliveCountMax=3", "-oForwardAgent=no"]


def notify(message):
    """Optional, best effort. Never print Telegram URLs, responses or secrets."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not (token or chat):
        return False
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not chat:
        print("Telegram: check TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID", file=sys.stderr)
        return False
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=json.dumps({"chat_id": chat, "text": message}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as response:
            if json.load(response).get("ok") is True:
                return True
    except Exception:
        # Even the exception text may contain the bot token.
        pass
    print("Telegram: delivery failed", file=sys.stderr)
    return False


class BenchmarkFailed(RuntimeError):
    pass


def check(ok, why):
    if not ok:
        raise RuntimeError(why)


class TemporaryReadError(RuntimeError):
    pass


def api(path, body=None):
    request = urllib.request.Request(
        "https://api.hetzner.cloud/v1/" + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + os.environ["HCLOUD_TOKEN"],
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as e:
        if body is None and (e.code == 429 or 500 <= e.code < 600):
            raise TemporaryReadError(f"{path}: HTTP {e.code}") from e
        raise RuntimeError(f"{path}: HTTP {e.code}: {e.read(600)!r}") from e


def wait(fn, seconds=300):
    end = time.monotonic() + seconds
    while not fn():
        check(time.monotonic() < end, "timeout; inspect actual state before retry")
        time.sleep(3)


def action(path, body=None):
    a = api(path, body or {})["action"]
    print(path, "action", a["id"], flush=True)

    await_action(a)


def await_action(a):
    def done():
        result = api(f"actions/{a['id']}")["action"]
        check(result["status"] != "error", result.get("error"))
        return result["status"] == "success"
    wait(done, 900)


def server(i):
    return api(f"servers/{i}")["server"]


def primary(i):
    return api(f"primary_ips/{i}")["primary_ip"]


def address(s):
    return str(ipaddress.IPv4Address(s["public_net"]["ipv4"]["ip"]))


def ssh(host, script, timeout=180):
    alias, ip = host
    return subprocess.run(SSH + ["-oHostKeyAlias=" + alias, "root@" + ip, "bash -se"],
                          input="set -o pipefail\n" + script + "\n", text=True,
                          env={k:v for k,v in os.environ.items() if k not in ("HCLOUD_TOKEN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")},
                          stdout=subprocess.PIPE, check=True, timeout=timeout).stdout.strip()


def persist(file, state, phase):
    state["phase"] = phase
    tmp = file.with_suffix(".tmp")
    with tmp.open("w") as out:
        json.dump(state, out, indent=2)
        out.flush()
        os.fsync(out.fileno())
    os.replace(tmp, file)
    print(phase, flush=True)


def inspect(host):
    return ssh(host, f"""test "$(uname -m)" = aarch64
test "$(realpath {PG})" = {PG}
test -z "$(find {PG} -type l -print -quit)"
test "$(pg_lsclusters -h | wc -l)" -eq 1
systemctl is-active --quiet {UNIT}
command -v rsync >/dev/null
test "$(runuser -u postgres -- psql -XAtw -p 5432 -d postgres -c 'show data_directory')" = {PG}
test "$(runuser -u postgres -- psql -XAtw -p 5432 -d postgres -c 'select pg_is_in_recovery()')" = f
cat {PG}/PG_VERSION
/usr/lib/postgresql/16/bin/postgres --version
id -u postgres
id -g postgres
python3 --version
sha256sum /etc/postgresql/16/main/{{postgresql.conf,pg_hba.conf,pg_ident.conf}}
""")


def sample(host):
    probe = (HERE / "cpu_probe.py").read_text()
    line = ssh(host, """d=$(mktemp -d)
trap 'rm -f "$d/test" "$d/test.stat"; rmdir "$d"' EXIT
chown postgres "$d"
runuser -u postgres -- env PGDATABASE=probe_test PGPORT=5432 nice -n 19 python3 - "$d/test" <<'END_PROBE'
""" + probe + "\nEND_PROBE")
    print(host[0], line, flush=True)
    m = dict(x.split("=", 1) for x in line.split() if "=" in x)
    check(m["sql_ram"] == "1" and m["nice"] == "19" and m["sql_rows"] == "30000",
          "invalid benchmark")
    return {k: float(m[k]) for k in ("pipe_us_med", "loop_ms", "sql_ms")}


def bench(src, dst, label):
    a, b = [], []
    for i in range(7):
        for h, values in ([(src, a), (dst, b)] if i % 2 == 0 else [(dst, b), (src, a)]):
            values.append(sample(h))
    lines, failed = [], []
    for k, title in [("pipe_us_med", "Ping-pong, мкс"), ("loop_ms", "Цикл, мс"),
                     ("sql_ms", "SQL, мс")]:
        old, new = [statistics.median(row[k] for row in group) for group in (a, b)]
        print(k, old, new, flush=True)
        ok = 0 < new <= old * (1.5 if k == "pipe_us_med" else 1.1)
        if not ok:
            failed.append(k)
        change = f" ({(new/old-1)*100:+.1f}%)" if old else ""
        lines.append(f"{title}  {old:g} → {new:g}{change}" + ("" if ok else " ❌"))
    result = ("❌ Тест не пройден. Подготовка остановлена. ВМ остаётся платной."
              if failed else "✅ Тест пройден. Далее – предварительная синхронизация.")
    notify("\n".join([label, result, "Медианы 7 замеров, CAX11 → CAX21", *lines]))
    if failed:
        raise BenchmarkFailed("benchmark failed: " + ", ".join(failed))


def sync(src, dst, stage, final=False):
    # Only the newly created staging directory is ever a deletion target.
    check(re.fullmatch(re.escape(PG) + r"[.]incoming-[0-9]+", stage), "bad path")
    transport = shlex.join(SSH + ["-oHostKeyAlias=cax-new", "-oIdentitiesOnly=yes",
                                  "-i", "/root/.ssh/cax-transfer"])
    base = (f"rsync -aH --numeric-ids --delete --timeout=120 -e {shlex.quote(transport)} "
            f"{PG}/ root@{dst[1]}:{stage}/")
    start = time.monotonic()
    if final:
        cmd = base.replace("rsync ", "rsync --checksum ")
        ssh(src, cmd, 14400)
        diff = ssh(src, cmd.replace("rsync ", "rsync -ni "), 14400)
        check(not diff, "final rsync still differs")
    else:
        ssh(src, base + " || test $? = 24", 14400)
    print("sync seconds", round(time.monotonic() - start, 1), flush=True)


def operator_id():
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    check(re.fullmatch(r"[1-9][0-9]*", chat) and
          re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", os.getenv("TELEGRAM_BOT_TOKEN", "").strip()),
          "Telegram control requires a bot token and a positive private chat ID")
    return int(chat)


def telegram(method, **payload):
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    try:
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/{method}",
            data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=payload.get("timeout", 0) + 8) as response:
            result = json.load(response)
        if result.get("ok") is True:
            return result["result"]
    except Exception:
        pass  # Telegram URLs include a secret. Never rethrow the raw exception.
    raise RuntimeError("Telegram failed: " + method)


def best_effort(method, **kwargs):
    try:
        telegram(method, **kwargs)
    except RuntimeError:
        print("Telegram failed:", method, file=sys.stderr)


def decision(args, file, st, config):
    """Called under the migration lock. Each prompt is valid only in this process."""
    uid = operator_id()
    check(st.get("phase") == "ready", "expected ready")
    old, new = int(config["source"]), st["target"]
    end = st["at"] + 3600
    deadline = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(end))
    label = f"CAX11 #{old} → CAX21 #{new}"
    offset = 0
    for final in (False, True):
        check(st["at"] <= time.time() < end, "approval expired")
        nonce = secrets.token_hex(16)
        yes, no = "yes:" + nonce, "no:" + nonce
        title = "⚠️ Остановить сайт и перенести Primary IPv4?" if final else "✅ Предварительная копия готова."
        button = "Подтвердить переключение" if final else "Перейти к подтверждению"
        text = (f"{label}\n{title}\nДо {deadline}. Будет простой на время синхронизации "
                "и перезапуска. Отмена оставит обе ВМ платными.")
        msg = telegram("sendMessage", chat_id=uid, text=text, reply_markup={"inline_keyboard": [
            [{"text": button, "callback_data": yes}],
            [{"text": "Отменить переключение", "callback_data": no}]]})
        mid = msg["message_id"]
        try:
            while True:
                left = end - time.time()
                check(0 < left <= 3600, "approval expired")
                updates = telegram("getUpdates", offset=offset, timeout=min(20, int(left)),
                                   allowed_updates=["callback_query"])
                accepted = False
                for update in updates:
                    offset = update["update_id"] + 1
                    cb = update.get("callback_query")
                    if not cb:
                        continue
                    message = cb.get("message", {})
                    chat = message.get("chat", {})
                    valid = (cb.get("from", {}).get("id") == uid and chat.get("id") == uid
                             and chat.get("type") == "private" and message.get("message_id") == mid
                             and cb.get("data") in (yes, no) and st["at"] <= time.time() < end)
                    if not valid:
                        best_effort("answerCallbackQuery", callback_query_id=cb["id"],
                                    text="Кнопка недействительна.")
                        continue
                    cancel = cb["data"] == no
                    if cancel:
                        persist(file, st, "cancelled")
                    best_effort("answerCallbackQuery", callback_query_id=cb["id"],
                                text="Отменено" if cancel else "Принято")
                    if cancel:
                        notify(f"{label}. Переключение отменено. Обе ВМ сохранены и оплачиваются.")
                        return
                    accepted = True
                    break
                if accepted:
                    break
        finally:
            best_effort("editMessageReplyMarkup", chat_id=uid, message_id=mid,
                        reply_markup={"inline_keyboard": []})
    check(json.loads(file.read_text()) == st, "state changed")
    try:
        main(argparse.Namespace(step="cutover", config=args.config, confirm=f"MOVE-{old}-{new}"),
             file, approved=config)
    except Exception:
        notify(f"⚠️ {label}. Ошибка переключения. Проверьте status, владельца IP и обе БД. "
               "Не запускайте старую ВМ без проверки.")
        raise
    notify(f"✅ {label}. Локальная проверка прошла. Проверьте сайт снаружи и данные PostgreSQL.")


def watch(args, file, config):
    old = int(config["source"])
    check(args.confirm == f"WATCH-{old}", "paid creation and staging require --confirm WATCH-ID")
    check(not file.exists(), "existing migration; inspect status")
    location = None
    while True:
        check(json.loads(Path(args.config).read_text()) == config, "config changed")
        try:
            current = server(old)
            loc = current["location"]["name"]
            check(current["server_type"]["name"] == "cax11" and current["status"] == "running"
                  and loc == (location or loc), "source changed or offline")
            location = loc
            result = api("server_types?name=cax21")["server_types"]
            target, = [t for t in result if t["name"] == "cax21"]
            if any(x["name"] == loc and x["available"] is True for x in target["locations"]):
                notify(f"🟢 CAX21 доступна в {loc} для CAX11 #{old}. "
                       "Запускаю создание. Ресурсы ещё не зарезервированы.")
                break
            reason = f"CAX21 unavailable in {loc}"
        except (TemporaryReadError, urllib.error.URLError, TimeoutError) as exc:
            reason = f"temporary read failure: {exc}"
        print(time.strftime("%Y-%m-%d %H:%M:%S"), reason, "retry in 300s", flush=True)
        time.sleep(300)

    # Use the same locked state and approved configuration. Never retry a POST.
    main(argparse.Namespace(step="create", config=args.config, confirm=f"CREATE-{old}"),
         file, approved=config, available_location=location)
    st = json.loads(file.read_text())
    new = st["target"]
    if st.get("creation_action"):
        await_action({"id": st["creation_action"]})

    def ready():
        d = server(new)
        if d["status"] != "running" or not d["public_net"].get("ipv4"):
            return False
        if not any(f["id"] == int(config["firewall"]) and f["status"] == "applied"
                   for f in d["public_net"]["firewalls"]):
            return False
        try:
            ssh(("cax-new", address(d)),
                "if command -v cloud-init >/dev/null; then cloud-init status --wait; fi\n"
                f"systemctl is-active --quiet {UNIT}", 30)
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return False

    wait(ready, 900)
    main(argparse.Namespace(step="prepare", config=args.config, confirm=None,
                            telegram_control=getattr(args, "telegram_control", False)),
         file, approved=config)


def main(args, file, approved=None, available_location=None):
    c = json.loads(Path(args.config).read_text())
    check(approved is None or approved == c, "config changed")
    old, snap, fw, key = [int(c[k]) for k in ("source", "snapshot", "firewall", "ssh_key")]
    apps = c["services"]
    check(isinstance(apps, list) and apps and all(
        re.fullmatch(r"[a-zA-Z0-9_@.-]+[.]service", s) and not s.startswith(("-", "postgres"))
        for s in apps), "specify application systemd services")
    units = shlex.join(apps)
    path = c["health"]
    check(re.fullmatch(r"/[a-zA-Z0-9_./-]*", path), "bad health path")
    st = json.loads(file.read_text()) if file.exists() else {}
    if st:
        check(st["config"] == c, "config changed")
    def save(phase):
        persist(file, st, phase)
    control = getattr(args, "telegram_control", False)
    if control or args.step == "telegram-wait":
        check(args.step in ("watch", "prepare", "telegram-wait"), "unexpected control flag")
        operator_id()
        check(not telegram("getWebhookInfo").get("url"), "use a dedicated bot without webhook")
    if args.step == "telegram-wait":
        return decision(args, file, st, c)
    if args.step == "watch":
        return watch(args, file, c)
    if args.step == "status":
        print(st.get("phase", "new"))
        for i in [old, st.get("target")]:
            if i:
                obj = server(i)
                print(i, obj["status"], obj["server_type"]["name"], obj["public_net"]["ipv4"])
        return
    s = server(old)
    loc = s["location"]["name"]
    ip = s["public_net"]["ipv4"]["id"]
    src = ("cax-old", address(s))
    check(s["status"] == "running" and s["server_type"]["name"] == "cax11"
          and not s["volumes"] and primary(ip)["assignee_id"] == old,
          "expected running CAX11 with local storage and Primary IPv4")
    if args.step in ("plan", "create"):
        check(not st, "state already exists")
        img = api(f"images/{snap}")["image"]
        check(img["type"] == "snapshot" and img["architecture"] == "arm"
              and img["status"] == "available", "need prepared ARM snapshot")
        if available_location is not None:
            check(loc == available_location, "source moved")
        else:
            types = api("server_types?name=cax21")["server_types"]
            t, = [x for x in types if x["name"] == "cax21"]
            check(any(x["name"] == loc and x["available"] for x in t["locations"]),
                  "CAX21 unavailable in " + loc)
        print("source", old, loc, src[1], "snapshot", snap, "firewall", fw)
        if args.step == "plan":
            return
        check(args.confirm == f"CREATE-{old}", "paid creation requires confirmation")
        st.update(config=c, ip=ip, source_ip=src[1], location=loc)
        save("creating")
        created = api("servers", dict(name=f"cax-test-{old}", server_type="cax21",
            image=snap, location=loc, ssh_keys=[key], firewalls=[{"firewall": fw}],
            public_net={"enable_ipv4": True, "enable_ipv6": False},
            start_after_create=True))
        st["target"] = created["server"]["id"]
        st["creation_action"] = (created.get("action") or {}).get("id")
        save("created")
        print("target", st["target"], "verify cloud actions, firewall and SSH keys")
        return
    new = st["target"]
    d = server(new)
    temp = d["public_net"]["ipv4"]["id"]
    dst = ("cax-new", address(d))
    check(old != new and st["ip"] == ip and st["source_ip"] == src[1]
          and d["location"]["name"] == loc == st["location"]
          and d["server_type"]["name"] == "cax21" and d["status"] == "running"
          and d["image"]["id"] == snap and not d["volumes"] and temp != ip
          and primary(temp)["assignee_id"] == new
          and any(f["id"] == fw and f["status"] == "applied" for f in d["public_net"]["firewalls"]),
          "unexpected target or IP")
    stage = PG + ".incoming-" + str(new)
    backup = PG + ".probe-" + str(new)
    if args.step == "prepare":
        check(st["phase"] == "created", "wrong phase")
    else:
        check(st["phase"] == "ready" and st["temp"] == temp and st["dst"] == dst[1]
              and 0 <= time.time() - st["at"] < 3600
              and args.confirm == f"MOVE-{old}-{new}", "not ready, expired or missing confirmation")
    check(inspect(src) == inspect(dst), "different PG config, UID, version or Python")
    ssh(dst, f"""for u in {units}; do
  test "$(systemctl is-enabled "$u" || true)" = masked
  test "$(systemctl is-active "$u" || true)" = inactive
done
test ! -e {backup}
test "$(cat /etc/postgresql/16/main/start.conf | grep -v '^#' | xargs)" = auto
""")
    ssh(src, f"for u in {units}; do systemctl is-active --quiet \"$u\"; done")
    ident = ssh(src, "runuser -u postgres -- psql -XAtw -p 5432 -d postgres -c 'select system_identifier from pg_control_system()'")
    check(ident.isdigit(), "invalid system identifier")
    if args.step == "prepare":
        st["system_id"] = ident
        bench(src, dst, f"Hetzner #{old} → #{new}")
        st.update(temp=temp, dst=dst[1])
        save("staging")
        ssh(dst, f"mkdir -m700 {stage}")
        sync(src, dst, stage)
        st["at"] = time.time()
        save("ready")
        if control:
            return decision(args, file, st, c)
        deadline = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(st["at"] + 3600))
        notify(f"✅ CAX11 #{old} → CAX21 #{new}. Предварительная копия готова. "
               f"Рабочий сервер и IP не переключены. Запустите cutover вручную до {deadline}.")
        return
    check(st["system_id"] == ident, "source cluster changed")
    ssh(dst, f"test -d {stage} && test ! -L {stage}")
    sync(src, dst, stage)
    ssh(dst, f"systemctl stop {UNIT}\ntest ! -e {PG}/postmaster.pid")
    ssh(src, f"test -z \"$(find {PG} -type l -print -quit)\"")
    check(primary(ip)["assignee_id"] == old and primary(temp)["assignee_id"] == new,
          "IP assignment changed")
    save("stopping-source")
    ssh(src, f"""systemctl stop {units}\nsystemctl stop {UNIT}\ntest ! -e {PG}/postmaster.pid\ntest -z "$(find {PG} -type l -print -quit)" """)
    save("final-sync")
    sync(src, dst, stage, True)
    ssh(dst, f"""test ! -e {PG}/postmaster.pid
test ! -e {stage}/postmaster.pid
LC_ALL=C /usr/lib/postgresql/16/bin/pg_controldata {stage} | grep -Eq '^Database cluster state: +shut down$'
mv -T {PG} {backup}
mv -T {stage} {PG}
sync""")
    check(ssh(src, f"test ! -e {PG}/postmaster.pid && echo stopped") == "stopped",
          "source restarted")
    for i in (old, new):
        save(f"shutdown-{i}")
        action(f"servers/{i}/actions/shutdown")
        wait(lambda: server(i)["status"] == "off")
    for i, owner in ((temp, new), (ip, old)):
        check(primary(i)["assignee_id"] == owner, "IP owner changed")
        save(f"unassign-{i}")
        action(f"primary_ips/{i}/actions/unassign")
    save("assigning")
    action(f"primary_ips/{ip}/actions/assign", {"assignee_id": new, "assignee_type": "server"})
    check(primary(ip)["assignee_id"] == new and server(old)["status"] == "off", "ownership")
    save("booting")
    action(f"servers/{new}/actions/poweron")
    live = ("cax-new", src[1])
    def online():
        try:
            ssh(live, "true", 15)
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return False
    wait(online)
    save("checking-db")
    ssh(live, f"""systemctl start {UNIT}
test "$(runuser -u postgres -- psql -XAtw -p 5432 -d postgres -c 'select pg_is_in_recovery()')" = f""")
    check(ssh(live, "runuser -u postgres -- psql -XAtw -p 5432 -d postgres -c 'select system_identifier from pg_control_system()'") == ident,
          "wrong cluster after boot")
    check(server(old)["status"] == "off", "source may have restarted")
    save("starting-app")
    ssh(live, f"systemctl unmask {units}\nsystemctl enable --now {units}")
    ssh(live, f"""for i in {{1..20}}; do
  if test "$(curl -sS -o /dev/null -w '%{{http_code}}' --max-time 5 http://127.0.0.1{path})" = 200; then exit 0; fi
  sleep 2
done
exit 1""")
    save("local-health-ok")


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("step", choices=["telegram-wait", "telegram-test", "watch", "plan", "create", "prepare", "cutover", "status"])
    p.add_argument("--config", default="migration.json")
    p.add_argument("--confirm")
    p.add_argument("--telegram-control", action="store_true",
                   help="allow two-step private chat approval after watch or prepare")
    args = p.parse_args()
    if args.step == "telegram-test":
        if not notify("🔔 Hetzner CAX11 → CAX21. Проверка уведомлений. Миграция не запущена."):
            sys.exit("Check Telegram settings and connectivity.")
        sys.exit(0)
    file = Path(args.config).resolve().with_suffix(".state")
    with file.with_suffix(".lock").open("a") as lock:
        try:
            if args.step != "status":
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                main(args, file)
            except BenchmarkFailed:
                raise
            except Exception:
                if args.step in ("watch", "prepare", "telegram-wait") and not (
                        file.exists() and json.loads(file.read_text()).get("phase") not in
                        ("creating", "created", "staging", "ready")):
                    notify(f"⚠️ Ошибка на этапе {args.step}. Проверьте журнал, status "
                           "и Hetzner Console. Созданная ВМ может оставаться платной.")
                raise
        except Exception as exc:
            sys.exit(f"STOP: {exc}. Inspect status and MIGRATION.md before recovery.")
