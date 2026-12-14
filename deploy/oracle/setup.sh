#!/usr/bin/env bash
# Run once on the Oracle Ubuntu VM:  sudo bash setup.sh
# It installs Python, creates the bot user, installs dependencies (including
# BGE-M3 semantic search, which fits the 12GB Always Free VM), and registers
# the systemd service. It does NOT set secrets: edit /opt/telegram-rag-bot/.env
# yourself afterwards (bot token, ADMIN_IDS, ALLOWED_IDS), then:
#   sudo systemctl start telegram-rag-bot
set -euo pipefail

APP_DIR=/opt/telegram-rag-bot
SRC_DIR="$(cd "$(dirname "$0")/../.." && pwd)"

apt-get update
apt-get install -y python3 python3-venv python3-pip rsync

id tgbot >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin tgbot
mkdir -p "$APP_DIR"
rsync -a --exclude .venv --exclude data/library.db "$SRC_DIR"/ "$APP_DIR"/
mkdir -p "$APP_DIR/data/sources/incoming"

python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt" sentence-transformers numpy

if [ ! -f "$APP_DIR/.env" ]; then
  cp "$APP_DIR/.env.example" "$APP_DIR/.env"
  sed -i 's/^ENABLE_EMBEDDINGS=.*/ENABLE_EMBEDDINGS=1/' "$APP_DIR/.env"
  echo "Created $APP_DIR/.env with ENABLE_EMBEDDINGS=1 - fill in the token and ids."
fi

chown -R tgbot:tgbot "$APP_DIR"
chmod 600 "$APP_DIR/.env"
cp "$SRC_DIR/deploy/oracle/telegram-rag-bot.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable telegram-rag-bot
echo "Done. Edit $APP_DIR/.env, then: systemctl start telegram-rag-bot && journalctl -u telegram-rag-bot -f"
