#!/usr/bin/env python3
"""ytfb-sync: собирает /etc/ytfb/config.json для ytfb-xray по /etc/ytfb/exit.json.
exit.json, вариант 1 — один прокси:
  {"type": "proxy", "url": "socks5://user:pass@host:port"}      (или http://host:port)
вариант 2 — выходы балансировщика из чужого конфига xray (например, 3x-ui на соседней машине):
  {"type": "xray-balancer", "config_cmd": "команда, печатающая config.json xray",
   "balancer": "тег балансировщика", "fallback": "http://host:port (необязательно)"}
Перезапускает ytfb-xray, только если конфиг изменился. Ключи живут только в /etc/ytfb (0600)."""
import json, subprocess, os, copy, sys, urllib.parse
MARK = 8192; OUT = "/etc/ytfb/config.json"; EXIT = "/etc/ytfb/exit.json"

def proxy_outbound(tag, url):
    u = urllib.parse.urlsplit(url)
    srv = {"address": u.hostname, "port": u.port}
    if u.username: srv["users"] = [{"user": urllib.parse.unquote(u.username), "pass": urllib.parse.unquote(u.password or "")}]
    return {"tag": tag, "protocol": "socks" if u.scheme.startswith("socks") else "http", "settings": {"servers": [srv]}}

try: ex = json.load(open(EXIT))
except FileNotFoundError: sys.exit("ytfb-sync: нет /etc/ytfb/exit.json — режим tunnel недоступен")
outs, routing = [], None
if ex["type"] == "proxy":
    outs = [proxy_outbound("exit", ex["url"])]
    routing = {"rules": [{"type": "field", "inboundTag": ["tp", "rd", "ex"], "outboundTag": "exit"}]}
elif ex["type"] == "xray-balancer":
    raw = subprocess.run(["bash", "-c", ex["config_cmd"]], capture_output=True, text=True, timeout=90)
    if raw.returncode != 0: sys.exit("ytfb-sync: config_cmd не сработала, оставляю старый конфиг")
    c = json.loads(raw.stdout)
    bal = next(b for b in c["routing"]["balancers"] if b["tag"] == ex["balancer"])
    outs = [copy.deepcopy(o) for o in c["outbounds"] if any(o["tag"].startswith(s) for s in bal["selector"])]
    b = {"tag": "exit", "selector": [o["tag"] for o in outs], "strategy": {"type": "leastPing"}}
    if ex.get("fallback"):
        outs.append(proxy_outbound("fallback", ex["fallback"])); b["fallbackTag"] = "fallback"
    routing = {"balancers": [b], "rules": [{"type": "field", "inboundTag": ["tp", "rd", "ex"], "balancerTag": "exit"}]}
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
    {"tag": "rd", "listen": "0.0.0.0", "port": 12702, "protocol": "dokodemo-door", "settings": {"network": "tcp", "followRedirect": True}, "sniffing": sniff}],
  "outbounds": outs, "routing": routing}
# локальный VLESS (UDP через XUDP) в те же выходы — например, для ноды Remnawave («весь трафик через заграницу»), только 127.0.0.1;
# включается файлом /etc/ytfb/own-exit.uuid (UUID клиента)
if os.path.exists("/etc/ytfb/own-exit.uuid"):
    cfg["inbounds"].append({"tag": "ex", "listen": "127.0.0.1", "port": 12703, "protocol": "vless",
        "settings": {"clients": [{"id": open("/etc/ytfb/own-exit.uuid").read().strip()}], "decryption": "none"}, "sniffing": sniff})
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
        if alive >= max(3, (len(cur) + 1) // 2) and not 3 <= time.localtime().tm_hour < 6:
            print(f"ytfb-sync: в новом списке есть {alive} из {len(cur)} текущих выходов — без перезапуска до ночи"); sys.exit(0)
    except (ValueError, KeyError): pass
if new != old:
    with open(OUT + ".tmp", "w") as f: f.write(new)
    os.chmod(OUT + ".tmp", 0o600); os.replace(OUT + ".tmp", OUT)
    subprocess.run(["systemctl", "try-restart", "ytfb-xray"])
    print(f"ytfb-sync: обновлено, выходов: {len(outs)}")
else:
    print("ytfb-sync: без изменений")
