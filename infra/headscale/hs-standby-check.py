#!/usr/bin/env python3
"""hs-standby-check (резервные узлы, каждые 30 с). Очерёдность: основной сервер → standby[0] → standby[1] … (/etc/hs-mesh.json).
Роль узла — /etc/hs-standby.role (поле role в standby).
Запуск: ни один сервер выше по очереди не отвечает start_after проверок подряд.
Остановка: сервер выше по очереди отвечает OK_N проверок подряд."""
import json, os, socket, subprocess, sys, time
sys.path.insert(0, "/usr/local/lib/hs-mesh"); from hs_mesh import SERVER, PORT, STANDBY
D = '/opt/headscale-standby'; ST = '/var/lib/hs-standby.json'; NAME = 'hs-standby'
ROLE = open('/etc/hs-standby.role').read().strip()
ME = [n["role"] for n in STANDBY].index(ROLE)
START_N = int(STANDBY[ME]["start_after"]); OK_N = 4
def log(*a): print(time.strftime('%F %T'), *a, flush=True)
def a_records(name):
    try: return {a[4][0] for a in socket.getaddrinfo(name, PORT, socket.AF_INET)}
    except Exception: return set()
def healthy(ip):
    r = subprocess.run(['curl', '-s', '-m', '6', '-o', '/dev/null', '-w', '%{http_code}', '--resolve', f'{SERVER}:{PORT}:{ip}',
                        f'https://{SERVER}:{PORT}/health'], capture_output=True, text=True).stdout
    return r == '200'
st = json.load(open(ST)) if os.path.exists(ST) else {}
st.setdefault('fail', 0); st.setdefault('ok', 0)
hs = a_records(SERVER); derp = {n["role"]: a_records(n["derp"]) for n in STANDBY}
if hs: st['primary'] = sorted(hs - set().union(*derp.values()))
for r, ips in derp.items():
    if ips: st[r] = sorted(ips)
higher = st.get('primary', []) + [ip for n in STANDBY[:ME] for ip in st.get(n["role"], [])]
up = any(healthy(ip) for ip in higher)
running = subprocess.run(['docker', 'inspect', '-f', '{{.State.Running}}', NAME], capture_output=True, text=True).stdout.strip() == 'true'
if up: st['ok'] += 1; st['fail'] = 0
else: st['fail'] += 1; st['ok'] = 0
if not up and st['fail'] >= START_N and not running:
    if not os.path.exists(f'{D}/lib/db.sqlite'): log('серверы выше по очереди недоступны, но копии нет')
    else:
        age = int(time.time()) - int(open(f'{D}/synced_at').read() or 0)
        subprocess.run(['docker', 'rm', '-f', NAME], capture_output=True)
        r = subprocess.run(['docker', 'run', '-d', '--name', NAME, '--restart', 'no', '--network', 'host',
                            '-v', f'{D}/config:/etc/headscale', '-v', f'{D}/lib:/var/lib/headscale', '-v', f'{D}/run:/var/run/headscale',
                            '-v', f'{D}/certs:/certs:ro', 'headscale/headscale:0.26.1', 'serve'], capture_output=True, text=True)
        log(f'[{ROLE}] не отвечают {higher} уже {st["fail"]*30} с → резервный Headscale запущен (копия {age} с назад)', r.stderr.strip()[:200])
elif up and st['ok'] >= OK_N and running:
    subprocess.run(['docker', 'stop', NAME], capture_output=True)
    log(f'[{ROLE}] сервер выше по очереди снова отвечает → резервный Headscale остановлен')
with open(ST, 'w') as f: json.dump(st, f)
