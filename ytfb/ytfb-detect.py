#!/usr/bin/env python3
"""ytfb-detect: раз в секунду смотрит conntrack. Соединения к адресам Google (goog.json), которые провайдер глушит
по адресу: TCP 443 — SYN без ответа >= 2 с или ClientHello без ответа (< 1500 Б) >= 3 с; QUIC (UDP 443) — пакеты
уходят, ответов нет >= 2 с. Такой адрес попадает в nft-набор `inet ytfb fb4`:
  режим reject — адрес /32 на 20 мин (соединения сразу сбрасываются, клиент берёт другой сервер);
  режим tunnel — подсеть /24 на 2 ч (соединения уводятся в xray с внешним выходом).
Исключения (например, кэш-узлы провайдера) — /etc/ytfb/exclude.txt. Состояние — /var/lib/ytfb/fb4.txt.
При поимке пишет TCP/ICMP-трассировку в /var/log/ytfb-trace.log. Лог: journalctl -u ytfb-detect."""
import subprocess, re, time, ipaddress, json, os, urllib.request
NETS_FILE = "/etc/ytfb/google4.json"
def load_nets():
    try:
        if not os.path.exists(NETS_FILE) or time.time() - os.path.getmtime(NETS_FILE) > 7 * 86400:
            d = json.load(urllib.request.urlopen("https://www.gstatic.com/ipranges/goog.json", timeout=15))
            json.dump([p["ipv4Prefix"] for p in d["prefixes"] if "ipv4Prefix" in p], open(NETS_FILE, "w"))
    except Exception as e: print("goog.json:", e, flush=True)
    try: return [ipaddress.ip_network(x) for x in json.load(open(NETS_FILE))]
    except Exception: return [ipaddress.ip_network(x) for x in ("142.250.0.0/15", "172.217.0.0/16", "173.194.0.0/16", "74.125.0.0/16", "209.85.128.0/17", "216.58.192.0/19", "108.177.0.0/17", "64.233.160.0/19", "192.178.0.0/15")]
NETS = load_nets()
def load_skip():
    out = []
    try:
        for l in open("/etc/ytfb/exclude.txt"):
            l = l.split("#")[0].strip()
            if l: out.append(ipaddress.ip_network(l, strict=False))
    except FileNotFoundError: pass
    return out
SKIP = load_skip()
def google(ip):
    a = ipaddress.ip_address(ip)
    return not any(a in n for n in SKIP) and any(a in n for n in NETS)
added = {}
STATE = "/var/lib/ytfb/fb4.txt"
MODE = (open("/etc/ytfb/mode").read().strip() if os.path.exists("/etc/ytfb/mode") else "reject")
# reject (чистый zapret): адрес /32 на 20 мин; tunnel (план Б): подсеть /24 на 2 ч
TTL = 7200 if MODE == "tunnel" else 1200
os.makedirs("/var/lib/ytfb", exist_ok=True)
def net24(ip): return str(ipaddress.ip_network(ip + "/24", strict=False)) if MODE == "tunnel" else ip
def nft_add(net, ttl):
    subprocess.run(["nft", "add", "element", "inet", "ytfb", "fb4", "{", net, "timeout", f"{int(ttl)}s", "}"], stderr=subprocess.DEVNULL)
def save():
    with open(STATE + ".tmp", "w") as f:
        for k, t in added.items(): f.write(f"{k} {t}\n")
    os.replace(STATE + ".tmp", STATE)
# после перезапуска правил или сервера — вернуть ещё действующие адреса
try:
    for l in open(STATE):
        k, t = l.split(); t = float(t)
        if time.time() - t < TTL: added[k] = t; nft_add(k, TTL - (time.time() - t))
    print(f"mode {MODE}, restored {len(added)}", flush=True)
except FileNotFoundError: pass
TRACE_LOG = "/var/log/ytfb-trace.log"
def trace(ip, why):
    # трассировка в момент блокировки, мимо zapret (0x40000000) и ytfb (0x2000) — чтобы увидеть, где глушат
    cmd = (f"( echo '=== $(date \"+%F %T\") {ip} {why}'; "
           f"echo '-- TCP SYN 443'; traceroute -n -T -p 443 --fwmark=0x40002000 -q 1 -w 2 -m 20 {ip} 2>&1 | tail -n +2; "
           f"echo '-- ICMP'; traceroute -n -I --fwmark=0x40002000 -q 1 -w 2 -m 20 {ip} 2>&1 | tail -n +2 ) >> {TRACE_LOG} 2>&1")
    subprocess.Popen(["bash", "-c", cmd])
while True:
    now = time.time()
    out = subprocess.run(["conntrack", "-L", "-p", "tcp", "--dport", "443", "-o", "timestamp"], capture_output=True, text=True).stdout  # delta-time = возраст, с
    for l in out.splitlines():
        m = re.search(r"(SYN_SENT|ESTABLISHED).*?src=(\S+) dst=(\S+) sport=\d+ dport=443 packets=(\d+) bytes=(\d+) .*?src=\S+ dst=\S+ sport=443 dport=\d+ packets=(\d+) bytes=(\d+)", l)
        st = re.search(r"delta-time=(\d+)", l)
        if not m or not st or "mark=" in l and re.search(r"mark=(\d+)", l) and int(re.search(r"mark=(\d+)", l)[1]) & 0x1000: continue
        state, src, dst, op, ob, rp, rb = m[1], m[2], m[3], int(m[4]), int(m[5]), int(m[6]), int(m[7])
        age = int(st[1])
        key = net24(dst)
        if key in added and now - added[key] < TTL - 60 or not google(dst): continue
        stuck = (state == "SYN_SENT" and age >= 2) or (state == "ESTABLISHED" and ob >= 500 and rb < 1500 and age >= 3)
        if stuck:
            nft_add(key, TTL)
            added[key] = now; save()
            print(f"fallback {key} via {dst} ({state}, src {src}, {age:.0f}s, sent {ob}B, got {rb}B)", flush=True)
            trace(dst, f"{state} sent={ob}B got={rb}B")
    for k in [k for k, t in added.items() if now - t > TTL]: added.pop(k)
    # QUIC: UDP 443 к Google — пакеты уходят, ответов нет >= 2 с
    uout = subprocess.run(["conntrack", "-L", "-p", "udp", "--dport", "443", "-o", "timestamp"], capture_output=True, text=True).stdout
    for l in uout.splitlines():
        m = re.search(r"src=(\S+) dst=(\S+) sport=\d+ dport=443 packets=(\d+) bytes=\d+ .*?sport=443 dport=\d+ packets=(\d+)", l)
        st = re.search(r"delta-time=(\d+)", l)
        if not m or not st: continue
        src, dst, op, rp = m[1], m[2], int(m[3]), int(m[4])
        if rp == 0 and op >= 3 and int(st[1]) >= 2 and google(dst):
            key = net24(dst)
            if key in added and now - added[key] < TTL - 60: continue
            nft_add(key, TTL); added[key] = now; save()
            print(f"fallback {key} via {dst} (QUIC no reply, src {src}, sent {op} pkts)", flush=True)
    time.sleep(1)
