# Panel Tugas — dashboard monitoring

## Pasang 1 perintah (VPS Ubuntu)

Perintahnya sama buat instal baru dan update. Installer mendeteksi
sendiri modenya dan mencetaknya di awal:
**MODE: INSTAL BARU** atau **MODE: UPDATE**.

### Instal baru (buat teman / orang lain, fresh)

Tempel 1 baris ini di terminal VPS kamu sendiri:

```bash
curl -fsSL https://raw.githubusercontent.com/Egipriyanto5/panel-tugas/main/install.sh | bash
```

- Installer mencetak **MODE: INSTAL BARU**, download kode, lalu
  minta kamu **buat password dashboard sendiri** (input tersembunyi,
  diketik 2 kali buat konfirmasi).
- **Tidak ada password bawaan/default.** Password yang kamu buat di
  situ hanya ada di VPS kamu, tidak sama dengan punya orang lain.
- Data mulai kosong (belum ada akun), proxy mati. Akun, cookie, dan
  proxy kamu isi sendiri lewat dashboard setelah login.
- Tiap VPS berdiri sendiri: password, data akun, dan proxy
  masing-masing, tidak nyampur dengan instalasi orang lain.
- Selesai, installer mencetak alamat dashboard-nya. Kalau tidak
  kebuka, buka port TCP 18081 di firewall VPS kamu.

### Update (yang sudah terpasang)

Jalankan perintah yang sama persis di VPS yang sudah ada Panel
Tugas-nya:

```bash
curl -fsSL https://raw.githubusercontent.com/Egipriyanto5/panel-tugas/main/install.sh | bash
```

- Installer mencetak **MODE: UPDATE**.
- Kode diperbarui + layanan di-restart. **Data akun, password
  dashboard, dan setting proxy yang sudah tersimpan dipertahankan**
  — password tidak ditanya lagi, tidak perlu isi proxy ulang.
- Aman dijalankan kapan pun ada versi baru.

Cara manual (instal baru maupun update):

```bash
git clone https://github.com/Egipriyanto5/panel-tugas.git
cd panel-tugas && bash install.sh
```

---


Versi VPS dari aplikasi Panel Tugas di HP. **Telegram tidak wajib.**
Semua kontrol bisa lewat dashboard web di browser: tambah akun,
login akun + 2FA, pasang cookie, jalan/stop, status real-time,
export/import, daftar kejadian terakhir (suspend/macet/sesi mati).

Telegram sifatnya opsional: kalau token + ID Telegram diisi di `.env`,
bot Telegram ikut jalan buat notifikasi + perintah chat. Kalau
dikosongkan, Telegram OFF dan mode dashboard saja yang jalan.

## Yang harus disiapkan

1. VPS Ubuntu (RAM 2 GB cukup) atau Docker.
2. Password dashboard buatanmu sendiri (kuat, tidak dipakai di
   tempat lain).
3. (Opsional, kalau mau notifikasi Telegram) Bot dari @BotFather +
   ID Telegram kamu.

## Langkah 1 (OPSIONAL) — bikin bot di BotFather, lewati kalau tanpa Telegram

1. Buka Telegram, cari **@BotFather**, kirim `/newbot`.
2. Kasih nama bot, lalu username bot (harus diakhiri `bot`).
3. BotFather kasih **token**, bentuknya seperti `123456789:AAE...`.
   Token ini rahasia, jangan dikirim ke siapa pun, jangan ditempel di chat
   mana pun selain file `.env` di VPS kamu sendiri.

## Langkah 2 (OPSIONAL) — cari ID Telegram kamu

1. Buka Telegram, cari **@userinfobot**, kirim `/start`.
2. Dia balas angka ID kamu, contoh `6189716838`. Itu yang diisi ke
   `ADMIN_IDS`.

## Langkah 3 — install di VPS (pilih A atau B)

### A. Docker (paling gampang)

Upload file `panel-tugas.zip` ke VPS, lalu tempel 1 blok ini di terminal VPS:

```bash
apt-get update && apt-get install -y unzip docker.io docker-compose-v2 || apt-get install -y docker-compose
unzip panel-tugas.zip && cd panel-tugas
cp .env.example .env
nano .env
```

Di editor nano, isi baris password dashboard ini (ganti tulisan
besarnya dengan password buatanmu). Baris Telegram boleh dibiarkan
komentar/kosong kalau tanpa Telegram:

```
TELEGRAM_BOT_TOKEN=ISI_TOKEN_BOT_DARI_BOTFATHER
ADMIN_IDS=ISI_ID_TELEGRAM_KAMU
DASHBOARD_PASSWORD=<redacted>

Simpan: tekan `Ctrl+O`, Enter, lalu `Ctrl+X`. Terus jalankan:

```bash
docker compose up -d --build
docker compose logs -f
```

Tanda berhasil mode dashboard: muncul `Telegram OFF, mode dashboard
saja` dan `Dashboard web jalan di port 18081`. Tekan `Ctrl+C` buat
keluar dari log (bot tetap jalan di latar belakang). Kalau Telegram
diisi, tanda berhasilnya `Bot jalan: nama_bot_kamu` + pesan
"Panel Tugas nyala" di Telegram.

### B. Tanpa Docker (venv + systemd)

Upload file `panel-tugas.zip` ke VPS, lalu tempel 1 blok ini:

```bash
apt-get update && apt-get install -y unzip python3 python3-venv
mkdir -p /opt && unzip panel-tugas.zip -d /opt && cd /opt/panel-tugas
python3 -m venv venv && venv/bin/pip install -r requirements.txt
cp .env.example .env
nano .env
```

Isi `.env` sama seperti di atas (password dashboard; token + ID
Telegram opsional), simpan `Ctrl+O`, Enter,
`Ctrl+X`. Terus:

```bash
cp panel-tugas.service /etc/systemd/system/
systemctl daemon-reload && systemctl enable --now panel-tugas
journalctl -u panel-tugas -f
```

Tanda berhasil sama: `Telegram OFF, mode dashboard saja` +
`Dashboard web jalan di port 18081` (atau `Bot jalan: ...` kalau
Telegram diisi).

## Langkah 4 — pakai dashboard-nya (tanpa Telegram)

1. Di browser HP, buka `http://IP-VPS-KAMU:18081` (ganti IP-VPS-KAMU
   dengan IP publik VPS kamu), login pakai password dashboard.
2. Isi form **Tambah Akun**: username IG, password, kunci TOTP 2FA
   (kosongkan kalau tanpa 2FA), cookie layanan. Tekan
   **LOGIN + TAMBAH AKUN**, tunggu sampai ada tulisan hasilnya
   (login bisa 1 menit). Password & kunci TOTP tidak disimpan.
3. Akun yang sesinya sudah ada di Termux/HP bisa lewat form
   **Import Sesi (instagrapi JSON)**: isi username, tempel isi file
   session JSON atau pilih file `.json`-nya, cookie layanan boleh
   sekalian. Tanpa login password. File session itu akses login,
   jangan dikirim ke siapa pun. Akun yang sama jangan dijalankan
   di HP dan VPS bersamaan.
4. Tekan **JALANKAN SEMUA**. Kartu akun bergerak real-time: status,
   jeda hitung mundur, Q/A/R, balance. **STOP SEMUA** menghentikan
   semua akun.
5. Tiap kartu akun punya tombol sendiri: **STOP AKUN** mematikan
   akun itu saja (akun lain tetap jalan; misalnya akun yang kena
   action block), **JALANKAN AKUN** menyalakan lagi akun itu saja.
   Akun yang dimatikan manual tetap berhenti walau **JALANKAN
   SEMUA** ditekan, sampai kamu nyalakan lagi dari kartunya.
   Akun berstatus STOP (action block/suspend) punya tombol
   **COBA LAGI** buat mencoba lagi setelah istirahat.
   Akun **SESI MATI** (sesi IG mati/terblokir) ditandai badge
   merah di kartunya dan punya tombol **PERBAIKI SESI**: form
   Import Sesi terbuka dengan username terisi, cukup pilih file
   session IG baru, kolom cookie kosongkan saja (cookie pr.social
   lama tetap dipakai), tekan **IMPORT SESI** — akun otomatis
   coba jalan lagi tanpa tombol tambahan.
   Tombol lain di kartu: **GANTI IP** (ganti IP proxy sticky akun
   itu saja kalau IP-nya lagi jelek, mis. error koneksi berulang;
   akun lain tidak berubah, akunnya di-restart biar IP baru
   langsung kepakai), **Pasang/Ganti Cookie**, **Hapus Akun**.
   Error 429 (Too Many Requests): akun istirahat 6 jam TANPA
   ganti IP dan TANPA retry follow (rotasi identitas saat
   throttling memperberat pola). Error koneksi proxy murni
   (mis. `ClientConnectionError`/SSL) boleh ganti IP otomatis
   maks 1x per tugas / 1x per hari. Action block
   (`FeedbackRequired`/`growth_friction_dialog`) freeze di tab
   Feedback; suspend/challenge/`IG_ACCOUNT_GONE` istirahat
   48 jam di tab Suspend TANPA auto-recheck write — perbaiki
   manual di Ig Hub / COBA LAGI sesudahnya. Proxy NYALA tapi
   belum lengkap = panel tidak jalan sama sekali (fail-closed,
   tidak direct IP VPS). Paralel bebas diatur di Setting (mis. 50), stagger awal
   2-5 menit, budget percobaan tulis IG 3/jam + 30/hari per
   akun (gagal ikut dihitung, persisten), fleet 9/jam.
   >=3 akun kena suspend/feedback/429 dalam 1 jam = circuit
   breaker: fleet istirahat 6 jam (dihitung juga dari insiden
   lama di data tersimpan saat panel baru nyala). Suspend lama
   dari versi sebelumnya dimigrasi ke istirahat 48 jam dan
   sesudahnya manual-only: tidak pernah jalan otomatis lagi,
   hanya COBA LAGI manual. v10: kunci canary 24 jam dihapus;
   saat circuit aktif JALANKAN massal ditahan, tapi COBA LAGI
   manual per akun tetap boleh jalan.
   Card tiap akun menampilkan IP keluar proxy-nya (dicek
   lewat proxy akun itu saat worker-nya jalan, cache 50
   menit; belum pernah jalan = "belum dicek").
6. **EXPORT SEMUA AKUN** download file backup; **IMPORT** buat
   memasukkan file backup dari aplikasi HP / VPS lain.
7. **Riwayat** di bawah: catatan suspend, sesi mati,
   macet, laporan tiap jam.
8. **Proxy Instagram (residential)** di bagian Setting: IP VPS
   (datacenter) sering kena rate-limit Instagram (error 429
   `ClientThrottledError`), beda dengan IP HP. Isi host, port,
   username, password proxy residential (mis. DataImpulse:
   host `gw.dataimpulse.com`, port `823`, username pakai akhiran
   negara seperti `__cr.id`), centang **Proxy NYALA**, tekan
   **SIMPAN SETTING**, lalu **TES PROXY** buat memastikan IP
   keluarnya bukan IP VPS. Tiap akun otomatis dapat IP sticky
   sendiri yang tetap ±60 menit. Hanya trafik Instagram yang
   lewat proxy; layanan tugas tetap langsung. Berlaku mulai akun
   dijalankan berikutnya — akun yang sedang jalan perlu di-stop
   lalu dijalankan lagi. Password proxy hanya disimpan di server,
   tidak ditampilkan lagi, dan tidak ikut file export; kosongkan
   kolomnya kalau tidak mau mengganti yang sudah tersimpan.
9. **Auto WD (USDT BEP20)** nyala secara bawaan, tanpa isi
   apa-apa: wallet tujuan diambil otomatis dari wallet yang
   terdaftar di akun pr.social itu sendiri (pastikan tiap akun
   sudah daftar wallet di halaman Dompet pr.social). Balance
   akun lewat **$0.10**, panel langsung withdraw otomatis
   (jumlah dibulatkan ke bawah ke sen), tanpa tombol manual.
   Dicek tiap balance diperbarui, sesudah tugas, tiap **CEK**,
   dan berkala tiap 5 menit; hasilnya (jumlah + ID withdrawal,
   wallet tersamar) muncul di Riwayat dan tercatat
   permanen di bagian **Log Withdraw** terpisah (file
   `data/wd-log.json`, maks 500 catatan): ada total terkirim
   hari ini + total semua, filter Terkirim/Sudah diajukan/
   Error/Dilewati, dan tombol **EXPORT LOG WD** (JSON, wallet
   cuma ujung tersamar). Akun yang
   withdraw-nya di-pause/cooldown/dibatasi otomatis ditunda.
   Di Setting ada kolom **Wallet override** opsional kalau mau
   semua akun WD ke satu wallet lain (isi `HAPUS` buat
   menghapus override); override hanya disimpan di server dan
   **tidak ikut file export**. Matikan lewat centang
   **Auto WD NYALA** lalu SIMPAN SETTING.
10. Kalau halaman tidak kebuka padahal log bilang jalan: buka port
   TCP `18081` di firewall Tencent Cloud (inbound dari `0.0.0.0/0`).

Muse bisa bantu memantau dashboard ini: kasih tahu Muse alamatnya
(`IP-VPS:18081`), nanti Muse membuka halamannya dan kamu yang
memasukkan password-nya sendiri lewat kolom aman yang Muse siapkan.
**Jangan pernah menulis password dashboard (atau password/TOTP/cookie
akun) di chat.**

## Langkah 4b (OPSIONAL) — pakai bot Telegram-nya

Kirim `/start` ke bot kamu. Perintah utama:

- `/tambah` — tambah akun. Bot tanya satu-satu: username IG, password,
  kunci TOTP 2FA, lalu cookie layanan. **Pesan password, TOTP, dan
  cookie langsung dihapus bot setelah dibaca**, tidak disimpan, tidak
  dicatat. Yang disimpan hanya sesi login akun.
  - Kunci TOTP = kode rahasia authenticator (huruf panjang), bukan kode
    6 digit. Kalau akun tanpa 2FA, kirim tanda `-`.
  - Cookie layanan: buka layanan di browser HP/PC, login akun itu,
    export cookie pakai ekstensi cookie-editor (format JSON), tempel
    hasilnya ke bot.
- `/jalan` — mulai kerja semua akun LENGKAP.
- `/stop` — berhenti.
- `/status` — dashboard: balance total, per akun status, progres x/240,
  Q (queued), A (approved), R (review), sisa jeda, target.
- `/laporan` — laporan lengkap sekarang juga.
- `/akun` — daftar akun + keadaan (BELUM LOGIN / BELUM COOKIE / LENGKAP /
  SESI MATI).
- `/cookie <username>` — pasang/ganti cookie akun itu.
- `/hapus <username>` — hapus akun (ada tombol konfirmasi).
- `/cek` — paksa update balance/A/R sekarang.
- `/paralel 50` — berapa akun jalan bareng (bebas diatur user).
- `/batas jam 10`, `/batas hari 240`, `/batas jeda 6` — batas tugas
  per jam, per hari, jeda antar tugas (menit). Sama seperti aplikasi.
- `/laporan_jam 1` — laporan otomatis tiap 1 jam. `0` = mati.
- `/export` — bot kirim file backup semua akun.
- **Import**: kirim file backup itu ke bot (sebagai dokumen), semua akun
  langsung masuk. File export dari aplikasi Panel Tugas di HP juga bisa
  di-import ke sini, dan sebaliknya.

Notifikasi otomatis ke kamu: akun STOP/suspend/challenge, sesi mati,
macet berulang, plus laporan tiap jam (akun jalan, tugas 24 jam, balance,
daftar bermasalah).

## Dashboard web real-time (kayak aplikasi)

Selain Telegram, ada dashboard web yang angkanya bergerak sendiri tiap
detik: kartu per akun, status jeda/follow/like/macet, hitung mundur
jeda, Q/A/R, balance, plus tombol JALANKAN / CEK / STOP dan setting.

Dashboard ini sekarang jadi kontrol utama, bukan cuma pantauan:
tambah akun, pasang/ganti cookie, hapus akun, export/import semua
dari browser. Telegram boleh tidak dipakai sama sekali.

Cara menyalakan:

1. Buka file `.env`, cari baris ini:

   ```
   DASHBOARD_PASSWORD=ISI_PASSWORD_DASHBOARD_KAMU
   ```

   Ganti `ISI_PASSWORD_DASHBOARD_KAMU` dengan password buatanmu sendiri,
   yang kuat dan tidak dipakai di tempat lain. Contoh bentuknya:
   `DASHBOARD_PASSWORD=password-kuat-buatanmu-sendiri`
   (itu contoh, jangan pakai persis tulisan contoh ini).
   Port-nya boleh tetap `DASHBOARD_PORT=18081`.
2. Restart bot: `docker compose up -d --build` (Docker) atau
   `systemctl restart panel-tugas` (systemd).
   Tanda berhasil: di log muncul `Dashboard web jalan di port 18081`.
   Password dashboard WAJIB diisi buat mode tanpa Telegram. Kalau
   password belum diisi dan Telegram juga kosong, program berhenti
   dan log menjelaskan yang harus diisi.
3. Di browser HP, buka `http://IP-VPS-KAMU:18081`
   (ganti IP-VPS-KAMU dengan IP publik VPS kamu), lalu login pakai
   password dashboard tadi.
4. Kalau halamannya tidak kebuka padahal log bilang jalan: port 18081
   kemungkinan tertutup firewall. Di panel Tencent Cloud, buka menu
   Firewall, tambah aturan masuk (inbound) TCP port `18081` dari
   `0.0.0.0/0`, lalu coba lagi.

Penting: dashboard menampilkan nama akun dan balance, dan tombolnya
bisa menjalankan/menghentikan bot. Pakai password yang kuat, jangan
bagikan link + password-nya ke siapa pun. Sesi, cookie, dan file data
akun TIDAK bisa diakses lewat dashboard.

## Keamanan — baca ini

- File export = akses login SEMUA akun. Jangan dikirim ke siapa pun,
  jangan taruh di chat/grup. Simpan di tempat aman.
- Password, kunci TOTP, dan cookie hanya diisi di form dashboard
  kamu sendiri (atau chat bot Telegram kamu, yang langsung menghapus
  pesannya). Jangan tempel di chat lain, termasuk chat dengan Muse.
- Token bot dan password dashboard hanya di file `.env` di VPS kamu.
- Dashboard web: password kuat (installer minta minimal 12 karakter),
  jangan bagikan link + password-nya. Login salah berulang dikunci
  otomatis per IP + global (backoff).
- **HTTP tidak terenkripsi — risiko diterima pemilik (keputusan Egi, 25 Des 2026: tetap HTTP publik).** Default dashboard terbuka di
  `http://IP-VPS:18081` biar gampang diakses, tapi password, cookie
  sesi, dan isi form bisa disadap di jalur jaringan. Pilihan aman,
  urut dari paling gampang:
  1. **SSH tunnel** (tanpa domain): isi `DASHBOARD_BIND=127.0.0.1`
     di `.env`, restart, tutup port 18081 di firewall, lalu dari
     komputer/HP: `ssh -L 18081:127.0.0.1:18081 user@IP-VPS` dan
     buka `http://127.0.0.1:18081`.
  2. **Tailscale/VPN**: sama, `DASHBOARD_BIND=127.0.0.1` atau bind
     ke IP Tailscale VPS, akses lewat jaringan privat saja.
  3. **HTTPS reverse proxy** (punya domain): `DASHBOARD_BIND=127.0.0.1`,
     `DASHBOARD_TRUST_PROXY=1`, proxy (Caddy/Nginx) meneruskan
     `https://domain-kamu` ke `127.0.0.1:18081` dengan header
     `X-Forwarded-Proto: https`. Cookie sesi otomatis jadi `Secure`.
     `DASHBOARD_TRUST_PROXY=1` hanya kalau proxy itu punyamu sendiri.
  Selama masih HTTP publik, batasi port 18081 di firewall ke IP kamu
  saja kalau bisa.

- Sesi dashboard: kedaluwarsa absolut 7 hari, idle 12 jam,
  maks 5 sesi (yang tertua dicabut), logout POST+CSRF.
  Re-auth export/import/hapus/wallet dikunci berulang salah
  (rate-limit per IP), password dibandingkan sebagai bytes UTF-8.
- Import session JSON/backup: proxy bawaan file dibuang, yang
  dipakai hanya proxy panel. Target like username polos ditolak
  (bukan shortcode). WD status unknown tidak pernah di-submit
  ulang (dedupe key server belum terbukti); bersih lewat
  rekonsiliasi balance saja.
- Aksi sensitif di dashboard (export/import semua akun, hapus akun,
  ganti wallet override) minta password dashboard ulang.
- Data akun tersimpan di folder `data/accounts.json` di VPS. Backup folder
  itu kalau pindah VPS, atau pakai `/export` lalu import di tempat baru.
- Semua akun keluar dari 1 IP VPS. Jangan jalankan akun yang sama di HP
  dan VPS bersamaan (dobel tugas). Akun tumbal saja, jangan akun utama.
- Login jangan beruntun cepat; 1 akun dulu, lihat hasilnya, baru tambah.

## Kalau bermasalah

- Dashboard tidak kebuka: cek log ada `Dashboard web jalan di port
  18081`, password di `.env` sudah diganti dari tulisan ISI_..., dan
  port 18081 sudah dibuka di firewall.
- Bot Telegram tidak balas (kalau dipakai): cek `ADMIN_IDS` di `.env`
  sudah ID kamu yang benar, lalu restart.
- Lihat log: `docker compose logs -f` atau `journalctl -u panel-tugas -f`.
- Akun macet terus: lihat tulisan alasannya di `/status`.
- Update bot: ganti file, restart. Folder `data/` jangan dihapus.
- Docker error permission di `data/`: container jalan non-root
  (uid 10001), jalankan `sudo chown -R 10001:10001 data` lalu
  `docker compose up -d` lagi. Installer 1 perintah sudah
  melakukan ini otomatis.
