#!/usr/bin/env python3
"""exits-local: свои зарубежные выходы узла — сам, без отдельного сервера с 3x-ui.
Раз в час: качает подписку (/etc/exits-local/sub.json: url, hwid, ua), разбирает vless-ссылки в выходы xray,
проверяет каждый реальным скачиванием и пишет /etc/exits-local/config.json:
  балансиры EXIT-FAST (самые быстрые, смесь протоколов) и EXIT-<страна> (рабочие сейчас).
ytfb берёт выходы оттуда (exit.json: config_cmd = cat config.json, balancer = EXIT-FAST)."""
import json, os, re, sys, time, fcntl, base64, statistics, subprocess, urllib.request, urllib.parse, concurrent.futures as cf

D = '/etc/exits-local'; SUB = f'{D}/sub.json'; LINKS = f'{D}/links.txt'; OUT = f'{D}/config.json'
VAR = '/var/lib/exits-local'; STATE = f'{VAR}/state.json'; REPORT = f'{VAR}/report.json'; TESTCFG = f'{VAR}/test.json'
XRAY = dict(l.strip().split('=', 1) for l in open('/etc/ytfb/xray.env') if '=' in l).get('XRAY_BIN', '/usr/local/bin/xray')
MARK = 8192             # как у ytfb: трафик выходов не заворачивается обратно в tproxy
COUNTRY = {'польша': 'PL', 'чехия': 'CZ', 'австрия': 'AT', 'сша': 'US', 'чикаго': 'US', 'сингапур': 'SG',
           'швейцария': 'CH', 'финляндия': 'FI', 'франция': 'FR', 'испания': 'ES', 'великобритания': 'GB',
           'израиль': 'IL', 'нидерланды': 'NL', 'германия': 'DE', 'индия': 'IN', 'япония': 'JP',
           'эстония': 'EE', 'швеция': 'SE', 'италия': 'IT', 'латвия': 'LV', 'литва': 'LT', 'турция': 'TR'}
MIN_MBIT, DL_BYTES, FAST_N, FAST_PER_TYPE, PAR, KEEP = 3.0, 4_000_000, 12, 6, 8, 6
DRY = '--dry' in sys.argv

def log(*a): print(time.strftime('%F %T'), *a, flush=True)

def fetch_links():
    s = json.load(open(SUB))
    try:
        r = urllib.request.urlopen(urllib.request.Request(s['url'], headers={'User-Agent': s.get('ua', '3x-ui'), 'x-hwid': s['hwid']}), timeout=30).read().decode()
        t = r if '://' in r else base64.b64decode(r.strip() + '==').decode(errors='ignore')
        links = [l.strip() for l in t.splitlines() if l.startswith('vless://')]
        if len(links) >= 5:
            with open(LINKS + '.tmp', 'w') as f: f.write('\n'.join(links))
            os.chmod(LINKS + '.tmp', 0o600); os.replace(LINKS + '.tmp', LINKS)
            return links, 'подписка'
        log(f'подписка вернула {len(links)} ссылок — беру сохранённые')
    except Exception as e:
        log('подписка недоступна:', e)
    return (open(LINKS).read().split() if os.path.exists(LINKS) else []), 'кэш'

def slug(s):
    s = re.sub(r'[^\w\s|-]', '', s, flags=re.U).strip().lower()
    return re.sub(r'[\s|_]+', '-', s).strip('-')

def parse(link):
    u = urllib.parse.urlsplit(link); q = dict(urllib.parse.parse_qsl(u.query, keep_blank_values=True))
    remark = urllib.parse.unquote(u.fragment or '')
    m = re.match(r'[а-яёa-z]+', remark.split('|')[-1].strip().lower()) if '|' in remark else None
    cc = COUNTRY.get(m.group(0)) if m else None   # «Нидерланды ^~2~^» → нидерланды
    net, sec = q.get('type', 'tcp'), q.get('security', 'none')
    st = {'network': net, 'security': sec, 'sockopt': {'mark': MARK}}
    if net == 'tcp': st['tcpSettings'] = {'header': {'type': q.get('headerType', 'none')}}
    elif net == 'grpc': st['grpcSettings'] = {'serviceName': q.get('serviceName', ''), 'multiMode': q.get('mode') == 'multi', 'authority': q.get('authority', '')}
    elif net == 'ws': st['wsSettings'] = {'path': q.get('path', '/'), 'host': q.get('host', '')}
    elif net == 'httpupgrade': st['httpupgradeSettings'] = {'path': q.get('path', '/'), 'host': q.get('host', '')}
    elif net == 'xhttp':
        st['xhttpSettings'] = {'path': q.get('path', '/'), 'host': q.get('host', ''), 'mode': q.get('mode', 'auto')}
        if q.get('extra'): st['xhttpSettings']['extra'] = json.loads(q['extra'])
    else: return None
    if sec == 'tls':
        st['tlsSettings'] = {'serverName': q.get('sni', ''), 'fingerprint': q.get('fp', ''),
                             'alpn': [a for a in q.get('alpn', '').split(',') if a],
                             'pinnedPeerCertSha256': q.get('pcs', ''), 'verifyPeerCertByName': q.get('vcn', ''),
                             'allowInsecure': q.get('allowInsecure') in ('1', 'true')}
        if q.get('ech'): st['tlsSettings']['echConfigList'] = q['ech']
    elif sec == 'reality':
        st['realitySettings'] = {'serverName': q.get('sni', ''), 'fingerprint': q.get('fp', 'chrome'), 'publicKey': q.get('pbk', ''),
                                 'shortId': q.get('sid', ''), 'spiderX': q.get('spx', ''), 'mldsa65Verify': q.get('pqv', '')}
    elif sec != 'none': return None
    if q.get('fm'): st['finalmask'] = json.loads(q['fm'])
    o = {'protocol': 'vless', 'settings': {'address': u.hostname, 'port': u.port or 443, 'id': urllib.parse.unquote(u.username or ''),
         'encryption': q.get('encryption', 'none') or 'none', 'flow': q.get('flow', '')}, 'streamSettings': st}
    return o, cc, slug(remark) or f'{u.hostname}-{u.port}'

def kind(o): s = o['streamSettings']; return f"{o['protocol']}/{s['network']}/{s['security']}"

def curl(port, url, t, fmt):
    return subprocess.run(['curl', '-s', '-o', '/dev/null', '-m', str(t), '-x', f'http://127.0.0.1:{port}', '-w', fmt, url], capture_output=True, text=True).stdout.split()

def probe(a):
    i, tag = a; port = 24000 + i
    t = curl(port, 'https://www.google.com/generate_204', 8, '%{http_code} %{time_total}')
    if len(t) != 2 or t[0] != '204': return tag, None, 0.0
    sp = curl(port, f'https://speed.cloudflare.com/__down?bytes={DL_BYTES}', 15, '%{size_download} %{speed_download}')
    mbit = round(float(sp[1]) * 8 / 1e6, 1) if len(sp) == 2 and int(sp[0]) >= DL_BYTES * 0.9 else 0.0
    return tag, round(float(t[1]) * 1000), mbit

def main():
    os.makedirs(VAR, exist_ok=True)
    lock = open(f'{VAR}/lock', 'w'); fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    links, src = fetch_links()
    ob, cc_of, seen = {}, {}, {}
    for l in links:
        try: p = parse(l)
        except Exception as e: log('не разобрал ссылку:', str(e)[:80]); continue
        if not p: continue
        o, cc, name = p
        n = seen[name] = seen.get(name, 0) + 1
        tag = f"x-{name}-{n}."   # точка в конце: селекторы xray — префиксы, так x-a-1. не захватит x-a-10.
        o['tag'] = tag; ob[tag] = o; cc_of[tag] = cc
    if not ob: sys.exit('нет выходов — оставляю старый конфиг')
    tags = list(ob)
    cfg = {'log': {'loglevel': 'none'}, 'inbounds': [], 'outbounds': [], 'routing': {'rules': []}}
    for i, t in enumerate(tags):
        o = json.loads(json.dumps(ob[t])); o['tag'] = f'o{i}'; cfg['outbounds'].append(o)
        cfg['inbounds'].append({'tag': f'i{i}', 'listen': '127.0.0.1', 'port': 24000 + i, 'protocol': 'http'})
        cfg['routing']['rules'].append({'type': 'field', 'inboundTag': [f'i{i}'], 'outboundTag': f'o{i}'})
    with open(TESTCFG, 'w') as f: json.dump(cfg, f)
    os.chmod(TESTCFG, 0o600)
    px = subprocess.Popen([XRAY, 'run', '-c', TESTCFG], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    try:
        time.sleep(3)
        if px.poll() is not None: sys.exit('тестовый xray не запустился: ' + px.stderr.read()[-300:])
        with cf.ThreadPoolExecutor(PAR) as ex: res = list(ex.map(probe, enumerate(tags)))
    finally:
        if px.poll() is None: px.terminate(); px.wait(10)
        os.remove(TESTCFG)
    now = int(time.time())
    st = json.load(open(STATE)) if os.path.exists(STATE) else {}
    for tag, lat, mbit in res: st[tag] = (st.get(tag, []) + [[now, lat, mbit]])[-KEEP:]
    st = {t: h for t, h in st.items() if t in ob}
    good = {t: statistics.median([x[2] for x in st[t] if x[2] > 0]) for t in tags if st[t][-1][0] == now and st[t][-1][2] >= MIN_MBIT}
    if not good: sys.exit('ни один выход не прошёл проверку — оставляю старый конфиг')
    fast, per = [], {}
    for t in sorted(good, key=lambda t: -good[t]):
        k = kind(ob[t])
        if per.get(k, 0) >= FAST_PER_TYPE: continue
        fast.append(t); per[k] = per.get(k, 0) + 1
        if len(fast) >= FAST_N: break
    bals = [{'tag': 'EXIT-FAST', 'selector': fast, 'strategy': {'type': 'leastPing'}}]
    by_cc = {}
    for t in good:
        if cc_of[t]: by_cc.setdefault(cc_of[t], []).append(t)
    for cc in sorted(by_cc): bals.append({'tag': f'EXIT-{cc}', 'selector': sorted(by_cc[cc], key=lambda t: -good[t]), 'strategy': {'type': 'leastPing'}})
    out = {'outbounds': [ob[t] for t in tags if t in good], 'routing': {'balancers': bals}}
    report = {'time': time.strftime('%F %T'), 'source': src, 'links': len(links), 'tested': len(tags), 'good': len(good),
              'fast': [[t, good[t], kind(ob[t])] for t in fast], 'countries': {cc: len(v) for cc, v in by_cc.items()}}
    json.dump(st, open(STATE, 'w')); json.dump(report, open(REPORT, 'w'), ensure_ascii=False, indent=1)
    log(f"{src}: ссылок {len(links)}, рабочих {len(good)}, FAST {per}, страны {report['countries']}{' (dry)' if DRY else ''}")
    if DRY: return
    new = json.dumps(out, ensure_ascii=False, indent=1)
    if not os.path.exists(OUT) or open(OUT).read() != new:
        with open(OUT + '.tmp', 'w') as f: f.write(new)
        os.chmod(OUT + '.tmp', 0o600); os.replace(OUT + '.tmp', OUT)
        if os.path.exists('/etc/ytfb/exit.json'): subprocess.run(['systemctl', 'start', 'ytfb-sync.service'])

if __name__ == '__main__':
    main()
