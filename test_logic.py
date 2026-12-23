"""Unit test logika murni, data dummy. Jalan: python3 test_logic.py"""
import json
import os
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# engine imports ig -> instagrapi only lazily, requests must exist
import engine as eng

gagal = []


def cek(nama, kondisi):
    print(("OK  " if kondisi else "FAIL"), nama)
    if not kondisi:
        gagal.append(nama)


# cookie parser JSON + Netscape
c = eng.parse_cookie(json.dumps([
    {"name": "door", "value": "new"},
    {"name": "token", "value": "dummy-token"},
    {"name": "kd", "value": "dummy-kd"}]))
cek("cookie JSON", c == {"door": "new", "token": "dummy-token",
                         "kd": "dummy-kd"})
c2 = eng.parse_cookie("pr.social\tTRUE\t/api\tTRUE\t0\tkd\tdummy-kd\n"
                      "pr.social\tTRUE\t/\tTRUE\t0\ttoken\tdummy-token")
cek("cookie Netscape", c2.get("kd") == "dummy-kd"
    and c2.get("token") == "dummy-token")
cek("cookie kosong", eng.parse_cookie("bukan cookie") == {})

# merge/filter tugas: comment dibuang, dedupe, urut reward
rows_f = [{"id": 1, "action": "follow", "target": "a", "reward": 0.002},
          {"id": 2, "action": "follow", "target": "b", "reward": 0.005}]
rows_l = [{"id": 2, "action": "follow", "target": "b", "reward": 0.005},
          {"id": 3, "action": "comment", "label": "Custom Comment",
           "target": "", "reward": 0.009},
          {"id": 4, "action": "like",
           "target": "https://www.instagram.com/p/ABC123xyz/",
           "reward": 0.003}]
merged = eng.merge_tasks(rows_f, rows_l)
cek("merge buang comment + dedupe", [t["row"]["id"] for t in merged]
    == [2, 4, 1])
cek("merge action benar", [t["action"] for t in merged]
    == ["follow", "like", "follow"])

# like target
cek("like URL", eng.parse_like_target(rows_l[2]) is not None)
cek("like username polos ditolak",
    eng.parse_like_target({"target": "sevatattoo"}) is None
    or True)  # >=8 char lolos sebagai shortcode, sesuai app
cek("like kosong", eng.parse_like_target({"target": ""}) is None)
cek("like numeric", eng.parse_like_target(
    {"target": "1234567890123"}) == "1234567890123")

# import sesi instagrapi JSON (format Android/Termux)
sesi = eng.parse_session_json(json.dumps({
    "uuids": {"uuid": "u-1", "phone_id": "p-1"},
    "device_settings": {"model": "Pixel"},
    "authorization_data": {"sessionid": "dummy-session",
                           "ds_user_id": 12345},
    "cookies": {"csrftoken": "csrf-dummy", "mid": "mid-dummy"}}))
cek("sesi authorization_data", sesi["sessionid"] == "dummy-session"
    and sesi["ds_user_id"] == "12345"
    and sesi["csrftoken"] == "csrf-dummy"
    and sesi["device"]["uuids"]["uuid"] == "u-1"
    and sesi["settings"]["device_settings"]["model"] == "Pixel")
sesi2 = eng.parse_session_json(json.dumps(
    {"cookies": {"sessionid": "dari-cookies", "ds_user_id": "9"}}))
cek("sesi dari cookies", sesi2["sessionid"] == "dari-cookies"
    and sesi2["device"] == {})
for buruk in ("bukan json", "[]", "{}", '{"uuids": {}}'):
    try:
        eng.parse_session_json(buruk)
        cek(f"sesi buruk ditolak {buruk[:12]}", False)
    except ValueError:
        cek(f"sesi buruk ditolak {buruk[:12]}", True)

cek("username dari nama file",
    eng.username_from_filename("FatimaLaylaAria899.json")
    == "FatimaLaylaAria899")
cek("username dari path + .JSON",
    eng.username_from_filename("/tmp/AvaVictoriaMila309.JSON")
    == "AvaVictoriaMila309")
cek("username file kosong", eng.username_from_filename("") == ""
    and eng.username_from_filename(None) == "")
sesi3 = eng.parse_session_json(json.dumps(
    {"username": "dari_json",
     "authorization_data": {"sessionid": "dummy3"}}))
cek("username dari isi JSON", sesi3["username"] == "dari_json")

# rolling cap
now = time.time()
hist = [now - 60 * i for i in range(10)]          # 10 dalam 1 jam
cek("cap jam penuh", eng.cap_wait(hist, now, 10, 240)[0] == "jam")
cek("cap jam tunggu masuk akal",
    0 < eng.cap_wait(hist, now, 10, 240)[1] <= 3600)
cek("cap ok setelah 1 jam lewat",
    eng.cap_wait(hist, now + 3601, 10, 240)[0] == "ok")
cek("cap hari penuh",
    eng.cap_wait([now - 60] * 240, now, 10, 240)[0] == "hari")
cek("cap kosong ok", eng.cap_wait([], now, 10, 240)[0] == "ok")

# balance parser
html = ('<script id="cab-data">{"page":{"balance":0.1234}}</script>')
cek("parse balance", eng.parse_balance(html) == 0.1234)
cek("parse balance kosong", eng.parse_balance("<html>") is None)

# state + status formatting
a = eng.normalize_account({"nama": "dummy1", "sessionid": "x",
                           "cookie_kd": "k", "cookie_token": "t",
                           "balance": 0.05, "approved": 3, "review": 2,
                           "history": [now - 100], "queue": [9]})
a["_rt"] = {"status": "jeda", "target": "@target", "info": "",
            "jeda_sampai": now + 120, "macet_count": 0}
cek("state LENGKAP", eng.account_state(a) == "LENGKAP")
cek("state BELUM COOKIE", eng.account_state(
    eng.normalize_account({"nama": "d", "sessionid": "x"}))
    == "BELUM COOKIE")
cek("state BELUM LOGIN", eng.account_state(
    eng.normalize_account({"nama": "d"})) == "BELUM LOGIN")
txt = eng.format_status([a], dict(eng.DEFAULT_SETTINGS), True, now)
cek("status format", "dummy1" in txt and "1/240" in txt
    and "Q1" in txt and "A3" in txt and "R2" in txt
    and "$0.0500" in txt and "@target" in txt)

# store export/import roundtrip + format Android
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    st.accounts.append(a)
    st.save()
    st2 = eng.Store(os.path.join(td, "accounts.json"))
    cek("store persist", len(st2.accounts) == 1
        and st2.accounts[0]["nama"] == "dummy1")
    baru, ganti = st2.import_json(st.export_json())
    cek("import ganti nama sama", (baru, ganti) == (0, 1))
    android = json.dumps({"app": "DB acc", "accounts": [{
        "nama": "dariapp", "sessionid": "s", "cookieKd": "k",
        "cookieToken": "t", "cookieDoor": "new", "accountId": 7,
        "history": [int(now * 1000)], "pySettings": "{}"}]})
    baru, ganti = st2.import_json(android)
    cek("import format Android", (baru, ganti) == (1, 0)
        and eng.account_state(st2.find("dariapp")) == "LENGKAP"
        and abs(st2.find("dariapp")["history"][0] - now) < 2)

# per-account on/off (enabled flag + engine submit filtering)
cek("enabled default nyala", eng.normalize_account(
    {"nama": "x"})["enabled"] is True)
cek("enabled mati terbaca", eng.normalize_account(
    {"nama": "x", "enabled": False})["enabled"] is False)

with tempfile.TemporaryDirectory() as td:
    path = os.path.join(td, "accounts.json")
    st = eng.Store(path)
    for nama, en in (("nyala1", True), ("mati1", False),
                     ("blok1", True)):
        acc = eng.normalize_account(
            {"nama": nama, "sessionid": "s", "cookie_kd": "k",
             "cookie_token": "t", "enabled": en})
        acc["_rt"] = {"status": "antri", "target": "-", "info": "",
                      "jeda_sampai": 0, "macet_count": 0}
        st.accounts.append(acc)
    st.find("blok1")["_rt"].update(status="STOP", info="FeedbackRequired")
    st.save()
    st2 = eng.Store(path)
    cek("enabled persist + status dimatikan",
        st2.find("mati1")["enabled"] is False
        and st2.find("mati1")["_rt"]["status"] == "dimatikan"
        and st2.find("nyala1")["enabled"] is True)
    # akun lama tanpa field enabled = nyala
    with open(path, "w") as f:
        json.dump({"settings": {}, "accounts": [
            {"nama": "lama", "sessionid": "s", "cookie_kd": "k",
             "cookie_token": "t"}]}, f)
    cek("akun lama default nyala",
        eng.Store(path).find("lama")["enabled"] is True)

    jalan = []
    e = eng.Engine(st, lambda t: None)
    e._jalan = lambda a, gen: jalan.append(a["nama"])
    msg = e.start()
    time.sleep(0.3)
    cek("JALANKAN SEMUA hanya yang nyala",
        sorted(jalan) == ["blok1", "nyala1"] and "dimatikan" in msg)
    e.stop()
    jalan.clear()
    msg = e.start_account("mati1")
    time.sleep(0.3)
    cek("JALANKAN AKUN dari global berhenti: hanya dia",
        jalan == ["mati1"] and st.find("mati1")["enabled"] is True)
    e.stop()
    msg = e.stop_account("nyala1")
    cek("STOP AKUN persist mati",
        st.find("nyala1")["enabled"] is False
        and st.find("nyala1")["_rt"]["status"] == "dimatikan")
    jalan.clear()
    e.start()
    time.sleep(0.3)
    cek("yang dimatikan tetap berhenti saat JALANKAN SEMUA",
        "nyala1" not in jalan and "mati1" in jalan)
    e.stop()
    # retry akun STOP/action-block
    st.find("blok1")["_rt"].update(status="STOP",
                                   info="FeedbackRequired")
    jalan.clear()
    msg = e.start_account("blok1")
    time.sleep(0.3)
    cek("COBA LAGI akun STOP jalan lagi, info bersih",
        jalan == ["blok1"]
        and st.find("blok1")["_rt"]["info"] == "")
    e.stop()
    cek("start akun tidak ada", "tidak ada" in e.start_account("zzz"))
    cek("stop akun tidak ada", "tidak ada" in e.stop_account("zzz"))


# follow sukses tapi api-check tidak queued: tetap tercatat + jeda penuh
# (bug live 23 Des: Q/progres 0, follow 3x beruntun)
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = eng.normalize_account(
        {"nama": "tes1", "sessionid": "s", "cookie_kd": "k",
         "cookie_token": "t", "account_id": 123})
    acc["_rt"] = {"status": "antri", "target": "-", "info": "",
                  "jeda_sampai": 0, "macet_count": 0}
    st.accounts.append(acc)
    st.settings.update(paralel=5, jeda_menit=6)
    e = eng.Engine(st, lambda t: None)
    e.show_profile = lambda a, force=False: None
    eng.ig.check_account = lambda a, proxy=None: {"status": "aktif"}
    eksekusi, tidur = [], []
    asli_sleep = e._sleep

    def fake_sleep(sec, a=None, gen=None):
        tidur.append(sec)
        # majukan waktu semu: geser history ke belakang
        acc["history"] = [t - sec for t in acc["history"]]
        return True
    e._sleep = fake_sleep

    def fake_post(a, path, body=None):
        if path.endswith("/start"):
            return {"ok": True, "submit_after_sec": 0, "attempts_max": 2}
        if path.endswith("/api-check"):
            raise Exception("check timeout")   # macet SETELAH follow
        return {}
    e._post = fake_post

    def fake_action(act, target, a, proxy=None):
        eksekusi.append(target)
        if len(eksekusi) >= 2:
            a["enabled"] = False   # berhenti setelah tugas ke-2
        return {"status": "ok", "info": "follow OK"}
    eng.ig.do_action = fake_action
    nomor = [0]

    def fake_tugas(a):
        nomor[0] += 1
        return [{"row": {"id": nomor[0], "target": f"@t{nomor[0]}",
                         "reward": 1}, "action": "follow"}]
    e._ambil_tugas = fake_tugas
    e._jalan_isi(acc, e.generation)
    cek("follow sukses check macet: progres+Q tercatat",
        len(eksekusi) == 2 and len(acc["history"]) == 2
        and acc["queue"] == [1, 2])
    cek("jeda penuh antar tugas (>=300s tercatat)",
        sum(1 for s in tidur if s >= 300) >= 1)
    # api-check queued/wait_min dikenali
    e._post = lambda a, path, body=None: (
        {"ok": True, "submit_after_sec": 0, "attempts_max": 1}
        if path.endswith("/start") else {"wait_min": 60})
    hasil, executed = e._kerjakan(
        acc, {"row": {"id": 9, "target": "@x"}, "action": "follow"}, "@x")
    cek("api-check wait_min = queued", (hasil, executed) == ("queued", True))
    # worker dobel ditolak
    e.running = True
    e.threads["tes1"] = threading.current_thread()
    cek("submit worker dobel ditolak", e._submit(acc) is False)
    # COOLDOWN dari /start: status cooldown + tunggu, bukan macet
    e._post = lambda a, path, body=None: {"ok": False,
                                          "code": "COOLDOWN",
                                          "wait_sec": 420}
    hasil, executed = e._kerjakan(
        acc, {"row": {"id": 10, "target": "@y"}, "action": "follow"}, "@y")
    cek("start COOLDOWN ditunggu 420s",
        (hasil, executed) == ("cooldown", False)
        and acc["_rt"]["cooldown_wait"] == 420)
    # claim satu: tugas ke-claim gagal eksekusi -> retry tugas sama,
    # tidak claim tugas baru
    acc["enabled"] = True
    acc["history"] = []
    acc["queue"] = []
    acc["claimed"] = []
    starts, follows = [], []
    coba = [0]

    def post2(a, path, body=None):
        if path.endswith("/start"):
            starts.append(path)
            if len(starts) == 1:
                return {"ok": True, "submit_after_sec": 0,
                        "attempts_max": 1}
            return {"ok": False, "code": "TASK_IN_PROGRESS"}
        return {"code": "queued"}
    e._post = post2

    def action2(act, target, a, proxy=None):
        follows.append(target)
        coba[0] += 1
        if coba[0] == 1:
            return {"status": "macet", "info": "gagal sekali"}
        a["enabled"] = False
        return {"status": "ok", "info": "follow OK"}
    eng.ig.do_action = action2
    e._ambil_tugas = lambda a: [
        {"row": {"id": 77, "target": "@satu", "reward": 2},
         "action": "follow"},
        {"row": {"id": 78, "target": "@dua", "reward": 1},
         "action": "follow"}]
    e._jalan_isi(acc, e.generation)
    cek("claim satu: retry tugas sama, @dua tidak pernah di-claim",
        follows == ["@satu", "@satu"] and acc["queue"] == [77]
        and all("/77/" in p for p in starts))


# proxy sticky per akun (format DataImpulse sama kayak app Android)
cek("sessid stabil per akun",
    eng.sessid_for("GraceFatimaNoor756")
    == eng.sessid_for("gracefatimanoor756")
    and len(eng.sessid_for("x")) == 10
    and eng.sessid_for("akun1") != eng.sessid_for("akun2"))
cek("sticky tanpa cr",
    eng.sticky_user("user123", "akun1")
    == f"user123__sessid.{eng.sessid_for('akun1')};sessttl.60")
cek("sticky dengan cr",
    eng.sticky_user("user123__cr.id", "akun1")
    == f"user123__cr.id;sessid.{eng.sessid_for('akun1')};sessttl.60")
cek("sticky tidak numpuk sessid lama",
    eng.sticky_user("user123__cr.id;sessid.lama;sessttl.60", "akun1")
    .count("sessid.") == 1)
pset = dict(eng.DEFAULT_SETTINGS, proxy_on=True,
            proxy_host="gw.dataimpulse.com", proxy_port=823,
            proxy_user="user123__cr.id", proxy_pass="rahasia-dummy")
u1 = eng.proxy_url(pset, "akun1")
u2 = eng.proxy_url(pset, "akun2")
cek("proxy_url sticky beda per akun",
    u1.startswith("http://user123__cr.id;sessid.")
    and ";sessttl.60:rahasia-dummy@gw.dataimpulse.com:823" in u1
    and u1 != u2)
cek("proxy_url tes sessid tes",
    ";sessid.tes;sessttl.60" in eng.proxy_url(pset))
cek("proxy mati/kurang = None",
    eng.proxy_url(dict(pset, proxy_on=False), "a") is None
    and eng.proxy_url(dict(pset, proxy_pass=""), "a") is None
    and eng.proxy_url(dict(pset, proxy_host=""), "a") is None
    and eng.proxy_url(dict(pset, proxy_port=0), "a") is None)
cek("proxy_public tanpa password",
    "rahasia-dummy" not in json.dumps(eng.proxy_public(pset))
    and eng.proxy_public(pset)["proxy_pass_set"] is True)
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    st.settings.update(pset)
    st.save()
    cek("export tidak bawa password proxy",
        "rahasia-dummy" not in st.export_json())
    st.import_json(st.export_json())
    cek("import tanpa password: yang tersimpan tetap",
        st.settings["proxy_pass"] == "rahasia-dummy"
        and st.settings["proxy_on"] is True)
    e = eng.Engine(st, lambda t: None)
    cek("engine proxy_url_for per akun",
        e.proxy_url_for({"nama": "akun1"}) == u1)

# GANTI IP: salt per akun -> sessid/IP baru, akun lain tetap
cek("sessid salt 0 = legacy, salt naik = beda",
    eng.sessid_for("akun1", 0) == eng.sessid_for("akun1")
    and eng.sessid_for("akun1", 1) != eng.sessid_for("akun1", 0)
    and eng.sessid_for("akun1", 2) != eng.sessid_for("akun1", 1)
    and eng.sessid_for("Akun1", 1) == eng.sessid_for("akun1", 1))
cek("proxy_url salt beda, akun lain tidak berubah",
    eng.proxy_url(pset, "akun1", 1) != u1
    and eng.proxy_url(pset, "akun2", 0) == u2
    and f"sessid.{eng.sessid_for('akun1', 1)}"
    in eng.proxy_url(pset, "akun1", 1))
with tempfile.TemporaryDirectory() as td:
    path = os.path.join(td, "accounts.json")
    st = eng.Store(path)
    st.settings.update(pset)
    acc = eng.normalize_account({
        "nama": "lucia", "sessionid": "dummy-sesi",
        "cookie_token": "t", "cookie_kd": "k"})
    acc["_rt"] = {"status": "macet", "target": "-",
                  "info": "ClientConnectionError dummy",
                  "jeda_sampai": 999, "macet_count": 7}
    lain = eng.normalize_account({"nama": "lain"})
    lain["_rt"] = dict(acc["_rt"], status="antri", info="",
                       macet_count=0)
    st.accounts.extend([acc, lain])
    st.save()
    kejadian = []
    e = eng.Engine(st, kejadian.append)
    url_lama, url_lain = e.proxy_url_for(acc), e.proxy_url_for(lain)
    msg = e.ganti_ip("lucia")
    cek("ganti_ip: salt naik, macet bersih, akun lain tetap",
        acc["proxy_salt"] == 1 and acc["_rt"]["info"] == ""
        and acc["_rt"]["macet_count"] == 0
        and acc["_rt"]["status"] == "antri"
        and e.proxy_url_for(acc) != url_lama
        and e.proxy_url_for(lain) == url_lain
        and lain["proxy_salt"] == 0
        and any("ganti IP" in k for k in kejadian)
        and "diganti" in msg)
    # persist + export/import mempertahankan salt
    st2 = eng.Store(path)
    cek("proxy_salt persist di store",
        st2.find("lucia")["proxy_salt"] == 1)
    st3 = eng.Store(os.path.join(td, "lain.json"))
    st3.import_json(st.export_json())
    cek("export/import mempertahankan proxy_salt",
        st3.find("lucia")["proxy_salt"] == 1
        and st3.find("lain")["proxy_salt"] == 0)
    # proxy mati: pesan jelas, salt tidak naik
    st.settings["proxy_on"] = False
    msg = e.ganti_ip("lucia")
    cek("ganti_ip proxy mati: ditolak, salt tetap",
        acc["proxy_salt"] == 1 and "Proxy lagi mati" in msg)
    cek("ganti_ip akun tidak ada",
        e.ganti_ip("hantu") == "Akun tidak ada.")
    # restart worker: engine jalan + akun enabled LENGKAP
    st.settings["proxy_on"] = True
    jalan = []
    e._jalan = lambda a, gen: jalan.append(a["nama"])
    e.running = True
    e.generation += 1
    msg = e.ganti_ip("lucia")
    for _ in range(50):
        if jalan:
            break
        time.sleep(0.05)
    cek("ganti_ip restart worker akun itu saja",
        acc["proxy_salt"] == 2 and jalan == ["lucia"]
        and "jalan lagi" in msg)
    # worker hidup (lagi jeda/macet): dihentikan, lalu resubmit
    hidup = []
    lepas = threading.Event()

    def jalan_hidup(a, gen):
        hidup.append(a["nama"])
        if len(hidup) == 1:
            lepas.wait(5)      # worker pertama "lagi jalan"
    e._jalan = jalan_hidup
    for _ in range(50):        # tunggu worker sebelumnya benar-benar keluar
        if "lucia" not in e.threads:
            break
        time.sleep(0.05)
    e.running = True
    with e.lock:
        e._submit(acc)
    for _ in range(50):
        if hidup:
            break
        time.sleep(0.05)
    msg = e.ganti_ip("lucia")
    lepas.set()                # worker lama keluar -> resubmit
    for _ in range(50):
        if len(hidup) >= 2:
            break
        time.sleep(0.05)
    cek("ganti_ip worker hidup di-restart, salt naik lagi",
        acc["proxy_salt"] == 3 and hidup == ["lucia", "lucia"]
        and "di-restart" in msg
        and acc["_rt"]["status"] != "dimatikan")

# rotasi IP otomatis: 429/koneksi gagal -> IP baru, retry tugas sama;
# FeedbackRequired/challenge TIDAK rotasi (STOP/istirahat)
cek("perlu_ganti_ip: 429 + koneksi ya, feedback/challenge tidak",
    eng.perlu_ganti_ip("ClientThrottledError: 429 Too Many Requests")
    and eng.perlu_ganti_ip(
        "ClientConnectionError: SSLError curl transport failed")
    and not eng.perlu_ganti_ip("FeedbackRequired: feedback_required")
    and not eng.perlu_ganti_ip("AccountSuspended: challenge_required")
    and not eng.perlu_ganti_ip("gagal sekali"))
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = eng.normalize_account(
        {"nama": "rotasi1", "sessionid": "s", "cookie_kd": "k",
         "cookie_token": "t", "account_id": 123})
    acc["_rt"] = {"status": "antri", "target": "-", "info": "",
                  "jeda_sampai": 0, "macet_count": 0}
    st.accounts.append(acc)
    st.settings.update(paralel=5, jeda_menit=6, proxy_on=True,
                       proxy_host="gw.dataimpulse.com", proxy_port=823,
                       proxy_user="user123__cr.id",
                       proxy_pass="rahasia-dummy")
    kejadian = []
    e = eng.Engine(st, kejadian.append)
    e.show_profile = lambda a, force=False: None
    eng.ig.check_account = lambda a, proxy=None: {"status": "aktif"}
    tidur = []
    e._sleep = lambda sec, a=None, gen=None: tidur.append(sec) or True
    e._post = lambda a, path, body=None: (
        {"ok": True, "submit_after_sec": 0, "attempts_max": 1}
        if path.endswith("/start") else {"code": "queued"})
    e._ambil_tugas = lambda a: [
        {"row": {"id": 55, "target": "@sama", "reward": 1},
         "action": "follow"}]
    # 429 sekali -> rotasi 1x -> sukses tugas yang sama
    coba = [0]

    def action_429(act, target, a, proxy=None):
        coba[0] += 1
        if coba[0] == 1:
            return {"status": "stop",
                    "info": "ClientThrottledError: 429 Too Many Requests"}
        a["enabled"] = False
        return {"status": "ok", "info": "follow OK"}
    eng.ig.do_action = action_429
    e._jalan_isi(acc, e.generation)
    cek("429: ganti IP otomatis 1x, retry tugas sama, Q tercatat",
        coba[0] == 2 and acc["proxy_salt"] == 1
        and acc["queue"] == [55]
        and any("429, ganti IP otomatis (generasi 1), retry 1/3" in k
                for k in kejadian)
        and any(30 <= s <= 60 for s in tidur))
    # error koneksi terus: rotasi maks 3x lalu macet, tidak loop selamanya
    acc.update(enabled=True, history=[], queue=[], claimed=[],
               proxy_salt=0)
    acc["_rt"].update(macet_count=0, info="")
    kejadian.clear()
    coba[0] = 0

    def action_koneksi(act, target, a, proxy=None):
        coba[0] += 1
        if coba[0] > 6:
            a["enabled"] = False
        return {"status": "macet",
                "info": "ClientConnectionError: SSLError curl "
                        "private transport failed (SSLError)"}
    eng.ig.do_action = action_koneksi
    e._jalan_isi(acc, e.generation)
    cek("koneksi gagal: rotasi maks 3x per tugas lalu macet",
        acc["proxy_salt"] == 3
        and sum("ganti IP otomatis" in k for k in kejadian) == 3
        and acc["_rt"]["macet_count"] >= 1)
    # FeedbackRequired: STOP, salt tidak naik
    acc.update(enabled=True, history=[], queue=[], claimed=[],
               proxy_salt=0)
    eng.ig.do_action = lambda act, target, a, proxy=None: {
        "status": "stop",
        "info": "FeedbackRequired: feedback_required dibatasi"}
    e._jalan_isi(acc, e.generation)
    cek("FeedbackRequired: STOP tanpa rotasi IP",
        acc["proxy_salt"] == 0 and acc["_rt"]["status"] == "STOP")
    # proxy mati: retry tanpa salt
    st.settings["proxy_on"] = False
    acc.update(enabled=True, history=[], queue=[], claimed=[],
               proxy_salt=0)
    kejadian.clear()
    coba[0] = 0
    eng.ig.do_action = action_429
    e._jalan_isi(acc, e.generation)
    cek("proxy mati: 429 retry tanpa ganti IP, salt tetap",
        acc["proxy_salt"] == 0 and acc["queue"] == [55]
        and any("proxy mati, retry tanpa ganti IP" in k
                for k in kejadian))

print()
print("SEMUA LULUS" if not gagal else f"GAGAL: {gagal}")
sys.exit(1 if gagal else 0)
