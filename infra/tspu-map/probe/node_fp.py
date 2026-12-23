#!/usr/bin/env python3
# Отпечаток ТСПУ с одного узла (Zenith tspu-map). Запускается от root, ~3–4 минуты.
#   python3 -I node_fp.py RECEIVER_IP PORT
# Делает:
#   1) обычные TLS-соединения с набором SNI на приёмник (мимо zapret, SO_MARK) и ловит
#      все входящие RST/SYN-ACK сырым сокетом — для сигнатуры поддельного RST;
#   2) ttlprobe: ClientHello с битой суммой (badsum), с опцией TCP-MD5 (md5),
#      и разрезанный на 40-байтные сегменты (split) — дошло ли продолжение, решает
#      оркестратор по логу приёмника.
# Печатает одну строку JSON в конце.
import json, os, select, socket, ssl, struct, subprocess, sys, threading, time

MARK = 0x40000000
HOST, PORT = sys.argv[1], int(sys.argv[2])
HERE = os.path.dirname(os.path.abspath(__file__))
SNIS = os.environ.get('FP_SNIS', 'example.com,example.org,www.google.com,ya.ru,www.microsoft.com,www.apple.com,github.com,'
                      'www.wikipedia.org,rutracker.org,www.youtube.com,instagram.com,x.com,discord.com,meduza.io,'
                      'protonvpn.com,signal.org').split(',')
TRIG = os.environ.get('FP_TRIG', 'example.com,www.google.com,ya.ru,rutracker.org,junk')

caps, stop = [], threading.Event()


def capture():
    rx = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_TCP)
    while not stop.is_set():
        r, _, _ = select.select([rx], [], [], 0.3)
        if not r:
            continue
        d, a = rx.recvfrom(65535)
        if a[0] != HOST:
            continue
        ihl = (d[0] & 15) * 4
        sp, dp, seq, ack = struct.unpack('!HHII', d[ihl:ihl + 12])
        fl = d[ihl + 13]
        if sp != PORT or not (fl & 0x06):          # только SYN-ACK и RST
            continue
        caps.append({'ts': round(time.time(), 4), 'dp': dp, 'fl': fl, 'ttl': d[8], 'tos': d[1], 'id': struct.unpack('!H', d[4:6])[0],
                     'win': struct.unpack('!H', d[ihl + 14:ihl + 16])[0], 'ack': ack})


def one(sni):
    s = socket.socket()
    s.settimeout(6)
    s.setsockopt(socket.SOL_SOCKET, 36, MARK)
    try:
        s.connect((HOST, PORT))
    except Exception as e:
        return {'sni': sni, 'sp': None, 'r': 'connect:' + type(e).__name__}
    sp = s.getsockname()[1]
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ss = ctx.wrap_socket(s, server_hostname=sni, do_handshake_on_connect=False)
    ss.settimeout(2.5)
    try:
        ss.do_handshake()
        r = 'answer'
    except ConnectionResetError:
        r = 'RST'
    except (socket.timeout, TimeoutError):
        r = 'sent'
    except Exception as e:
        r = type(e).__name__
    try:
        s.close()
    except Exception:
        pass
    return {'sni': sni, 'sp': sp, 'r': r}


def ttlprobe(env):
    e = dict(os.environ, REPS='2', LATER='3', MODE='cont', **env)
    p = subprocess.run([sys.executable, '-I', os.path.join(HERE, 'ttlprobe.py'), HOST, str(PORT), TRIG, '64'],
                       env=e, capture_output=True, text=True, timeout=600)
    try:
        return json.loads(p.stdout.strip().splitlines()[-1])
    except Exception:
        return {'error': (p.stderr or '')[-300:]}


t0 = time.time()
th = threading.Thread(target=capture, daemon=True)
th.start()
time.sleep(0.5)
sni = []
for x in SNIS:
    sni.append(one(x))
    time.sleep(1)
time.sleep(1.5)
stop.set()
out = {'v': 1, 't0': t0, 'sni': sni, 'caps': caps,
       'badsum': ttlprobe({'FOOL': 'badsum'}), 'md5': ttlprobe({'FOOL': 'md5'}),
       'split': ttlprobe({'FOOL': 'ttl', 'SEG': '40'}), 't1': time.time()}
print(json.dumps(out, separators=(',', ':')))
