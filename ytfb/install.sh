#!/bin/bash
# ytfb — обход блокировок по адресу (надстройка над zapret/zator). Установка/обновление:  sudo ./install.sh
# Режим по умолчанию — reject (только zapret). Режим tunnel — после настройки /etc/ytfb/exit.json: ytfb-mode tunnel
set -e
D="$(cd "$(dirname "$0")" && pwd)"
[ "$(id -u)" = 0 ] || { echo "нужен root"; exit 1; }
need=(); for b in conntrack traceroute nft python3; do command -v $b >/dev/null || need+=($b); done
if [ ${#need[@]} -gt 0 ]; then
  pk=(); for b in "${need[@]}"; do case $b in nft) pk+=(nftables);; *) pk+=($b);; esac; done
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "${pk[@]}" >/dev/null
fi
install -d -m700 /etc/ytfb; install -d /var/lib/ytfb
install -m755 "$D/ytfb-detect.py" "$D/ytfb-sync.py" /usr/local/sbin/
install -m755 "$D/ytfb-net.sh" /usr/local/sbin/ytfb-net
install -m755 "$D/ytfb-mode" /usr/local/sbin/ytfb-mode
install -m644 "$D/ytfb-tunnel.nft" "$D/ytfb-reject.nft" /etc/ytfb/
install -m644 "$D"/systemd/ytfb-* /etc/systemd/system/
[ -f /etc/ytfb/mode ] || echo reject > /etc/ytfb/mode
# xray для режима tunnel: из 3x-ui, системный или заданный вручную в /etc/ytfb/xray.env
if [ ! -f /etc/ytfb/xray.env ]; then
  for x in /usr/local/x-ui/bin/xray-linux-amd64 /usr/local/bin/xray /usr/bin/xray; do [ -x "$x" ] && { echo "XRAY_BIN=$x" > /etc/ytfb/xray.env; break; }; done
  [ -f /etc/ytfb/xray.env ] || echo "XRAY_BIN=/usr/local/bin/xray" > /etc/ytfb/xray.env
fi
# старая раскладка (до модуля): /usr/local/sbin/ytfb-net.sh
rm -f /usr/local/sbin/ytfb-net.sh /etc/ytfb/ytfb.nft
sed -i 's#/usr/local/sbin/ytfb-net.sh#/usr/local/sbin/ytfb-net#' /etc/systemd/system/ytfb-net.service
systemctl daemon-reload
systemctl enable ytfb-net ytfb-detect >/dev/null 2>&1
systemctl restart ytfb-net ytfb-detect
if [ "$(cat /etc/ytfb/mode)" = tunnel ]; then
  python3 /usr/local/sbin/ytfb-sync.py || true
  systemctl enable --now ytfb-xray ytfb-sync.timer >/dev/null 2>&1; systemctl restart ytfb-xray
else
  systemctl disable --now ytfb-xray ytfb-sync.timer >/dev/null 2>&1 || true
fi
# обход по доменам: только если задан список /etc/ytfb/domains.txt
install -d /usr/local/lib/ytfb
install -m755 "$D/ytfb-dns.py" /usr/local/lib/ytfb/
systemctl daemon-reload
if [ -f /etc/ytfb/domains.txt ]; then
  systemctl enable ytfb-dns >/dev/null 2>&1; systemctl restart ytfb-dns
else
  systemctl disable --now ytfb-dns >/dev/null 2>&1 || true
fi
# ytfb-ui: страница для списка доменов и поиска связанных доменов сайта (нужны node и google-chrome)
install -d /usr/local/lib/ytfb/ui
install -m644 "$D"/ui/server.py "$D"/ui/discover.mjs "$D"/ui/index.html /usr/local/lib/ytfb/ui/
systemctl daemon-reload
if [ -f /etc/ytfb/domains.txt ]; then
  systemctl enable ytfb-ui >/dev/null 2>&1; systemctl restart ytfb-ui
else
  systemctl disable --now ytfb-ui >/dev/null 2>&1 || true
fi
echo "ytfb установлен. $(ytfb-mode)"
