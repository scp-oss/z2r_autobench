#!/bin/bash
# hs-sync (основной сервер, раз в 5 мин): копия Headscale (база, ключи, конфиг, сертификат) на резервные узлы.
# Настройки — /etc/hs-mesh.json.
set -e
J=/etc/hs-mesh.json; q(){ python3 -c "import json,sys;c=json.load(open('$J'));print(eval(sys.argv[1]))" "$1"; }
S=$(q 'c["server"]'); D=$(q 'c.get("headscale_dir","/opt/headscale")'); T=$(mktemp -d); trap 'rm -rf $T' EXIT
mkdir -p $T/lib $T/config $T/certs/live/$S
python3 -c "import sqlite3;s=sqlite3.connect('$D/lib/db.sqlite');d=sqlite3.connect('$T/lib/db.sqlite');s.backup(d);d.close()"
cp $D/lib/noise_private.key $D/lib/derp_server_private.key $T/lib/ 2>/dev/null || cp $D/lib/noise_private.key $T/lib/
cp $D/config/config.yaml $D/config/derp.yaml $T/config/
cp -L $D/le/live/$S/fullchain.pem $D/le/live/$S/privkey.pem $T/certs/live/$S/
export SSHPASS=$(cat "$(q 'c["ssh_pass_file"]')")
q '"\n".join(n["role"]+" "+n["ssh"] for n in c["standby"])' | while read -r role ssh; do
  tar czf - -C $T . | "$ssh" /usr/local/sbin/hs-standby-receive || echo "$role: копия не доставлена"
done
