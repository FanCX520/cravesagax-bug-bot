#!/usr/bin/env bash
# Install / refresh the bot as a systemd system service with heartbeat watchdog.
# Idempotent: safe to re-run to restore the service (e.g. after a VM replacement).
set -euo pipefail
BASE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$BASE/data"
for unit in cravesagax-tg-bot.service cravesagax-tg-bot-watchdog.service cravesagax-tg-bot-watchdog.timer; do
  sed "s|__BASE__|$BASE|g" "$BASE/systemd/$unit" > "/etc/systemd/system/$unit"
done
# On the Muse VM, outbound HTTPS goes through the runtime egress proxy.
# systemd services do not inherit the shell proxy environment, so point
# the unit at the runtime-maintained environment file when it exists.
if [ -f /etc/environment.d/80-hatch-egress.conf ]; then
  mkdir -p /etc/systemd/system/cravesagax-tg-bot.service.d
  cat > /etc/systemd/system/cravesagax-tg-bot.service.d/proxy.conf <<'EOF'
[Service]
EnvironmentFile=/etc/environment.d/80-hatch-egress.conf
Environment=SSL_CERT_FILE=/run/hatch/egress-tls/ca-bundle.pem
EOF
fi
if [ ! -f /etc/cravesagax-tg-bot.env ] && [ ! -f /etc/environment.d/80-hatch-egress.conf ]; then
  echo "提示：自托管需要 Bot token。创建 /etc/cravesagax-tg-bot.env，内容一行："
  echo "  CRAVE_TG_BOT_TOKEN=<BotFather 给的 token>"
  echo "然后 chmod 600 /etc/cravesagax-tg-bot.env 再重启服务。"
fi
systemctl daemon-reload
systemctl enable --now cravesagax-tg-bot.service
systemctl enable --now cravesagax-tg-bot-watchdog.timer
sleep 3
systemctl --no-pager status cravesagax-tg-bot.service | head -n 12
echo "--- heartbeat ---"
cat "$BASE/data/heartbeat.json" 2>/dev/null || echo "(not written yet)"
