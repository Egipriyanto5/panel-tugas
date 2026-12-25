"""Unit test logika murni, data dummy. Jalan: python3 test_logic.py"""
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# engine imports ig -> instagrapi only lazily, requests must exist
import engine as eng
import ig

gagal = []


# --- jam palsu + tidur cepat -------------------------------------
# Backoff/rotasi/jeda sekarang menit-jaman (rotasi 429 tunggu
# 5-10 menit, macet backoff sampai 900s, cooldown escalating).
# Kalau _sleep dipalsukan tanpa memajukan jam, pending_next tetap
# di masa depan dan worker busy-wait sampai waktu asli lewat
# (suite pernah 18 menit). Jadi: eng.time diganti shim yang bisa
# dimajukan, dan tidur_cepat() mencatat + memajukan jam sejumlah
# detik tidurnya. Offset di-reset di awal blok yang membandingkan
# timestamp engine dengan time.time() asli.
class _JamPalsu:
    def __init__(self, asli):
        self._asli = asli
        self.offset = 0.0

    def time(self):
        return self._asli.time() + self.offset

    def monotonic(self):
        return self._asli.monotonic()

    def sleep(self, sec):
        return self._asli.sleep(sec)

    def advance(self, sec):
        self.offset += max(0.0, float(sec or 0))

    def reset(self):
        self.offset = 0.0

    def __getattr__(self, nama):
        return getattr(self._asli, nama)


JAM = _JamPalsu(time)
eng.time = JAM


def tidur_cepat(e, catatan=None):
    """Pasang e._sleep palsu: catat detiknya, majukan jam palsu,
    langsung kembali (tidak tidur asli)."""
    def _tidur(sec, a=None, gen=None):
        if catatan is not None:
            catatan.append(sec)
        JAM.advance(sec)
        return True
    e._sleep = _tidur
    return _tidur


# Loop latar (sweep WD 5 mnt / recheck 30s) bukan yang dites di
# sini; matikan biar tidak ikut campur di tengah suite.
eng.Engine._wd_loop = lambda self: None
eng.Engine._checkpoint_loop = lambda self: None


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
    and eng.parse_like_target({"target": "user_12345"}) is None
    and eng.parse_like_target({"target": "abc-def12"}) is None
    and eng.parse_like_target({"shortcode": "ABC123xyz"})
    == "ABC123xyz")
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
    # Export lama membawa wd_last_id numerik (withdrawalId
    # pr.social): import harus menerima + menormalkan ke teks,
    # bukan menolak export-nya sendiri.
    for nilai, harap in ((4242, "4242"), (4242.0, "4242"),
                         ("4242", "4242"), ("", ""), (None, "")):
        st2.import_json(json.dumps({"accounts": [{
            "nama": "wdid1", "sessionid": "s", "cookie_kd": "k",
            "cookie_token": "t", "wd_last_id": nilai}]}))
        cek(f"import wd_last_id {nilai!r} -> {harap!r}",
            st2.find("wdid1")["wd_last_id"] == harap)
    st2.find("wdid1")["wd_last_id"] = 7777   # bentuk export lama
    st2.import_json(st2.export_json())
    cek("roundtrip export wd_last_id numerik tidak ditolak",
        st2.find("wdid1")["wd_last_id"] == "7777")
    try:
        st2.import_json(json.dumps({"accounts": [{
            "nama": "wdid1", "wd_last_id": {"x": 1}}]}))
        cek("import wd_last_id object ditolak", False)
    except ValueError:
        cek("import wd_last_id object ditolak", True)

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
JAM.reset()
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
    # tidur palsu memajukan jam palsu: jeda/backoff/cooldown
    # tercatat tapi tidak menunggu waktu asli.
    tidur_cepat(e, tidur)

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
    # _kerjakan langsung (gen=None): pace submit tidur asli
    # sejumlah slot monotonic yang menumpuk -> stub dulu, pace
    # aslinya dites terpisah di bawah.
    pace_asli = e._pace_submit
    e._pace_submit = lambda a, gen=None: True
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
    acc["attempt_history"] = []   # budget attempt v7: reset uji
    e._post = lambda a, path, body=None: {"ok": False,
                                          "code": "COOLDOWN",
                                          "wait_sec": 420}
    hasil, executed = e._kerjakan(
        acc, {"row": {"id": 10, "target": "@y"}, "action": "follow"}, "@y")
    cek("start COOLDOWN ditunggu 420+5 buffer",
        (hasil, executed) == ("cooldown", False)
        and acc["_rt"]["cooldown_wait"] == 425)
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
    # COOLDOWN -> tunggu -> retry tugas SAMA -> queued, Q+1
    # (bug live 24 Des: Q0 nunggu -> cooldown -> tidak tersubmit)
    acc["enabled"] = True
    acc["history"] = []
    acc["queue"] = []
    acc["claimed"] = []
    acc["_rt"]["cooldown_count"] = 0
    tidur.clear()
    starts2, follows2 = [], []

    def post3(a, path, body=None):
        if path.endswith("/start"):
            starts2.append(path)
            if len(starts2) <= 2:
                return {"ok": False, "code": "COOLDOWN",
                        "wait_sec": 20}
            return {"ok": True, "submit_after_sec": 0,
                    "attempts_max": 1}
        return {"code": "queued", "wait_min": 60}
    e._post = post3

    def action3(act, target, a, proxy=None):
        follows2.append(target)
        a["enabled"] = False
        return {"status": "ok", "info": "follow OK"}
    eng.ig.do_action = action3
    e._ambil_tugas = lambda a: [
        {"row": {"id": 88, "target": "@cool", "reward": 1},
         "action": "follow"}]
    e._jalan_isi(acc, e.generation)
    cek("cooldown 2x -> retry tugas sama -> queued Q+1",
        starts2 == ["/api/tasks/88/start"] * 3
        and follows2 == ["@cool"] and acc["queue"] == [88]
        and len(acc["history"]) == 1)
    cek("cooldown escalating 35 lalu 70 (tidak reset timer)",
        35 in tidur and 70 in tidur)
    # parse bentuk wait lain
    cek("parse cooldown wait_min/ms/default",
        eng.parse_cooldown_wait({"wait_min": 2}) == 125
        and eng.parse_cooldown_wait({"wait": 45000}) == 50
        and eng.parse_cooldown_wait({}) == 365
        and eng.parse_cooldown_wait({"wait_sec": 1}) == 35)
    # throttle claim: penuh beruntun berhenti di 8, jeda 5s antar claim
    acc["enabled"] = True
    acc["history"] = []
    acc["queue"] = []
    acc["claimed"] = []
    tidur.clear()
    starts3 = []

    def post4(a, path, body=None):
        starts3.append(path)
        return {"ok": False, "code": "SLOTS_TAKEN"}
    e._post = post4
    e._ambil_tugas = lambda a: [
        {"row": {"id": 100 + i, "target": f"@p{i}", "reward": 1},
         "action": "follow"} for i in range(20)]
    # berhenti sesudah siklus penuh pertama (sleep 60 terakhir)
    tidur_asli = e._sleep

    def sleep4(sec, a=None, gen=None):
        r = tidur_asli(sec, a, gen)
        if sec == 60:
            a["enabled"] = False
        return r
    e._sleep = sleep4
    e._jalan_isi(acc, e.generation)
    e._sleep = tidur_asli
    cek("claim penuh di-throttle: maks 8 start lalu istirahat",
        len(starts3) == 8 and tidur.count(5) >= 7
        and acc["queue"] == [])
    e._pace_submit = pace_asli
    # pacing submit: jeda minimal 5s per akun, 1s global (Egi:
    # nembak tugas tidak bisa beruntun, jeda submit minimal 5s)
    cek("next_submit_slot: akun 5s, global 1s, bebas kalau lama",
        eng.next_submit_slot(100.0, 100.0, 101.0) == 105.0
        and eng.next_submit_slot(None, 100.0, 100.5) == 101.0
        and eng.next_submit_slot(100.0, 90.0, 200.0) == 200.0
        and eng.SUBMIT_GAP >= 5)
    e.submit_last.clear()
    e.submit_global = 0.0
    tidur.clear()
    e._pace_submit(acc, e.generation)          # pertama: langsung
    e._pace_submit(acc, e.generation)          # kedua: tunggu ~5s
    lain = dict(acc, nama="tes2")
    e._pace_submit(lain, e.generation)         # akun lain: global
    cek("pace submit: beruntun ditahan >=5s, akun lain kena global",
        len(tidur) == 2 and 4.5 < tidur[0] <= 5.0
        and 5.5 < tidur[1] <= 6.0
        and e.submit_last["tes2"] - e.submit_last["tes1"] >= 1.0)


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
cek("proxy_missing sebut yang kurang persis",
    eng.proxy_missing(pset) == []
    and eng.proxy_missing(dict(pset, proxy_on=False))
        == ["centang Proxy NYALA belum aktif"]
    and "password belum tersimpan"
        in eng.proxy_missing(dict(pset, proxy_pass=""))
    and "host kosong" in eng.proxy_missing(dict(pset, proxy_host=" ")))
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
JAM.reset()
cek("perlu_ganti_ip: 429 TIDAK rotasi, koneksi proxy ya",
    not eng.perlu_ganti_ip("ClientThrottledError: 429 Too Many Requests")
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
    # Rotasi tunggu 5-10 menit: dicatat + jam dimajukan, bukan
    # tidur asli (itu yang bikin suite belasan menit).
    tidur_cepat(e, tidur)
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
    cek("429: istirahat 6 jam, TANPA rotasi/retry follow",
        coba[0] == 1 and acc["proxy_salt"] == 0
        and acc["queue"] == []
        and acc["_rt"]["status"] == "COOLDOWN"
        and acc["please_wait_until"] > time.time() + 20000
        and not any("ganti IP otomatis" in k for k in kejadian))
    # error koneksi terus: rotasi maks 3x lalu macet, tidak loop selamanya
    acc.update(enabled=True, history=[], queue=[], claimed=[],
               proxy_salt=0, attempt_history=[],
               please_wait_until=0, please_wait_info="",
               please_wait_count=0, rate_limit_since=0)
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
    cek("koneksi gagal: rotasi maks 1x per tugas lalu macet",
        acc["proxy_salt"] == 1
        and sum("ganti IP otomatis" in k for k in kejadian) == 1
        and acc["_rt"]["macet_count"] >= 1)
    # FeedbackRequired: STOP, salt tidak naik
    acc.update(enabled=True, history=[], queue=[], claimed=[],
               proxy_salt=0, attempt_history=[])
    eng.ig.do_action = lambda act, target, a, proxy=None: {
        "status": "stop",
        "info": "FeedbackRequired: feedback_required dibatasi"}
    e._jalan_isi(acc, e.generation)
    cek("FeedbackRequired: FEEDBACK tanpa rotasi IP",
        acc["proxy_salt"] == 0
        and acc["_rt"]["status"] == "FEEDBACK"
        and acc["feedback_until"] > time.time() + 80000
        and acc["feedback_action"] == "follow")
    # proxy mati: retry tanpa salt
    st.settings["proxy_on"] = False
    acc.update(enabled=True, history=[], queue=[], claimed=[],
               proxy_salt=0, feedback_until=0, feedback_action="",
               feedback_count=0, attempt_history=[])
    kejadian.clear()
    coba[0] = 0
    eng.ig.do_action = action_429
    e._jalan_isi(acc, e.generation)
    cek("proxy mati: 429 tetap istirahat, tanpa retry/salt",
        acc["proxy_salt"] == 0 and acc["queue"] == []
        and coba[0] == 1
        and acc["_rt"]["status"] == "COOLDOWN")

# auto-WD: wallet dari API cabinet/wallet, balance >$0.10 submit
JAM.reset()
WALLET_DUMMY = "0x" + "ab" * 20
WALLET_API = "0x" + "cd" * 20
cek("wd_amount floor sen, tepat 0.10 belum",
    eng.wd_amount(0.1499) == 0.14 and eng.wd_amount(0.1001) == 0.10
    and eng.wd_amount(0.10) is None and eng.wd_amount(0.05) is None
    and eng.wd_amount(None) is None)
cek("wallet valid + mask ujung saja",
    eng.wallet_valid(WALLET_DUMMY)
    and not eng.wallet_valid("0x123")
    and eng.mask_wallet(WALLET_DUMMY) == "...ababab"
    and eng.wd_public({"wd_auto": True, "wd_wallet": WALLET_DUMMY})
    == {"wd_auto": True, "wd_wallet_set": True,
        "wd_wallet_masked": "...ababab"})
cek("Auto WD default ON",
    eng.DEFAULT_SETTINGS["wd_auto"] is True)
# parse cabinet/wallet dummy (bentuk respons asli terbukti)
cab = {"ok": True, "restricted": False, "balance": 0.1499,
       "withdraw": {"paused": False, "cooldown_until": None,
                    "problem": None,
                    "email": {"required": True, "verified": True},
                    "methods": [{"id": "usdt_bep20", "min": 0.1}],
                    "last": {"usdt_bep20": WALLET_DUMMY},
                    "addresses": {"usdt_bep20": {
                        "address": WALLET_API, "used": True}}},
       "payouts": {"waiting": {"n": 0, "sum": 0}, "pending": 0,
                   "paid": {"n": 1, "sum": 0.14}}}
info = eng.cabinet_wallet_info(cab)
cek("cabinet: balance + wallet addresses menang atas last",
    info == {"balance": 0.1499, "wallet": WALLET_API,
             "blocked": ""})
cab2 = {"ok": True, "balance": 0.5, "withdraw": {
    "last": {"usdt_bep20": WALLET_DUMMY}}}
cek("cabinet: fallback wallet dari last",
    eng.cabinet_wallet_info(cab2)["wallet"] == WALLET_DUMMY)
for nama_c, mut in [
        ("restricted", {"restricted": True}),
        ("paused", {"withdraw": {"paused": True}}),
        ("problem", {"withdraw": {"problem": "cek manual"}}),
        ("cooldown", {"withdraw": {
            "cooldown_until": "2999-01-01T00:00:00Z"}}),
        ("email", {"withdraw": {"email": {
            "required": True, "verified": False}}})]:
    r = {"ok": True, "balance": 0.5, "withdraw": {}}
    r.update(mut)
    if "withdraw" in mut:
        r["withdraw"] = mut["withdraw"]
    cek(f"cabinet blocked: {nama_c}",
        eng.cabinet_wallet_info(r)["blocked"] != "")
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = eng.normalize_account(
        {"nama": "wd1", "sessionid": "s", "cookie_kd": "k",
         "cookie_token": "t", "balance": 0.1499})
    acc["_rt"] = {"status": "jeda", "target": "-", "info": "",
                  "jeda_sampai": 0, "macet_count": 0}
    st.accounts.append(acc)
    kejadian = []
    e = eng.Engine(st, kejadian.append)
    kirim, gets = [], []
    state = {"bal": 0.1499, "wallet": WALLET_API, "blocked": ""}

    def get_cab(a, path, referer=None):
        gets.append((path, referer))
        wd = {"paused": state["blocked"] == "paused",
              "addresses": {"usdt_bep20": {
                  "address": state["wallet"]}}}
        return {"ok": True, "balance": state["bal"],
                "restricted": state["blocked"] == "restricted",
                "withdraw": wd}
    e._get = get_cab

    def post_wd(a, path, body=None, referer=None):
        kirim.append((path, body, referer))
        state["bal"] = 0.0099
        return {"ok": True, "repeated": False,
                "withdrawalId": 4242, "amount": body["amount"],
                "fee": 0, "netAmount": body["amount"],
                "holdUntil": "2026-12-24 03:00:00",
                "message": "Withdrawal request submitted"}
    e._post = post_wd
    # tanpa override: wallet diambil dari API, langsung submit
    st.settings.update(wd_auto=True, wd_wallet="")
    hasil = e._withdraw(acc)
    cek("WD wallet dari API submit $0.14 body benar",
        hasil["status"] == "ok" and len(kirim) == 1
        and gets[0] == ("/api/cabinet/wallet", "/wallet")
        and kirim[0][1]["amount"] == 0.14
        and kirim[0][1]["method"] == "usdt_bep20"
        and kirim[0][1]["wallet_address"] == WALLET_API
        # key = idempotency UUID dari intent, tidak boleh kosong
        and len(kirim[0][1]["key"]) == 32
        and all(c in "0123456789abcdef" for c in kirim[0][1]["key"])
        and acc["wd_last_id"] == "4242"
        and acc["wd_intent"] is None
        and any("WD terkirim $0.14 ke ...cdcdcd (ID 4242)" in k
                for k in kejadian)
        and WALLET_API not in " ".join(kejadian))
    # balance sisa di bawah ambang: rearm + skip
    cek("WD balance <=0.10 dilewati + rearm",
        e._withdraw(acc)["status"] == "skip" and len(kirim) == 1
        and acc["wd_armed"] is True)
    # wallet belum terdaftar di pr.social: skip + log jelas
    state.update(bal=0.50, wallet="")
    cek("WD wallet belum terdaftar dilewati",
        e._withdraw(acc)["status"] == "skip" and len(kirim) == 1
        and any("wallet belum terdaftar di pr.social" in k
                for k in kejadian))
    # paused/restricted: ditunda, tidak submit
    state.update(wallet=WALLET_API, blocked="paused")
    cek("WD paused ditunda",
        e._withdraw(acc)["status"] == "skip" and len(kirim) == 1
        and any("WD ditunda" in k for k in kejadian))
    state["blocked"] = "restricted"
    cek("WD restricted ditunda",
        e._withdraw(acc)["status"] == "skip" and len(kirim) == 1)
    state["blocked"] = ""
    # auto mati: skip
    st.settings.update(wd_auto=False)
    cek("WD auto mati dilewati",
        e._withdraw(acc)["status"] == "skip" and len(kirim) == 1)
    # override menang atas wallet API
    st.settings.update(wd_auto=True, wd_wallet=WALLET_DUMMY)
    state["bal"] = 0.25
    hasil = e._withdraw(acc)
    cek("WD override menang atas wallet API",
        hasil["status"] == "ok"
        and kirim[-1][1]["wallet_address"] == WALLET_DUMMY)
    # repeated: tercatat, submit berikutnya ditahan
    state["bal"] = 0.25
    e._post = lambda a, path, body=None, referer=None: {
        "ok": True, "repeated": True, "withdrawalId": 4242,
        "amount": 0.25, "message": "already"}
    hasil = e._withdraw(acc)
    cek("WD repeated tercatat, submit berikutnya ditahan",
        hasil["status"] == "ok"
        and any("sudah pernah diajukan" in k for k in kejadian)
        and e._withdraw(acc)["status"] == "skip")
    # insufficient: error code + balance respons + cooldown
    acc.update(wd_armed=True, wd_error_time=0)
    state["bal"] = 0.20
    e._post = lambda a, path, body=None, referer=None: {
        "error": "Insufficient balance",
        "code": "INSUFFICIENT_BALANCE", "balance": 0.0037}
    hasil = e._withdraw(acc)
    cek("WD insufficient: error + balance diperbarui + cooldown",
        hasil["status"] == "error" and acc["balance"] == 0.0037
        and any("INSUFFICIENT_BALANCE" in k for k in kejadian)
        and e._withdraw(acc)["status"] == "skip")
    # log withdraw terpisah: file data/wd-log.json, semua status
    log_path = os.path.join(td, "wd-log.json")
    with open(log_path) as f:
        log_file = json.load(f)
    status_log = [r["status"] for r in log_file]
    cek("log WD tertulis: submitted/repeated/error/skipped",
        status_log.count("submitted") == 2
        and status_log.count("repeated") == 1
        and status_log.count("error") == 1
        and status_log.count("skipped") >= 4
        and all(r["account"] == "wd1" and r["time"] > 0
                for r in log_file))
    sub = [r for r in log_file if r["status"] == "submitted"][0]
    cek("log WD submitted: amount/ID/wallet tersamar, tanpa wallet utuh",
        sub["amount"] == 0.14 and sub["withdrawal_id"] == "4242"
        and sub["wallet_masked"] == "...cdcdcd"
        and WALLET_API not in json.dumps(log_file)
        and WALLET_DUMMY not in json.dumps(log_file))
    err = [r for r in log_file if r["status"] == "error"][0]
    cek("log WD error: code + amount percobaan tercatat",
        err["code"] == "INSUFFICIENT_BALANCE"
        and err["amount"] == 0.20)
    pub = st.wd_log_public(50)
    cek("log WD totals: hari ini = total, repeated tidak dobel",
        pub["totals"]["today"] == pub["totals"]["all"] == 0.39
        and pub["totals"]["all_count"] == 2
        and pub["records"][0]["status"] == "skipped"
        and pub["total_records"] == len(log_file))
    cek("export log WD JSON masked saja",
        WALLET_API not in st.wd_log_export_json()
        and json.loads(st.wd_log_export_json())["kind"] == "wd-log")
    # dedupe skip sama <1 jam + cap 500 + reload dari file
    n0 = len(st.wd_log)
    st.record_wd("wd1", "skipped", message="alasan sama")
    st.record_wd("wd1", "skipped", message="alasan sama")
    cek("log WD skip sama didedupe",
        len(st.wd_log) == n0 + 1)
    tulis_asli = eng._atomic_write_json
    eng._atomic_write_json = lambda path, obj: None
    try:
        for i in range(600):
            st.record_wd("cap", "error", message=f"e{i}", code="X")
    finally:
        eng._atomic_write_json = tulis_asli
    eng._atomic_write_json(st.wd_log_path, st.wd_log)
    cek("log WD cap 500",
        len(st.wd_log) == 500
        and st.wd_log[-1]["message"] == "e599")
    st3 = eng.Store(os.path.join(td, "accounts.json"))
    cek("log WD reload dari file sesudah restart",
        len(st3.wd_log) == 500)
    # export tidak bawa override, import mempertahankan lokal
    cek("export tidak bawa wallet override",
        WALLET_DUMMY not in st.export_json())
    st.import_json(st.export_json())
    cek("import mempertahankan wallet override lokal",
        st.settings["wd_wallet"] == WALLET_DUMMY)

# perbaiki sesi mati: import session IG saja, cookie lama tetap,
# akun otomatis coba lagi; UI Riwayat + badge/tombol PERBAIKI SESI
import dashboard as dash
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = eng.normalize_account({
        "nama": "sesiMati1", "sessionid": "sesi-lama",
        "cookie_token": "token-lama", "cookie_kd": "kd-lama",
        "cookie_door": "new", "sesi_mati": True})
    acc["_rt"] = {"status": "SESI MATI", "target": "-",
                  "info": "LoginRequired", "jeda_sampai": 0,
                  "macet_count": 0}
    st.accounts.append(acc)
    st.save()
    mulai = []

    class FakeEngine:
        store = st

        def start_account(self, nama):
            mulai.append(nama)
            return f"{nama} mulai jalan."

        def pasang_cookie(self, a, cookie):
            raise AssertionError("cookie kosong tidak boleh dipasang")

    _cek_asli = dash.ig.check_account
    dash.ig.check_account = lambda a, proxy=None: {
        "status": "aktif", "username": "sesiMati1"}
    try:
        msg = dash.import_sesi(FakeEngine(), {
            "username": "sesiMati1", "cookie": "",
            "text": json.dumps({"authorization_data": {
                "sessionid": "sesi-baru", "ds_user_id": 777},
                "cookies": {"csrftoken": "csrf-baru"}})})
    finally:
        dash.ig.check_account = _cek_asli
    cek("perbaiki sesi: cookie pr.social lama dipertahankan",
        acc["cookie_token"] == "token-lama"
        and acc["cookie_kd"] == "kd-lama"
        and acc["sessionid"] == "sesi-baru"
        and acc["sesi_mati"] is False
        and eng.account_state(acc) == "LENGKAP")
    cek("perbaiki sesi: status reset + otomatis coba lagi",
        acc["_rt"]["status"] == "antri" and mulai == ["sesiMati1"]
        and "Otomatis coba lagi" in msg
        and "cookie pr.social lama tetap dipakai" in msg)
cek("UI Riwayat + PERBAIKI SESI + badge SESI MATI",
    "<h2>Riwayat</h2>" in dash.DASH_HTML
    and "Kejadian terakhir" not in dash.DASH_HTML
    and "PERBAIKI SESI" in dash.DASH_HTML
    and "sesibadge" in dash.DASH_HTML
    and "perbaikiSesi" in dash.DASH_HTML)


# tambah/perbaiki via sessionid (port DB acc v3.0.15, terbukti Yuki)
import ig as igmod
cek("parse sessionid polos %3A",
    igmod.parse_session_input("123%3Aabcdef%3A12")
    == {"sessionid": "123:abcdef:12"})
cek("parse cookie string lengkap",
    igmod.parse_session_input(
        "mid=m1; sessionid=123%3Aabc%3A1; ds_user_id=123")
    == {"mid": "m1", "sessionid": "123:abc:1",
        "ds_user_id": "123"})
_out_sid = json.loads(igmod.login_sessionid(
    "dummy", "YukiZaraValentina497.json", "{}"))
cek("sessionid nama file ditolak, tidak bocor di error",
    _out_sid["ok"] is False
    and "YukiZaraValentina497.json" not in _out_sid["error"])
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = eng.normalize_account({
        "nama": "sidMati1", "sessionid": "sesi-lama",
        "cookie_token": "token-lama", "cookie_kd": "kd-lama",
        "cookie_door": "new", "sesi_mati": True,
        "checkpoint_recheck_at": 9999999999})
    acc["_rt"] = {"status": "SESI MATI", "target": "-",
                  "info": "LoginRequired", "jeda_sampai": 0,
                  "macet_count": 0}
    st.accounts.append(acc)
    st.save()
    mulai = []
    SID_RAHASIA = "777:rahasia-sessionid-dummy:12"

    class FakeEngineSid:
        store = st

        def start_account(self, nama):
            mulai.append(nama)
            return f"{nama} mulai jalan."

        def pasang_cookie(self, a, cookie):
            raise AssertionError(
                "cookie kosong tidak boleh dipasang")

    _asli_login_sid = dash.ig.login_sessionid_account
    dash.ig.login_sessionid_account = lambda u, raw, a, proxy=None: {
        "ok": True, "username": u,
        "settings": {"authorization_data":
                     {"sessionid": "sesi-sid-baru"}},
        "sessionid": "sesi-sid-baru", "ds_user_id": "777",
        "csrftoken": "csrf-sid", "auth_token": "", "mid": "mid-sid"}
    try:
        msg = dash.tambah_sessionid(FakeEngineSid(), {
            "username": "sidMati1", "sessionid": SID_RAHASIA,
            "cookie": ""})
        cek("sessionid perbaiki: cookie lama tetap + auto jalan",
            acc["cookie_token"] == "token-lama"
            and acc["cookie_kd"] == "kd-lama"
            and acc["sessionid"] == "sesi-sid-baru"
            and acc["sesi_mati"] is False
            and acc["checkpoint_recheck_at"] == 0
            and acc["_rt"]["status"] == "antri"
            and mulai == ["sidMati1"]
            and "terverifikasi hidup" in msg
            and "cookie pr.social lama tetap dipakai" in msg)
        msg2 = dash.tambah_sessionid(FakeEngineSid(), {
            "username": "sidBaru1", "sessionid": SID_RAHASIA,
            "cookie": ""})
        baru = st.find("sidBaru1")
        cek("sessionid akun baru tanpa cookie: BELUM COOKIE",
            baru is not None and "BELUM COOKIE" in msg2
            and eng.account_state(baru) != "LENGKAP")
        dash.ig.login_sessionid_account = \
            lambda u, raw, a, proxy=None: {
                "ok": False,
                "error": "AssertionError: Invalid sessionid | "
                         "Sessionid ditolak"}
        msg3 = dash.tambah_sessionid(FakeEngineSid(), {
            "username": "sidGagal1", "sessionid": SID_RAHASIA,
            "cookie": ""})
        cek("sessionid gagal: akun baru tidak tertinggal",
            st.find("sidGagal1") is None and "GAGAL" in msg3)
        msg4 = dash.tambah_sessionid(FakeEngineSid(), {
            "username": "sidMati1", "sessionid": SID_RAHASIA,
            "cookie": ""})
        cek("sessionid gagal: sesi lama tidak ditimpa",
            acc["sessionid"] == "sesi-sid-baru" and "GAGAL" in msg4)
    finally:
        dash.ig.login_sessionid_account = _asli_login_sid
    cek("sessionid tidak bocor ke pesan/Riwayat",
        SID_RAHASIA not in (msg + msg2 + msg3 + msg4)
        and all(SID_RAHASIA not in t for _, t in dash.EVENTS))
cek("UI Tambah/Perbaiki via Sessionid kolom tersembunyi",
    "Tambah / Perbaiki Akun via Sessionid" in dash.DASH_HTML
    and 'id="sessionid_box"' in dash.DASH_HTML
    and 'id="sid_input" type="password"' in dash.DASH_HTML
    and "LOGIN SESSIONID" in dash.DASH_HTML
    and "tambahSessionid" in dash.DASH_HTML
    and "/api/sessionid" in dash.DASH_HTML)

cek("UI mockup bersih: hero/alert/stats/tabs/kartu/setting",
    all(t in dash.DASH_HTML for t in
        ["tab-akun", "tab-feedback", "tab-suspend", "tab-logwd",
         "tab-riwayat", "tab-setting", "akun_search", "akunFilter",
         "akunSort", "toggleAkun", "expandedAkun", "Sesi Mati",
         "renderAccounts", "renderFeedback", "renderSuspend",
         ".tabpanel{display:none!important}",
         "#cards{display:grid;grid-template-columns:repeat(2,1fr)",
         "TOTAL SALDO", "fb_alert", "susp_alert", "actionState",
         "segmented", "setMethod", "method-password",
         "meta-grid", "Antrean Q", "Sisa target", "stopcard",
         "JALANKAN SEMUA", "JALANKAN ULANG", "GANTI IP",
         "LOGIN SESSIONID", "IMPORT SESI", "EXPORT SEMUA AKUN",
         "SIMPAN + TES PROXY", "SIMPAN SETTING", "EXPORT LOG WD"])
    and ".tabs{" not in dash.LOGIN_HTML
    and "akun_contoh" not in dash.DASH_HTML
    and "Download HTML" not in dash.DASH_HTML)
cek("tes proxy simpan form dulu baru tes",
    'await post("/api/proxy-save-test",body)' in dash.DASH_HTML
    and "proxy_host:document.getElementById" in dash.DASH_HTML
    and "await saveSettings" not in dash.DASH_HTML)
cek("stats id span valid, tidak ada teks literal id=",
    all(f'<span id="st_{k}">0</span>' in dash.DASH_HTML
        for k in ["aktif","jeda","stop","macet","wd"])
    and '</i> id="st_' not in dash.DASH_HTML)
JAM.reset()
# Q macet 24 Des: rebutan claim antar akun + penuh cache + prune Q
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    a1 = eng.normalize_account({"nama": "q1", "sessionid": "s",
        "cookie_kd": "k", "cookie_token": "t", "account_id": 1})
    a2 = eng.normalize_account({"nama": "q2", "sessionid": "s",
        "cookie_kd": "k", "cookie_token": "t", "account_id": 2})
    for a in (a1, a2):
        a["_rt"] = {"status": "antri", "target": "-", "info": "",
                    "jeda_sampai": 0, "macet_count": 0}
        st.accounts.append(a)
    e = eng.Engine(st, lambda t: None)
    a2["queue"] = [101]                 # sudah di-Q akun lain
    e.task_inflight[102] = "q2"         # lagi dikerjain akun lain
    e.penuh_cache["q1"] = {103: time.time() + 600}   # SLOTS_TAKEN
    a1["queue"] = [104]                 # sudah di-Q sendiri
    rows = {1: [{"id": i, "target": f"@t{i}", "reward": 9 - i,
                 "action": "follow", "left": 9999}
                for i in (101, 102, 103, 104)],
            2: [{"id": 201, "target": "@bebas", "reward": 1,
                 "action": "follow", "left": 9999}]}
    e._ambil_rows = lambda a, action, page=1: \
        rows.get(page, []) if action == "follow" else []
    hasil = e._ambil_tugas(a1)
    cek("ambil tugas: skip rebutan/penuh/Q, ambil halaman 2",
        [t["row"]["id"] for t in hasil] == [201])
    # filter tersisa >500 (Egi 24 Des): 500 pas ditolak, 501 lolos,
    # left hilang/invalid ditolak, page dalam dicari sampai 9
    cek("left_ok batas 500/501/hilang",
        not eng.left_ok({"left": 500})
        and eng.left_ok({"left": 501})
        and not eng.left_ok({"left": 47})
        and not eng.left_ok({})
        and not eng.left_ok({"left": "banyak"}))
    halaman = []
    rows2 = {1: [{"id": 301, "target": "@a", "reward": 5,
                   "action": "follow", "left": 500},
                  {"id": 302, "target": "@b", "reward": 4,
                   "action": "follow", "left": 96}],
             2: [{"id": 303, "target": "@c", "reward": 3,
                  "action": "follow", "left": 258}],
             3: [{"id": 304, "target": "@d", "reward": 2,
                  "action": "follow", "left": 2498}]}
    def ambil2(a, action, page=1):
        if action == "follow":
            halaman.append(page)
            return rows2.get(page, [])
        return []
    e._ambil_rows = ambil2
    hasil = e._ambil_tugas(a1)
    cek("filter left>500: page 1-2 habis, dapat di page 3",
        [t["row"]["id"] for t in hasil] == [304]
        and halaman == [1, 2, 3, 4])  # page 4 kosong: berhenti
    # tidak ada yang >500 sampai page 9: kosong (caller nunggu)
    halaman.clear()
    rows3 = {p: [{"id": 400 + p, "target": "@x", "reward": 1,
                  "action": "follow", "left": 100}]
             for p in range(1, 10)}
    e._ambil_rows = lambda a, action, page=1: \
        (halaman.append(page) or rows3.get(page, [])) \
        if action == "follow" else []
    hasil = e._ambil_tugas(a1)
    cek("left<=500 semua: kosong sesudah page 9",
        hasil == [] and halaman == list(range(1, 10)))
    # reserve konflik: penuh tanpa panggil /start
    e.task_inflight[201] = "q2"
    panggil = []
    e._post = lambda a, path, body=None: panggil.append(path) or {}
    hasil, executed = e._kerjakan(
        a1, {"row": {"id": 201, "target": "@bebas"}, "action": "follow"},
        "@bebas")
    cek("tugas inflight akun lain: penuh tanpa start",
        (hasil, executed) == ("penuh", False) and not panggil)
    # prune Q >2 jam
    a1["queue"] = [1, 2]
    a1["queue_ts"] = {"1": time.time() - 8000, "2": time.time()}
    e._prune_queue(a1)
    cek("prune Q lama >2 jam", a1["queue"] == [2])
    # checkpoint/suspend: istirahat 1 jam, recheck 1x, tidak hammer
    cek("is_checkpoint klasifikasi",
        eng.is_checkpoint("AccountSuspended: challenge_required")
        and eng.is_checkpoint("ChallengeRequired checkpoint")
        and not eng.is_checkpoint("FeedbackRequired feedback_required")
        and not eng.is_checkpoint("ClientConnectionError"))
    log = []
    e.notify = log.append
    e._tandai_checkpoint(a1, "AccountSuspended: challenge_required")
    cek("checkpoint parkir 48 jam status SUSPEND tab Suspend",
        a1["_rt"]["status"] == "SUSPEND"
        and 47 * 3600 < a1["checkpoint_recheck_at"]
        - time.time() <= 48 * 3600
        and any("istirahat 48 jam" in t for t in log))
    e.running = True
    e._submit = lambda a: log.append("submit:" + a["nama"])
    cek("recheck belum waktunya: tidak jalan",
        e._recheck_checkpoint_once() == [])
    a1["checkpoint_recheck_at"] = time.time() - 1
    a2["_rt"]["status"] = "STOP"
    a2["checkpoint_recheck_at"] = time.time() - 1
    mulai = e._recheck_checkpoint_once()
    cek("suspend jatuh tempo: TIDAK auto-recheck write (v7)",
        mulai == [] and "submit:q1" not in log
        and "submit:q2" not in log)
    a2["enabled"] = False
    cek("recheck akun dimatikan: dilewati",
        e._recheck_checkpoint_once() == [])
    e.running = False
    a2["enabled"] = True
    cek("recheck engine berhenti: tidak jalan",
        e._recheck_checkpoint_once() == [])


JAM.reset()
# FeedbackRequired terpisah (Egi 24 Des): tab Feedback, freeze,
# cooldown parse/escalating, recheck stagger, sukses balik Akun
cek("is_feedback + parse wait ID/EN",
    eng.is_feedback("FeedbackRequired: feedback_required")
    and not eng.is_feedback("AccountSuspended")
    and eng.parse_feedback_wait("coba lagi dalam 24 jam") == 86400
    and eng.parse_feedback_wait("try again in 2 days") == 172800
    and eng.parse_feedback_wait("tunggu 30 menit") == 3600
    and eng.parse_feedback_wait("kami membatasi aktivitas") is None)
cek("feedback cooldown escalating 24/48/72 cap 7 hari",
    eng.feedback_cooldown(1) == (86400, False)
    and eng.feedback_cooldown(2) == (172800, False)
    and eng.feedback_cooldown(3) == (259200, False)
    and eng.feedback_cooldown(99) == (604800, False)
    and eng.feedback_cooldown(2, "dalam 6 jam") == (21600, True))
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    f1 = eng.normalize_account(
        {"nama": "fb1", "sessionid": "s", "cookie_kd": "k",
         "cookie_token": "t", "account_id": 1})
    f2 = eng.normalize_account(
        {"nama": "fb2", "sessionid": "s", "cookie_kd": "k",
         "cookie_token": "t", "account_id": 2})
    for a in (f1, f2):
        a["_rt"] = {"status": "antri", "target": "-", "info": "",
                    "jeda_sampai": 0, "macet_count": 0}
        st.accounts.append(a)
    log = []
    e = eng.Engine(st, log.append)
    e.show_profile = lambda a, force=False: None
    tidur_cepat(e)
    now = time.time()
    e._tandai_feedback(f1, "FeedbackRequired: feedback_required",
                       action="follow",
                       message="Kami membatasi aktivitas, "
                               "coba lagi dalam 24 jam",
                       now=now)
    cek("tandai feedback: since/until/action/count + status",
        f1["_rt"]["status"] == "FEEDBACK"
        and f1["feedback_since"] == now
        and f1["feedback_until"] == now + 86400
        and f1["feedback_action"] == "follow"
        and f1["feedback_count"] == 1
        and any("tab Feedback" in t for t in log))
    # persist/export/import fields survive
    st.save()
    st2 = eng.Store(os.path.join(td, "accounts.json"))
    cek("feedback persist sesudah restart",
        st2.find("fb1")["feedback_until"] == now + 86400)
    cek("feedback ikut export/import",
        eng.normalize_account(
            json.loads(st.export_json())["accounts"][0]
        )["feedback_action"] == "follow")
    # recheck: belum waktunya / stagger 1 / dimatikan / engine off
    e.running = True
    mulai = []
    e.start_account = lambda nama, _recheck=False: \
        mulai.append((nama, _recheck))
    cek("recheck feedback belum waktunya: tidak jalan",
        e._recheck_feedback_once(now=now + 100) == [])
    e._tandai_feedback(f2, "FeedbackRequired", action="like",
                       message="", now=now - 90000)
    f1["feedback_until"] = now - 1
    f2["feedback_until"] = now - 1
    f2["_rt"]["status"] = "FEEDBACK"
    cek("recheck feedback jatuh tempo: 1 saja stagger",
        e._recheck_feedback_once(now=now) == ["fb1"]
        and mulai == [("fb1", True)])
    f2["enabled"] = False
    f1["_rt"]["status"] = "antri"   # fb1 sudah mulai recheck
    cek("recheck feedback dimatikan: dilewati",
        e._recheck_feedback_once(now=now) == [])
    f2["enabled"] = True
    e.running = False
    cek("recheck feedback engine berhenti: tidak jalan",
        e._recheck_feedback_once(now=now) == [])
    # masih kena saat recheck: freeze lagi escalating (count naik)
    e._tandai_feedback(f1, "FeedbackRequired", action="follow",
                       message="", now=now)
    cek("feedback lagi: count 2, cooldown 48 jam perkiraan",
        f1["feedback_count"] == 2
        and f1["feedback_until"] == now + 172800)
    # sukses tugas sesudah recheck: feedback bersih, balik Akun
    f1.update(enabled=True, history=[], queue=[], claimed=[],
              feedback_until=now - 1)
    eng.ig.check_account = lambda a, proxy=None: {"status": "aktif"}
    e._post = lambda a, path, body=None: (
        {"ok": True, "submit_after_sec": 0, "attempts_max": 1}
        if path.endswith("/start") else {"code": "queued"})
    e._ambil_tugas = lambda a: [
        {"row": {"id": 88, "target": "@bebas", "reward": 1},
         "action": "follow"}]
    eng.ig.do_action = lambda act, target, a, proxy=None: (
        a.update(enabled=False) or {"status": "ok", "info": "follow OK"})
    e._jalan_isi(f1, e.generation)
    cek("recheck sukses: feedback bersih, Q tercatat",
        f1["feedback_until"] == 0 and f1["feedback_count"] == 0
        and f1["queue"] == [88]
        and any("feedback selesai" in t for t in log))
    # dashboard: status FEEDBACK + fields, tab terpisah, Akun exclude
    f2["feedback_until"] = now + 3600
    f2["feedback_since"] = now
    f2["feedback_message"] = "dibatasi"
    class FakeE:
        store = st
        running = True
    d = dash.status_dict(FakeE())
    fb = [a for a in d["accounts"] if a["nama"] == "fb2"][0]
    cek("status_dict feedback fields + countdown",
        fb["status"] == "FEEDBACK" and fb["feedback"] is True
        and fb["feedback_until"] == int(now + 3600)
        and 3500 < fb["jeda_sisa"] <= 3600
        and fb["feedback_message"] == "dibatasi")
cek("UI tab Feedback terpisah, Akun exclude feedback",
    'data-tab="feedback"' in dash.DASH_HTML
    and 'id="tab-feedback"' in dash.DASH_HTML
    and 'id="fb_cards"' in dash.DASH_HTML
    and "renderFeedback" in dash.DASH_HTML
    and "if(a.feedback||a.suspend)return false" in dash.DASH_HTML
    and "Selesai / recheck otomatis" in dash.DASH_HTML)
cek("ig feedback_message dari last_json",
    igmod._feedback_message(
        type("C", (), {"last_json": {
            "feedback_message": "coba lagi dalam 24 jam"}})())
    == "coba lagi dalam 24 jam")

JAM.reset()
# Suspend terpisah + Jalankan Ulang (Egi 25 Des)
cek("UI tab Suspend terpisah + tombol Jalankan Ulang",
    'data-tab="suspend"' in dash.DASH_HTML
    and 'id="tab-suspend"' in dash.DASH_HTML
    and 'id="susp_cards"' in dash.DASH_HTML
    and "renderSuspend" in dash.DASH_HTML
    and "JALANKAN ULANG" in dash.DASH_HTML
    and 'data-act="control" data-arg="ulang"' in dash.DASH_HTML)
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    def mk(nama, status, **kw):
        a = eng.normalize_account({"nama": nama, "sessionid": "x",
            "cookie_kd": "k", "cookie_token": "t", **kw})
        a["_rt"] = {"status": status, "target": "-", "info": "",
                    "jeda_sampai": 0, "macet_count": 0}
        st.accounts.append(a); return a
    susp = mk("susp1", "STOP",
              checkpoint_info="AccountSuspended",
              checkpoint_recheck_at=time.time() + 1800)
    fb = mk("fb1", "FEEDBACK", feedback_until=time.time() + 86400)
    mac = mk("mac1", "macet"); nung = mk("nung1", "nunggu")
    jed = mk("jed1", "jeda"); run = mk("run1", "follow")
    ant = mk("ant1", "antri"); stp = mk("stp1", "STOP")
    e = eng.Engine.__new__(eng.Engine)
    e.store = st; e.running = True; e.generation = 1
    e.aktif = {}; e.threads = {}; e.restart_akun = set()
    e.stop_akun = {}; e.lock = threading.RLock()
    e.stop_flag = threading.Event()
    e.sem = threading.Semaphore(5); log = []
    e.notify = log.append
    e._submit = lambda a: (e.aktif.__setitem__(a["nama"], 1),
                           log.append("submit:" + a["nama"]), True)[-1]
    # jeda/run punya worker hidup palsu
    class FakeT:
        def is_alive(self): return True
    for a in (jed, run, mac, nung):
        e.aktif[a["nama"]] = 1; e.threads[a["nama"]] = FakeT()
    d = dash.status_dict(e)
    by = {a["nama"]: a for a in d["accounts"]}
    cek("status_dict suspend: tab Suspend bukan STOP/Feedback",
        by["susp1"]["suspend"] and by["susp1"]["status"] == "SUSPEND"
        and not by["susp1"]["feedback"]
        and 1700 < by["susp1"]["jeda_sisa"] <= 1800)
    msg = e.restart_idle()
    cek("jalankan ulang: macet/nunggu restart, antri/STOP submit",
        "mac1" in e.restart_akun and "nung1" in e.restart_akun
        and "submit:ant1" in log and "submit:stp1" in log)
    cek("jalankan ulang: jeda/jalan/feedback/suspend tidak diganggu",
        "jed1" not in e.restart_akun and "run1" not in e.restart_akun
        and "submit:jed1" not in log and "submit:run1" not in log
        and "submit:fb1" not in log and "submit:susp1" not in log
        and susp["checkpoint_recheck_at"] > time.time())



JAM.reset()
# Deteksi suspend total (Egi 25 Des: suspend masih follow+claim)
import ig as igmod
cek("suspend variants EN/ID/error_type terdeteksi",
    eng.is_checkpoint("ClientError: Your account has been disabled")
    and eng.is_checkpoint("Akun Anda ditangguhkan sementara")
    and eng.is_checkpoint("account_disabled")
    and eng.is_checkpoint("checkpoint_required")
    and not eng.is_checkpoint("ClientConnectionError timeout")
    and igmod.is_suspend_error("AccountSuspended", "")
    and igmod.is_suspend_error("ClientError", "akun dinonaktifkan")
    and igmod.is_suspend_error(last_json={"challenge": {"x": 1}})
    and igmod.is_suspend_error(
        last_json={"user": {"is_active": False}}, own_account=True)
    and not igmod.is_suspend_error(
        last_json={"user": {"is_active": False}})
    and not igmod.is_suspend_error("ClientError", "media not found")
    and "AccountSuspended" in igmod.STOP_EXCEPTIONS
    and not eng.perlu_ganti_ip("AccountSuspended 429"))
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = eng.normalize_account(
        {"nama": "suspX", "sessionid": "s", "cookie_kd": "k",
         "cookie_token": "t", "account_id": 123})
    acc["_rt"] = {"status": "antri", "target": "-", "info": "",
                  "jeda_sampai": 0, "macet_count": 0}
    st.accounts.append(acc)
    st.settings.update(paralel=5, jeda_menit=6)
    e = eng.Engine(st, lambda t: None)
    e.show_profile = lambda a, force=False: None
    tidur_cepat(e)
    posts, claims = [], []
    e._post = lambda a, path, body=None: (
        posts.append(path),
        {"ok": True, "submit_after_sec": 0, "attempts_max": 1}
        if path.endswith("/start") else {"code": "queued"})[-1]
    def tugas_susp(a):
        claims.append(len(claims) + 1)
        return [{"row": {"id": claims[-1], "target": "@t",
                         "reward": 1}, "action": "follow"}]
    e._ambil_tugas = tugas_susp
    # 1) action suspend -> parkir, tidak claim tugas ke-2
    eng.ig.check_account = lambda a, proxy=None: {"status": "aktif"}
    eng.ig.do_action = lambda act, target, a, proxy=None: {
        "status": "suspend",
        "info": "AccountSuspended: follow tidak terverifikasi"}
    e._jalan_isi(acc, e.generation)
    cek("action suspend: parkir Suspend, 1 claim saja, Q kosong",
        acc["_rt"]["status"] == "SUSPEND" and claims == [1]
        and acc["queue"] == [] and acc["history"] == []
        and acc["checkpoint_recheck_at"] > time.time())
    # 2) sudah parkir: _kerjakan/_ambil_tugas tidak claim apa pun
    posts.clear()
    hasil, executed = e._kerjakan(
        acc, {"row": {"id": 99, "target": "@x"}, "action": "follow"},
        "@x")
    cek("parkir suspend: _kerjakan/_ambil_tugas nol claim",
        (hasil, executed) == ("suspend", False) and posts == []
        and eng.Engine._ambil_tugas(e, acc) == [])
    # 3) suspend datang di tengah jalan: cek pra-claim menangkap,
    #    tugas ke-2 tidak pernah di-claim
    acc["checkpoint_info"] = ""; acc["checkpoint_since"] = 0
    acc["checkpoint_recheck_at"] = 0
    acc["enabled"] = True; acc["history"] = []; acc["queue"] = []
    acc["claimed"] = []; acc["pending_task"] = None
    acc["blocked_tasks"] = {}
    claims.clear(); posts.clear()
    cek_seq = [{"status": "aktif"},
               {"status": "suspend", "info": "AccountSuspended"}]
    eng.ig.check_account = lambda a, proxy=None: cek_seq.pop(0)
    eng.ig.do_action = lambda act, target, a, proxy=None: {
        "status": "ok", "info": "follow OK"}
    lama_interval = eng.CEK_SESI_INTERVAL
    eng.CEK_SESI_INTERVAL = -1
    try:
        e._jalan_isi(acc, e.generation)
    finally:
        eng.CEK_SESI_INTERVAL = lama_interval
    cek("suspend tengah jalan: pra-claim parkir, claim cuma 1",
        acc["_rt"]["status"] == "SUSPEND" and claims == [1]
        and acc["queue"] == [1]
        and sum(1 for x in posts if x.endswith("/start")) == 1)


# ================================================================
# Prioritas laporan 25 Des: feedback!=suspend, parkir recheck
# awet, semaphore lokal, pending cap/expiry, state korup,
# WD intent unknown, dashboard reauth/body/XSS/rate-limit,
# stop worker sebelum delete/import.
# ================================================================
def mk_acc(st, nama, **kw):
    a = eng.normalize_account(
        {"nama": nama, "sessionid": "s", "cookie_kd": "k",
         "cookie_token": "t", "account_id": 123, **kw})
    a["_rt"] = {"status": "antri", "target": "-", "info": "",
                "jeda_sampai": 0, "macet_count": 0}
    st.accounts.append(a)
    return a


def mk_engine(st, log=None):
    e = eng.Engine(st, (log.append if log is not None
                        else lambda t: None))
    e.show_profile = lambda a, force=False: None
    tidur_cepat(e)
    e._pace_submit = lambda a, gen=None: True
    return e


# --- feedback bukan suspend (tipe exception menang) ---
JAM.reset()
_pesan_fb = ("Your account has been temporarily blocked. "
             "Please try again in 24 hours.")
cek("feedback bukan suspend: klasifikasi engine+ig",
    eng.is_feedback("FeedbackRequired: " + _pesan_fb)
    and not eng.is_checkpoint("FeedbackRequired: " + _pesan_fb)
    and not eng.perlu_ganti_ip("FeedbackRequired 429")
    and igmod._classify_error(
        "FeedbackRequired", _pesan_fb,
        {"feedback_message": _pesan_fb}) == "feedback"
    and not igmod.is_suspend_error(
        "FeedbackRequired", _pesan_fb,
        {"feedback_message": _pesan_fb,
         "media": {"user": {"is_active": False}}})
    and igmod._classify_error(
        "PleaseWaitFewMinutes", "please wait a few minutes")
        == "please_wait"
    and igmod._classify_error("LoginRequired", "login_required")
        == "mati")
cek("sinyal suspend eksplisit tetap menang atas feedback",
    igmod._classify_error(
        "FeedbackRequired", _pesan_fb,
        {"error_type": "account_disabled"}) == "suspend"
    and igmod._classify_error(
        "FeedbackRequired", _pesan_fb,
        {"challenge": {"api_path": "/challenge/"}}) == "suspend"
    and eng.is_checkpoint("FeedbackRequired account_disabled"))

# --- parkir recheck awet: tidak dibersihkan sebelum aksi sukses ---
JAM.reset()
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    now = eng.time.time()
    fb = mk_acc(st, "parkfb", feedback_until=now - 10,
                feedback_action="follow", feedback_count=1)
    susp = mk_acc(st, "parksusp", checkpoint_recheck_at=now - 10,
                  checkpoint_info="AccountSuspended")
    e = mk_engine(st)
    e.running = True
    mulai = []
    e.start_account = lambda nama, _recheck=False: mulai.append(nama)
    cek("recheck feedback: parkir awet + guard 1 jam",
        e._recheck_feedback_once(now=now) == ["parkfb"]
        and fb["feedback_until"] == now - 10
        and fb["recheck_attempt_at"] == now
        and e._recheck_feedback_once(now=now) == []
        and e._recheck_feedback_once(now=now + 3600) == ["parkfb"]
        and fb["feedback_until"] == now - 10)
    cek("recheck suspend: tidak auto write, parkir awet (v7)",
        e._recheck_checkpoint_once(now=now) == []
        and susp["checkpoint_recheck_at"] == now - 10
        and "parksusp" not in mulai)
    # start_account jalur recheck tidak menghapus parkir;
    # jalur manual (COBA LAGI) memang menghapus.
    e2 = mk_engine(st)
    jalan = []
    e2._jalan = lambda a, gen: jalan.append(
        (a["nama"], a["feedback_until"]))
    e2.start_account("parkfb", _recheck=True)
    for _ in range(100):
        if "parkfb" not in e2.threads:
            break
        time.sleep(0.01)
    cek("start_account recheck: parkir tidak dibersihkan",
        jalan == [("parkfb", now - 10)]
        and fb["feedback_until"] == now - 10)
    e2.start_account("parkfb")
    for _ in range(100):
        if "parkfb" not in e2.threads:
            break
        time.sleep(0.01)
    cek("start_account manual: parkir dibersihkan (COBA LAGI)",
        fb["feedback_until"] == 0)
    # macet saat recheck: parkir tetap, pending tersimpan
    fb.update(feedback_until=now - 10, feedback_action="follow",
              feedback_count=1, history=[], queue=[], claimed=[],
              pending_task=None)
    fb["_rt"].update(status="antri", info="", macet_count=0)
    eng.ig.check_account = lambda a, proxy=None: {"status": "aktif"}
    parkir_saat_aksi = []
    eng.ig.do_action = lambda act, target, a, proxy=None: (
        parkir_saat_aksi.append(a["feedback_until"])
        or {"status": "macet", "info": "gagal sekali"})
    e2._post = lambda a, path, body=None: (
        {"ok": True, "submit_after_sec": 0, "attempts_max": 1}
        if path.endswith("/start") else {"code": "queued"})
    e2._ambil_tugas = lambda a: [
        {"row": {"id": 61, "target": "@x", "reward": 1},
         "action": "follow"}]
    e2._jalan_isi(fb, e2.generation)
    cek("recheck macet: parkir awet, status FEEDBACK, pending ada",
        parkir_saat_aksi == [now - 10]
        and fb["feedback_until"] == now - 10
        and fb["_rt"]["status"] == "FEEDBACK"
        and fb["queue"] == []
        and fb["pending_task"]["row"]["id"] == 61)

# --- semaphore lokal: release objek yang di-acquire ---
JAM.reset()
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = mk_acc(st, "sem1")
    e = mk_engine(st)
    sem_lama = threading.Semaphore(1)
    sem_baru = threading.Semaphore(1)
    e.sem = sem_lama

    def jalan_tukar(a, gen):
        e.sem = sem_baru          # start baru menukar semaphore
        assert sem_baru.acquire(blocking=False)
    e._jalan_isi = jalan_tukar
    e._jalan(acc, e.generation)
    cek("semaphore lokal: yang di-release yang di-acquire",
        sem_lama.acquire(blocking=False)
        and not sem_baru.acquire(blocking=False))
    sem_lama.release(); sem_baru.release()
    # _sem_baru tidak menukar saat worker masih hidup
    class Hidup:
        def is_alive(self):
            return True
    e.threads = {"sem1": Hidup()}
    e._sem_baru()
    cek("_sem_baru: worker hidup, semaphore tidak ditukar",
        e.sem is sem_baru)
    e.threads = {}
    st.settings["paralel"] = 3
    e._sem_baru()
    cek("_sem_baru: tidak ada worker, semaphore baru = paralel",
        e.sem is not sem_baru
        and all(e.sem.acquire(blocking=False) for _ in range(3))
        and not e.sem.acquire(blocking=False))

# --- pending cap + expiry ---
JAM.reset()
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = mk_acc(st, "pend1")
    e = mk_engine(st)
    now = eng.time.time()
    acc["claimed"] = [1, 2]
    acc["claimed_meta"] = {
        "1": {"claimed_at": now - eng.CLAIMED_TTL - 1},
        "2": {"claimed_at": now - 60}}
    acc["blocked_tasks"] = {"7": now - 1, "8": now + 3600}
    acc["pending_task"] = {
        "row": {"id": 1}, "action": "follow", "target": "@x",
        "attempt": 2, "cooldown_attempt": 0,
        "claimed_at": now - eng.CLAIMED_TTL - 1, "next_retry_at": 0}
    hasil = e._prune_claimed(acc, now=now)
    cek("pending/claimed/blocked kedaluwarsa dibersihkan",
        hasil is None and acc["pending_task"] is None
        and acc["claimed"] == [2]
        and acc["blocked_tasks"] == {"8": now + 3600})
    acc["pending_task"] = {
        "row": {"id": 2, "target":
                "https://www.instagram.com/p/ABC123xyz/"}, "action": "like",
        "target": "https://www.instagram.com/p/ABC123xyz/",
        "attempt": 1, "cooldown_attempt": 3,
        "claimed_at": now - 60, "next_retry_at": now + 30}
    hasil = e._prune_claimed(acc, now=now)
    cek("pending segar dipertahankan apa adanya",
        hasil["row"]["id"] == 2 and hasil["attempt"] == 1
        and hasil["cooldown_attempt"] == 3)
    # pending persisten lewat restart + export/import
    st.save()
    st2 = eng.Store(os.path.join(td, "accounts.json"))
    st3 = eng.Store(os.path.join(td, "lain.json"))
    st3.import_json(st.export_json())
    cek("pending persist restart + export/import",
        st2.find("pend1")["pending_task"]["row"]["id"] == 2
        and st3.find("pend1")["pending_task"]["action"] == "like")
    # macet berulang: cap attempt -> parkir permanen + blocked
    acc.update(history=[], queue=[], claimed=[], pending_task=None,
               blocked_tasks={}, enabled=True)
    acc["_rt"].update(status="antri", info="", macet_count=0)
    tidur = []
    tidur_cepat(e, tidur)
    starts, aksi = [], [0]
    e._post = lambda a, path, body=None: (
        starts.append(path)
        or {"ok": True, "submit_after_sec": 0, "attempts_max": 1}
        if path.endswith("/start") else {"code": "queued"})
    eng.ig.check_account = lambda a, proxy=None: {"status": "aktif"}

    def aksi_macet(act, target, a, proxy=None):
        aksi[0] += 1
        if aksi[0] >= eng.PENDING_MAX_ATTEMPT:
            a["enabled"] = False
        return {"status": "macet", "info": "gagal terus"}
    eng.ig.do_action = aksi_macet
    e._ambil_tugas = lambda a: [
        {"row": {"id": 71, "target": "@x", "reward": 1},
         "action": "follow"}]
    e._jalan_isi(acc, e.generation)
    cek("pending macet cap: parkir permanen, claim bersih, blocked",
        aksi[0] == eng.PENDING_MAX_ATTEMPT
        and acc["pending_task"] is None and acc["claimed"] == []
        and acc["blocked_tasks"].get("71", 0) > eng.time.time()
        and all(x in tidur for x in (60, 120, 240, 480, 900)))
    # cooldown berulang: cap -> parkir permanen, aksi tidak pernah
    acc.update(history=[], queue=[], claimed=[], pending_task=None,
               blocked_tasks={}, enabled=True)
    acc["_rt"].update(status="antri", info="", macet_count=0,
                      cooldown_count=0)
    starts2, aksi2 = [], [0]

    def post_cooldown(a, path, body=None):
        starts2.append(path)
        if len(starts2) >= eng.PENDING_MAX_COOLDOWN:
            a["enabled"] = False
        return {"ok": False, "code": "COOLDOWN", "wait_sec": 20}
    e._post = post_cooldown
    eng.ig.do_action = lambda act, target, a, proxy=None: (
        aksi2.__setitem__(0, aksi2[0] + 1)
        or {"status": "ok", "info": "follow OK"})
    e._ambil_tugas = lambda a: [
        {"row": {"id": 72, "target": "@y", "reward": 1},
         "action": "follow"}]
    e._jalan_isi(acc, e.generation)
    cek("pending cooldown cap: parkir permanen, aksi nol",
        len(starts2) == eng.PENDING_MAX_COOLDOWN and aksi2[0] == 0
        and acc["pending_task"] is None and acc["claimed"] == []
        and acc["blocked_tasks"].get("72", 0) > eng.time.time())

# --- state korup: quarantine + backup + 0600 ---
JAM.reset()
with tempfile.TemporaryDirectory() as td:
    path = os.path.join(td, "accounts.json")
    st = eng.Store(path)
    mk_acc(st, "aman1")
    st.save()
    cek("state + backup mode 0600",
        stat.S_IMODE(os.stat(path).st_mode) == 0o600
        and stat.S_IMODE(os.stat(path + ".bak").st_mode) == 0o600)
    with open(path, "w") as f:
        f.write("{korup bukan json")
    os.chmod(path, 0o644)
    st2 = eng.Store(path)
    karantina = [x for x in os.listdir(td)
                 if x.startswith("accounts.json.corrupt-")]
    cek("state korup: quarantine 0600, pulih dari backup",
        st2.find("aman1") is not None
        and "korup" in st2.load_error
        and "backup" in st2.load_error
        and len(karantina) == 1
        and stat.S_IMODE(os.stat(
            os.path.join(td, karantina[0])).st_mode) == 0o600)
    st2.save()
    cek("save sesudah korup: file utama balik 0600",
        stat.S_IMODE(os.stat(path).st_mode) == 0o600
        and eng.Store(path).find("aman1") is not None)
    # korup dua-duanya: mulai kosong, tidak crash, tetap quarantine
    for p in (path, path + ".bak"):
        with open(p, "w") as f:
            f.write("rusak")
    st3 = eng.Store(path)
    cek("state+backup korup: kosong + load_error, tidak crash",
        len(st3.accounts) == 0 and "korup" in st3.load_error)
    # wd-log korup ikut diquarantine
    with open(os.path.join(td, "wd-log.json"), "w") as f:
        f.write("rusak")
    st4 = eng.Store(path)
    cek("wd-log korup: quarantine, log kosong",
        st4.wd_log == []
        and any(x.startswith("wd-log.json.corrupt-")
                for x in os.listdir(td)))
    # parkir eksklusif saat load: yang berakhir paling akhir menang
    now = time.time()
    with open(path, "w") as f:
        json.dump({"settings": {}, "accounts": [
            {"nama": "park1", "sessionid": "s", "cookie_kd": "k",
             "cookie_token": "t", "feedback_until": now + 1000,
             "checkpoint_recheck_at": now + 2000},
            {"nama": "park2", "sessionid": "s", "cookie_kd": "k",
             "cookie_token": "t", "feedback_until": now + 2000,
             "checkpoint_recheck_at": now + 1000}]}, f)
    st5 = eng.Store(path)
    cek("parkir eksklusif: suspend/feedback tidak dobel tab",
        st5.find("park1")["feedback_until"] == 0
        and st5.find("park1")["_rt"]["status"] == "SUSPEND"
        and st5.find("park2")["checkpoint_recheck_at"] == 0
        and st5.find("park2")["_rt"]["status"] == "FEEDBACK")

# --- WD intent unknown: tidak submit ulang buta ---
JAM.reset()
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = mk_acc(st, "wdunk", balance=0.50)
    e = mk_engine(st)
    keadaan = {"bal": 0.50}
    e._get = lambda a, path, referer=None: {
        "ok": True, "balance": keadaan["bal"],
        "withdraw": {"addresses": {"usdt_bep20": {
            "address": WALLET_API}}}}
    posts = []
    e._post = lambda a, path, body=None, referer=None: (
        posts.append(body)
        or {"ok": True, "withdrawalId": 99, "amount": body["amount"]})
    now = eng.time.time()
    acc.update(wd_armed=False, wd_error_time=0, wd_intent={
        "key": "kunci-lama", "amount": 0.14,
        "wallet_masked": eng.mask_wallet(WALLET_API),
        "created_at": now, "status": "unknown"})
    hasil = e._withdraw(acc)
    cek("WD intent unknown segar: tidak submit ulang",
        hasil["status"] == "unknown" and posts == []
        and acc["wd_intent"]["key"] == "kunci-lama")
    acc["wd_intent"].update(created_at=now - 7200,
                            wallet_masked="...000000")
    hasil = e._withdraw(acc)
    cek("WD intent unknown wallet berubah: tidak submit baru",
        hasil["status"] == "unknown" and posts == [])
    # POST ambigu -> unknown; TIDAK retry walau cooldown lewat
    # (dedupe key server belum terbukti)
    acc.update(wd_intent=None, wd_armed=True, wd_error_time=0)

    def post_putus(a, path, body=None, referer=None):
        posts.append(body)
        raise ConnectionError("timeout dummy")
    e._post = post_putus
    hasil = e._withdraw(acc)
    kunci = posts[-1]["key"]
    cek("WD POST ambigu: unknown, intent+key tersimpan",
        hasil["status"] == "unknown" and len(posts) == 1
        and acc["wd_intent"]["status"] == "unknown"
        and acc["wd_intent"]["key"] == kunci and len(kunci) == 32
        and acc["wd_armed"] is False)
    hasil = e._withdraw(acc)
    cek("WD unknown cooldown: tidak POST kedua",
        hasil["status"] == "skip" and len(posts) == 1)
    acc["wd_error_time"] = 0
    acc["wd_intent"]["created_at"] = eng.time.time() - 7200
    e._post = lambda a, path, body=None, referer=None: (
        posts.append(body)
        or {"ok": True, "repeated": True, "withdrawalId": 99,
            "amount": body["amount"]})
    hasil = e._withdraw(acc)
    cek("WD unknown sesudah cooldown: tetap tidak POST ulang",
        hasil["status"] == "unknown" and len(posts) == 1
        and acc["wd_intent"]["key"] == kunci)
    # balance turun di bawah intent: rekonsiliasi, intent bersih
    keadaan["bal"] = 0.20
    acc.update(wd_armed=False, wd_error_time=0, wd_intent={
        "key": "kunci-basi", "amount": 0.50,
        "wallet_masked": eng.mask_wallet(WALLET_API),
        "created_at": eng.time.time() - 7200, "status": "unknown"})
    hasil = e._withdraw(acc)
    cek("WD balance turun: intent rekonsiliasi, submit sisa key baru",
        hasil["status"] == "ok" and posts[-1]["amount"] == 0.20
        and posts[-1]["key"] != "kunci-basi"
        and acc["wd_intent"] is None)

# --- dashboard: reauth / body / XSS / rate limit (stub handler) ---
JAM.reset()
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    mk_acc(st, "korban1")
    mk_acc(st, "tetap1")
    st.save()

    class FakeDashEngine:
        store = st
        running = False

        def stop_account(self, nama):
            return f"{nama} berhenti."

        def auto_wd_semua(self):
            return "cek"

        def delete_account(self, nama):
            a = st.find(nama)
            if a is None:
                return "Akun tidak ada."
            st.accounts.remove(a); st.save()
            return f"Akun {a['nama']} dihapus."

    Handler = dash.make_handler(FakeDashEngine(), "pw-test-123")
    dash.SESSIONS["tok-test"] = {"csrf": "csrf-test",
                                 "created": time.time()}

    def req(path, body=None, raw=None, cookie="panel_session=tok-test",
            content_length=None):
        data = raw if raw is not None else json.dumps(
            body or {}).encode()
        h = object.__new__(Handler)
        h.path = path
        h.headers = {"Cookie": cookie,
                     "Content-Length": str(
                         len(data) if content_length is None
                         else content_length)}
        h.rfile = io.BytesIO(data)
        h.wfile = io.BytesIO()
        h.client_address = ("127.0.0.1", 1234)
        h.requestline = f"POST {path} HTTP/1.1"
        h.request_version = "HTTP/1.1"
        h.close_connection = False
        h._headers_buffer = []
        h.do_POST()
        out = h.wfile.getvalue().decode("utf-8", "ignore")
        return int(out.split()[1]), out.split("\r\n\r\n", 1)[-1], out

    def badan(**kw):
        return {"csrf": "csrf-test", **kw}

    kode, _, _ = req("/api/hapus", badan(username="korban1",
                                         reauth_password="salah"))
    cek("dashboard hapus reauth salah: 403, akun tetap",
        kode == 403 and st.find("korban1") is not None)
    kode, isi, _ = req("/api/export", badan(reauth_password=""))
    cek("dashboard export tanpa reauth: 403, tidak bocor",
        kode == 403 and "sessionid" not in isi)
    kode, isi, _ = req("/api/settings", badan(wd_wallet=WALLET_DUMMY,
                                              reauth_password="salah"))
    cek("dashboard ganti wallet reauth salah: 403, wallet tetap",
        kode == 403 and not st.settings.get("wd_wallet"))
    kode, isi, _ = req("/api/settings", badan(
        wd_wallet=WALLET_DUMMY, reauth_password="pw-test-123"))
    cek("dashboard ganti wallet reauth benar: tersimpan, termasker",
        kode == 200 and st.settings["wd_wallet"] == WALLET_DUMMY
        and WALLET_DUMMY not in isi)
    kode, _, _ = req("/api/hapus", badan(
        username="korban1", reauth_password="pw-test-123"))
    cek("dashboard hapus reauth benar: akun hilang",
        kode == 200 and st.find("korban1") is None)
    kode, isi, _ = req("/api/import", badan(
        reauth_password="pw-test-123",
        text=json.dumps({"accounts": [
            {"nama": "<script>alert(1)</script>"}]})))
    cek("dashboard import username XSS ditolak",
        kode == 200 and "GAGAL" in isi and len(st.accounts) == 1
        and not dash.valid_username("<script>alert(1)</script>")
        and dash.validate_import_text(json.dumps(
            {"accounts": [{"nama": "a/b"}]}))[2] != "")
    cek("dashboard UI esc() buat nama/info/event",
        "function esc(s)" in dash.DASH_HTML
        and "esc(a.nama)" in dash.DASH_HTML
        and "esc(a.info)" in dash.DASH_HTML
        and "esc(e.text)" in dash.DASH_HTML)
    kode, _, _ = req("/api/control", raw=b"x" * 10,
                     content_length=10 ** 9)
    cek("dashboard body kegedean: 413", kode == 413)
    kode, _, _ = req("/api/control", raw=b"{}", content_length="abc")
    cek("dashboard Content-Length invalid: 400", kode == 400)
    kode, _, _ = req("/api/control", raw=b"bukan json")
    cek("dashboard body bukan JSON: 400", kode == 400)
    kode, _, _ = req("/api/control", raw=b"[1,2]")
    cek("dashboard body JSON bukan object: 400", kode == 400)
    kode, _, _ = req("/api/control", {"csrf": "salah",
                                      "action": "stop"})
    cek("dashboard csrf salah: 403", kode == 403)
    kode, _, _ = req("/api/control", badan(action="stop"), cookie="")
    cek("dashboard tanpa sesi: 401", kode == 401)
    # rate limit login: per-IP + global, handler balas 429
    simpan_fails = json.loads(json.dumps(dash.LOGIN_FAILS))
    try:
        dash.LOGIN_FAILS["ips"] = {}
        dash.LOGIN_FAILS["global"] = [0, 0.0, 0.0]
        t0 = time.time()
        for _ in range(5):
            dash._login_failed("1.2.3.4", now=t0)
        cek("rate limit login per-IP sesudah 5 gagal",
            dash._login_locked("1.2.3.4", now=t0) > 0
            and dash._login_locked("5.6.7.8", now=t0) == 0)
        dash._login_success("1.2.3.4")
        cek("rate limit login: sukses membersihkan IP",
            dash._login_locked("1.2.3.4", now=t0) == 0)
        for i in range(20):
            dash._login_failed(f"10.0.0.{i}", now=t0)
        cek("rate limit login global sesudah 20 gagal",
            dash._login_locked("9.9.9.9", now=t0) > 0)
        kode, _, out = req("/login", raw=b"password=pw-test-123",
                           cookie="")
        cek("dashboard login terkunci: 429 + Retry-After",
            kode == 429 and "Retry-After" in out)
    finally:
        dash.LOGIN_FAILS["ips"] = {
            k: list(v) for k, v in simpan_fails["ips"].items()}
        dash.LOGIN_FAILS["global"] = list(simpan_fails["global"])
        dash.SESSIONS.pop("tok-test", None)

# --- stop worker dulu sebelum delete/import ---
JAM.reset()
def worker_terblokir(e, acc):
    mulai, lepas = threading.Event(), threading.Event()

    def jalan(a, gen):
        mulai.set()
        lepas.wait(5)
    e._jalan = jalan
    e.running = True
    with e.lock:
        assert e._submit(acc)
    assert mulai.wait(2)
    return lepas


with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = mk_acc(st, "hapus1")
    e = mk_engine(st)
    lepas = worker_terblokir(e, acc)
    hasil = []
    t = threading.Thread(
        target=lambda: hasil.append(e.delete_account("hapus1")))
    t.start()
    t.join(0.3)
    cek("delete menunggu worker berhenti, akun belum hilang",
        t.is_alive() and st.find("hapus1") is not None
        and "hapus1" in e.deleting)
    lepas.set()
    t.join(5)
    cek("delete selesai sesudah worker keluar",
        not t.is_alive() and st.find("hapus1") is None
        and "hapus1" not in e.deleting
        and hasil and "dihapus" in hasil[0])
    # import mengganti akun yang workernya hidup: sama, ditunggu
    acc = mk_acc(st, "impor1", sessionid="sesi-lama")
    lepas = worker_terblokir(e, acc)
    hasil = []
    teks = json.dumps({"accounts": [{
        "nama": "impor1", "sessionid": "sesi-baru",
        "cookie_kd": "k", "cookie_token": "t"}]})
    t = threading.Thread(
        target=lambda: hasil.append(st.import_json(teks)))
    t.start()
    t.join(0.3)
    cek("import menunggu worker berhenti, sesi lama belum tertimpa",
        t.is_alive() and st.find("impor1")["sessionid"] == "sesi-lama"
        and "impor1" in e.deleting)
    lepas.set()
    t.join(5)
    cek("import selesai sesudah worker keluar, sesi baru masuk",
        not t.is_alive() and hasil == [(0, 1)]
        and st.find("impor1")["sessionid"] == "sesi-baru"
        and "impor1" not in e.deleting)
    # timeout: batal, akun tetap, tetap terblokir dari kerja baru
    acc = st.find("impor1")
    lepas = worker_terblokir(e, acc)
    try:
        e._stop_workers_for(["impor1"], timeout=0.2)
        cek("stop worker timeout: batal + akun tetap terblokir", False)
    except TimeoutError:
        cek("stop worker timeout: batal + akun tetap terblokir",
            st.find("impor1") is not None
            and "impor1" in e.deleting
            and e._submit(acc) is False)
    lepas.set()
    for _ in range(100):
        if "impor1" not in e.threads:
            break
        time.sleep(0.01)
    for _ in range(200):
        if "impor1" not in e.deleting:
            break
        time.sleep(0.01)
    cek("sesudah worker keluar: blokir dilepas watcher",
        "impor1" not in e.deleting)


# --- fix re-review Yus: save fallback, import sesi username,
# replace guard, timeout deleting auto-lepas ---
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = mk_acc(st, "save1", sessionid="sesi-aman")
    st.save()
    isi_lama = open(st.path).read()
    # snapshot selalu gagal (dict berubah saat deepcopy)
    import copy as _copy
    _dc_asli = eng.copy.deepcopy
    def _dc_gagal(x):
        raise RuntimeError("dictionary changed size")
    eng.copy.deepcopy = _dc_gagal
    try:
        try:
            st.save()
            cek("save snapshot gagal: abort, bukan accounts kosong",
                False)
        except RuntimeError:
            cek("save snapshot gagal: abort, bukan accounts kosong",
                open(st.path).read() == isi_lama
                and open(st.path + ".bak").read() == isi_lama)
    finally:
        eng.copy.deepcopy = _dc_asli

    # import sesi username lain ditolak, sesi lama utuh
    e = mk_engine(st)
    _cek_asli = dash.ig.check_account
    dash.ig.check_account = lambda a, proxy=None: {
        "status": "aktif", "username": "orangLain9"}
    try:
        msg = dash.import_sesi(e, {
            "username": "save1", "cookie": "",
            "text": json.dumps({"authorization_data": {
                "sessionid": "sesi-orang", "ds_user_id": 999}})})
    finally:
        dash.ig.check_account = _cek_asli
    cek("import sesi username beda ditolak, sesi lama utuh",
        "GAGAL" in msg and "orangLain9" in msg
        and acc["sessionid"] == "sesi-aman")
    # username di file beda: ditolak tanpa cek jaringan
    msg = dash.import_sesi(e, {
        "username": "save1", "cookie": "",
        "text": json.dumps({"username": "orangLain9",
            "authorization_data": {"sessionid": "sesi-orang"}})})
    cek("import sesi username file beda ditolak",
        "GAGAL" in msg and acc["sessionid"] == "sesi-aman")
    # belum terverifikasi (macet): ditolak, sesi lama utuh
    dash.ig.check_account = lambda a, proxy=None: {
        "status": "macet", "username": ""}
    try:
        msg = dash.import_sesi(e, {
            "username": "save1", "cookie": "",
            "text": json.dumps({"authorization_data": {
                "sessionid": "sesi-baru2"}})})
    finally:
        dash.ig.check_account = _cek_asli
    cek("import sesi belum terverifikasi ditolak",
        "belum terverifikasi" in msg
        and acc["sessionid"] == "sesi-aman")

    # replace_guard: worker hidup ditunggu, blokir lepas sesudah
    lepas = worker_terblokir(e, acc)
    hasil = []
    def _guard():
        with e.replace_guard("save1"):
            hasil.append("save1" in e.deleting)
    t = threading.Thread(target=_guard); t.start(); t.join(0.3)
    cek("replace_guard menunggu worker keluar",
        t.is_alive() and hasil == [])
    lepas.set(); t.join(5)
    cek("replace_guard selesai + blokir lepas",
        hasil == [True] and "save1" not in e.deleting)

    # timeout deleting: watcher melepas otomatis saat worker keluar
    lepas = worker_terblokir(e, acc)
    try:
        e._stop_workers_for(["save1"], timeout=0.2)
    except TimeoutError:
        pass
    cek("timeout: akun terblokir sementara",
        "save1" in e.deleting)
    lepas.set()
    for _ in range(200):
        if "save1" not in e.deleting:
            break
        time.sleep(0.01)
    cek("timeout: blokir auto-lepas sesudah worker keluar",
        "save1" not in e.deleting)


# --- v3 sisa re-review: kapitalisasi, token deleting, proxy
#     impor, reauth rate-limit, password bytes, sesi dashboard ---
JAM.reset()
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = mk_acc(st, "SaveCase1")
    e = mk_engine(st)
    # strip proxy dari session JSON + normalize + export
    sesi_p = eng.parse_session_json(json.dumps({
        "proxy": "http://user:rahasia@host:1234",
        "authorization_data": {"sessionid": "s1"}}))
    acc["settings"] = {"proxy": "http://user:rahasia@host:1234",
                       "uuids": {}}
    cek("proxy sesi impor dibuang (parse+export)",
        "proxy" not in sesi_p["settings"]
        and "rahasia" not in st.export_json())
    cek("proxy settings normalize dibuang",
        "proxy" not in eng.normalize_account(
            {"nama": "x1", "settings": {"proxy": "http://a:b@c"}})
        ["settings"])
    # kapitalisasi: guard nama beda kapital tetap blokir canonical
    with e.replace_guard("savecase1"):
        cek("guard kapitalisasi: canonical terblokir",
            "SaveCase1" in e.deleting)
    cek("guard kapitalisasi: blokir lepas sesudahnya",
        "SaveCase1" not in e.deleting)
    # token: watcher/forget lama tidak melepas blokir baru
    tok_lama = e._stop_workers_for(["SAVECASE1"])["SaveCase1"]
    tok_baru = e._stop_workers_for(["savecase1"])["SaveCase1"]
    e._forget_account("SaveCase1", tok_lama)
    cek("token deleting: forget lama tidak melepas blokir baru",
        "SaveCase1" in e.deleting)
    e._forget_account("SaveCase1", tok_baru)
    cek("token deleting: forget pemilik melepas",
        "SaveCase1" not in e.deleting)
    # mutex replace bersamaan ditolak bersih
    masuk = threading.Event(); lepas2 = threading.Event()
    def _tahan():
        with e.replace_guard("SaveCase1"):
            masuk.set(); lepas2.wait(5)
    t = threading.Thread(target=_tahan); t.start(); masuk.wait(5)
    try:
        with e.replace_guard("savecase1"):
            mutex_ok = False
    except TimeoutError:
        mutex_ok = True
    lepas2.set(); t.join(5)
    cek("replace bersamaan: kedua ditolak, bukan balapan", mutex_ok)
    # import gagal save: rollback + blokir deleting lepas
    st.save()
    isi = st.export_json()
    _save_asli = st.save
    st.save = lambda: (_ for _ in ()).throw(OSError("disk dummy"))
    try:
        st.import_json(isi)
        import_ok = False
    except OSError:
        import_ok = True
    finally:
        st.save = _save_asli
    cek("import gagal save: rollback, deleting tidak macet",
        import_ok and st.find("SaveCase1") is not None
        and "SaveCase1" not in e.deleting)
    # hapus timeout bersih (worker hidup tidak berhenti)
    lepas3 = worker_terblokir(e, acc)
    _stop_asli = e._stop_workers_for
    e._stop_workers_for = lambda names, timeout=0.2: \
        _stop_asli(names, timeout=0.2)
    try:
        msg = e.delete_account("savecase1")
    finally:
        e._stop_workers_for = _stop_asli
    cek("hapus timeout: pesan bersih, akun tetap ada",
        msg.startswith("GAGAL hapus") and st.find("SaveCase1")
        is not None)
    lepas3.set()
    for _ in range(200):
        if "SaveCase1" not in e.deleting:
            break
        time.sleep(0.01)
    cek("hapus timeout: blokir auto-lepas token watcher",
        "SaveCase1" not in e.deleting)
    # password bytes UTF-8 + reauth rate limit
    cek("password non-ASCII bytes",
        dash._password_ok("pässwörd-ü", "pässwörd-ü")
        and not dash._password_ok("pässwörd-ü", "lain")
        and not dash._password_ok(None, "x"))
    dash.REAUTH_FAILS.clear()
    for _ in range(5):
        dash._reauth_failed("1.2.3.4")
    cek("reauth rate-limit sesudah 5 gagal",
        dash._reauth_locked("1.2.3.4") > 0
        and dash._reauth_locked("5.6.7.8") == 0)
    dash._reauth_success("1.2.3.4")
    cek("reauth sukses reset lockout",
        dash._reauth_locked("1.2.3.4") == 0)
    # exception target/proxy/transport = macet, bukan parkir
    cek("exception target/proxy/transport macet",
        all(igmod._classify_error(n, "x") == "macet" for n in (
            "UserNotFound", "MediaNotFound", "ClientProxyError",
            "ConnectTimeout", "SSLError")))




# --- v4 blocker: guard timeout, import tanpa username, mutex
#     delete/import token, pending like invalid, proxy, logout ---
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    acc = mk_acc(st, "v4acc1", sessionid="sesi-lama")
    e = mk_engine(st)
    # 1. replace_guard timeout: blokir TIDAK lepas saat worker hidup
    lepas = worker_terblokir(e, acc)
    _stop_asli = e._stop_workers_for
    e._stop_workers_for = lambda names, timeout=0.2: \
        _stop_asli(names, timeout=0.2)
    try:
        try:
            with e.replace_guard("v4acc1"):
                guard_timeout_ok = False
        except TimeoutError:
            guard_timeout_ok = "v4acc1" in e.deleting
    finally:
        e._stop_workers_for = _stop_asli
    cek("replace_guard timeout: blokir tetap, worker hidup",
        guard_timeout_ok and e._submit(acc) is False)
    lepas.set()
    for _ in range(200):
        if "v4acc1" not in e.deleting:
            break
        time.sleep(0.01)
    cek("replace_guard timeout: watcher lepas sesudah keluar",
        "v4acc1" not in e.deleting)
    # forget tanpa token tidak melepas blokir siapa pun
    tok = e._stop_workers_for(["v4acc1"])["v4acc1"]
    e._forget_account("v4acc1")
    cek("forget tanpa token: blokir tetap", "v4acc1" in e.deleting)
    e._forget_account("v4acc1", tok)
    cek("forget dengan token pemilik: lepas",
        "v4acc1" not in e.deleting)
    # 3. mutex cover delete/import: replace dipegang -> ditolak
    masuk = threading.Event(); bebas = threading.Event()
    def _tahan_v4():
        with e.replace_guard("v4acc1"):
            masuk.set(); bebas.wait(5)
    t = threading.Thread(target=_tahan_v4); t.start()
    masuk.wait(5)
    msg_del = e.delete_account("v4acc1")
    try:
        st.import_json(json.dumps({"accounts": [{
            "nama": "v4acc1", "sessionid": "x",
            "cookie_kd": "k", "cookie_token": "t"}]}))
        import_mutex_ok = False
    except TimeoutError:
        import_mutex_ok = True
    bebas.set(); t.join(5)
    cek("mutex: delete saat replace jalan ditolak bersih",
        msg_del.startswith("GAGAL hapus")
        and st.find("v4acc1") is not None)
    cek("mutex: import saat replace jalan ditolak bersih",
        import_mutex_ok and acc["sessionid"] == "sesi-lama")
    # 2. import sesi tanpa username/filename: guard dari isi JSON
    lepas = worker_terblokir(e, acc)
    hasil = []
    dash.ig.check_account = lambda a, proxy=None: {
        "status": "aktif", "username": "v4acc1"}
    try:
        t = threading.Thread(target=lambda: hasil.append(
            dash.import_sesi(e, {"username": "", "filename": "",
                "cookie": "", "text": json.dumps({
                    "username": "v4acc1",
                    "authorization_data": {
                        "sessionid": "sesi-baru-v4"}})})))
        t.start(); t.join(0.3)
        cek("import sesi tanpa username: worker ditunggu guard",
            t.is_alive() and acc["sessionid"] == "sesi-lama"
            and "v4acc1" in e.deleting)
        lepas.set(); t.join(5)
    finally:
        dash.ig.check_account = _cek_asli
    cek("import sesi tanpa username: selesai sesudah guard",
        hasil and "tersimpan" in hasil[0]
        and acc["sessionid"] == "sesi-baru-v4"
        and "v4acc1" not in e.deleting)
    # 4. pending like invalid diparkir, tidak macet permanen
    acc["pending_task"] = {
        "row": {"id": 424242, "target": "username.polus"},
        "action": "like", "target": "username.polus",
        "attempt": 0, "cooldown_attempt": 0,
        "claimed_at": time.time(), "next_retry_at": 0}
    cek("pending like invalid: dibuang+parkir saat prune",
        e._prune_claimed(acc) is None
        and acc["pending_task"] is None
        and "424242" in str(acc.get("blocked_tasks")))
    # non-blocker: proxy murni rotasi, feedback tetap tidak
    cek("proxy error murni: rotasi IP",
        eng.perlu_ganti_ip("ProxyError: tunnel connection failed")
        and eng.perlu_ganti_ip("407 Proxy Authentication Required")
        and not eng.perlu_ganti_ip(
            "FeedbackRequired proxy error temporarily blocked"))
    cek("tombol logout ada di UI",
        'data-act="logout"' in dash.DASH_HTML
        and "async function logout" in dash.DASH_HTML)

# --- v5: daftar seluruhnya like invalid = tidak busy loop ---
with tempfile.TemporaryDirectory() as td:
    path = os.path.join(td, "accounts.json")
    st = eng.Store(path)
    acc = eng.normalize_account({"nama": "v5acc", "sessionid": "s",
        "cookie_kd": "k", "cookie_token": "t", "account_id": 5})
    acc["_rt"] = {"status": "antri", "target": "-", "info": "",
                  "jeda_sampai": 0, "macet_count": 0}
    st.accounts.append(acc); st.save()
    e = eng.Engine(st, lambda t: None)
    rows = [{"id": 900 + i, "target": f"username{i}.polos",
             "reward": 10 - i, "action": "like", "left": 9999}
            for i in range(6)]
    e._ambil_rows = lambda a, action, page=1: \
        rows if action == "like" and page == 1 else []
    hasil = e._ambil_tugas(acc)
    cek("semua like invalid: kosong (caller istirahat 60s)",
        hasil == [])
    cek("semua like invalid: semua id diblokir persisten",
        all(str(900 + i) in acc["blocked_tasks"] for i in range(6))
        and all(str(900 + i) in
                eng.Store(path).accounts[0]["blocked_tasks"]
                for i in range(6)))
    cek("semua like invalid: ambil ulang tetap kosong",
        e._ambil_tugas(acc) == [])
    rows.append({"id": 999, "reward": 1, "action": "like",
                 "left": 9999,
                 "target": "https://www.instagram.com/p/ABC123xyz/"})
    cek("like invalid+valid: hanya valid yang lolos",
        [t["row"]["id"] for t in e._ambil_tugas(acc)] == [999])

# --- v6: growth_friction_dialog = Feedback-like (live 25 Des) ---
cek("growth friction: ig classify feedback bukan macet/suspend",
    ig._classify_error("UnknownError",
        "growth_friction_dialog") == "feedback"
    and ig._classify_error("UnknownError", "",
        {"error_type": "growth_friction_dialog"}) == "feedback"
    and ig._classify_error("UnknownError", "",
        {"growth_friction_dialog": {"title": "x"}}) == "feedback"
    and not ig.is_suspend_error("UnknownError",
        "growth_friction_dialog"))
cek("growth friction + challenge eksplisit: suspend menang",
    ig._classify_error("UnknownError",
        "growth_friction_dialog",
        {"challenge": {"x": 1}}) == "suspend")
cek("growth friction: engine feedback, no rotasi IP, bukan checkpoint",
    eng.is_feedback("UnknownError: growth_friction_dialog")
    and not eng.is_checkpoint(
        "UnknownError: growth_friction_dialog")
    and not eng.perlu_ganti_ip(
        "UnknownError: growth_friction_dialog 429 proxy error"))

# --- v7: 429 rate-limit bukan Suspend (live 25 Des) ---
cek("429: ig classify macet bukan suspend/stop",
    ig._classify_error("ClientThrottledError",
        "429 Client Error: Too Many Requests") == "macet"
    and not ig.is_suspend_error("ClientThrottledError",
        "429 Too Many Requests", {"challenge": {"x": 1}}))
cek("429: engine bukan checkpoint, TIDAK rotasi IP",
    not eng.is_checkpoint(
        "ClientThrottledError: 429 Too Many Requests")
    and not eng.perlu_ganti_ip(
        "ClientThrottledError: 429 Too Many Requests"))
cek("429 + suspend eksplisit: tetap checkpoint",
    eng.is_checkpoint("AccountSuspended 429"))
_row429 = {"nama": "uji429", "sessionid": "x",
           "cookie_token": "t", "cookie_kd": "k",
           "checkpoint_info":
               "ClientThrottledError: 429 Too Many Requests",
           "checkpoint_recheck_at": 9999999999}
cek("429: parkir Suspend lama dibersihkan saat load",
    eng.normalize_account(_row429)["checkpoint_recheck_at"] == 0)

# --- v7 fix (Yus Jas): fail-closed, circuit, attempt budget ---
cek("proxy fail-closed: on tapi pass kosong = blocked",
    eng.proxy_blocked(dict(pset, proxy_pass=""))
    and eng.proxy_blocked(pset) == []
    and eng.proxy_blocked(dict(pset, proxy_on=False,
                               proxy_pass="")) == [])
cek("IG_ACCOUNT_GONE: checkpoint/freeze, bukan macet",
    eng.is_checkpoint("start: IG_ACCOUNT_GONE")
    and not eng.perlu_ganti_ip("start: IG_ACCOUNT_GONE"))
cek("v10 paralel bebas user (setting 50 dihormati), stagger 2-5 menit",
    eng.DEFAULT_SETTINGS["paralel"] == 3
    and eng.PARALEL_MAX >= 50
    and (eng.STAGGER_MIN, eng.STAGGER_MAX) == (120, 300))
cek("suspend recheck 48 jam", eng.CHECKPOINT_RECHECK == 48 * 3600)
with tempfile.TemporaryDirectory() as td:
    JAM.reset()
    st = eng.Store(os.path.join(td, "accounts.json"))
    st.settings.update(proxy_on=True, proxy_host="h",
                       proxy_port=823, proxy_user="u",
                       proxy_pass="")
    acc = eng.normalize_account(
        {"nama": "fc1", "sessionid": "s", "cookie_kd": "k",
         "cookie_token": "t", "account_id": 1})
    acc["_rt"] = {"status": "antri", "target": "-", "info": "",
                  "jeda_sampai": 0, "macet_count": 0}
    st.accounts.append(acc); st.save()
    e = eng.Engine(st, lambda t: None)
    cek("start ditahan fail-closed, worker tidak jalan direct",
        "fail-closed" in e.start()
        and "fail-closed" in e.start_account("fc1")
        and "fail-closed" in e.restart_idle())
    st.settings["proxy_pass"] = "dummy"
    # attempt budget: 3 attempt/jam habis -> tunggu
    acc["attempt_history"] = [time.time() - 10] * 3
    cek("attempt budget 3/jam: tunggu, gagal pun dihitung",
        e._attempt_wait(acc) > 3000)
    acc["attempt_history"] = [time.time() - 90000] * 5
    cek("attempt budget: attempt lama >24 jam tidak dihitung",
        e._attempt_wait(acc) == 0)
    # circuit breaker: 3 sinyal buruk/jam -> fleet istirahat
    for i in range(3):
        x = eng.normalize_account({"nama": f"cb{i}"})
        x["_rt"] = {"status": "SUSPEND", "target": "-",
                    "info": "", "jeda_sampai": 0,
                    "macet_count": 0}
        x["checkpoint_since"] = time.time()
        st.accounts.append(x)
    e._catat_sinyal_buruk()
    cek("v10 circuit info saja: 3 suspend/jam tidak menahan start",
        e._circuit_until() == 0
        and "Circuit breaker" not in e.start())
    cek("suspend: tidak ada auto-recheck write",
        e._recheck_checkpoint_once() == [])
    # attempt_history persisten lewat save/load
    acc["attempt_history"] = [time.time()]
    st.save()
    cek("attempt_history persisten sesudah restart",
        len(eng.Store(os.path.join(
            td, "accounts.json")).accounts[0]
            ["attempt_history"]) == 1)

# --- v8 fix (blocker Yus): migrasi suspend lama, circuit dari
# insiden lama, canary tunggal global ---
_mig = eng.normalize_account(
    {"nama": "mig1", "checkpoint_info": "AccountSuspended",
     "checkpoint_since": 1000000,
     "checkpoint_recheck_at": 1000000 + 3600})
eng.migrate_checkpoint_lama(_mig)
cek("v8 migrasi: suspend lama v5 -> since+48 jam",
    _mig["checkpoint_recheck_at"] == 1000000 + 48 * 3600)
_mig2 = eng.normalize_account(
    {"nama": "mig2", "checkpoint_info": "AccountSuspended",
     "checkpoint_recheck_at": 1000000 + 3600})
eng.migrate_checkpoint_lama(_mig2)
cek("v8 migrasi: since kosong dipulihkan dari recheck-1 jam",
    _mig2["checkpoint_since"] == 1000000
    and _mig2["checkpoint_recheck_at"] == 1000000 + 48 * 3600)
with tempfile.TemporaryDirectory() as td:
    JAM.reset()
    _now = time.time()
    # State v5: 3 insiden cluster lama, circuit_until masih 0,
    # suspend due sudah lewat. Load harus mengunci fleet.
    _rows = []
    for _i, _dt in enumerate((1800, 1200, 600)):
        _rows.append(
            {"nama": f"lama{_i}", "sessionid": "s",
             "cookie_kd": "k", "cookie_token": "t",
             "account_id": 1,
             "checkpoint_info": "AccountSuspended",
             "checkpoint_since": _now - _dt,
             "checkpoint_recheck_at": _now - _dt + 3600})
    _rows.append({"nama": "can1", "sessionid": "s",
                  "cookie_kd": "k", "cookie_token": "t",
                  "account_id": 2})
    _rows.append({"nama": "can2", "sessionid": "s",
                  "cookie_kd": "k", "cookie_token": "t",
                  "account_id": 3, "enabled": False,
                  "feedback_info": "FeedbackRequired",
                  "feedback_since": _now - 300,
                  "feedback_until": _now + 3600})
    with open(os.path.join(td, "accounts.json"), "w") as f:
        json.dump({"settings": {"circuit_until": 0},
                   "accounts": _rows}, f)
    st = eng.Store(os.path.join(td, "accounts.json"))
    cek("v8 migrasi load: recheck lama diperpanjang 48 jam",
        all(a["checkpoint_recheck_at"]
            == a["checkpoint_since"] + 48 * 3600
            for a in st.accounts[:3]))
    e = eng.Engine(st, lambda t: None)
    _submit = []
    e._submit = lambda a: _submit.append(a["nama"]) or True
    cek("v10 circuit info saja: insiden lama tidak mengunci load",
        e._circuit_until() == 0
        and "Circuit breaker" not in e.start())
    cek("v10 canary dihapus: manual pertama jalan, tanpa kunci",
        "mulai jalan" in e.start_account("can1")
        and not st.settings.get("canary_nama")
        and not st.settings.get("canary_until"))
    _can2 = st.find("can2")
    cek("v10 canary dihapus: COBA LAGI akun lain juga boleh",
        "mulai jalan" in e.start_account("can2")
        and _submit[-2:] == ["can1", "can2"])
    cek("v10 circuit longgar: start massal + Jalankan Ulang jalan",
        "Circuit breaker" not in e.start()
        and "Circuit breaker" not in e.restart_idle())
    # legacy canary lama di state tidak memblokir sesudah restart
    st.settings["canary_nama"] = "can1"
    st.settings["canary_until"] = _now + 24 * 3600
    st.save()
    st2 = eng.Store(os.path.join(td, "accounts.json"))
    e2 = eng.Engine(st2, lambda t: None)
    e2._submit = lambda a: _submit.append(a["nama"]) or True
    cek("v10 canary lama persisten tidak memblokir COBA LAGI",
        "mulai jalan" in e2.start_account("can2")
        and _submit[-1] == "can2")
    cek("v10 paralel setting 50 tidak dipotong semaphore",
        eng.PARALEL_MAX >= 50)
with tempfile.TemporaryDirectory() as td:
    JAM.reset()
    _now = time.time()
    st = eng.Store(os.path.join(td, "accounts.json"))
    _susp = mk_acc(st, "suspmanual",
                   checkpoint_info="AccountSuspended",
                   checkpoint_since=_now - 50 * 3600,
                   checkpoint_recheck_at=_now - 49 * 3600)
    _susp["_rt"]["status"] = "SUSPEND"
    _sehat = mk_acc(st, "sehat1")
    st.save()
    e = eng.Engine(st, lambda t: None)
    _submit = []
    e._submit = lambda a: _submit.append(a["nama"]) or True
    e.start()
    cek("v8 suspend manual-only: due lewat tidak ikut start",
        _submit == ["sehat1"]
        and _susp["_rt"]["status"] == "SUSPEND")
    e.running = True
    _sehat["_rt"]["status"] = "follow"
    e.aktif["sehat1"] = e.generation
    e.restart_idle()
    cek("v8 suspend manual-only: Jalankan Ulang melewati",
        _submit == ["sehat1"])
    cek("v8 suspend manual-only: tidak claim/kerjakan tugas",
        e._ambil_tugas(_susp) == []
        and e._kerjakan(_susp, {"row": {"id": 1},
                                "action": "follow"},
                        "target") == ("suspend", False))
    e._jalan(_susp, e.generation)
    cek("v8 suspend manual-only: worker berhenti di tab Suspend",
        _susp["_rt"]["status"] == "SUSPEND")
    # cluster insiden yang sudah lama lewat: tidak mengunci lagi
    for _i in range(3):
        _x = mk_acc(st, f"tua{_i}")
        _x["checkpoint_since"] = _now - 7 * 3600 + _i * 600
    st.settings["circuit_until"] = 0
    cek("v8 circuit: cluster lama >6 jam tidak mengunci ulang",
        e._evaluasi_circuit(now=_now) <= _now)

# --- v9: IP keluar proxy per akun di card (cache) ---
_ipacc = {"nama": "ip1", "proxy_salt": 2}
cek("v9 ip: valid_ip menolak teks bebas",
    eng.valid_ip("203.0.113.7") == "203.0.113.7"
    and eng.valid_ip("bukan-ip") == ""
    and eng.valid_ip("1.2.3.4;rm") == "")
cek("v9 ip: cache tampil selama TTL + salt sama",
    eng.set_proxy_ip_cache(_ipacc, "203.0.113.7", now=1000)
    == "203.0.113.7"
    and eng.proxy_ip_cache(_ipacc, now=1000 + 49 * 60)
    == "203.0.113.7")
cek("v9 ip: cache kedaluwarsa tidak tampil",
    eng.proxy_ip_cache(
        _ipacc, now=1000 + eng.PROXY_IP_CACHE_TTL + 1) == "")
_ipacc["proxy_salt"] = 3
cek("v9 ip: salt berubah (GANTI IP) cache lama tidak tampil",
    eng.proxy_ip_cache(_ipacc, now=1000) == "")
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    st.settings.update(proxy_on=True, proxy_host="gw.example",
                       proxy_port=10000, proxy_user="user__cr.id",
                       proxy_pass="rahasia-dummy")
    _a = mk_acc(st, "ipcard1")
    e = eng.Engine(st, lambda t: None)
    _calls = []
    class _R:
        status_code = 200
        text = "198.51.100.9"
    _orig_get = eng.requests.get
    eng.requests.get = lambda url, **kw: _calls.append(
        (url, kw.get("proxies"))) or _R()
    try:
        _ip = e.refresh_proxy_ip(_a)
        _ip2 = e.refresh_proxy_ip(_a)
    finally:
        eng.requests.get = _orig_get
    cek("v9 ip: refresh via proxy akun + cache, 1 request saja",
        _ip == _ip2 == "198.51.100.9" and len(_calls) == 1
        and "sessid." in _calls[0][1]["https"]
        and "rahasia-dummy" in _calls[0][1]["https"])
    import dashboard as dash
    _st = dash.status_dict(e)
    _row = [x for x in _st["accounts"]
            if x["nama"] == "ipcard1"][0]
    cek("v9 ip: status card bawa IP, tanpa password proxy",
        _row["proxy_ip"] == "198.51.100.9"
        and "rahasia-dummy" not in json.dumps(_st))
    cek("v9 ip: card HTML ada baris IP proxy",
        "IP proxy:" in dash.DASH_HTML
        and "belum dicek" in dash.DASH_HTML)
    st.settings["proxy_on"] = False
    _a["proxy_ip"] = ""
    cek("v9 ip: proxy mati tidak request",
        e.refresh_proxy_ip(_a) == "" and len(_calls) == 1)

# --- export akun aktif ke Panel Steel ---
with tempfile.TemporaryDirectory() as td:
    st = eng.Store(os.path.join(td, "accounts.json"))
    st.settings.update(proxy_pass="rahasia-dummy", wd_wallet="0xrahasia")
    def _mk(nama, **kw):
        a = mk_acc(st, nama); a.update(kw); return a
    _mk("aktif1")
    _mk("aktif2"); st.accounts[-1]["_rt"]["status"] = "jeda"
    _mk("fb1", feedback_until=9999999999)
    _mk("sp1", checkpoint_recheck_at=9999999999)
    _mk("mati1", sesi_mati=True)
    _mk("off1", enabled=False)
    _mk("macet1"); st.accounts[-1]["_rt"]["status"] = "macet"
    _mk("stop1"); st.accounts[-1]["_rt"]["status"] = "STOP"
    _out = json.loads(st.export_aktif_steel_json())
    _nama = sorted(x["nama"] for x in _out["accounts"])
    cek("export aktif: hanya akun aktif", _nama == ["aktif1", "aktif2"])
    cek("export aktif: format panel-steel",
        _out["app"] == "panel-steel" and _out["version"] == 2
        and all(x["sessionid"] and x["cookie_token"] and x["cookie_kd"]
                for x in _out["accounts"]))
    cek("export aktif: tanpa proxy_pass/wallet",
        "rahasia-dummy" not in json.dumps(_out)
        and "0xrahasia" not in json.dumps(_out))

print()
print("SEMUA LULUS" if not gagal else f"GAGAL: {gagal}")
sys.exit(1 if gagal else 0)
