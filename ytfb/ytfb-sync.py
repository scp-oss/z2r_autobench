#!/usr/bin/env python3
"""ytfb-sync: собирает /etc/ytfb/config.json для ytfb-xray по /etc/ytfb/exit.json.
exit.json, вариант 1 — один прокси:
  {"type": "proxy", "url": "socks5://user:pass@host:port"}      (или http://host:port)
вариант 2 — выходы балансировщика из чужого конфига xray (например, 3x-ui на соседней машине):
  {"type": "xray-balancer", "config_cmd": "команда, печатающая config.json xray",
   "balancer": "тег балансировщика", "fallback": "http://host:port (необязательно)",
   "tiers": ["/etc/ytfb/kz-exit.json", "/etc/ytfb/own-exit.json"]}
  tiers — запасные ступени (файлы со списком outbound xray): пока в балансире есть живые выходы, работает он;
  все мертвы (observatory) — следующая ступень через loopback. Порядок владельца: ALL VPN → KZ → FL (свой FI).
groups — свои балансиры для отдельных сайтов (по доменам), например сайт режет часть выходов (Cloudflare 1005):
  "groups": [{"tag": "patreon", "domains": ["patreon.com", ...], "check_url": "https://www.patreon.com/",
              "prefer": ["подстрока тега", ...] (необязательно), "fallback": ["тег", ...] (необязательно)}]
  check_url — при каждом запуске каждый выход проверяется запросом; в группу идут только ответившие 2xx/3xx
  (последний удачный состав — /var/lib/ytfb/group-<tag>.json, если проверка не удалась целиком).
Перезапускает ytfb-xray, только если конфиг изменился. Ключи живут только в /etc/ytfb (0600)."""
import json, subprocess, os, copy, sys, urllib.parse
MARK = 8192; OUT = "/etc/ytfb/config.json"; EXIT = "/etc/ytfb/exit.json"

def proxy_outbound(tag, url):
    u = urllib.parse.urlsplit(url)
    srv = {"address": u.hostname, "port": u.port}
    if u.username: srv["users"] = [{"user": urllib.parse.unquote(u.username), "pass": urllib.parse.unquote(u.password or "")}]
    return {"tag": tag, "protocol": "socks" if u.scheme.startswith("socks") else "http", "settings": {"servers": [srv]}}

def probe_group(gtag, gouts, url):
    """Проверить url через каждый выход (временный xray с socks на 127.0.0.1) → теги, ответившие 2xx/3xx."""
    import tempfile, time, concurrent.futures
    cache = f"/var/lib/ytfb/group-{gtag}.json"
    xb = "/usr/local/bin/xray"
    try:
        for ln in open("/etc/ytfb/xray.env"):
            if ln.startswith("XRAY_BIN="): xb = ln.split("=", 1)[1].strip()
    except OSError: pass
    ins, rules, ports = [], [], {}
    for k, o in enumerate(gouts):
        port = 19400 + k; ports[o["tag"]] = port
        ins.append({"tag": f"g{k}", "listen": "127.0.0.1", "port": port, "protocol": "socks", "settings": {"udp": False}})
        rules.append({"type": "field", "inboundTag": [f"g{k}"], "outboundTag": o["tag"]})
    outs2 = copy.deepcopy(gouts)
    for o in outs2: o.get("streamSettings", {}).get("sockopt", {}).pop("dialerProxy", None)
    for o in outs2: o.setdefault("streamSettings", {}).setdefault("sockopt", {})["mark"] = MARK
    d = tempfile.mkdtemp(prefix="ytfb-probe-"); cf = os.path.join(d, "c.json")
    with open(cf, "w") as f: json.dump({"log": {"loglevel": "none"}, "inbounds": ins, "outbounds": outs2, "routing": {"rules": rules}}, f)
    os.chmod(cf, 0o600)
    x = subprocess.Popen([xb, "run", "-c", cf], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def one(tag):
        r = subprocess.run(["curl", "-s", "-o", "/dev/null", "-m", "15", "-w", "%{http_code}", "-x", f"socks5h://127.0.0.1:{ports[tag]}",
                            "-A", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36", url],
                           capture_output=True, text=True)
        return tag, r.stdout.strip()
    try:
        time.sleep(3)
        with concurrent.futures.ThreadPoolExecutor(8) as ex_:
            res = dict(ex_.map(one, list(ports)))
    finally:
        x.kill(); x.wait()
        try: os.remove(cf); os.rmdir(d)
        except OSError: pass
    ok = [t for t in ports if res.get(t, "")[:1] in ("2", "3")]
    print(f"ytfb-sync: проверка {gtag}: " + ", ".join(f"{t}={res.get(t) or '-'}" for t in ports))
    if ok:
        os.makedirs("/var/lib/ytfb", exist_ok=True)
        with open(cache, "w") as f: json.dump({"ok": ok, "at": int(time.time())}, f)
        return ok
    if any(c not in ("", "000") for c in res.values()): return []          # выходы отвечают, но все — отказ
    try: return [t for t in json.load(open(cache))["ok"] if t in ports]   # проверка не удалась целиком — прежний состав
    except (OSError, ValueError, KeyError): return []

try: ex = json.load(open(EXIT))
except FileNotFoundError: sys.exit("ytfb-sync: нет /etc/ytfb/exit.json — режим tunnel недоступен")
outs, routing, loops = [], None, []
if ex["type"] == "proxy":
    outs = [proxy_outbound("exit", ex["url"])]
    routing = {"rules": [{"type": "field", "inboundTag": ["tp", "rd", "ex"], "outboundTag": "exit"}]}
elif ex["type"] == "xray-balancer":
    raw = subprocess.run(["bash", "-c", ex["config_cmd"]], capture_output=True, text=True, timeout=90)
    if raw.returncode != 0: sys.exit("ytfb-sync: config_cmd не сработала, оставляю старый конфиг")
    c = json.loads(raw.stdout)
    bal = next(b for b in c["routing"]["balancers"] if b["tag"] == ex["balancer"])
    outs = [copy.deepcopy(o) for o in c["outbounds"] if any(o["tag"].startswith(s) for s in bal["selector"])]
    # свой выход (VPS FI, Reality gRPC): own_only -> только он, иначе вместе с выходами балансира
    if ex.get("own"):
        try: own = json.load(open(ex["own"]))
        except (OSError, ValueError): own = []
        if own: outs = copy.deepcopy(own) if ex.get("own_only") else copy.deepcopy(own) + outs
    b = {"tag": "exit", "selector": [o["tag"] for o in outs], "strategy": {"type": "leastPing"}}
    # own_only с двумя своими выходами: первый основной, второй -- запасной (fallbackTag)
    if ex.get("own_only") and len(outs) > 1:
        b["selector"] = [outs[0]["tag"]]; b["fallbackTag"] = outs[1]["tag"]
    if ex.get("fallback"):
        outs.append(proxy_outbound("fallback", ex["fallback"])); b["fallbackTag"] = "fallback"
    bals = [b]; rules = [{"type": "field", "inboundTag": ["tp", "rd", "ex"], "balancerTag": "exit"}]
    prev = None if ex.get("fallback") else b
    for f in ex.get("tiers") or []:
        if prev is None: break
        try: t = json.load(open(f))
        except (OSError, ValueError): t = []
        have = {o["tag"] for o in outs}; t = [copy.deepcopy(o) for o in t if o["tag"] not in have]
        if not t: continue
        n = len(bals)
        outs += t; loops.append({"tag": f"to-t{n}", "protocol": "loopback", "settings": {"inboundTag": f"t{n}"}})
        prev["fallbackTag"] = f"to-t{n}"
        prev = {"tag": f"tier{n}", "selector": [o["tag"] for o in t], "strategy": {"type": "leastPing"}, "fallbackTag": t[0]["tag"]}
        bals.append(prev); rules.append({"type": "field", "inboundTag": [f"t{n}"], "balancerTag": prev["tag"]})
    # ai: домены из ai.domains_file (Gemini и т.п.) — только через выходы, которые Google считает не-РФ
    # (ai.prefer — подстроки тегов, ai.fallback — теги запасных; проверка страны: /tmp/gltest.py)
    ai = ex.get("ai")
    if ai:
        doms = []
        try:
            for line in open(ai["domains_file"], encoding="utf-8"):
                d = line.split("#", 1)[0].strip().lower().strip(".")
                if d: doms.append("domain:" + d)
        except OSError: pass
        tags = [o["tag"] for o in outs]
        sel = [t for t in tags if any(x in t for x in ai.get("prefer", []))]
        fb = [t for t in ai.get("fallback", []) if t in tags]
        if doms and (sel or fb):
            ab = {"tag": "ai", "selector": sel + fb, "strategy": {"type": "leastPing"}}
            if fb: ab["fallbackTag"] = fb[0]
            bals.append(ab)
            rules.insert(0, {"type": "field", "inboundTag": ["tp", "rd", "ex"], "domain": doms, "balancerTag": "ai"})
    # groups: свои балансиры для сайтов по доменам; состав — выходы, прошедшие проверку check_url
    for g in ex.get("groups") or []:
        gtag = str(g.get("tag") or "")
        doms = ["domain:" + d.strip().lower().strip(".") for d in g.get("domains") or [] if d.strip()]
        if not gtag or not doms: continue
        tags = [o["tag"] for o in outs]
        cand = [t for t in tags if not g.get("prefer") or any(x in t for x in g["prefer"])]
        ok = probe_group(gtag, [o for o in outs if o["tag"] in cand], g["check_url"]) if g.get("check_url") else cand
        fb = [t for t in g.get("fallback", []) if t in tags and t not in ok]
        if not ok and not fb: print(f"ytfb-sync: группа {gtag}: рабочих выходов нет — домены идут общим балансиром"); continue
        gb = {"tag": "g-" + gtag, "selector": ok + fb, "strategy": {"type": "leastPing"}}
        if fb: gb["fallbackTag"] = fb[0]
        bals.append(gb)
        rules.insert(0, {"type": "field", "inboundTag": ["tp", "rd", "ex"], "domain": doms, "balancerTag": "g-" + gtag})
        print(f"ytfb-sync: группа {gtag}: {len(ok)} из {len(cand)} выходов прошли проверку")
    routing = {"balancers": bals, "rules": rules}
else:
    sys.exit(f"ytfb-sync: неизвестный type {ex['type']}")
for o in outs:
    so = o.setdefault("streamSettings", {}).setdefault("sockopt", {}); so["mark"] = MARK; so.pop("dialerProxy", None)
sniff = {"enabled": True, "destOverride": ["tls", "http"], "routeOnly": True}
cfg = {"log": {"loglevel": "warning"},
  "inbounds": [
    # свой трафик сервера: tproxy через lo
    {"tag": "tp", "listen": "0.0.0.0", "port": 12701, "protocol": "dokodemo-door", "settings": {"network": "tcp", "followRedirect": True},
     "streamSettings": {"sockopt": {"tproxy": "tproxy"}}, "sniffing": sniff},
    # транзит (устройства за сервером): NAT-redirect
    {"tag": "rd", "listen": "0.0.0.0", "port": 12702, "protocol": "dokodemo-door", "settings": {"network": "tcp", "followRedirect": True}, "sniffing": sniff},
    # локальный VLESS (UDP через XUDP) в те же выходы — для ноды Remnawave («весь трафик через заграницу»), только 127.0.0.1
    {"tag": "ex", "listen": "127.0.0.1", "port": 12703, "protocol": "vless",
     "settings": {"clients": [{"id": open("/etc/ytfb/own-exit.uuid").read().strip()}], "decryption": "none"}, "sniffing": sniff}],
  "outbounds": outs + loops, "routing": routing}
if ex["type"] == "xray-balancer":
    cfg["observatory"] = {"subjectSelector": [o["tag"] for o in outs if o["tag"] != "fallback"],
                          "probeURL": "https://www.google.com/generate_204", "probeInterval": "1m", "enableConcurrency": True}
new = json.dumps(cfg, ensure_ascii=False, indent=1)
old = open(OUT).read() if os.path.exists(OUT) else ""
# перезапуск xray рвёт все соединения (видео в Instagram/YouTube спотыкается): днём меняем выходы,
# только если из текущих в новом списке осталось меньше половины (или меньше 3); полностью — ночью 03:00–05:59
if new != old and old and "--force" not in sys.argv:
    try:
        cur = [o["tag"] for o in json.loads(old)["outbounds"] if o["tag"] != "fallback"]
        fresh = {o["tag"] for o in outs}
        alive = sum(t in fresh for t in cur)
        import time
        def gsel(c): return {b["tag"]: set(b["selector"]) for b in c.get("routing", {}).get("balancers", []) if b["tag"].startswith("g-")}
        og, ng = gsel(json.loads(old)), gsel(cfg)
        broken = [t for t in ng if t not in og or not (og[t] & ng[t])]   # новая группа или ни одного прежнего рабочего
        if alive >= max(3, (len(cur) + 1) // 2) and not broken and not 3 <= time.localtime().tm_hour < 6:
            print(f"ytfb-sync: в новом списке есть {alive} из {len(cur)} текущих выходов — без перезапуска до ночи"); sys.exit(0)
    except (ValueError, KeyError): pass
if new != old:
    with open(OUT + ".tmp", "w") as f: f.write(new)
    os.chmod(OUT + ".tmp", 0o600); os.replace(OUT + ".tmp", OUT)
    subprocess.run(["systemctl", "try-restart", "ytfb-xray"])
    print(f"ytfb-sync: обновлено, выходов: {len(outs)}")
else:
    print("ytfb-sync: без изменений")
