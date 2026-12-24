"""Tuya local LAN protocol (TCP 6668), versions 3.3, 3.4 and 3.5 — just what a status query and a
DP write need. Follows tinytuya (github.com/jasonacox/tinytuya), the reference every Tuya local
integration builds on; only `cryptography` is used, which Mate already ships.

3.3  frames 000055AA … CRC32 … 0000AA55, payload AES-128-ECB with the device's local key.
3.4  same frames with HMAC-SHA256 instead of CRC; a session key is negotiated first (cmd 3/4/5).
3.5  frames 00006699 … 00009966, AES-GCM (header as associated data); session key as in 3.4.

One connection per call: the device takes a single local client at a time, so nothing is kept open.
"""
import binascii
import hashlib
import hmac
import json
import os
import socket
import struct
import time

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PORT = 6668
P55, S55 = 0x000055AA, 0x0000AA55
P66, S66 = 0x00006699, 0x00009966
NEG_START, NEG_RESP, NEG_FINISH = 3, 4, 5
CONTROL, STATUS, HEART_BEAT, DP_QUERY, CONTROL_NEW, DP_QUERY_NEW = 7, 8, 9, 0x0A, 0x0D, 0x10
_NO_HEADER = {DP_QUERY, DP_QUERY_NEW, HEART_BEAT, NEG_START, NEG_RESP, NEG_FINISH}
VERSIONS = ("3.5", "3.4", "3.3")


class TuyaError(Exception):
    pass


# ── crypto helpers ───────────────────────────────────────────────────────────────────────────────

def ecb_encrypt(key: bytes, data: bytes, pad: bool = True) -> bytes:
    if pad:
        p = padding.PKCS7(128).padder()
        data = p.update(data) + p.finalize()
    e = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return e.update(data) + e.finalize()


def ecb_decrypt(key: bytes, data: bytes, unpad: bool = True) -> bytes:
    d = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    out = d.update(data) + d.finalize()
    if unpad and out:
        n = out[-1]
        if 1 <= n <= 16 and out.endswith(bytes([n]) * n):
            out = out[:-n]
    return out


# ── framing ──────────────────────────────────────────────────────────────────────────────────────

def pack(version: str, seq: int, cmd: int, payload: bytes, key: bytes) -> bytes:
    """One frame. `payload` is already encrypted for 3.3/3.4; for 3.5 it is plaintext and is
    sealed here with AES-GCM (the frame's header as associated data)."""
    if version == "3.5":
        header = struct.pack(">IHIII", P66, 0, seq, cmd, len(payload) + 12 + 16)
        iv = os.urandom(12)
        sealed = AESGCM(key).encrypt(iv, payload, header[4:])
        return header + iv + sealed + struct.pack(">I", S66)
    if version == "3.4":
        header = struct.pack(">IIII", P55, seq, cmd, len(payload) + 32 + 4)
        mac = hmac.new(key, header + payload, hashlib.sha256).digest()
        return header + payload + mac + struct.pack(">I", S55)
    header = struct.pack(">IIII", P55, seq, cmd, len(payload) + 4 + 4)
    crc = binascii.crc32(header + payload) & 0xFFFFFFFF
    return header + payload + struct.pack(">I", crc) + struct.pack(">I", S55)


def unpack_all(buf: bytes, version: str, key: bytes):
    """Split a byte stream into complete frames: ([(cmd, payload bytes)], rest). 3.5 payloads come
    back decrypted; 3.3/3.4 ones still encrypted (their return code removed)."""
    out = []
    while True:
        i55, i66 = buf.find(struct.pack(">I", P55)), buf.find(struct.pack(">I", P66))
        starts = [i for i in (i55, i66) if i >= 0]
        if not starts:
            return out, b""
        i = min(starts)
        buf = buf[i:]
        if buf[:4] == struct.pack(">I", P66):
            if len(buf) < 18:
                return out, buf
            _, _, seq, cmd, length = struct.unpack(">IHIII", buf[:18])
            total = 18 + length + 4
            if len(buf) < total:
                return out, buf
            frame, buf = buf[:total], buf[total:]
            iv, sealed = frame[18:30], frame[30:18 + length]
            try:
                data = AESGCM(key).decrypt(iv, sealed, frame[4:18])
            except Exception as e:  # noqa: BLE001
                raise TuyaError(f"cannot decrypt (wrong local key or version?): {type(e).__name__}")
            out.append((cmd, _strip_retcode(data)))
            continue
        if len(buf) < 16:
            return out, buf
        _, seq, cmd, length = struct.unpack(">IIII", buf[:16])
        total = 16 + length
        if len(buf) < total:
            return out, buf
        frame, buf = buf[:total], buf[total:]
        tail = 36 if version == "3.4" else 8
        payload = frame[16:total - tail]
        if version == "3.4":
            mac = frame[total - 36:total - 4]
            if not hmac.compare_digest(mac, hmac.new(key, frame[:total - 36], hashlib.sha256).digest()):
                raise TuyaError("HMAC mismatch (wrong local key or version?)")
        out.append((cmd, _strip_retcode(payload)))


def _strip_retcode(p: bytes) -> bytes:
    if len(p) >= 4 and p[:3] == b"\x00\x00\x00" and p[3] < 0x10:
        return p[4:]
    return p


def _strip_version(p: bytes) -> bytes:
    if len(p) >= 15 and p[:1] == b"3" and p[1:2] == b".":
        return p[15:]
    return p


def parse_json(p: bytes):
    p = _strip_version(p)
    a, b = p.find(b"{"), p.rfind(b"}")
    if a < 0 or b < a:
        return None
    try:
        return json.loads(p[a:b + 1].decode("utf-8", "replace"))
    except ValueError:
        return None


# ── device ───────────────────────────────────────────────────────────────────────────────────────

class Device:
    def __init__(self, dev_id: str, local_key: str, host: str, version: str = "auto", timeout: float = 6.0):
        self.dev_id, self.host, self.timeout = dev_id, host, timeout
        self.key = local_key.encode("latin1")
        if len(self.key) != 16:
            raise TuyaError("the local key must be 16 characters")
        self.version = version if version in VERSIONS else "auto"
        self.seq = 1

    # one session ─────────────────────────────────────────────
    def _open(self, version):
        s = socket.create_connection((self.host, PORT), timeout=self.timeout)
        s.settimeout(self.timeout)
        session = self.key
        buf = b""
        if version in ("3.4", "3.5"):
            local_nonce = os.urandom(16)
            self._send(s, version, NEG_START, local_nonce, self.key)
            frames, buf = self._recv(s, version, self.key, buf, want=NEG_RESP)
            data = dict(frames).get(NEG_RESP)
            if data is None:
                s.close()
                raise TuyaError("no session-key answer")
            if version == "3.4":
                data = ecb_decrypt(self.key, data)
            if not data or len(data) < 48:
                s.close()
                raise TuyaError("no session-key answer")
            remote_nonce, mac = data[-48:-32], data[-32:]
            if not hmac.compare_digest(mac, hmac.new(self.key, local_nonce, hashlib.sha256).digest()):
                s.close()
                raise TuyaError("session-key answer does not match the local key")
            self._send(s, version, NEG_FINISH, hmac.new(self.key, remote_nonce, hashlib.sha256).digest(), self.key)
            x = bytes(a ^ b for a, b in zip(local_nonce, remote_nonce))
            if version == "3.4":
                session = ecb_encrypt(self.key, x, pad=False)
            else:
                session = AESGCM(self.key).encrypt(local_nonce[:12], x, None)[:16]
        return s, session, buf

    def _send(self, s, version, cmd, plain: bytes, key: bytes):
        if version == "3.5":
            payload = plain
        elif version == "3.4":
            payload = ecb_encrypt(key, plain)
        else:
            payload = plain if cmd in (NEG_START, NEG_FINISH) else ecb_encrypt(key, plain)
        self.seq += 1
        s.sendall(pack(version, self.seq, cmd, payload, key))

    def _recv(self, s, version, key, buf, want=None, until_json=False):
        frames, deadline = [], time.time() + self.timeout
        while time.time() < deadline:
            try:
                chunk = s.recv(4096)
            except socket.timeout:
                break
            if not chunk:
                break
            got, buf = unpack_all(buf + chunk, version, key)
            frames += got
            if want is not None and any(c == want for c, _ in frames):
                break
            if until_json and any(self._decode(version, key, c, p) for c, p in frames):
                break
        return frames, buf

    def _decode(self, version, key, cmd, payload):
        if not payload:
            return None
        if version == "3.3":
            p = _strip_version(payload)
            p = ecb_decrypt(key, p) if p[:1] != b"{" else p
        elif version == "3.4":
            p = ecb_decrypt(key, payload)
        else:
            p = payload
        j = parse_json(p)
        return j if isinstance(j, dict) else None

    def _query(self, version) -> dict:
        s, key, buf = self._open(version)
        try:
            t = str(int(time.time()))
            body = json.dumps({"gwId": self.dev_id, "devId": self.dev_id, "uid": self.dev_id, "t": t},
                              separators=(",", ":")).encode()
            self._send(s, version, DP_QUERY if version == "3.3" else DP_QUERY_NEW, body, key)
            frames, _ = self._recv(s, version, key, buf, until_json=True)
            for c, p in frames:
                j = self._decode(version, key, c, p)
                if j:
                    dps = j.get("dps") or (j.get("data") or {}).get("dps")
                    if dps is not None:
                        return dps
            raise TuyaError("no status answer")
        finally:
            s.close()

    def status(self) -> dict:
        """The device's data points {"101": …}. With version "auto" the versions are tried newest
        first and the one that answers is remembered."""
        versions = [self.version] if self.version != "auto" else list(VERSIONS)
        last = None
        for v in versions:
            try:
                dps = self._query(v)
                self.version = v
                return dps
            except (OSError, TuyaError, ValueError) as e:
                last = e
        raise TuyaError(f"no answer from {self.host}: {last}")

    def set(self, dps: dict) -> dict:
        """Write data points; returns whatever the device reported back (may be {})."""
        if self.version == "auto":
            self.status()
        v = self.version
        s, key, buf = self._open(v)
        try:
            t = int(time.time())
            if v == "3.3":
                body = json.dumps({"devId": self.dev_id, "uid": self.dev_id, "t": str(t), "dps": dps},
                                  separators=(",", ":")).encode()
                plain = ecb_encrypt(key, body)
                self.seq += 1
                s.sendall(pack(v, self.seq, CONTROL, b"3.3" + b"\x00" * 12 + plain, key))
            else:
                body = json.dumps({"protocol": 5, "t": t, "data": {"dps": dps}}, separators=(",", ":")).encode()
                self._send(s, v, CONTROL_NEW, v.encode() + b"\x00" * 12 + body, key)
            frames, _ = self._recv(s, v, key, buf, until_json=True)
            for c, p in frames:
                j = self._decode(v, key, c, p)
                if j:
                    return j.get("dps") or (j.get("data") or {}).get("dps") or {}
            return {}
        finally:
            s.close()


def scan(subnet_prefix: str, timeout: float = 0.5) -> list[str]:
    """Hosts of a /24 (e.g. "192.168.1.") with the Tuya port open."""
    import concurrent.futures as cf

    def probe(i):
        ip = f"{subnet_prefix}{i}"
        try:
            with socket.create_connection((ip, PORT), timeout=timeout):
                return ip
        except OSError:
            return None
    with cf.ThreadPoolExecutor(64) as ex:
        return [r for r in ex.map(probe, range(1, 255)) if r]
