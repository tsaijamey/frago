"""Shared test fixtures for `tests/unit/whisper/`:
- In-memory fake GitHub Gist HTTP server (with ETag 304, Fine-grained PAT, and call logging)
- Subprocess `whisper-crypto` test binary implementing `02b-whisper-crypto-wire-spec` over stdin/stdout
- Isolated per-actor (`alice`, `bob`, `mallory`) HOME / FRAGO_HOME environments
"""

from __future__ import annotations

import json
import sys
import threading
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest

_CRYPTO_STUB_SOURCE = """#!__PYTHON__
import base64
import hashlib
import hmac
import json
import secrets
import sys
import time

# RFC 3526 1024-bit MODP Group prime for fast pure-stdlib DH key agreement in tests
_P = int(
    "FFFFFFFFFFFFFFFFC90FDAA22168C234C4C6628B80DC1CD1"
    "29024E088A67CC74020BBEA63B139B22514A08798E3404DD"
    "EF9519B3CD3A431B302B0A6DF25F14374FE1356D6D51C245"
    "E485B576625E7EC6F44C42E9A637ED6B0BFF5CB6F406B7ED"
    "EE386BFB5A899FA5AE9F24117C4B1FE649286651ECE65381"
    "FFFFFFFFFFFFFFFF",
    16,
)
_G = 2
_ROOT_SECRET = b"frago-test-stub-root-secret-v1"


def _b64u_enc(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_dec(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _stream_xor(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < len(data):
        block = hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(a ^ b for a, b in zip(data, out[: len(data)], strict=True))


def _aead_seal(key: bytes, aad: bytes, plaintext: bytes) -> bytes:
    nonce = secrets.token_bytes(12)
    ct = _stream_xor(key, nonce, plaintext)
    tag = hmac.new(key, nonce + aad + len(aad).to_bytes(4, "big") + ct, hashlib.sha256).digest()[:16]
    return nonce + ct + tag


def _aead_open(key: bytes, aad: bytes, blob: bytes) -> bytes | None:
    if len(blob) < 28:
        return None
    nonce, ct, tag = blob[:12], blob[12:-16], blob[-16:]
    expected = hmac.new(key, nonce + aad + len(aad).to_bytes(4, "big") + ct, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, expected):
        return None
    return _stream_xor(key, nonce, ct)


def _interleave_bits(b1: bytes, b2: bytes) -> bytes:
    bits1 = "".join(f"{byte:08b}" for byte in b1)
    bits2 = "".join(f"{byte:08b}" for byte in b2)
    common = min(len(bits1), len(bits2))
    mixed = []
    for i in range(common):
        mixed.append(bits1[i])
        mixed.append(bits2[i])
    mixed.extend(bits1[common:])
    mixed.extend(bits2[common:])
    bitstr = "".join(mixed)
    return bytes(int(bitstr[i : i + 8], 2) for i in range(0, len(bitstr), 8))


def _deinterleave_bits(data: bytes, len1: int, len2: int) -> tuple[bytes, bytes] | None:
    if len(data) != len1 + len2:
        return None
    bits = "".join(f"{byte:08b}" for byte in data)
    n1, n2 = len1 * 8, len2 * 8
    common = min(n1, n2)
    b1 = []
    b2 = []
    pos = 0
    for _ in range(common):
        b1.append(bits[pos])
        b2.append(bits[pos + 1])
        pos += 2
    if n1 > common:
        b1.extend(bits[pos : pos + (n1 - common)])
    elif n2 > common:
        b2.extend(bits[pos : pos + (n2 - common)])
    out1 = bytes(int("".join(b1[i : i + 8]), 2) for i in range(0, n1, 8))
    out2 = bytes(int("".join(b2[i : i + 8]), 2) for i in range(0, n2, 8))
    return out1, out2


def _k_outer(info: bytes) -> bytes:
    return hashlib.sha256(_ROOT_SECRET + b"|" + info).digest()


def _derive_session(shared: bytes, hs_key: bytes, channel_id: str, a_login: str, b_login: str):
    info = f"fgw-v1|{channel_id}|{a_login.lower()}|{b_login.lower()}".encode("utf-8")
    prk = hmac.new(hs_key, shared, hashlib.sha256).digest()
    k_a2b = hmac.new(prk, info + b"\\x01", hashlib.sha256).digest()
    k_b2a = hmac.new(prk, k_a2b + info + b"\\x02", hashlib.sha256).digest()
    sas_bytes = hmac.new(prk, k_b2a + info + b"\\x03", hashlib.sha256).digest()[:4]
    sas = f"{int.from_bytes(sas_bytes, 'big') % 1_000_000:06d}"
    return k_a2b, k_b2a, sas


def _fail(code: str, msg: str) -> None:
    sys.stdout.write(json.dumps({"ok": False, "error_code": code, "error": msg}, ensure_ascii=False) + "\\n")
    sys.exit(1)


def _ok(data: dict) -> None:
    sys.stdout.write(json.dumps({"ok": True, **data}, ensure_ascii=False) + "\\n")
    sys.exit(0)


def _unpack(token: str, now_ts: int | None):
    if not isinstance(token, str) or not token.startswith("fgw1_"):
        _fail("invalid_invite", "missing fgw1_ prefix")
    try:
        raw = _b64u_dec(token[5:])
    except Exception:
        _fail("invalid_invite", "bad base64url")
    if len(raw) < 10:
        _fail("invalid_invite", "truncated invite")
    masked_hdr, body, chk4 = raw[:6], raw[6:-4], raw[-4:]
    if hashlib.sha256(b"fgw1-chk" + masked_hdr + body).digest()[:4] != chk4:
        _fail("invalid_invite", "checksum mismatch")
    hmask = _k_outer(b"header-mask")[:6]
    hdr = bytes(a ^ b for a, b in zip(masked_hdr, hmask, strict=True))
    if hdr[0] != 0x01 or hdr[1] != 0x00:
        _fail("invalid_invite", "bad version")
    len1 = int.from_bytes(hdr[2:4], "big")
    len2 = int.from_bytes(hdr[4:6], "big")
    split = _deinterleave_bits(body, len1, len2)
    if split is None:
        _fail("invalid_invite", "length mismatch")
    c1, c2 = split
    p1_bytes = _aead_open(_k_outer(b"outer-acct"), b"fgw1-part1", c1)
    p2_bytes = _aead_open(_k_outer(b"outer-key"), b"fgw1-part2", c2)
    if p1_bytes is None or p2_bytes is None:
        _fail("invalid_invite", "aead auth failed")
    p1 = json.loads(p1_bytes.decode("utf-8"))
    p2 = json.loads(p2_bytes.decode("utf-8"))
    now = int(now_ts if now_ts is not None else time.time())
    if now > int(p2["expires_at"]):
        _fail("invite_expired", "invite expired")
    return p1, p2


def main() -> None:
    if len(sys.argv) != 3 or sys.argv[1] != "whisper-crypto":
        _fail("invalid_input", "expected argv: whisper-crypto <op>")
    op = sys.argv[2]
    req = json.loads(sys.stdin.read() or "{}")

    if op == "init-invite":
        ttl = int(req.get("ttl_seconds") or 86400)
        now = int(req["now_ts"]) if req.get("now_ts") is not None else int(time.time())
        expires_at = now + ttl
        channel_id = secrets.token_hex(16)
        hs_key = secrets.token_bytes(32)
        priv_int = int.from_bytes(secrets.token_bytes(32), "big") | 1
        pub_int = pow(_G, priv_int, _P)
        priv_bytes = priv_int.to_bytes(32, "big")
        pub_bytes = pub_int.to_bytes(128, "big")
        p1 = json.dumps(
            {
                "v": 1,
                "a_login": req["a_login"],
                "a_gist_id": req["a_gist_id"],
                "expected_peer": req.get("expected_peer") or "",
            },
            separators=(",", ":"),
        ).encode("utf-8")
        p2 = json.dumps(
            {
                "v": 1,
                "channel_id": channel_id,
                "hs_key": _b64u_enc(hs_key),
                "a_eph_pub": _b64u_enc(pub_bytes),
                "expires_at": expires_at,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        c1 = _aead_seal(_k_outer(b"outer-acct"), b"fgw1-part1", p1)
        c2 = _aead_seal(_k_outer(b"outer-key"), b"fgw1-part2", p2)
        hdr = b"\\x01\\x00" + len(c1).to_bytes(2, "big") + len(c2).to_bytes(2, "big")
        hmask = _k_outer(b"header-mask")[:6]
        masked_hdr = bytes(a ^ b for a, b in zip(hdr, hmask, strict=True))
        interleaved = _interleave_bits(c1, c2)
        chk4 = hashlib.sha256(b"fgw1-chk" + masked_hdr + interleaved).digest()[:4]
        token = "fgw1_" + _b64u_enc(masked_hdr + interleaved + chk4)
        _ok(
            {
                "protocol": "fgw-v1",
                "channel_id": channel_id,
                "invite_token": token,
                "hs_key_b64": _b64u_enc(hs_key),
                "a_eph_priv_b64": _b64u_enc(priv_bytes),
                "a_eph_pub_b64": _b64u_enc(pub_bytes),
                "a_pub_fingerprint": hashlib.sha256(pub_bytes).hexdigest()[:16],
                "expires_at": expires_at,
            }
        )

    if op == "unpack-invite":
        p1, p2 = _unpack(req["invite_token"], req.get("now_ts"))
        _ok(
            {
                "protocol": "fgw-v1",
                "channel_id": p2["channel_id"],
                "a_login": p1["a_login"],
                "a_gist_id": p1["a_gist_id"],
                "expected_peer": p1.get("expected_peer") or "",
                "hs_key_b64": p2["hs_key"],
                "a_eph_pub_b64": p2["a_eph_pub"],
                "expires_at": int(p2["expires_at"]),
            }
        )

    if op == "build-handshake-reply":
        p1, p2 = _unpack(req["invite_token"], req.get("now_ts"))
        exp_peer = (p1.get("expected_peer") or "").strip()
        b_login = req["b_login"]
        if exp_peer and exp_peer.lower() != b_login.lower():
            _fail("peer_mismatch", f"expected {exp_peer}, got {b_login}")
        hs_key = _b64u_dec(p2["hs_key"])
        a_pub_int = int.from_bytes(_b64u_dec(p2["a_eph_pub"]), "big")
        b_priv_int = int.from_bytes(secrets.token_bytes(32), "big") | 1
        b_pub_bytes = pow(_G, b_priv_int, _P).to_bytes(128, "big")
        shared = pow(a_pub_int, b_priv_int, _P).to_bytes(128, "big")
        channel_id = p2["channel_id"]
        k_a2b, k_b2a, sas = _derive_session(shared, hs_key, channel_id, p1["a_login"], b_login)
        reply_plain = json.dumps(
            {
                "v": 1,
                "channel_id": channel_id,
                "b_login": b_login,
                "b_gist_id": req["b_gist_id"],
                "b_eph_pub": _b64u_enc(b_pub_bytes),
            },
            separators=(",", ":"),
        ).encode("utf-8")
        sealed = _aead_seal(hs_key, f"fgw-hs-reply|{channel_id}".encode("utf-8"), reply_plain)
        _ok(
            {
                "protocol": "fgw-v1",
                "channel_id": channel_id,
                "a_login": p1["a_login"],
                "a_gist_id": p1["a_gist_id"],
                "expected_peer": exp_peer,
                "comment_body": "fgw1_hs_" + _b64u_enc(sealed),
                "k_a2b_b64": _b64u_enc(k_a2b),
                "k_b2a_b64": _b64u_enc(k_b2a),
                "sas_code": sas,
                "expires_at": int(p2["expires_at"]),
            }
        )

    if op == "complete-handshake":
        exp_peer = (req.get("expected_peer") or "").strip()
        author = req["comment_author"]
        if exp_peer and exp_peer.lower() != author.lower():
            _fail("unauthorized_peer", f"expected {exp_peer}, got {author}")
        body = req["comment_body"]
        if not isinstance(body, str) or not body.startswith("fgw1_hs_"):
            _fail("invalid_handshake_reply", "missing prefix")
        try:
            blob = _b64u_dec(body[8:])
            hs_key = _b64u_dec(req["hs_key_b64"])
            a_priv_int = int.from_bytes(_b64u_dec(req["a_eph_priv_b64"]), "big")
        except Exception:
            _fail("invalid_handshake_reply", "malformed b64")
        channel_id = req["channel_id"]
        plain = _aead_open(hs_key, f"fgw-hs-reply|{channel_id}".encode("utf-8"), blob)
        if plain is None:
            _fail("invalid_handshake_reply", "decrypt failed")
        payload = json.loads(plain.decode("utf-8"))
        if payload.get("channel_id") != channel_id:
            _fail("invalid_handshake_reply", "channel_id mismatch")
        if str(payload.get("b_login") or "").lower() != author.lower():
            _fail("author_spoof", "b_login != comment_author")
        b_pub_int = int.from_bytes(_b64u_dec(payload["b_eph_pub"]), "big")
        shared = pow(b_pub_int, a_priv_int, _P).to_bytes(128, "big")
        k_a2b, k_b2a, sas = _derive_session(shared, hs_key, channel_id, req["a_login"], payload["b_login"])
        _ok(
            {
                "channel_id": channel_id,
                "b_login": payload["b_login"],
                "b_gist_id": payload["b_gist_id"],
                "k_a2b_b64": _b64u_enc(k_a2b),
                "k_b2a_b64": _b64u_enc(k_b2a),
                "sas_code": sas,
            }
        )

    if op == "seal-frame":
        channel_id = req["channel_id"]
        direction = req["direction"]
        seq = int(req["seq"])
        if direction not in ("a2b", "b2a"):
            _fail("invalid_input", "bad direction")
        if req["frame_type"] not in ("handshake_ack", "message"):
            _fail("invalid_input", "bad frame_type")
        if req["sender_role"] not in ("human", "agent", "system"):
            _fail("invalid_input", "bad sender_role")
        key = _b64u_dec(req["key_b64"])
        aad = f"fgw-frame-v1|{channel_id}|{direction}|{seq}".encode("utf-8")
        plain = json.dumps(
            {
                "v": 1,
                "frame_type": req["frame_type"],
                "sender_role": req["sender_role"],
                "text": req["text"],
                "sent_at": int(req.get("sent_at") or time.time()),
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        ct = _aead_seal(key, aad, plain)
        _ok(
            {
                "frame": {
                    "v": 1,
                    "seq": seq,
                    "dir": direction,
                    "ct": _b64u_enc(ct),
                }
            }
        )

    if op == "open-frame":
        frame = req["frame"]
        if frame.get("v") != 1:
            _fail("invalid_input", "bad version")
        expected_dir = req["expected_direction"]
        if frame.get("dir") != expected_dir:
            _fail("direction_mismatch", f"expected {expected_dir}, got {frame.get('dir')}")
        seq = int(frame["seq"])
        if req.get("min_seq") is not None and seq < int(req["min_seq"]):
            _fail("replay_rejected", f"seq {seq} < min_seq {req['min_seq']}")
        channel_id = req["channel_id"]
        key = _b64u_dec(req["key_b64"])
        aad = f"fgw-frame-v1|{channel_id}|{expected_dir}|{seq}".encode("utf-8")
        try:
            blob = _b64u_dec(frame["ct"])
        except Exception:
            _fail("decrypt_failed", "bad ct b64")
        plain = _aead_open(key, aad, blob)
        if plain is None:
            _fail("decrypt_failed", "auth failed")
        obj = json.loads(plain.decode("utf-8"))
        _ok(
            {
                "seq": seq,
                "direction": expected_dir,
                "frame_type": obj["frame_type"],
                "sender_role": obj["sender_role"],
                "text": obj["text"],
                "sent_at": int(obj["sent_at"]),
            }
        )

    _fail("invalid_input", f"unknown op {op}")


if __name__ == "__main__":
    main()
"""


@dataclass
class FakeGistStore:
    """Thread-safe in-memory GitHub Gist sandbox supporting users, ETags (304), comments & deletion."""

    tokens: dict[str, dict[str, Any]] = field(
        default_factory=lambda: {
            "ghp_alice_classic": {"login": "alice", "id": 1001, "scopes": "gist"},
            "ghp_bob_classic": {"login": "bob", "id": 1002, "scopes": "gist"},
            "ghp_mallory_classic": {"login": "mallory", "id": 1003, "scopes": "gist"},
            "github_pat_alice_fg": {
                "login": "alice-fg",
                "id": 1004,
                "scopes": None,
                "fine_grained": True,
            },
            "ghp_noscope_token": {"login": "noscope", "id": 1005, "scopes": ""},
        }
    )
    gists: dict[str, dict[str, Any]] = field(default_factory=dict)
    deleted_gists: set[str] = field(default_factory=set)
    requests_log: list[dict[str, Any]] = field(default_factory=list)
    rate_limit_remaining: int | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def _bump_gist_etag(self, gist: dict[str, Any]) -> None:
        gist["rev"] += 1
        gist["etag"] = f'W/"gist-{gist["id"]}-v{gist["rev"]}"'

    def _bump_comments_etag(self, gist: dict[str, Any]) -> None:
        gist["comments_rev"] += 1
        gist["comments_etag"] = f'W/"comments-{gist["id"]}-v{gist["comments_rev"]}"'


class FakeGistServer:
    """Embedded HTTP server wrapping `FakeGistStore`."""

    def __init__(self) -> None:
        self.store = FakeGistStore()
        store = self.store

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _auth_user(self) -> tuple[str, dict[str, Any]] | None:
                auth = self.headers.get("Authorization") or ""
                if not auth.startswith(("Bearer ", "token ")):
                    return None
                tok = auth.split(" ", 1)[1].strip()
                user = store.tokens.get(tok)
                if user is None:
                    return None
                return tok, user

            def _send_json(
                self,
                status: int,
                body: Any,
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                for hk, hv in (extra_headers or {}).items():
                    self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(raw)

            def _send_empty(
                self,
                status: int,
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                self.send_response(status)
                for hk, hv in (extra_headers or {}).items():
                    self.send_header(hk, hv)
                self.end_headers()

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}

            def _record(self, method: str, path: str, status: int, user_login: str | None) -> None:
                store.requests_log.append(
                    {
                        "method": method,
                        "path": path,
                        "status": status,
                        "login": user_login,
                        "if_none_match": self.headers.get("If-None-Match"),
                    }
                )

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                with store.lock:
                    if store.rate_limit_remaining == 0:
                        self._record("GET", path, 403, None)
                        self._send_json(
                            403,
                            {"message": "API rate limit exceeded"},
                            extra_headers={"X-RateLimit-Remaining": "0"},
                        )
                        return

                    auth = self._auth_user()
                    if auth is None:
                        self._record("GET", path, 401, None)
                        self._send_json(401, {"message": "Bad credentials"})
                        return
                    _, user = auth

                    if path == "/user":
                        headers: dict[str, str] = {}
                        if user.get("scopes") is not None:
                            headers["X-OAuth-Scopes"] = str(user["scopes"])
                        self._record("GET", path, 200, user["login"])
                        self._send_json(
                            200,
                            {"login": user["login"], "id": user["id"]},
                            extra_headers=headers,
                        )
                        return

                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 2 and parts[0] == "gists":
                        gid = parts[1]
                        gist = store.gists.get(gid)
                        if gist is None:
                            self._record("GET", path, 404, user["login"])
                            self._send_json(404, {"message": "Not Found"})
                            return
                        if user.get("fine_grained") and gist["owner"]["login"] != user["login"]:
                            self._record("GET", path, 404, user["login"])
                            self._send_json(404, {"message": "Not Found"})
                            return
                        if self.headers.get("If-None-Match") == gist["etag"]:
                            self._record("GET", path, 304, user["login"])
                            self._send_empty(304, extra_headers={"ETag": gist["etag"]})
                            return
                        self._record("GET", path, 200, user["login"])
                        self._send_json(
                            200,
                            {
                                "id": gist["id"],
                                "public": gist["public"],
                                "description": gist["description"],
                                "owner": gist["owner"],
                                "files": {
                                    fn: {"content": fc} for fn, fc in gist["files"].items()
                                },
                            },
                            extra_headers={"ETag": gist["etag"]},
                        )
                        return

                    if len(parts) == 3 and parts[0] == "gists" and parts[2] == "comments":
                        gid = parts[1]
                        gist = store.gists.get(gid)
                        if gist is None:
                            self._record("GET", path, 404, user["login"])
                            self._send_json(404, {"message": "Not Found"})
                            return
                        if self.headers.get("If-None-Match") == gist["comments_etag"]:
                            self._record("GET", path, 304, user["login"])
                            self._send_empty(304, extra_headers={"ETag": gist["comments_etag"]})
                            return
                        self._record("GET", path, 200, user["login"])
                        self._send_json(
                            200,
                            gist["comments"],
                            extra_headers={"ETag": gist["comments_etag"]},
                        )
                        return

                    self._record("GET", path, 404, user["login"])
                    self._send_json(404, {"message": "Not Found"})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                body = self._read_json()
                with store.lock:
                    auth = self._auth_user()
                    if auth is None:
                        self._record("POST", path, 401, None)
                        self._send_json(401, {"message": "Bad credentials"})
                        return
                    _, user = auth

                    if user.get("scopes") == "":
                        self._record("POST", path, 403, user["login"])
                        self._send_json(403, {"message": "Resource not accessible by integration"})
                        return

                    if path == "/gists":
                        gid = f"gist_{uuid.uuid4().hex[:12]}"
                        files = {
                            k: str(v.get("content") or "")
                            for k, v in (body.get("files") or {}).items()
                            if isinstance(v, dict)
                        }
                        gist: dict[str, Any] = {
                            "id": gid,
                            "public": bool(body.get("public", False)),
                            "description": str(body.get("description") or ""),
                            "owner": {"login": user["login"]},
                            "files": files,
                            "comments": [],
                            "rev": 1,
                            "comments_rev": 1,
                        }
                        gist["etag"] = f'W/"gist-{gid}-v1"'
                        gist["comments_etag"] = f'W/"comments-{gid}-v1"'
                        store.gists[gid] = gist
                        self._record("POST", path, 201, user["login"])
                        self._send_json(
                            201,
                            {
                                "id": gid,
                                "public": gist["public"],
                                "description": gist["description"],
                                "owner": gist["owner"],
                                "files": {fn: {"content": fc} for fn, fc in files.items()},
                            },
                            extra_headers={"ETag": gist["etag"]},
                        )
                        return

                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 3 and parts[0] == "gists" and parts[2] == "comments":
                        gid = parts[1]
                        gist = store.gists.get(gid)
                        if gist is None:
                            self._record("POST", path, 404, user["login"])
                            self._send_json(404, {"message": "Not Found"})
                            return
                        if user.get("fine_grained") and gist["owner"]["login"] != user["login"]:
                            self._record("POST", path, 403, user["login"])
                            self._send_json(403, {"message": "Fine-grained PAT cannot comment"})
                            return
                        cid = str(len(gist["comments"]) + 100)
                        comment = {
                            "id": cid,
                            "user": {"login": user["login"]},
                            "body": str(body.get("body") or ""),
                            "created_at": "2026-12-27T00:00:00Z",
                            "updated_at": "2026-12-27T00:00:00Z",
                        }
                        gist["comments"].append(comment)
                        store._bump_comments_etag(gist)
                        self._record("POST", path, 201, user["login"])
                        self._send_json(201, comment)
                        return

                    self._record("POST", path, 404, user["login"])
                    self._send_json(404, {"message": "Not Found"})

            def do_PATCH(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                body = self._read_json()
                with store.lock:
                    auth = self._auth_user()
                    if auth is None:
                        self._record("PATCH", path, 401, None)
                        self._send_json(401, {"message": "Bad credentials"})
                        return
                    _, user = auth
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 2 and parts[0] == "gists":
                        gid = parts[1]
                        gist = store.gists.get(gid)
                        if gist is None:
                            self._record("PATCH", path, 404, user["login"])
                            self._send_json(404, {"message": "Not Found"})
                            return
                        if gist["owner"]["login"] != user["login"]:
                            self._record("PATCH", path, 403, user["login"])
                            self._send_json(403, {"message": "Forbidden"})
                            return
                        for fname, finfo in (body.get("files") or {}).items():
                            if finfo is None:
                                gist["files"].pop(fname, None)
                            elif isinstance(finfo, dict):
                                gist["files"][fname] = str(finfo.get("content") or "")
                        store._bump_gist_etag(gist)
                        self._record("PATCH", path, 200, user["login"])
                        self._send_json(
                            200,
                            {
                                "id": gid,
                                "public": gist["public"],
                                "description": gist["description"],
                                "owner": gist["owner"],
                                "files": {
                                    fn: {"content": fc} for fn, fc in gist["files"].items()
                                },
                            },
                            extra_headers={"ETag": gist["etag"]},
                        )
                        return
                    self._record("PATCH", path, 404, user["login"])
                    self._send_json(404, {"message": "Not Found"})

            def do_DELETE(self) -> None:
                parsed = urlparse(self.path)
                path = parsed.path
                with store.lock:
                    auth = self._auth_user()
                    if auth is None:
                        self._record("DELETE", path, 401, None)
                        self._send_json(401, {"message": "Bad credentials"})
                        return
                    _, user = auth
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 2 and parts[0] == "gists":
                        gid = parts[1]
                        gist = store.gists.get(gid)
                        if gist is None:
                            self._record("DELETE", path, 404, user["login"])
                            self._send_json(404, {"message": "Not Found"})
                            return
                        if gist["owner"]["login"] != user["login"]:
                            self._record("DELETE", path, 403, user["login"])
                            self._send_json(403, {"message": "Forbidden"})
                            return
                        del store.gists[gid]
                        store.deleted_gists.add(gid)
                        self._record("DELETE", path, 204, user["login"])
                        self._send_empty(204)
                        return
                    if len(parts) == 4 and parts[0] == "gists" and parts[2] == "comments":
                        gid, cid = parts[1], parts[3]
                        gist = store.gists.get(gid)
                        if gist is None:
                            self._record("DELETE", path, 404, user["login"])
                            self._send_json(404, {"message": "Not Found"})
                            return
                        if gist["owner"]["login"] != user["login"]:
                            self._record("DELETE", path, 403, user["login"])
                            self._send_json(403, {"message": "Forbidden"})
                            return
                        before = len(gist["comments"])
                        gist["comments"] = [c for c in gist["comments"] if str(c["id"]) != cid]
                        if len(gist["comments"]) == before:
                            self._record("DELETE", path, 404, user["login"])
                            self._send_json(404, {"message": "Not Found"})
                            return
                        store._bump_comments_etag(gist)
                        self._record("DELETE", path, 204, user["login"])
                        self._send_empty(204)
                        return
                    self._record("DELETE", path, 404, user["login"])
                    self._send_json(404, {"message": "Not Found"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    @property
    def base_url(self) -> str:
        host, port = self._httpd.server_address
        return f"http://{host}:{port}"

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture()
def gist_server():
    srv = FakeGistServer()
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


@pytest.fixture()
def whisper_crypto_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_path = tmp_path / "frago-core-whisper-stub"
    bin_path.write_text(_CRYPTO_STUB_SOURCE.replace("__PYTHON__", sys.executable), encoding="utf-8")
    bin_path.chmod(0o755)
    monkeypatch.setenv("FRAGO_WHISPER_CORE_BIN", str(bin_path))
    return bin_path


@pytest.fixture()
def whisper_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gist_server: FakeGistServer,
    whisper_crypto_bin: Path,
) -> dict[str, Any]:
    """Provide isolated Alice / Bob / Mallory directories + fake Gist server + crypto binary."""
    monkeypatch.setenv("FRAGO_GIST_API_BASE", gist_server.base_url)
    monkeypatch.delenv("FRAGO_GIST_TOKEN", raising=False)
    monkeypatch.delenv("FRAGO_WHISPER_DIR", raising=False)
    monkeypatch.delenv("FRAGO_HOOK_PROMPT", raising=False)
    monkeypatch.delenv("FRAGO_SESSION_ID", raising=False)

    alice_home = tmp_path / "alice_home"
    bob_home = tmp_path / "bob_home"
    mallory_home = tmp_path / "mallory_home"
    for h in (alice_home, bob_home, mallory_home):
        (h / ".frago").mkdir(parents=True, exist_ok=True)

    # Default to alice_home; tests can switch actor via `use_actor("alice" | "bob" | "mallory")`
    def use_actor(actor: str, *, set_token: bool = True) -> Path:
        mapping = {
            "alice": (alice_home, "ghp_alice_classic"),
            "bob": (bob_home, "ghp_bob_classic"),
            "mallory": (mallory_home, "ghp_mallory_classic"),
        }
        home_dir, tok = mapping[actor]
        monkeypatch.setenv("HOME", str(home_dir))
        monkeypatch.setenv("FRAGO_HOME", str(home_dir / ".frago"))
        if set_token:
            monkeypatch.setenv("FRAGO_GIST_TOKEN", tok)
        else:
            monkeypatch.delenv("FRAGO_GIST_TOKEN", raising=False)
        return home_dir / ".frago" / "whisper"

    use_actor("alice", set_token=True)
    return {
        "server": gist_server,
        "store": gist_server.store,
        "crypto_bin": whisper_crypto_bin,
        "use_actor": use_actor,
        "alice_home": alice_home,
        "bob_home": bob_home,
        "mallory_home": mallory_home,
    }
