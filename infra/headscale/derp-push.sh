#!/bin/bash
# derp-push.sh [install] — доставляет derper и сертификаты на DERP-узлы (standby в /etc/hs-mesh.json), перезапускает при изменении
J=/etc/hs-mesh.json; q(){ python3 -c "import json,sys;c=json.load(open('$J'));print(eval(sys.argv[1]))" "$1"; }
export SSHPASS=$(cat "$(q 'c["ssh_pass_file"]')")
MODE=$1; LE=$(q 'c.get("headscale_dir","/opt/headscale")')/le/live; BIN=${DERPER_BIN:-/root/derper-build/derper}
q '"\n".join(n["role"]+" "+n["derp"]+" "+str(n["derp_port"])+" "+n["ssh"] for n in c["standby"])' | while read -r ROLE H P W; do
  if [ "$MODE" = install ]; then
    $W 'mkdir -p /opt/derper/certs && cat > /opt/derper/derper.new && chmod 755 /opt/derper/derper.new && mv /opt/derper/derper.new /opt/derper/derper' < $BIN
    $W "cat > /etc/systemd/system/derper-hs.service" <<U
[Unit]
Description=DERP relay for Headscale mesh ($H:$P, TCP only)
After=network-online.target tailscaled-hs.service
[Service]
ExecStart=/opt/derper/derper -a :$P -http-port -1 -certmode manual -certdir /opt/derper/certs -hostname $H -stun -stun-port 3478 -verify-clients -socket /run/tailscale-hs.sock
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
U
  fi
  new=$(cat $LE/$H/fullchain.pem $LE/$H/privkey.pem | sha256sum | cut -c1-16)
  old=$($W "cat /opt/derper/certs/.sum 2>/dev/null" </dev/null)
  if [ "$new" != "$old" ]; then
    $W "umask 077; cat > /opt/derper/certs/$H.crt" < $LE/$H/fullchain.pem
    $W "umask 077; cat > /opt/derper/certs/$H.key" < $LE/$H/privkey.pem
    $W "echo $new > /opt/derper/certs/.sum; systemctl daemon-reload; systemctl enable derper-hs >/dev/null 2>&1; systemctl restart derper-hs" </dev/null
    echo "$ROLE: сертификат обновлён, derper перезапущен"
  fi
  [ "$MODE" = install ] && echo "$ROLE derper: $($W 'systemctl daemon-reload; systemctl restart derper-hs; sleep 2; systemctl is-active derper-hs' </dev/null)"
done
exit 0
