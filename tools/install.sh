#!/usr/bin/env bash
# KHP Telegram sales bot — one-command install on the Panel VPS
# (Ubuntu 20.04). Run as root:
#   bash install.sh
# Then fill in /opt/khp-sales-bot/.env (BOT_TOKEN + PANEL_PASSWORD)
# and start the service. See README.md.
set -e
REPO_DIR=/opt/khp-sales-bot
REPO_URL=https://github.com/ahssoe93-wq/khp-tg-sales-bot.git

echo "== apt packages (tesseract OCR + tools) =="
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq python3-venv python3-pip curl \
    tesseract-ocr tesseract-ocr-mya libzbar0 git

echo "== repo =="
if [ -d "$REPO_DIR/.git" ]; then
    git -C "$REPO_DIR" pull --ff-only
else
    git clone "$REPO_URL" "$REPO_DIR"
fi
cd "$REPO_DIR"

echo "== python venv + deps =="
python3 -m venv venv
./venv/bin/pip install -q --upgrade pip
./venv/bin/pip install -q -r requirements.txt
# sslocal (test-connect) — classic shadowsocks client.
./venv/bin/pip install -q "shadowsocks==2.8.2" || {
    echo "pip shadowsocks failed — trying shadowsocks-rust binary"
    curl -sL -o /tmp/ss-rust.tar.xz \
      https://github.com/shadowsocks/shadowsocks-rust/releases/download/v1.21.2/shadowsocks-v1.21.2.x86_64-unknown-linux-musl.tar.xz
    tar -xf /tmp/ss-rust.tar.xz -C /tmp
    install -m 755 /tmp/sslocal /usr/local/bin/sslocal
}

echo "== .env =="
if [ ! -f .env ]; then
    cp .env.example .env
    echo "EDIT /opt/khp-sales-bot/.env now (BOT_TOKEN + PANEL_PASSWORD), then:"
    echo "  systemctl enable --now khp-sales-bot"
else
    echo ".env already exists — leaving it alone."
fi

echo "== systemd unit =="
cp khp-sales-bot.service /etc/systemd/system/khp-sales-bot.service
systemctl daemon-reload
systemctl enable khp-sales-bot || true

echo "== self-test (dry-run, no Telegram, no panel writes) =="
./venv/bin/python bot.py --dry-run || {
    echo "DRY-RUN FAILED — check .env (PANEL_PASSWORD) and the output above."
    exit 1
}
echo
echo "DONE. Fill in .env, then: systemctl start khp-sales-bot"
echo "Check it: systemctl status khp-sales-bot ; tail -f data/bot.log"
