#!/usr/bin/env python3
# Zenith tspu-map: ежедневный отпечаток ТСПУ на узлах, поколения («прошивка по поведению»),
# данные для карты и для LLM-агента.
#   python3 -I tspu_fp.py [-c /etc/tspu-fp.json] [--only node1,node2] [--dry]
# Конфиг — см. tspu-fp.example.json. Узлы и доступ к ним — только в конфиге на хосте.
import argparse, base64, hashlib, io, json, os, subprocess, sys, tarfile, threading, time
from collections import Counter, defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
ap = argparse.ArgumentParser()
ap.add_argument('-c', '--config', default='/etc/tspu-fp.json')
ap.add_argument('--only', default='')
ap.add_argument('--dry', action='store_true', help='не писать состояние и карту, только напечатать')
A = ap.parse_args()
C = json.load(open(A.config))
STATE_DIR = C.get('state_dir', '/var/lib/tspu-fp')
RCV = C['receiver']
CONFIRM = int(C.get('confirm_runs', 2))       # столько прогонов подряд с новым отпечатком → новое поколение


def log(*a):
    print(time.strftime('%F %T'), *a, flush=True)


def bundle():
    b = io.BytesIO()
    with tarfile.open(fileobj=b, mode='w:gz') as t:
        for f in ('node_fp.py', 'ttlprobe.py'):
            t.add(os.path.join(HERE, 'probe', f), arcname=f)
    return base64.b64encode(b.getvalue()).decode()


def node_script():
    return ('set -e; D=$(mktemp -d /tmp/tspu-fp.XXXXXX); cd "$D"; echo ' + bundle() +
            ' | base64 -d | tar xz; timeout 900 python3 -I node_fp.py ' + RCV['ip'] + ' ' + str(RCV.get('port', 47400)) +
            '; cd /; rm -rf "$D"\n')


def run_node(n, res):
    sc = node_script()
    try:
        if n.get('mode', 'stdin') == 'stdin':          # команда читает bash-скрипт со stdin (bash -s, ssh host bash -s, …)
            p = subprocess.run(n['cmd'], input=sc, capture_output=True, text=True, timeout=1200)
        else:                                          # команда принимает скрипт последним аргументом
            p = subprocess.run(n['cmd'] + [sc], capture_output=True, text=True, timeout=1200)
        line = [l for l in p.stdout.splitlines() if l.startswith('{"v":')]
        res[n['id']] = json.loads(line[-1]) if line else {'error': (p.stderr or p.stdout)[-400:]}
    except Exception as e:
        res[n['id']] = {'error': repr(e)}


def fetch_rx_log(since):
    p = subprocess.run(RCV['log_cmd'], capture_output=True, text=True, timeout=180)
    out = []
    for l in p.stdout.splitlines():
        try:
            r = json.loads(l)
        except Exception:
            continue
        if r.get('t', 0) >= since:
            out.append(r)
    return out


def tri(v):
    return None if v is None else bool(v)


def evaluate(d, rx):
    """Признаки одного узла по его выводу и логу приёмника."""
    sps = {x['sp'] for x in d['sni'] if x.get('sp')}
    for k in ('badsum', 'md5', 'split'):
        sps |= {r['sp'] for r in d.get(k, {}).get('res', []) if r.get('sp')}
    srcs = Counter(r['src'] for r in rx if r.get('k') == 'conn' and r.get('sp') in sps)
    src = srcs.most_common(1)[0][0] if srcs else None
    conns = {r['sp']: r for r in rx if r.get('k') == 'conn' and r.get('src') == src}
    heads = set()
    for r in rx:
        if r.get('k') == 'pkt' and r.get('src') == src and r.get('len', 0) > 0 and r.get('h'):
            try:
                heads.add(bytes.fromhex(r['h'])[:11].decode('latin1'))
            except Exception:
                pass
    # 1) SNI
    st = {}
    for x in d['sni']:
        c = conns.get(x.get('sp'))
        if x['r'] == 'RST':
            st[x['sni']] = 'rst'
        elif not x.get('sp'):
            st[x['sni']] = 'nosyn'
        elif c and c['end'] == 'fin':
            st[x['sni']] = 'ok'
        elif c:
            st[x['sni']] = 'cut'
        else:
            st[x['sni']] = 'none'
    ok_ctrl = st.get('example.org') == 'ok' or st.get('www.wikipedia.org') == 'ok'
    all_cut = not any(v == 'ok' for v in st.values())
    spoof = sorted(k for k, v in st.items() if v == 'cut') if not all_cut else []
    rstl = sorted(k for k, v in st.items() if v == 'rst')
    # 2) сигнатура поддельного RST: SYN-ACK того же соединения = эталон сервера
    by = defaultdict(list)
    for c in d.get('caps', []):
        by[c['dp']].append(c)
    sig = None
    for x in d['sni']:                               # только соединения, сброшенные RST у клиента
        if x['r'] != 'RST' or not x.get('sp'):
            continue
        lst = sorted(by.get(x['sp'], []), key=lambda c: c.get('ts', 0))
        sa = [c for c in lst if c['fl'] & 0x12 == 0x12]
        rs = [c for c in lst if c['fl'] & 0x04]
        if sa and rs:
            a, r = sa[0], rs[0]                      # первый RST — вброшенный, настоящий сервер шлёт позже
            sig = {'win': r['win'], 'tos': r['tos'], 'tos_srv': a['tos'],
                   'id': 'zero' if r['id'] == 0 else ('same' if r['id'] == a['id'] else 'rand'),
                   'ttl': 'srv' if r['ttl'] == a['ttl'] else 'd%+d' % (r['ttl'] - a['ttl'])}
            break

    # 3) фейки и сборка — по ttlprobe
    def killed(run, sni):
        rr = [r for r in run.get('res', []) if r.get('sni') == sni and 'tag' in r]
        if not rr:
            return None
        k = sum(1 for r in rr if r.get('rst_in') or not any(h.startswith('P' + r['tag'] + '-') for h in heads))
        return k * 2 > len(rr)

    trig = next((x for x in ('example.com', 'www.google.com', 'ya.ru') if x in spoof), None) or \
        ('rutracker.org' if 'rutracker.org' in rstl else None)

    def seen(run):
        if trig and trig in rstl:                    # поддельный RST — прямое доказательство, контроль не нужен
            rr = [r for r in run.get('res', []) if r.get('sni') == trig and 'tag' in r]
            return (sum(1 for r in rr if r.get('rst_in')) * 2 > len(rr)) if rr else None
        if not trig or killed(run, 'junk') is not False:
            return None                              # без триггера или контроль не проходит — не определить
        return tri(killed(run, trig))

    f = {'src_ok': bool(src), 'whitelist_mode': all_cut and not ok_ctrl, 'spoof_sni': spoof, 'rst_sni': rstl,
         'rst_sig': sig, 'badsum_seen': seen(d.get('badsum', {})), 'md5_seen': seen(d.get('md5', {})),
         'reassembles': seen(d.get('split', {})), 'trigger': trig}
    return f, st


def fp_hash(f):
    # по сути, а не по точным спискам SNI: отдельные SNI проходят/режутся от прогона к прогону
    keep = {'whitelist': f['whitelist_mode'], 'spoof': bool(f['spoof_sni']), 'rst': bool(f['rst_sni']),
            'rst_sig': f['rst_sig'], 'badsum': f['badsum_seen'], 'md5': f['md5_seen'], 'reasm': f['reassembles']}
    return hashlib.sha1(json.dumps(keep, sort_keys=True).encode()).hexdigest()[:10]


def next_gen(g):
    base, _, letter = g.rpartition('-')
    n, s = 0, letter or 'A'
    for ch in s:
        n = n * 26 + (ord(ch) - 64)
    n += 1
    out = ''
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return f'{base}-{out}'


def hints(f, site):
    h = {}
    t = (site or {}).get('tspu') or {}
    if t.get('after_hop') is not None:
        h['fake_ttl_max'] = t['after_hop']           # фейк с таким TTL не дойдёт до сервера, но коробка его увидит
    if f['badsum_seen'] is not None:
        h['badsum_fake'] = f['badsum_seen']
    if f['md5_seen'] is not None:
        h['md5sig_fake'] = f['md5_seen']
    if f['reassembles'] is not None:
        h['split_helps'] = not f['reassembles']
    if f['spoof_sni']:
        h['avoid_masquerade_sni'] = f['spoof_sni']
    if f['rst_sni']:
        h['rst_blacklist'] = f['rst_sni']
    if f['whitelist_mode']:
        h['whitelist_mode'] = True
    return h


def main():
    only = set(filter(None, A.only.split(',')))
    nodes = [n for n in C['nodes'] if not only or n['id'] in only]
    t0 = time.time() - 5
    res, ths = {}, []
    for n in nodes:
        th = threading.Thread(target=run_node, args=(n, res))
        th.start()
        ths.append(th)
    for th in ths:
        th.join()
    time.sleep(15)                                     # приёмник закрывает соединения по таймауту 12 с
    rx = fetch_rx_log(t0)
    log('лог приёмника:', len(rx), 'записей')
    os.makedirs(STATE_DIR, exist_ok=True)
    sp = os.path.join(STATE_DIR, 'state.json')
    state = json.load(open(sp)) if os.path.exists(sp) else {}
    mapf = os.path.join(C['map_dir'], 'data.json') if C.get('map_dir') else None
    data = json.load(open(mapf)) if mapf and os.path.exists(mapf) else None
    sites = {s['id']: s for s in (data or {}).get('sites', [])}
    latest = {}
    day = time.strftime('%Y-%m-%d')
    for n in nodes:
        d = res.get(n['id'])
        if not d or 'error' in d:
            log(n['id'], 'ошибка:', (d or {}).get('error', 'нет ответа'))
            continue
        f, st = evaluate(d, rx)
        try:
            rd = os.path.join(STATE_DIR, 'raw')
            os.makedirs(rd, exist_ok=True)
            json.dump({'node': d, 'sni_state': st}, open(os.path.join(rd, f"{n['id']}-{time.strftime('%Y%m%d-%H%M')}.json"), 'w'))
            for old in sorted(x for x in os.listdir(rd) if x.startswith(n['id'] + '-'))[:-30]:
                os.remove(os.path.join(rd, old))
        except Exception:
            pass
        if not f['src_ok']:
            log(n['id'], 'в логе приёмника нет соединений узла')
            continue
        h = fp_hash(f)
        s = state.setdefault(n['id'], {'gen': n.get('cls', n['id'].upper()) + '-A', 'hash': h, 'since': day, 'pending': None, 'pcount': 0})
        changed = False
        if h == s['hash']:
            s['pending'], s['pcount'] = None, 0
        elif h == s.get('pending'):
            s['pcount'] += 1
            if s['pcount'] >= CONFIRM:
                s.update(gen=next_gen(s['gen']), hash=h, since=day, pending=None, pcount=0)
                changed = True
        else:
            s['pending'], s['pcount'] = h, 1
        s['checked'] = day
        rec = {'t': int(time.time()), 'node': n['id'], 'hash': h, 'gen': s['gen'], 'changed': changed, 'features': f, 'sni': st}
        latest[n['id']] = {'gen': s['gen'], 'since': s['since'], 'checked': day, 'hash': h,
                           'pending': s.get('pending'), 'features': f, 'hints': hints(f, sites.get(n['id']))}
        log(n['id'], s['gen'], h, '(новое поколение)' if changed else '', json.dumps(f, ensure_ascii=False))
        if A.dry:
            continue
        with open(os.path.join(STATE_DIR, 'history.jsonl'), 'a') as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + '\n')
        site = sites.get(n['id'])
        if site is not None:
            site['cls'] = s['gen']
            site['fp'] = {'gen': s['gen'], 'since': s['since'], 'checked': day, 'hash': h, 'pending': s.get('pending')}
            hist = site.setdefault('history', [])
            if not hist or hist[-1]['hash'] != h or hist[-1]['gen'] != s['gen']:
                hist.append({'date': day, 'gen': s['gen'], 'hash': h})
            site['history'] = hist[-60:]
            ft = site.setdefault('features', {})
            ft.update(rst=bool(f['rst_sni']), badsum_seen=f['badsum_seen'], md5_seen=f['md5_seen'],
                      reassembles=f['reassembles'], proto_whitelist=f['whitelist_mode'])
            if f['spoof_sni']:
                ft['sni_mismatch'] = f['spoof_sni']
            if f['rst_sni']:
                ft['rst_sni'] = f['rst_sni']
            if f['rst_sig']:
                ft['rst_sig'] = f['rst_sig']
    if A.dry:
        print(json.dumps(latest, ensure_ascii=False, indent=1))
        return
    json.dump(state, open(sp + '.tmp', 'w'), ensure_ascii=False, indent=1)
    os.replace(sp + '.tmp', sp)
    lp = os.path.join(STATE_DIR, 'latest.json')
    old = json.load(open(lp)) if os.path.exists(lp) else {}
    old.update(latest)
    json.dump(old, open(lp + '.tmp', 'w'), ensure_ascii=False, indent=1)
    os.replace(lp + '.tmp', lp)
    if data is not None:
        data['updated'] = 'отпечаток ' + time.strftime('%Y-%m-%d %H:%M')
        json.dump(data, open(mapf + '.tmp', 'w'), ensure_ascii=False, indent=1)
        os.replace(mapf + '.tmp', mapf)


if __name__ == '__main__':
    main()
