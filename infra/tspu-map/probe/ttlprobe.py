#!/usr/bin/env python3
# Зонд ТСПУ по TTL (Zenith). Сырые пакеты: рукопожатие обычным TTL, затем ClientHello
# с SNI-триггером и TTL=N (до сервера не доходит), затем «PING» полным TTL на тот же seq.
# Дошёл PING до приёмника → коробка дальше N хопов; не дошёл → ТСПУ в пределах N.
# Ядро на время замера не шлёт RST с порта зонда (одно правило iptables, снимается).
import socket, struct, random, time, sys, os, ssl, json, subprocess, select
DST = sys.argv[1]; DPORT = int(sys.argv[2]); SNIS = sys.argv[3].split(',')
TTLS = [int(x) for x in sys.argv[4].split(',')] if len(sys.argv) > 4 else list(range(1, 13))
MODE = os.environ.get('MODE', 'cont')
FOOL = os.environ.get('FOOL', 'ttl')   # ttl | badsum | md5 — чем «испорчен» ClientHello   # cont: PING сразу за ClientHello; same: на том же seq
MARK = 0x40000000
def csum(b):
    if len(b) % 2: b += b'\0'
    s = sum(struct.unpack('!%dH' % (len(b) // 2), b)); s = (s >> 16) + (s & 0xffff); s += s >> 16
    return ~s & 0xffff
SRC = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); SRC.connect((DST, 1)); SRC_IP = SRC.getsockname()[0]; SRC.close()
def pkt(sp, seq, ack, flags, payload=b'', ttl=64, ipid=None, fool=None):
    win = 64240
    opt = b''
    if fool == 'md5': opt = b'\x13\x12' + os.urandom(16) + b'\x01\x01'     # TCP MD5 (сервер без ключа отбросит)
    tcp = struct.pack('!HHIIBBHHH', sp, DPORT, seq, ack, (5 + len(opt) // 4) << 4, flags, win, 0, 0) + opt + payload
    ph = socket.inet_aton(SRC_IP) + socket.inet_aton(DST) + struct.pack('!BBH', 0, 6, len(tcp))
    c = csum(ph + tcp)
    if fool == 'badsum': c = (c + 1) & 0xffff or 1
    tcp = tcp[:16] + struct.pack('!H', c) + tcp[18:]
    ip = struct.pack('!BBHHHBBH4s4s', 0x45, 0, 20 + len(tcp), ipid if ipid is not None else random.randint(1, 65535), 0x4000, ttl, 6, 0,
                     socket.inet_aton(SRC_IP), socket.inet_aton(DST))
    ip = ip[:10] + struct.pack('!H', csum(ip)) + ip[12:]
    return ip + tcp
tx = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW); tx.setsockopt(socket.SOL_SOCKET, 36, MARK)
rx = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_TCP)
ic = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP)
def send(p): tx.sendto(p, (DST, 0))
def recv_tcp(sp, timeout):
    end = time.time() + timeout; out = []
    while time.time() < end:
        r, _, _ = select.select([rx, ic], [], [], max(0, end - time.time()))
        for s in r:
            d, a = s.recvfrom(65535)
            ihl = (d[0] & 15) * 4
            if s is rx:
                if a[0] != DST: continue
                tsp, tdp, seq, ack = struct.unpack('!HHII', d[ihl:ihl + 12])
                if tdp != sp: continue
                out.append(('tcp', d[13] if False else d[ihl + 13], seq, ack, d[8], struct.unpack('!H', d[4:6])[0]))
            else:
                if d[ihl] != 11: continue          # time exceeded
                inner = d[ihl + 8:]; iihl = (inner[0] & 15) * 4
                if socket.inet_ntoa(inner[16:20]) != DST: continue
                isp = struct.unpack('!H', inner[iihl:iihl + 2])[0]
                if isp != sp: continue
                out.append(('icmp', a[0]))
    return out
def client_hello(sni):
    ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
    i, o = ssl.MemoryBIO(), ssl.MemoryBIO(); so = ctx.wrap_bio(i, o, server_hostname=sni)
    try: so.do_handshake()
    except ssl.SSLWantReadError: pass
    return o.read()
def payload_for(x):
    if x == 'junk': return os.urandom(1555)
    if x == 'gap': return b'\0' * 1555          # не отправляется — только сдвиг seq
    return client_hello(x)
CHS = {x: payload_for(x) for x in SNIS}
REPS = int(os.environ.get('REPS', '1'))
res = []
plan = [(n, x) for _ in range(REPS) for n in TTLS for x in SNIS]
random.shuffle(plan)
for n, SNI in plan:
    CH = CHS[SNI]
    sp = random.randint(40000, 59000)
    rule = ['iptables', '-I', 'OUTPUT', '-p', 'tcp', '--sport', str(sp), '-d', DST, '--tcp-flags', 'RST', 'RST', '-j', 'DROP']
    subprocess.run(rule, check=True)
    try:
        isn = random.randint(0, 2**32 - 1)
        send(pkt(sp, isn, 0, 0x02))
        sa = [x for x in recv_tcp(sp, 3) if x[0] == 'tcp' and x[1] & 0x12 == 0x12]
        if not sa: res.append({'ttl': n, 'sni': SNI, 'r': 'no-synack'}); continue
        sseq = sa[0][2]; seq = isn + 1; ack = sseq + 1
        send(pkt(sp, seq, ack, 0x10))
        if SNI != 'gap':
            SEG = int(os.environ.get('SEG', '1000'))
            for off in range(0, len(CH), SEG):
                send(pkt(sp, seq + off, ack, 0x18, CH[off:off + SEG], ttl=n) if FOOL == 'ttl' else pkt(sp, seq + off, ack, 0x18, CH[off:off + SEG], fool=FOOL))
        ev = recv_tcp(sp, 0.8)
        tag = b'%05d' % sp
        ping = b'P' + tag + b'-%02d-' % n + b'x' * (54 - 10)
        pseq = seq + len(CH) if MODE == 'cont' else seq
        send(pkt(sp, pseq, ack, 0x18, ping))
        ev += recv_tcp(sp, 1.2)
        # серия продолжений: блокировка может включаться не сразу
        t0 = time.time(); q = pseq + len(ping); extra = []
        for at in [float(x) for x in os.environ.get('LATER', '').split(',') if x]:
            ev += recv_tcp(sp, max(0, at - (time.time() - t0)))
            pl = b'L' + tag + b'-%04.1f' % at; pl += b'y' * (54 - len(pl))
            send(pkt(sp, q, ack, 0x18, pl)); extra.append((round(at, 1), q)); q += len(pl)
        routers = sorted({e[1] for e in ev if e[0] == 'icmp'})
        rsts = [e for e in ev if e[0] == 'tcp' and e[1] & 0x04]
        acks = [e for e in ev if e[0] == 'tcp' and not e[1] & 0x04 and e[3] > seq]
        res.append({'ttl': n, 'sni': SNI, 'sp': sp, 'pseq': pseq, 'router': routers, 'rst_in': [(e[4], e[5]) for e in rsts], 'acked': max([e[3] - seq for e in acks], default=0), 'tag': tag.decode(), 'later': [a for a, q in extra]})
    finally:
        subprocess.run(['iptables', '-D'] + rule[2:], check=False)
    time.sleep(2)
print(json.dumps({'dst': DST, 'port': DPORT, 'mode': MODE, 'fool': FOOL, 'src': SRC_IP, 'res': res}))
