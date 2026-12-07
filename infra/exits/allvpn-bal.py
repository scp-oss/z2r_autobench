#!/usr/bin/env python3
"""allvpn-bal: раз в час проверяет выходы подписки реальным скачиванием и пересобирает
балансиры 3x-ui: ALLVPN-<страна> (рабочие серверы страны) и ALLVPN-FAST (самые быстрые, смесь протоколов).
Отбор по факту передачи данных, а не по типу протокола (ТСПУ периодически режет и TLS, и Reality)."""
import json, os, re, sqlite3, subprocess, sys, time, fcntl, statistics, concurrent.futures as cf

# настройки — /etc/allvpn-bal.json (пример — allvpn-bal.example.json); без файла — значения ниже
_C = json.load(open('/etc/allvpn-bal.json')) if os.path.exists('/etc/allvpn-bal.json') else {}
DB = _C.get('db', '/etc/x-ui/x-ui.db')
STATE_DIR = '/var/lib/allvpn-bal'; STATE = f'{STATE_DIR}/state.json'; REPORT = f'{STATE_DIR}/report.json'
XRAY = f'{STATE_DIR}/xray'; TESTCFG = f'{STATE_DIR}/test.json'
CONTAINER = _C.get('container', '3xui_app')
SUB_PREFIXES = tuple(_C.get('sub_prefixes', ['sub1-', 'sub2-']))   # серверы из подписок
OWN_PREFIXES = tuple(_C.get('own_prefixes', []))                  # свои узлы — только в ALLVPN-FAST
COUNTRY = {'польша': 'PL', 'чехия': 'CZ', 'австрия': 'AU', 'сша': 'USA', 'чикаго': 'USA', 'сингапур': 'SG',
           'швейцария': 'SW', 'финляндия': 'FI', 'франция': 'FR', 'испания': 'ES', 'великобритания': 'GB',
           'израиль': 'IL', 'нидерланды': 'NL', 'германия': 'DE', 'индия': 'IN', 'япония': 'JP',
           'эстония': 'EE', 'швеция': 'SE'}   # AU = Австрия и SW = Швейцария — исторические имена балансиров
MIN_MBIT = 3.0          # порог «передаёт данные»
DL_BYTES = 4_000_000    # объём пробного скачивания
FAST_N, FAST_PER_TYPE = 12, 6
KEEP_RUNS = 6           # история на сервер (для медианы скорости); в балансир — только прошедшие в последнем прогоне
PAR = 8
DRY = '--dry' in sys.argv

def log(*a): print(time.strftime('%F %T'), *a, flush=True)

def country(tag):
    base = re.sub(r'-\d+$', '', tag)
    return COUNTRY.get(base.split('-')[-1])

def kind(o):
    ss = o.get('streamSettings', {}) or {}
    return f"{o['protocol']}/{ss.get('network', 'tcp')}/{ss.get('security', 'none')}"

def curl(port, url, maxt, fmt):
    r = subprocess.run(['curl', '-s', '-o', '/dev/null', '-m', str(maxt), '-x', f'http://127.0.0.1:{port}', '-w', fmt, url],
                       capture_output=True, text=True)
    return r.stdout.strip()

def probe(args):
    i, tag = args; port = 23000 + i
    t = curl(port, 'https://www.google.com/generate_204', 8, '%{http_code} %{time_total}').split()
    if len(t) != 2 or t[0] != '204': return tag, None, 0.0
    lat = round(float(t[1]) * 1000)
    sp = curl(port, f'https://speed.cloudflare.com/__down?bytes={DL_BYTES}', 12, '%{size_download} %{speed_download}').split()
    mbit = round(float(sp[1]) * 8 / 1e6, 1) if len(sp) == 2 and int(sp[0]) >= DL_BYTES * 0.9 else 0.0
    return tag, lat, mbit

def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(f'{STATE_DIR}/lock', 'w'); fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    live = json.loads(subprocess.check_output(['docker', 'exec', CONTAINER, 'cat', 'bin/config.json']))
    ob = {o['tag']: o for o in live['outbounds']}
    cand = [t for t in ob if t.startswith(SUB_PREFIXES + OWN_PREFIXES) and ob[t]['protocol'] not in ('freedom', 'blackhole')]
    # тестовый xray на хосте (копия бинарника из контейнера), по http-входу на каждый выход
    subprocess.run(['docker', 'cp', f'{CONTAINER}:/app/bin/xray-linux-amd64', XRAY], check=True, capture_output=True)
    cfg = {'log': {'loglevel': 'none'}, 'inbounds': [], 'outbounds': [], 'routing': {'rules': []}}
    for i, t in enumerate(cand):
        o = dict(ob[t]); o['tag'] = f'o{i}'; o.pop('proxySettings', None); cfg['outbounds'].append(o)
        cfg['inbounds'].append({'tag': f'i{i}', 'listen': '127.0.0.1', 'port': 23000 + i, 'protocol': 'http'})
        cfg['routing']['rules'].append({'type': 'field', 'inboundTag': [f'i{i}'], 'outboundTag': f'o{i}'})
    json.dump(cfg, open(TESTCFG, 'w')); os.chmod(TESTCFG, 0o600)
    px = subprocess.Popen([XRAY, 'run', '-c', TESTCFG], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(3)
        with cf.ThreadPoolExecutor(PAR) as ex: res = list(ex.map(probe, enumerate(cand)))
    finally:
        px.terminate(); px.wait(10); os.remove(TESTCFG)
    st = json.load(open(STATE)) if os.path.exists(STATE) else {}
    now = int(time.time())
    for tag, lat, mbit in res:
        h = st.get(tag, [])[-(KEEP_RUNS - 1):]; h.append([now, lat, mbit]); st[tag] = h
    st = {t: h for t, h in st.items() if t in ob}
    good = {}
    for t in cand:
        h = st.get(t, [])
        if h and h[-1][0] == now and h[-1][2] >= MIN_MBIT:
            good[t] = statistics.median([x[2] for x in h if x[2] > 0] or [0])
    # шаблон 3x-ui
    db = sqlite3.connect(DB)
    tpl = json.loads(db.execute("select value from settings where key='xrayTemplateConfig'").fetchone()[0])
    bals = {b['tag']: b for b in tpl['routing'].setdefault('balancers', [])}
    sets = lambda: {b['tag']: sorted(b.get('selector', [])) for b in tpl['routing']['balancers']}
    before = sets()
    report = {'time': time.strftime('%F %T'), 'tested': len(cand), 'good': len(good), 'balancers': {}}
    by_cc = {}
    for t in cand:
        if t.startswith(SUB_PREFIXES) and country(t): by_cc.setdefault(country(t), []).append(t)
    for cc, tags in sorted(by_cc.items()):
        name = f'ALLVPN-{cc}'; sel = sorted((t for t in tags if t in good), key=lambda t: -good[t])
        b = bals.get(name)
        if not b:
            if not sel: continue
            b = {'tag': name, 'selector': [], 'strategy': {'type': 'leastPing'}, 'fallbackTag': 'blocked'}
            tpl['routing']['balancers'].append(b); bals[name] = b
        if sel: b['selector'] = sel          # нет рабочих — оставляем прежний состав
        report['balancers'][name] = {'servers': len(tags), 'working': len(sel), 'kept_old': not sel}
    # смешанный быстрый
    fast, per = [], {}
    for t in sorted(good, key=lambda t: -good[t]):
        k = kind(ob[t])
        if per.get(k, 0) >= FAST_PER_TYPE: continue
        fast.append(t); per[k] = per.get(k, 0) + 1
        if len(fast) >= FAST_N: break
    if fast:
        b = bals.get('ALLVPN-FAST') or {'tag': 'ALLVPN-FAST', 'strategy': {'type': 'leastPing'}, 'fallbackTag': 'blocked'}
        if 'ALLVPN-FAST' not in bals: tpl['routing']['balancers'].append(b)
        b['selector'] = fast
        report['balancers']['ALLVPN-FAST'] = {'servers': len(fast), 'mix': per, 'top': [[t, good[t]] for t in fast]}
    # наблюдатель должен пинговать всех участников
    obs = tpl.setdefault('observatory', {'probeURL': 'https://www.google.com/generate_204', 'probeInterval': '1m', 'enableConcurrency': True})
    ss = obs.setdefault('subjectSelector', [])
    for b in tpl['routing']['balancers']:
        for t in b.get('selector', []):
            if not any(t.startswith(s) for s in ss): ss.append(t)
    changed = sets() != before
    report['changed'] = changed
    json.dump(st, open(STATE, 'w')); json.dump(report, open(REPORT, 'w'), ensure_ascii=False, indent=1)
    log(f"проверено {len(cand)}, рабочих {len(good)}, FAST: {per}, изменения: {changed}{' (dry)' if DRY else ''}")
    for n, r in report['balancers'].items():
        if n != 'ALLVPN-FAST': log(f"  {n}: {r['working']}/{r['servers']}{' (оставлен прежний состав)' if r['kept_old'] else ''}")
    if changed and not DRY:
        db.execute("update settings set value=? where key='xrayTemplateConfig'", (json.dumps(tpl, ensure_ascii=False, indent=2),)); db.commit()
        subprocess.run(['docker', 'restart', CONTAINER], check=True, capture_output=True)
        log('шаблон записан, 3x-ui перезапущен')

if __name__ == '__main__':
    main()
