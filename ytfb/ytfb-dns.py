#!/usr/bin/env python3
"""ytfb-dns: обход по доменам.

Два источника имён, оба сверяются со списком /etc/ytfb/domains.txt
(имя и все поддомены; файл перечитывается на ходу):

1. DNS-ответы (UDP, порт-источник 53), проходящие через сервер: совпало
   спрошенное имя или любое имя в цепочке CNAME -> A-адреса в набор.
2. SNI из начала TLS-рукопожатия транзитного трафика: TCP ClientHello
   (порт 443) и QUIC Initial (UDP 443, расшифровывается по RFC 9001 --
   ключи Initial выводятся из открытого DCID). Нужно, когда DNS за
   устройство делает кто-то другой (роутер, DoH/DoT): адрес назначения
   соединения с нужным SNI -> в набор.

Адреса кладутся в nft-набор inet ytfb fb4 (по умолчанию на 2 ч) -- дальше
работает ytfb: TCP уходит во внешний выход, QUIC к этим адресам
сбрасывается, и клиент переходит на TCP. Первое соединение к новому
адресу может успеть уйти напрямую -- следующие идут уже в обход.
"""
import os, socket, struct, subprocess, sys, time, select

DOMAINS_FILE = os.environ.get("YTFB_DOMAINS", "/etc/ytfb/domains.txt")
TIMEOUT = os.environ.get("YTFB_DNS_TIMEOUT", "2h")
WITH_OUTGOING = os.environ.get("YTFB_SNI_OUTGOING", "0") == "1"   # для отладки: и свой трафик сервера
DEBUG = os.environ.get("YTFB_DEBUG", "0") == "1"                  # печатать каждое увиденное имя
REFRESH = 600          # тот же адрес повторно в nft не чаще раза в 10 мин
ETH_P_IP = 0x0800
SO_ATTACH_FILTER = 26
PACKET_OUTGOING = 4

# --- classic BPF -------------------------------------------------------------
def asm(prog):
    """Мини-ассемблер: метки 'name:' и переходы по имени метки."""
    labels, out, i = {}, [], 0
    for x in prog:
        if isinstance(x, str):
            labels[x.rstrip(":")] = i
        else:
            i += 1
    i = 0
    for x in prog:
        if isinstance(x, str):
            continue
        code, jt, jf, k = x
        jt = labels[jt] - i - 1 if isinstance(jt, str) else jt
        jf = labels[jf] - i - 1 if isinstance(jf, str) else jf
        out.append((code, jt, jf, k))
        i += 1
    return out

LDB, LDH, JEQ, JSET, MSH, LDH_X, LDB_X, AND, RSH, ADDX, TAX, RET = 0x30, 0x28, 0x15, 0x45, 0xb1, 0x48, 0x50, 0x54, 0x74, 0x0c, 0x07, 0x06
# DNS: IPv4 UDP, не фрагмент, порт-источник 53
BPF_DNS = asm([(LDB, 0, 0, 9), (JEQ, 0, "no", 17), (LDH, 0, 0, 6), (JSET, "no", 0, 0x1fff),
               (MSH, 0, 0, 0), (LDH_X, 0, 0, 0), (JEQ, 0, "no", 53), (RET, 0, 0, 65535), "no:", (RET, 0, 0, 0)])
# SNI: TCP->443 с началом TLS-записи (0x16) или UDP->443 с QUIC long header Initial
BPF_SNI = asm([
    (LDB, 0, 0, 9), (JEQ, "tcp", 0, 6), (JEQ, "udp", "no", 17),
    "tcp:", (LDH, 0, 0, 6), (JSET, "no", 0, 0x1fff), (MSH, 0, 0, 0), (LDH_X, 0, 0, 2), (JEQ, 0, "no", 443),
    (LDB_X, 0, 0, 12), (AND, 0, 0, 0xf0), (RSH, 0, 0, 2), (ADDX, 0, 0, 0), (TAX, 0, 0, 0),
    (LDB_X, 0, 0, 0), (JEQ, "yes", "no", 0x16),
    "udp:", (LDH, 0, 0, 6), (JSET, "no", 0, 0x1fff), (MSH, 0, 0, 0), (LDH_X, 0, 0, 2), (JEQ, 0, "no", 443),
    (LDB_X, 0, 0, 8), (AND, 0, 0, 0xf0), (JEQ, "yes", "no", 0xc0),
    "yes:", (RET, 0, 0, 65535), "no:", (RET, 0, 0, 0)])


def raw_socket(bpf):
    import ctypes
    s = socket.socket(socket.AF_PACKET, socket.SOCK_DGRAM, socket.htons(ETH_P_IP))
    prog = b"".join(struct.pack("HBBI", *i) for i in bpf)
    buf = ctypes.create_string_buffer(prog)
    s.setsockopt(socket.SOL_SOCKET, SO_ATTACH_FILTER, struct.pack("HL", len(bpf), ctypes.addressof(buf)))
    return s


# --- список доменов ------------------------------------------------------------
def load_domains():
    out = set()
    try:
        with open(DOMAINS_FILE) as f:
            for line in f:
                d = line.split("#", 1)[0].strip().lower().strip(".")
                if d:
                    out.add(d)
    except FileNotFoundError:
        pass
    return out


def match(name, domains):
    parts = name.lower().rstrip(".").split(".")
    return any(".".join(parts[i:]) in domains for i in range(len(parts)))


# --- DNS -----------------------------------------------------------------------
def read_name(buf, off):
    labels, jumped, end, hops = [], False, off, 0
    while True:
        if off >= len(buf) or hops > 64:
            raise ValueError("bad name")
        n = buf[off]
        if n == 0:
            off += 1
            break
        if n & 0xC0 == 0xC0:
            ptr = ((n & 0x3F) << 8) | buf[off + 1]
            if not jumped:
                end = off + 2
            off, jumped, hops = ptr, True, hops + 1
            continue
        labels.append(buf[off + 1:off + 1 + n].decode("ascii", "replace"))
        off += 1 + n
    return ".".join(labels), (end if jumped else off)


def parse_dns(dns):
    """-> (имена из вопроса и CNAME, [A-адреса])"""
    if len(dns) < 12:
        return [], []
    flags, qd, an = struct.unpack("!2xHHH4x", dns[:12])
    if not flags & 0x8000 or flags & 0x000F:
        return [], []
    off, names, ips = 12, [], []
    for _ in range(qd):
        n, off = read_name(dns, off)
        names.append(n)
        off += 4
    for _ in range(an):
        n, off = read_name(dns, off)
        typ, _cls, _ttl, ln = struct.unpack("!HHIH", dns[off:off + 10])
        off += 10
        if typ == 1 and ln == 4:
            ips.append(socket.inet_ntoa(dns[off:off + 4]))
        elif typ == 5:
            names.append(n)
            names.append(read_name(dns, off)[0])
        off += ln
    return names, ips


# --- TLS ClientHello -> SNI ----------------------------------------------------
class Incomplete(Exception):
    pass


def sni_from_handshake(hs):
    """hs -- начало handshake-потока (без заголовка TLS-записи). Incomplete,
    если данных пока не хватает; None, если это не ClientHello или SNI нет."""
    if len(hs) < 4:
        raise Incomplete
    if hs[0] != 1:
        return None
    ln = int.from_bytes(hs[1:4], "big")
    body = hs[4:4 + ln]
    if len(body) < ln:
        raise Incomplete
    p = 2 + 32
    p += 1 + body[p]
    p += 2 + int.from_bytes(body[p:p + 2], "big")
    p += 1 + body[p]
    end = p + 2 + int.from_bytes(body[p:p + 2], "big")
    p += 2
    while p + 4 <= end:
        et, el = struct.unpack("!HH", body[p:p + 4])
        p += 4
        if et == 0:
            q = p + 2
            if body[q] == 0:
                nl = int.from_bytes(body[q + 1:q + 3], "big")
                return body[q + 3:q + 3 + nl].decode("ascii", "replace")
            return None
        p += el
    return None


def tls_records_handshake(data):
    """Склеивает handshake-данные из TLS-записей (ClientHello бывает длиннее одной записи)."""
    out, p = b"", 0
    while p + 5 <= len(data):
        if data[p] != 0x16:
            break
        rl = int.from_bytes(data[p + 3:p + 5], "big")
        out += data[p + 5:p + 5 + rl]
        if p + 5 + rl > len(data):
            break
        p += 5 + rl
    return out


# --- QUIC Initial (RFC 9001) ---------------------------------------------------
try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives import hmac, hashes
    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False

QUIC_V1_SALT = bytes.fromhex("38762cf7f55934b34d179ae6a4c80cadccbb7f0a")


def _hkdf_extract(salt, ikm):
    h = hmac.HMAC(salt, hashes.SHA256())
    h.update(ikm)
    return h.finalize()


def _hkdf_label(secret, label, length):
    full = b"tls13 " + label
    info = struct.pack("!H", length) + bytes([len(full)]) + full + b"\x00"
    out, t, i = b"", b"", 1
    while len(out) < length:
        h = hmac.HMAC(secret, hashes.SHA256())
        h.update(t + info + bytes([i]))
        t = h.finalize()
        out += t
        i += 1
    return out[:length]


def _varint(b, p):
    l = 1 << (b[p] >> 6)
    v = b[p] & 0x3f
    for i in range(1, l):
        v = (v << 8) | b[p + i]
    return v, p + l


def quic_initial_crypto(pkt):
    """-> (dcid, [(offset, data)]) из клиентского QUIC v1 Initial, или None."""
    if len(pkt) < 7 or pkt[0] & 0xf0 != 0xc0 or pkt[1:5] != b"\x00\x00\x00\x01":
        return None
    p = 5
    dl = pkt[p]; dcid = pkt[p + 1:p + 1 + dl]; p += 1 + dl
    sl = pkt[p]; p += 1 + sl
    tl, p = _varint(pkt, p); p += tl
    length, p = _varint(pkt, p)
    pn_off = p
    secret = _hkdf_label(_hkdf_extract(QUIC_V1_SALT, dcid), b"client in", 32)
    key, iv, hp = (_hkdf_label(secret, b"quic key", 16), _hkdf_label(secret, b"quic iv", 12),
                   _hkdf_label(secret, b"quic hp", 16))
    sample = pkt[pn_off + 4:pn_off + 20]
    if len(sample) < 16:
        return None
    enc = Cipher(algorithms.AES(hp), modes.ECB()).encryptor()
    mask = enc.update(sample) + enc.finalize()
    first = pkt[0] ^ (mask[0] & 0x0f)
    pnl = (first & 3) + 1
    pn = bytes(pkt[pn_off + i] ^ mask[1 + i] for i in range(pnl))
    header = bytes([first]) + pkt[1:pn_off] + pn
    payload = pkt[pn_off + pnl:pn_off + length]
    nonce = bytes(a ^ b for a, b in zip(iv, int.from_bytes(pn, "big").to_bytes(12, "big")))
    try:
        plain = AESGCM(key).decrypt(nonce, bytes(payload), header)
    except Exception:
        return None
    frames, p = [], 0
    while p < len(plain):
        t = plain[p]
        if t in (0x00, 0x01):                 # PADDING, PING
            p += 1
        elif t == 0x06:                       # CRYPTO
            off, p = _varint(plain, p + 1)
            ln, p = _varint(plain, p)
            frames.append((off, plain[p:p + ln]))
            p += ln
        elif t in (0x02, 0x03):               # ACK
            _, p = _varint(plain, p + 1)
            _, p = _varint(plain, p)
            cnt, p = _varint(plain, p)
            _, p = _varint(plain, p)
            for _ in range(cnt):
                _, p = _varint(plain, p)
                _, p = _varint(plain, p)
            if t == 0x03:
                for _ in range(3):
                    _, p = _varint(plain, p)
        else:
            break
    return bytes(dcid), frames


def assemble(chunks):
    """Непрерывный префикс потока с нуля из кусков (offset, data)."""
    buf = b""
    for off, data in sorted(chunks):
        if off > len(buf):
            break
        buf += data[len(buf) - off:]
    return buf


# --- nft -------------------------------------------------------------------------
def _nft_add1(elems):
    r = subprocess.run(["nft", "add", "element", "inet", "ytfb", "fb4", "{ " + elems + " }"],
                       capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()


def nft_add(ips):
    ok, err = _nft_add1(", ".join(f"{ip} timeout {TIMEOUT}" for ip in ips))
    if ok:
        return ok, err
    # fb4 — набор с интервалами: адрес внутри уже добавленной подсети даёт «interval overlaps»
    # и nft отвергает ВСЮ пачку. Добавляем по одному; покрытые подсетью считаем добавленными.
    bad = []
    for ip in ips:
        o, e = _nft_add1(f"{ip} timeout {TIMEOUT}")
        if not o and "overlaps" not in e:
            bad.append(f"{ip}: {e.splitlines()[-1] if e else '?'}")
    return (not bad), "; ".join(bad)


def main():
    domains = load_domains()
    mtime = os.path.getmtime(DOMAINS_FILE) if os.path.exists(DOMAINS_FILE) else 0
    sdns, ssni = raw_socket(BPF_DNS), raw_socket(BPF_SNI)
    seen, pend = {}, {}   # pend: ключ потока -> (время, данные/куски)
    print(f"ytfb-dns: {len(domains)} доменов из {DOMAINS_FILE}; SNI: TCP" +
          (" + QUIC" if HAVE_CRYPTO else " (QUIC без python3-cryptography не разбирается)"), flush=True)
    last_check = time.time()

    def hit(source, name, ips):
        now = time.time()
        new = [ip for ip in ips if now - seen.get(ip, 0) > REFRESH]
        if not new:
            return
        ok, err = nft_add(new)
        if ok:
            for ip in new:
                seen[ip] = now
            print(f"+ {source} {name} -> {' '.join(new)}", flush=True)
        else:
            print(f"! nft: {err}", flush=True)

    while True:
        r, _, _ = select.select([sdns, ssni], [], [], 5)
        now = time.time()
        if now - last_check > 30:
            last_check = now
            try:
                m = os.path.getmtime(DOMAINS_FILE)
                if m != mtime:
                    mtime, domains = m, load_domains()
                    print(f"ytfb-dns: список обновлён, {len(domains)} доменов", flush=True)
            except FileNotFoundError:
                pass
            pend = {k: v for k, v in pend.items() if now - v[0] < 5}
            if len(seen) > 50000:
                seen = {k: v for k, v in seen.items() if now - v < REFRESH}
        for s in r:
            try:
                pkt, addr = s.recvfrom(65535)
            except OSError:
                continue
            if s is ssni and addr[2] == PACKET_OUTGOING and not WITH_OUTGOING:
                continue
            try:
                ihl = (pkt[0] & 0x0F) * 4
                if s is sdns:
                    names, ips = parse_dns(pkt[ihl + 8:])
                    if ips and any(match(n, domains) for n in names):
                        hit("dns", names[0], ips)
                    continue
                dst = socket.inet_ntoa(pkt[16:20])
                if now - seen.get(dst, 0) <= REFRESH:
                    continue
                if pkt[9] == 6:
                    doff = (pkt[ihl + 12] >> 4) * 4
                    payload = pkt[ihl + doff:]
                    key = (pkt[12:16], pkt[ihl:ihl + 2], dst)
                    data = payload
                    if key in pend:
                        data = pend.pop(key)[1] + payload
                    try:
                        name = sni_from_handshake(tls_records_handshake(data))
                    except (Incomplete, IndexError):
                        if len(data) < 16384:
                            pend[key] = (now, data)
                        continue
                    if DEBUG:
                        print(f"  tls {dst} {name}", flush=True)
                    if name and match(name, domains):
                        hit("tls", name, [dst])
                elif HAVE_CRYPTO:
                    res = quic_initial_crypto(pkt[ihl + 8:])
                    if not res:
                        continue
                    dcid, frames = res
                    key = ("q", dcid, dst)
                    chunks = (pend.pop(key)[1] if key in pend else []) + frames
                    try:
                        name = sni_from_handshake(assemble(chunks))
                    except (Incomplete, IndexError):
                        pend[key] = (now, chunks)
                        continue
                    if DEBUG:
                        print(f"  quic {dst} {name}", flush=True)
                    if name and match(name, domains):
                        hit("quic", name, [dst])
            except Exception:
                continue


if __name__ == "__main__":
    sys.exit(main())
