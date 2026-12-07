#!/bin/sh
# hs-cert-renew (основной сервер, раз в сутки): продление сертификатов (certbot DNS-01 Cloudflare), при обновлении — перезапуск headscale и раздача на DERP-узлы
J=/etc/hs-mesh.json
S=$(python3 -c "import json;print(json.load(open('$J'))['server'])"); D=$(python3 -c "import json;print(json.load(open('$J')).get('headscale_dir','/opt/headscale'))")
before=$(stat -c %Y $D/le/live/$S/fullchain.pem)
docker run --rm -v $D/le:/etc/letsencrypt -v $D/cf.ini:/cf.ini:ro certbot/dns-cloudflare:latest renew -q
after=$(stat -c %Y $D/le/live/$S/fullchain.pem)
[ "$before" = "$after" ] || docker restart headscale
/usr/local/sbin/derp-push.sh
