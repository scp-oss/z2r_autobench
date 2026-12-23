#!/usr/bin/env python3
"""ytfb-ui: список доменов обхода (/etc/ytfb/domains.txt) и поиск связанных доменов сайта.
Адрес — YTFB_UI_HOST/YTFB_UI_PORT (по умолчанию 127.0.0.1:8099; задать в /etc/ytfb/ui.env). ytfb-dns перечитывает файл сам по времени изменения."""
import json, os, re, shutil, socket, ssl, subprocess, threading, time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

DOM = os.environ.get("YTFB_DOMAINS", "/etc/ytfb/domains.txt")
BAK = "/etc/ytfb/bak-ui"
HERE = os.path.dirname(os.path.abspath(__file__))
LISTEN = (os.environ.get("YTFB_UI_HOST", "127.0.0.1"), int(os.environ.get("YTFB_UI_PORT", "8099")))
LOCK = threading.Lock()
DOMAIN_RX = re.compile(r"^(?=.{3,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")
# вторые уровни, под которыми регистрируют домены (co.uk и т.п.) — чтобы группировать по «сайту»
SLD2 = {"co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "co.jp", "ne.jp", "com.br", "com.tr", "com.cn", "com.hk",
        "co.kr", "co.in", "com.mx", "com.ar", "co.za", "com.sg", "com.ua", "com.ru", "msk.ru", "spb.ru", "co.il", "com.tw", "co.nz"}
DISC_SEM = threading.Semaphore(2)

def site_of(h):
    p = h.split(".")
    if len(p) >= 3 and ".".join(p[-2:]) in SLD2: return ".".join(p[-3:])
    return ".".join(p[-2:])

def read_list():
    """[(section, [domains])] в порядке файла; секция — последний комментарий перед доменами."""
    secs, cur, head = [], None, []
    with open(DOM, encoding="utf-8") as f:
        for ln in f:
            s = ln.strip()
            if not s: continue
            if s.startswith("#"):
                if cur is None and not secs and s.startswith("# ytfb-dns"): head.append(s); continue
                cur = [s.lstrip("# ").strip(), []]; secs.append(cur); continue
            d = s.split("#")[0].strip().lower()
            if not d: continue
            if cur is None: cur = ["Без раздела", []]; secs.append(cur)
            cur[1].append(d)
    return head, secs

def write_list(head, secs):
    os.makedirs(BAK, exist_ok=True)
    shutil.copy2(DOM, os.path.join(BAK, "domains.txt." + time.strftime("%Y%m%d-%H%M%S")))
    for old in sorted(os.listdir(BAK))[:-50]: os.remove(os.path.join(BAK, old))   # хранить 50 последних
    lines = list(head)
    for name, ds in secs:
        if not ds: continue
        lines.append("# " + name); lines += ds
    tmp = DOM + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: f.write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o644); os.replace(tmp, DOM)

def all_domains(secs): return {d for _, ds in secs for d in ds}

def covered(h, doms):
    """Домен в списке, если он сам или его родитель есть в списке (поддомены входят)."""
    p = h.split(".")
    return next((".".join(p[i:]) for i in range(len(p) - 1) if ".".join(p[i:]) in doms), "")

def direct_check(h):
    """С этого сервера напрямую (без обхода): TLS до 443 с SNI. ok / timeout / reset / dns / error."""
    try: ip = socket.getaddrinfo(h, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    except OSError: return {"st": "dns", "ip": ""}
    t = time.time()
    try:
        ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
        with socket.create_connection((ip, 443), timeout=6) as s:
            with ctx.wrap_socket(s, server_hostname=h) as ts:
                ts.settimeout(6); ts.sendall(f"HEAD / HTTP/1.1\r\nHost: {h}\r\nConnection: close\r\n\r\n".encode()); ts.recv(64)
        return {"st": "ok", "ip": ip, "ms": int((time.time() - t) * 1000)}
    except socket.timeout: return {"st": "timeout", "ip": ip}
    except (ConnectionResetError, ssl.SSLError) as e: return {"st": "reset", "ip": ip, "e": type(e).__name__}
    except OSError as e: return {"st": "error", "ip": ip, "e": str(e)[:60]}

def discover(url):
    if not re.match(r"^https?://", url): url = "https://" + url
    u = urlsplit(url)
    if not u.hostname or not DOMAIN_RX.match(u.hostname.lower()): raise ValueError("Неверный адрес")
    with DISC_SEM:
        p = subprocess.run([os.environ.get("YTFB_NODE", "node"), "--experimental-websocket", os.path.join(HERE, "discover.mjs"), url, os.environ.get("YTFB_PROXY", "socks5://127.0.0.1:10808")], capture_output=True, text=True, timeout=90)
    r = json.loads(p.stdout or "{}")
    hosts = {h.lower(): n for h, n in (r.get("hosts") or {}).items() if DOMAIN_RX.match(h.lower())}
    _, secs = read_list(); doms = all_domains(secs)
    with ThreadPoolExecutor(16) as ex: chk = dict(zip(hosts, ex.map(direct_check, hosts)))
    main = site_of(u.hostname.lower())
    sites = {}
    for h, n in hosts.items():
        s = sites.setdefault(site_of(h), {"site": site_of(h), "hosts": [], "req": 0})
        s["hosts"].append({"host": h, "req": n, "in": covered(h, doms), **chk[h]}); s["req"] += n
    out = []
    for s in sites.values():
        s["hosts"].sort(key=lambda x: -x["req"])
        s["in"] = s["site"] in doms or (all(x["in"] for x in s["hosts"]) and s["hosts"][0]["in"])
        s["blocked"] = sum(1 for x in s["hosts"] if x["st"] != "ok"); s["main"] = s["site"] == main
        out.append(s)
    out.sort(key=lambda s: (not s["main"], -s["blocked"], -s["req"]))
    return {"url": url, "final": r.get("final", ""), "title": r.get("title", ""), "error": r.get("error", ""), "sites": out}

class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ct="application/json; charset=utf-8"):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", ct); self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store"); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "index.html"), "rb") as f: return self._send(200, f.read(), "text/html; charset=utf-8")
        if self.path == "/api/list":
            _, secs = read_list(); return self._send(200, {"sections": [{"name": n, "domains": d} for n, d in secs]})
        self._send(404, {"error": "нет"})
    def do_POST(self):
        if self.headers.get("X-Ytfb") != "1": return self._send(403, {"error": "нет заголовка"})   # от чужих форм (CSRF)
        try: j = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length") or 0), 200000)) or b"{}")
        except ValueError: return self._send(400, {"error": "плохой JSON"})
        try:
            if self.path == "/api/add":
                ds = [d.strip().lower().rstrip(".") for d in re.split(r"[\s,;]+", str(j.get("domains", ""))) if d.strip()]
                ds = [re.sub(r"^(https?://)?(www\.)?", "", d).split("/")[0] if "/" in d or d.startswith("http") else d for d in ds]
                bad = [d for d in ds if not DOMAIN_RX.match(d)]
                if bad: return self._send(400, {"error": "Не домен: " + ", ".join(bad[:5])})
                sec = " ".join(str(j.get("section") or "").split())[:80] or "Добавлено вручную"
                with LOCK:
                    head, secs = read_list(); doms = all_domains(secs)
                    new = [d for d in dict.fromkeys(ds) if not covered(d, doms)]
                    if new:
                        tgt = next((s for s in secs if s[0] == sec), None)
                        if not tgt: tgt = [sec, []]; secs.append(tgt)
                        tgt[1] += new; write_list(head, secs)
                return self._send(200, {"added": new, "skipped": [d for d in ds if d not in new]})
            if self.path == "/api/remove":
                d = str(j.get("domain", "")).strip().lower()
                with LOCK:
                    head, secs = read_list(); n = 0
                    for s in secs:
                        if d in s[1]: s[1].remove(d); n += 1
                    if n: write_list(head, secs)
                return self._send(200, {"removed": n})
            if self.path == "/api/discover":
                return self._send(200, discover(str(j.get("url", "")).strip()))
            if self.path == "/api/check":
                h = str(j.get("host", "")).strip().lower()
                if not DOMAIN_RX.match(h): return self._send(400, {"error": "Не домен"})
                return self._send(200, direct_check(h))
        except (ValueError, subprocess.TimeoutExpired) as e:
            return self._send(400, {"error": str(e) or "время вышло"})
        self._send(404, {"error": "нет"})

if __name__ == "__main__":
    ThreadingHTTPServer(LISTEN, H).serve_forever()
