#!/usr/bin/env python3
"""Panel Tugas: multi-account task dashboard, dashboard-first.

Telegram is OPTIONAL: if TELEGRAM_BOT_TOKEN/ADMIN_IDS are empty or
placeholder, polling is skipped and only engine + web dashboard run.
Secrets ONLY from .env.
Password/TOTP/cookie messages are deleted right after reading and
never stored or logged; only the session JSON is kept.
"""
import json
import os
import re
import sys
import threading
import time

import requests

import dashboard
import engine as eng
import ig

HERE = os.path.dirname(os.path.abspath(__file__))


def load_env():
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


load_env()
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ADMIN_IDS = {int(x) for x in os.environ.get("ADMIN_IDS", "")
             .replace(" ", "").split(",") if x.isdigit()}
DATA_FILE = os.environ.get(
    "DATA_FILE", os.path.join(HERE, "data", "accounts.json"))
TG = f"https://api.telegram.org/bot{TOKEN}"
TELEGRAM_ON = bool(TOKEN) and "ISI_" not in TOKEN and bool(ADMIN_IDS)

store = eng.Store(DATA_FILE)
conversations = {}          # chat_id -> {step, data, ts}
conv_lock = threading.Lock()
CONV_TTL = 600              # secret conversation expires in 10 min
USERNAME_RE = re.compile(r"^[A-Za-z0-9._]{1,30}$")
OFFSET_FILE = os.path.join(os.path.dirname(DATA_FILE) or ".",
                           "telegram_offset.json")


def valid_username(u):
    return isinstance(u, str) and bool(USERNAME_RE.match(u)) \
        and not u.startswith(".") and not u.endswith(".") \
        and ".." not in u


def load_offset():
    try:
        return int(json.load(open(OFFSET_FILE)).get("offset") or 0)
    except Exception:
        return 0


def save_offset(offset):
    try:
        os.makedirs(os.path.dirname(OFFSET_FILE) or ".", exist_ok=True)
        tmp = OFFSET_FILE + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"offset": offset}, f)
        os.replace(tmp, OFFSET_FILE)
    except Exception:
        pass


def conv_set(chat_id, step, data):
    with conv_lock:
        conversations[chat_id] = {"step": step, "data": data,
                                  "ts": time.time()}


def conv_get(chat_id):
    """Live conversation or None; expired ones (with any secret
    already typed) are dropped."""
    with conv_lock:
        conv = conversations.get(chat_id)
        if conv and time.time() - conv.get("ts", 0) > CONV_TTL:
            conversations.pop(chat_id, None)
            if isinstance(conv.get("data"), dict):
                conv["data"].clear()
            return None
        return conv


def hapus_pesan(chat_id, msg_id):
    """Delete a secret message and CHECK the result."""
    out = tg("deleteMessage", chat_id=chat_id, message_id=msg_id)
    if not (isinstance(out, dict) and out.get("ok")):
        send(chat_id, "PERHATIAN: pesan rahasia tadi GAGAL kuhapus "
                      "otomatis. Hapus manual pesan itu sekarang ya.")
        return False
    return True


def tg(method, **params):
    try:
        r = requests.post(f"{TG}/{method}", json=params, timeout=35)
        return r.json()
    except Exception:
        return {}


def send(chat_id, text, reply_markup=None):
    params = {"chat_id": chat_id, "text": text[:4000]}
    if reply_markup:
        params["reply_markup"] = reply_markup
    return tg("sendMessage", **params)


def notify_admin(text):
    # Always: dashboard event list + log. Telegram only if configured.
    dashboard.record_event(text)
    print("[kejadian]", text.replace("\n", " | ")[:300], flush=True)
    if TELEGRAM_ON:
        for admin in ADMIN_IDS:
            send(admin, text)


engine = eng.Engine(store, notify_admin)

HELP = """Panel Tugas - perintah:
 /status - dashboard semua akun
 /laporan - laporan lengkap
 /akun - daftar akun + keadaan
 /tambah - tambah akun (username, password, TOTP, cookie)
 /cookie <username> - pasang/ganti cookie layanan
 /hapus <username> - hapus akun
 /jalan - jalankan bot
 /stop - hentikan bot
 /cek - paksa update balance/A/R
 /paralel <n> - jumlah akun jalan bareng
 /batas jam|hari|jeda <n> - batas tugas / jeda menit
 /laporan_jam <n> - laporan otomatis tiap n jam (0 = mati)
 /export - kirim file backup semua akun
 Dashboard web real-time: buka http://IP-VPS:18081 (isi DASHBOARD_PASSWORD di .env dulu)
 Kirim file backup ke bot ini buat import.
 /batal - batalkan proses tambah/cookie"""


def akun_text():
    if not store.accounts:
        return "Belum ada akun. /tambah buat mulai."
    lines = []
    for a in store.accounts:
        lines.append(f"{a['nama']} - {eng.account_state(a)}"
                     + (f" (layanan: {a['pr_username']})"
                        if a.get("pr_username") else ""))
    return "\n".join(lines)


def start_tambah(chat_id):
    conv_set(chat_id, "username", {})
    send(chat_id, "Kirim username IG-nya bro (tanpa @). /batal buat batal.")


def do_login(chat_id, data):
    a_lama = store.find(data["username"])
    guard = getattr(engine, "replace_guard", None)
    if a_lama is not None and guard is not None:
        try:
            with guard(data["username"]):
                _do_login_inner(chat_id, data)
        except TimeoutError as e:
            data["password"] = data["totp"] = ""
            send(chat_id, f"GAGAL {e}")
        return
    _do_login_inner(chat_id, data)


def _do_login_inner(chat_id, data):
    kurang = eng.proxy_blocked(store.settings)
    if kurang:
        data["password"] = data["totp"] = ""
        send(chat_id, "Login ditahan (fail-closed): Proxy NYALA "
             "tapi " + ", ".join(kurang)
             + ". Lengkapi proxy dulu.")
        return
    send(chat_id, f"Login {data['username']}... (bisa 1 menit, "
                  "nunggu kode TOTP segar)")
    a = store.find(data["username"])
    if a is None:
        a = eng.normalize_account({"nama": data["username"]})
        a["_rt"] = {"status": "antri", "target": "-", "info": "",
                    "jeda_sampai": 0, "macet_count": 0}
        store.accounts.append(a)
    out = ig.login_account(
        data["username"], data["password"], data["totp"], a,
        proxy=eng.proxy_url(store.settings, data["username"],
                            a.get("proxy_salt", 0)))
    data["password"] = data["totp"] = ""
    if not out.get("ok"):
        send(chat_id, "Login GAGAL: " + str(out.get("error"))[:300]
             + "\nCoba lagi /tambah. Jangan login beruntun cepat.")
        return
    a["settings"] = out.get("settings") or a["settings"]
    a["sessionid"] = out.get("sessionid") or a["sessionid"]
    a["ds_user_id"] = out.get("ds_user_id") or a["ds_user_id"]
    a["csrftoken"] = out.get("csrftoken") or a.get("csrftoken", "")
    a["auth_token"] = out.get("auth_token") or a.get("auth_token", "")
    a["mid"] = out.get("mid") or a.get("mid", "")
    a["sesi_mati"] = False
    store.save()
    if eng.account_state(a) == "LENGKAP":
        send(chat_id, f"Login OK, {a['nama']} sudah LENGKAP. /jalan")
        return
    conv_set(chat_id, "cookie", {"username": a["nama"]})
    send(chat_id, "Login OK. Sekarang tempel cookie layanan akun ini "
                  "(JSON dari cookie-editor, isinya door/token/kd). "
                  "Pesan cookie langsung kuhapus setelah dibaca.")


def do_cookie(chat_id, username, teks):
    a = store.find(username)
    if a is None:
        send(chat_id, f"Akun {username} tidak ada. /tambah dulu.")
        return
    hasil = engine.pasang_cookie(a, teks)
    send(chat_id, hasil + ("\nAkun LENGKAP, /jalan buat mulai."
                           if eng.account_state(a) == "LENGKAP" else ""))


def handle_text(chat_id, msg_id, text):
    text = (text or "").strip()
    conv = conv_get(chat_id)
    if conv and not text.startswith("/"):
        conv["ts"] = time.time()
        step, data = conv["step"], conv["data"]
        if step == "username":
            username = text.lstrip("@")
            if not valid_username(username):
                send(chat_id, "Username IG tidak valid (huruf/angka/"
                              "titik/_ saja). Kirim ulang, /batal "
                              "buat batal.")
                return
            data["username"] = username
            conv["step"] = "password"
            send(chat_id, "Kirim password IG-nya. Pesan password "
                          "langsung kuhapus, tidak disimpan.")
        elif step == "password":
            hapus_pesan(chat_id, msg_id)
            data["password"] = text
            conv["step"] = "totp"
            send(chat_id, "Kirim kunci TOTP 2FA-nya (kode rahasia "
                          "authenticator, bukan kode 6 digit). Kalau akun "
                          "tanpa 2FA, kirim tanda - . Pesan langsung "
                          "kuhapus, tidak disimpan.")
        elif step == "totp":
            hapus_pesan(chat_id, msg_id)
            data["totp"] = "" if text == "-" else text.replace(" ", "")
            with conv_lock:
                conversations.pop(chat_id, None)
            threading.Thread(target=do_login, args=(chat_id, data),
                             daemon=True).start()
        elif step == "cookie":
            hapus_pesan(chat_id, msg_id)
            username = data["username"]
            with conv_lock:
                conversations.pop(chat_id, None)
            threading.Thread(target=do_cookie,
                             args=(chat_id, username, text),
                             daemon=True).start()
        return

    parts = text.split()
    cmd = parts[0].lower().split("@")[0] if parts else ""
    arg = parts[1] if len(parts) > 1 else ""
    if cmd in ("/start", "/help"):
        send(chat_id, HELP)
    elif cmd == "/status":
        send(chat_id, engine.status_text())
    elif cmd == "/laporan":
        send(chat_id, engine.laporan_text())
    elif cmd == "/akun":
        send(chat_id, akun_text())
    elif cmd == "/tambah":
        start_tambah(chat_id)
    elif cmd == "/batal":
        with conv_lock:
            conversations.pop(chat_id, None)
        send(chat_id, "Batal.")
    elif cmd == "/cookie":
        if not arg:
            send(chat_id, "Pakai: /cookie <username>")
        elif store.find(arg) is None:
            send(chat_id, f"Akun {arg} tidak ada. /tambah dulu.")
        else:
            conv_set(chat_id, "cookie", {"username": arg})
            send(chat_id, f"Tempel cookie layanan buat {arg} "
                          "(JSON cookie-editor). Pesan langsung kuhapus.")
    elif cmd == "/hapus":
        if not arg or store.find(arg) is None:
            send(chat_id, "Pakai: /hapus <username> (akun harus ada)")
        else:
            send(chat_id, f"Hapus akun {arg} permanen?",
                 {"inline_keyboard": [[
                     {"text": "Ya, hapus", "callback_data": f"hapus:{arg}"},
                     {"text": "Batal", "callback_data": "batal"}]]})
    elif cmd == "/jalan":
        send(chat_id, engine.start())
    elif cmd == "/stop":
        send(chat_id, engine.stop())
    elif cmd == "/cek":
        send(chat_id, engine.cek())
    elif cmd == "/paralel":
        if arg.isdigit() and 1 <= int(arg) <= 50:
            store.settings["paralel"] = int(arg)
            store.save()
            send(chat_id, f"Paralel = {arg}. Berlaku penuh saat "
                          "/jalan berikutnya.")
        else:
            send(chat_id, "Pakai: /paralel <1-50>")
    elif cmd == "/batas":
        jenis = arg.lower()
        nilai = parts[2] if len(parts) > 2 else ""
        key = {"jam": "max_jam", "hari": "max_hari",
               "jeda": "jeda_menit"}.get(jenis)
        if key and nilai.isdigit() and int(nilai) >= 1:
            store.settings[key] = int(nilai)
            store.save()
            send(chat_id, f"Batas {jenis} = {nilai}.")
        else:
            send(chat_id, "Pakai: /batas jam 10 | /batas hari 240 | "
                          "/batas jeda 6")
    elif cmd == "/laporan_jam":
        if arg.isdigit() and 0 <= int(arg) <= 24:
            store.settings["laporan_jam"] = int(arg)
            store.save()
            send(chat_id, "Laporan otomatis mati." if arg == "0"
                 else f"Laporan otomatis tiap {arg} jam.")
        else:
            send(chat_id, "Pakai: /laporan_jam <0-24>")
    elif cmd == "/export":
        send(chat_id, "File backup isinya akses login SEMUA akun. "
                      "Jangan dikirim ke siapa pun.")
        try:
            requests.post(f"{TG}/sendDocument",
                          data={"chat_id": chat_id},
                          files={"document": (
                              "panel-tugas-backup.json",
                              engine.store.export_json().encode(),
                              "application/json")}, timeout=60)
        except Exception as e:
            send(chat_id, f"Export gagal: {e}")
    else:
        send(chat_id, "Perintah tidak dikenal. /help")


def handle_document(chat_id, doc):
    try:
        if int(doc.get("file_size") or 0) > 32 * 1024 * 1024:
            send(chat_id, "Import GAGAL: file terlalu besar (maks 32 MB).")
            return
        info = tg("getFile", file_id=doc["file_id"])
        path = info["result"]["file_path"]
        r = requests.get(
            f"https://api.telegram.org/file/bot{TOKEN}/{path}", timeout=60)
        if len(r.content) > 32 * 1024 * 1024:
            send(chat_id, "Import GAGAL: file terlalu besar (maks 32 MB).")
            return
        clean, names, err = dashboard.validate_import_text(r.text)
        if err:
            send(chat_id, f"Import GAGAL: {err}.")
            return
        for nama in names:      # stop worker akun yang diganti
            if store.find(nama) is not None:
                try:
                    engine.stop_account(nama)
                except Exception:
                    pass
        baru, ganti = store.import_json(clean)
        send(chat_id, f"Import OK: {baru} akun baru, {ganti} akun "
                      "diganti. /akun buat cek, /jalan buat mulai.")
    except Exception as e:
        send(chat_id, f"Import GAGAL: {e}")


def handle_callback(cb):
    chat_id = cb["message"]["chat"]["id"]
    data = cb.get("data") or ""
    tg("answerCallbackQuery", callback_query_id=cb["id"])
    if data.startswith("hapus:"):
        nama = data.split(":", 1)[1]
        a = store.find(nama)
        if a:
            # delete_account: mutex replace/delete/import +
            # stop worker + token, pesan bersih saat timeout.
            send(chat_id, engine.delete_account(nama))
    else:
        send(chat_id, "Batal.")


def laporan_loop():
    while True:
        jam = store.settings.get("laporan_jam", 1)
        time.sleep(max(60, jam * 3600) if jam else 300)
        if store.settings.get("laporan_jam", 1):
            notify_admin(engine.laporan_text())


def main():
    dashboard.TELEGRAM_ON = TELEGRAM_ON
    # no double-run lock
    lock_path = os.path.join(os.path.dirname(DATA_FILE) or ".", "bot.lock")
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    try:
        import fcntl
        lock_f = open(lock_path, "w")
        fcntl.flock(lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        print("Bot sudah jalan di proses lain, berhenti.")
        sys.exit(1)
    server = dashboard.start_from_env(engine)
    threading.Thread(target=laporan_loop, daemon=True).start()
    if store.settings.get("was_running"):
        notify_admin(engine.start())
    if not TELEGRAM_ON:
        print("Telegram OFF, mode dashboard saja. "
              "Kontrol semua lewat dashboard web.", flush=True)
        if server is None:
            print("DASHBOARD_PASSWORD juga belum diisi di .env, "
                  "tidak ada yang bisa dikontrol. Isi "
                  "DASHBOARD_PASSWORD=... lalu jalankan lagi.")
            sys.exit(1)
        notify_admin("Panel Tugas nyala (mode dashboard saja).")
        while True:
            time.sleep(3600)
    me = tg("getMe")
    print("Bot jalan:", (me.get("result") or {}).get("username"))
    notify_admin("Panel Tugas nyala. /status buat lihat dashboard.")
    offset = load_offset()
    while True:
        try:
            r = requests.get(f"{TG}/getUpdates",
                             params={"offset": offset, "timeout": 30},
                             timeout=40)
            updates = r.json().get("result") or []
        except Exception:
            time.sleep(5)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            try:
                if "callback_query" in u:
                    cb = u["callback_query"]
                    if cb["from"]["id"] in ADMIN_IDS:
                        handle_callback(cb)
                    continue
                msg = u.get("message") or {}
                if (msg.get("from") or {}).get("id") not in ADMIN_IDS:
                    continue          # non-admin: diam saja
                chat_id = msg["chat"]["id"]
                if "document" in msg:
                    handle_document(chat_id, msg["document"])
                elif "text" in msg:
                    handle_text(chat_id, msg["message_id"], msg["text"])
            except Exception as e:
                print("update error:", type(e).__name__, e)
            finally:
                # Persist AFTER handling: restart does not replay
                # old commands (incl. secret messages).
                save_offset(offset)


if __name__ == "__main__":
    main()
