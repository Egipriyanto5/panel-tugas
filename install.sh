#!/usr/bin/env bash
# Panel Tugas - installer 1 perintah untuk VPS Ubuntu/Debian.
# Cara pakai (tempel di terminal VPS):
#   curl -fsSL https://raw.githubusercontent.com/Egipriyanto5/panel-tugas/main/install.sh | bash
# Aman dijalankan ulang: update kode + restart, data/ dan .env tidak dihapus.
# Dua mode, terdeteksi otomatis:
#   INSTAL BARU - belum ada .env: buat password dashboard sendiri,
#                 data kosong, proxy mati. Tidak ada password bawaan.
#   UPDATE      - .env sudah ada: data/.env/proxy dipertahankan,
#                 password tidak ditanya lagi.
set -euo pipefail

REPO_URL="https://github.com/Egipriyanto5/panel-tugas.git"
DIR="${PANEL_DIR:-$HOME/panel-tugas}"

# --- Deteksi mode di awal ---
if [ -f "$DIR/.env" ] && grep -q '^DASHBOARD_PASSWORD=.' "$DIR/.env" \
   && ! grep -q 'ISI_PASSWORD' "$DIR/.env"; then
  PANEL_MODE="UPDATE"
else
  PANEL_MODE="INSTAL BARU"
fi
if [ -z "${PANEL_IN_REPO:-}" ]; then
echo "=================================================="
if [ "$PANEL_MODE" = "UPDATE" ]; then
  echo " MODE: UPDATE (sudah terpasang)"
  echo " Data akun, password dashboard, dan proxy yang sudah"
  echo " tersimpan dipertahankan. Password tidak ditanya lagi."
else
  echo " MODE: INSTAL BARU (fresh)"
  echo " Kamu akan buat password dashboard sendiri, data mulai"
  echo " kosong, proxy mati. Tidak ada password bawaan."
fi
echo "=================================================="
fi

# Kalau dijalankan lewat pipe (curl | bash), file ini tidak ada di disk:
# clone / update repo dulu, lalu jalankan installer dari dalam repo.
if [ ! -f "$(dirname "$0")/bot.py" ] || [ -z "${PANEL_IN_REPO:-}" ]; then
  if [ -d "$DIR/.git" ]; then
    echo "==> Update kode di $DIR"
    git -C "$DIR" pull --ff-only || true
  elif [ -f "$DIR/bot.py" ]; then
    echo "==> Folder $DIR sudah ada, pakai yang itu"
  else
    echo "==> Download kode ke $DIR"
    command -v git >/dev/null || { sudo apt-get update -qq && sudo apt-get install -y -qq git; }
    git clone "$REPO_URL" "$DIR"
  fi
  cd "$DIR"
  PANEL_IN_REPO=1 PANEL_MODE="$PANEL_MODE" exec bash "$DIR/install.sh"
fi

cd "$DIR"
mkdir -p data

# --- .env: tanya password dashboard kalau belum ada (input tersembunyi) ---
if [ ! -f .env ] || ! grep -q '^DASHBOARD_PASSWORD=.' .env \
   || grep -q 'ISI_PASSWORD' .env; then
  echo ""
  echo "Buat password dashboard (yang kuat, jangan dipakai di tempat lain)."
  echo "Ketik passwordnya lalu Enter. Hurufnya tidak kelihatan, itu normal."
  printf "Password dashboard: "
  read -rs DASH_PW < /dev/tty; echo
  printf "Ulangi password: "
  read -rs DASH_PW2 < /dev/tty; echo
  if [ -z "$DASH_PW" ] || [ "$DASH_PW" != "$DASH_PW2" ]; then
    echo "Password kosong / tidak sama. Jalankan installer lagi ya."
    exit 1
  fi
  cat > .env <<EOF
DASHBOARD_PASSWORD=$DASH_PW
DASHBOARD_PORT=18081
EOF
  chmod 600 .env
  echo "==> .env tersimpan"
fi
PORT="$(grep -E '^DASHBOARD_PORT=' .env | cut -d= -f2 || echo 18081)"
PORT="${PORT:-18081}"

# --- Jalankan: Docker kalau ada, selain itu venv + systemd ---
if command -v docker >/dev/null && docker compose version >/dev/null 2>&1; then
  echo "==> Docker ketemu, build + jalan"
  docker compose up -d --build
  echo "==> Log: docker compose logs -f   (di folder $DIR)"
else
  if command -v docker >/dev/null; then
    echo "==> Docker ada tapi plugin compose tidak ada, pakai venv + systemd"
  else
    echo "==> Docker tidak ada, pakai venv + systemd"
  fi
  command -v python3 >/dev/null || { sudo apt-get update -qq && sudo apt-get install -y -qq python3 python3-venv; }
  # venv rusak/sisa gagal (pip tidak ada) -> buat ulang. Kalau
  # ensurepip tidak ada, pasang python3-venv dulu lewat apt.
  if [ ! -x venv/bin/pip ]; then
    rm -rf venv
    if ! python3 -m venv venv 2>/dev/null; then
      echo "==> Pasang python3-venv dulu"
      sudo apt-get update -qq
      sudo apt-get install -y -qq python3-venv || \
        sudo apt-get install -y -qq "python3.$(python3 -c 'import sys;print(sys.version_info[1])')-venv"
      rm -rf venv
      python3 -m venv venv
    fi
  fi
  venv/bin/pip install -q --upgrade pip
  venv/bin/pip install -q -r requirements.txt
  # systemd unit menunjuk ke folder ini
  sed "s|/opt/panel-tugas|$DIR|g" panel-tugas.service | sudo tee /etc/systemd/system/panel-tugas.service >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl enable panel-tugas >/dev/null 2>&1 || true
  sudo systemctl restart panel-tugas
  echo "==> Log: journalctl -u panel-tugas -f"
fi

sleep 3
IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
echo ""
echo "=================================================="
echo " BERHASIL. Dashboard:  http://$IP:$PORT"
if [ "$PANEL_MODE" = "UPDATE" ]; then
  echo " Login pakai password dashboard kamu yang lama."
else
  echo " Login pakai password yang barusan kamu buat."
fi
echo " Kalau tidak kebuka: buka port TCP $PORT di firewall VPS"
echo " (Tencent Cloud: Firewall > tambah aturan inbound TCP $PORT)."
echo "=================================================="
