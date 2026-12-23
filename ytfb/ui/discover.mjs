// Открыть сайт в headless Chrome через обход и собрать все домены, к которым обращается страница.
// node discover.mjs <url> [proxy]  → JSON {url, final, title, hosts:{host:count}, error}
import { spawn } from "node:child_process"; import fs from "node:fs";
const url = process.argv[2], proxy = process.argv[3] || "socks5://127.0.0.1:10808";
const port = 9470 + Math.floor(Math.random() * 20), dir = `/tmp/ytfb-disc-${port}`;
fs.rmSync(dir, { recursive: true, force: true });
const chrome = spawn("/usr/bin/google-chrome", ["--headless=new", `--remote-debugging-port=${port}`, "--remote-debugging-address=127.0.0.1",
  "--no-first-run", "--no-default-browser-check", `--user-data-dir=${dir}`, "--no-sandbox", `--proxy-server=${proxy}`, "--window-size=1366,900", "--lang=ru-RU", "about:blank"], { stdio: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const out = { url, final: "", title: "", hosts: {}, error: "" };
const done = (code = 0) => { try { chrome.kill("SIGKILL"); } catch {} setTimeout(() => fs.rmSync(dir, { recursive: true, force: true }), 300);
  process.stdout.write(JSON.stringify(out)); setTimeout(() => process.exit(code), 400); };
setTimeout(() => { out.error = out.error || "время вышло"; done(); }, 60000);
(async () => {
  let wsu = "";
  for (let i = 0; i < 60 && !wsu; i++) { try { const l = await (await fetch(`http://127.0.0.1:${port}/json`)).json(); const p = l.find((x) => x.type === "page"); if (p) wsu = p.webSocketDebuggerUrl; } catch {} if (!wsu) await sleep(250); }
  if (!wsu) { out.error = "Chrome не запустился"; return done(); }
  const ws = new WebSocket(wsu); let id = 0; const pend = new Map();
  const send = (m, p = {}) => { const i = ++id; ws.send(JSON.stringify({ id: i, method: m, params: p })); return new Promise((r) => pend.set(i, r)); };
  ws.onmessage = (m) => { const d = JSON.parse(m.data);
    if (d.id && pend.has(d.id)) { pend.get(d.id)(d); pend.delete(d.id); return; }
    if (d.method === "Network.requestWillBeSent") { try { const u = new URL(d.params.request.url); if (/^(https?|wss?):$/.test(u.protocol)) out.hosts[u.hostname] = (out.hosts[u.hostname] || 0) + 1; } catch {} }
    if (d.method === "Network.webSocketCreated") { try { const u = new URL(d.params.url); out.hosts[u.hostname] = (out.hosts[u.hostname] || 0) + 1; } catch {} } };
  await new Promise((r) => (ws.onopen = r));
  await send("Network.enable"); await send("Page.enable");
  await send("Network.setUserAgentOverride", { userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36", acceptLanguage: "ru-RU,ru;q=0.9,en;q=0.8" });
  const nav = await send("Page.navigate", { url });
  if (nav.result && nav.result.errorText) out.error = nav.result.errorText;
  await sleep(9000);
  // прокрутка — подгружаются ленивые картинки и виджеты
  for (let k = 0; k < 4; k++) { await send("Runtime.evaluate", { expression: "window.scrollBy(0, innerHeight)" }); await sleep(1200); }
  await sleep(2500);
  const r = await send("Runtime.evaluate", { expression: "JSON.stringify([location.href, document.title])", returnByValue: true });
  try { [out.final, out.title] = JSON.parse(r.result.result.value); } catch {}
  done();
})().catch((e) => { out.error = String(e); done(); });
