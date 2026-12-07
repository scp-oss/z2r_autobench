#!/usr/bin/env python3
# hs-ddns (основной сервер, раз в 5 мин): A-записи сети Headscale в Cloudflare (без прокси):
#   <server>         = внешний IP основного сервера + резервных узлов, у которых проброшен порт Headscale
#   <derp> узлов     = их внешние IP (узнаются по ssh)
# Настройки — /etc/hs-mesh.json.
import json, re, subprocess, urllib.request, sys, socket
sys.path.insert(0, "/usr/local/lib/hs-mesh"); from hs_mesh import CFG, SERVER, PORT, STANDBY, cf_email
ZONE = CFG["dns"]["zone"]
K = open(CFG["dns"]["cf_key_file"]).read().strip()
E = cf_email()
def api(m, p, b=None):
    r = urllib.request.Request('https://api.cloudflare.com/client/v4' + p, method=m, data=json.dumps(b).encode() if b else None,
        headers={'X-Auth-Email': E, 'X-Auth-Key': K, 'Content-Type': 'application/json'})
    return json.load(urllib.request.urlopen(r, timeout=20))
isip = lambda v: bool(re.fullmatch(r'\d+\.\d+\.\d+\.\d+', v or ''))
def local_ip():
    for u in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"):
        try:
            v = urllib.request.urlopen(u, timeout=10).read().decode().strip()
            if isip(v): return v
        except Exception: pass
def remote_ip(wrapper):
    try:
        v = subprocess.run([wrapper, 'curl -s -m 8 https://api.ipify.org || curl -s -m 8 https://icanhazip.com'], capture_output=True, text=True, timeout=40,
                           env={'SSHPASS': open(CFG["ssh_pass_file"]).read().strip(), 'PATH': '/usr/bin:/bin'}).stdout.strip()
        return v if isip(v) else None
    except Exception: return None
def forwarded(ip, port=PORT):
    # порт проброшен до узла: соединение принято или сброшено (RST), а не тишина
    s = socket.socket(); s.settimeout(5)
    try: s.connect((ip, port)); return True
    except ConnectionRefusedError: return True
    except Exception: return False
    finally: s.close()
ips = {n["role"]: remote_ip(n["ssh"]) for n in STANDBY}
# server: основной + резервы, если у них проброшен порт (их headscale запущен только при аварии)
records = {SERVER: lambda: [x for x in [local_ip()] + [ips[n["role"]] if ips[n["role"]] and forwarded(ips[n["role"]]) else None for n in STANDBY] if x]}
for n in STANDBY: records[n["derp"]] = (lambda r: lambda: ips[r])(n["role"])
z = api('GET', f'/zones?name={ZONE}')['result'][0]['id']
for name, src in records.items():
    want = src(); want = [want] if isinstance(want, str) else (want or [])
    if not want: print(name, "нет IP, пропуск"); continue
    ex = api('GET', f'/zones/{z}/dns_records?name={name}&type=A')['result']
    have = {r['content']: r for r in ex}
    for ip in want:
        if ip not in have:
            print("added", name, ip, api('POST', f'/zones/{z}/dns_records', {"type": "A", "name": name, "content": ip, "proxied": False, "ttl": 120, "comment": CFG["dns"].get("comment", "headscale mesh")})['success'])
    for ip, r in have.items():
        if ip not in want: print("removed", name, ip, api('DELETE', f"/zones/{z}/dns_records/{r['id']}")['success'])
