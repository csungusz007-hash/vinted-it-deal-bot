#!/usr/bin/env bash
# Vinted IT-figyelő Discord-bot telepítése Linux szerverre (Ubuntu / Oracle Cloud).
# Indítás a szerveren:  bash <(curl -fsSL https://raw.githubusercontent.com/csungusz007-hash/vinted-it-deal-bot/main/server/install.sh)
set -euo pipefail

REPO=https://github.com/csungusz007-hash/vinted-it-deal-bot.git
APP="$HOME/vinted-it-deal-bot"
DATA="$HOME/vinted-data"
VENV="$HOME/vf-venv"

echo "== Csomagok telepítése =="
sudo apt-get update -y -qq
sudo apt-get install -y -qq python3-venv git curl >/dev/null

echo "== Program letöltése =="
if [ -d "$APP/.git" ]; then git -C "$APP" pull --ff-only; else git clone -q "$REPO" "$APP"; fi
python3 -m venv "$VENV"
"$VENV/bin/pip" install -q -U pip discord.py

mkdir -p "$DATA"
if [ ! -s "$DATA/bot.env" ]; then
  echo
  echo "Illeszd be a Discord-bot tokenjét (nem fog látszani gépelés közben), majd nyomj Entert:"
  read -rs TOKEN
  echo
  [ -n "$TOKEN" ] || { echo "Nem kaptam tokent, kilépek."; exit 1; }
  printf 'DISCORD_TOKEN=%s\nVF_DATA=%s\n' "$TOKEN" "$DATA" > "$DATA/bot.env"
  chmod 600 "$DATA/bot.env"
fi

echo "== Szolgáltatás beállítása (0-24 futás, újraindulás hiba után) =="
sudo tee /etc/systemd/system/vinted-bot.service >/dev/null <<EOF
[Unit]
Description=Vinted IT-figyelő Discord-bot
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$APP
EnvironmentFile=$DATA/bot.env
ExecStart=$VENV/bin/python -u discord_bot.py
Restart=always
RestartSec=15

[Install]
WantedBy=multi-user.target
EOF

# Automatikus frissítés: óránként megnézi a GitHubot, és ha van új verzió, frissít és újraindul.
sudo tee /etc/systemd/system/vinted-bot-update.service >/dev/null <<EOF
[Unit]
Description=Vinted IT-figyelő frissítése a GitHubról

[Service]
Type=oneshot
ExecStart=/bin/bash -c 'cd $APP && sudo -u $USER git fetch -q && if [ "\$(sudo -u $USER git rev-parse HEAD)" != "\$(sudo -u $USER git rev-parse @{u})" ]; then sudo -u $USER git pull -q --ff-only && systemctl restart vinted-bot; fi'
EOF

sudo tee /etc/systemd/system/vinted-bot-update.timer >/dev/null <<EOF
[Unit]
Description=Vinted IT-figyelő óránkénti frissítése

[Timer]
OnBootSec=5min
OnUnitActiveSec=1h

[Install]
WantedBy=timers.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now vinted-bot.service vinted-bot-update.timer
sudo systemctl restart vinted-bot.service
sleep 8
echo
sudo systemctl --no-pager --lines=15 status vinted-bot.service || true
echo
echo "Kész. Napló: journalctl -u vinted-bot -f    Leállítás: sudo systemctl stop vinted-bot"
