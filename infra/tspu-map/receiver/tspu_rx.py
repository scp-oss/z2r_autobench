#!/usr/bin/env python3
# Приёмник зонда ТСПУ (Zenith). Слушает TCP-порты, ничего не отвечает, пишет:
#  - что пришло в приложение (первые байты, сколько, чем закончилось: FIN/RST/таймаут);
#  - все TCP-пакеты этих портов с интерфейса (TTL, IP ID, флаги, seq, длина) — видно
#    вброшенные ТСПУ RST в сторону сервера. Только эти порты (BPF в ядре), лёгкий.
import socket, struct, json, time, threading, os, sys, hashlib
PORTS = [int(p) for p in os.environ.get('PORTS', '47400,8443').split(',')]
IFACE = os.environ.get('IFACE', 'eth0')
LOG = os.environ.get('LOG', '/var/lib/tspu-rx/log.jsonl')
MAXLOG = 5 * 1024 * 1024
lock = threading.Lock()

def log(rec):
    rec['t'] = round(time.time(), 4)
    line = json.dumps(rec, separators=(',', ':')) + '\n'
    with lock:
        try:
            if os.path.exists(LOG) and os.path.getsize(LOG) > MAXLOG:
                os.replace(LOG, LOG + '.1')
            with open(LOG, 'a') as f: f.write(line)
        except Exception: pass

def bpf():
    p1, p2 = PORTS[0], PORTS[1] if len(PORTS) > 1 else PORTS[0]
    ins = [(0x28,0,0,12),(0x15,0,12,0x800),(0x30,0,0,23),(0x15,0,10,6),(0x28,0,0,20),(0x45,8,0,0x1fff),
           (0xb1,0,0,14),(0x48,0,0,16),(0x15,4,0,p1),(0x15,3,0,p2),(0x48,0,0,14),(0x15,1,0,p1),(0x15,0,1,p2),
           (0x6,0,0,0x40000),(0x6,0,0,0)]
    import ctypes
    buf = ctypes.create_string_buffer(b''.join(struct.pack('HBBI', *i) for i in ins))
    return struct.pack('HL', len(ins), ctypes.addressof(buf)), buf

def sniff():
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0800))
    prog, keep = bpf()
    s.setsockopt(socket.SOL_SOCKET, 26, prog)  # SO_ATTACH_FILTER
    s.bind((IFACE, 0))
    while True:
        pkt, addr = s.recvfrom(65535)
        try:
            ip = pkt[14:]
            ihl = (ip[0] & 15) * 4
            tot, ipid, ttl = struct.unpack('!H', ip[2:4])[0], struct.unpack('!H', ip[4:6])[0], ip[8]
            src, dst = socket.inet_ntoa(ip[12:16]), socket.inet_ntoa(ip[16:20])
            tcp = ip[ihl:]
            sp, dp, seq, ack = struct.unpack('!HHII', tcp[:12])
            off = (tcp[12] >> 4) * 4; fl = tcp[13]; win = struct.unpack('!H', tcp[14:16])[0]
            plen = tot - ihl - off
            out = addr[2] == socket.PACKET_OUTGOING
            pl = tcp[off:off + min(plen, 64)]
            log({'k': 'pkt', 'dir': 'out' if out else 'in', 'src': src, 'sp': sp, 'dst': dst, 'dp': dp,
                 'ttl': ttl, 'id': ipid, 'fl': fl, 'seq': seq, 'ack': ack, 'win': win, 'len': plen,
                 'h': pl[:16].hex() if plen else ''})
        except Exception: pass

def serve(port):
    ls = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    ls.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ls.bind(('0.0.0.0', port)); ls.listen(64)
    while True:
        c, a = ls.accept()
        threading.Thread(target=conn, args=(c, a, port), daemon=True).start()

def conn(c, a, port):
    c.settimeout(12); got = b''; end = 'timeout'
    try:
        while len(got) < 16384:
            d = c.recv(4096)
            if not d: end = 'fin'; break
            got += d
    except ConnectionResetError: end = 'rst'
    except socket.timeout: end = 'timeout'
    except Exception as e: end = 'err:' + type(e).__name__
    finally:
        try: c.close()
        except Exception: pass
    log({'k': 'conn', 'port': port, 'src': a[0], 'sp': a[1], 'n': len(got), 'end': end,
         'head': got[:24].hex(), 'sha': hashlib.sha256(got).hexdigest()[:12] if got else ''})

os.makedirs(os.path.dirname(LOG), exist_ok=True)
threading.Thread(target=sniff, daemon=True).start()
for p in PORTS[1:]: threading.Thread(target=serve, args=(p,), daemon=True).start()
serve(PORTS[0])
