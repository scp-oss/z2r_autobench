#!/bin/bash
# ytfb-net up|down — nft-правила и маршрутизация ytfb.
# Режим в /etc/ytfb/mode: reject (по умолчанию: только zapret, заблокированные адреса сбрасываются)
#                          tunnel (заблокированное уводится в xray с внешним выходом, см. exit.json).
MODE=$(cat /etc/ytfb/mode 2>/dev/null || echo reject)
case "$1" in
up)
  if [ "$MODE" = tunnel ]; then
    nft -f /etc/ytfb/ytfb-tunnel.nft
    ip rule show | grep -q "lookup 100" || ip rule add fwmark 0x1000/0x1000 lookup 100 priority 5100
    ip route replace local 0.0.0.0/0 dev lo table 100
    # постоянный обход: /etc/ytfb/static.txt — «адрес/подсеть [fwd] # комментарий»;
    # fwd — только для транзита (устройства за сервером), собственные службы сервера не трогаются
    if [ -f /etc/ytfb/static.txt ]; then
      sed -e "s/#.*//" /etc/ytfb/static.txt | while read -r n flag; do
        [ -z "$n" ] && continue
        if [ "$flag" = fwd ]; then nft add element inet ytfb fwd4 { "$n" }; else nft add element inet ytfb fb4 { "$n" timeout 3650d }; fi
      done
    fi
  else
    nft -f /etc/ytfb/ytfb-reject.nft
    ip rule del fwmark 0x1000/0x1000 lookup 100 2>/dev/null
    ip route del local 0.0.0.0/0 dev lo table 100 2>/dev/null
  fi
  sysctl -qw net.netfilter.nf_conntrack_acct=1 net.netfilter.nf_conntrack_timestamp=1
  ;;
down)
  nft delete table inet ytfb 2>/dev/null
  ip rule del fwmark 0x1000/0x1000 lookup 100 2>/dev/null
  ip route del local 0.0.0.0/0 dev lo table 100 2>/dev/null
  ;;
esac
