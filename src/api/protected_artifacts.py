"""Game-bound, chunk-delivered protected Luau artifacts.

Version 3 stores independently authenticated ChaCha20-Poly1305 chunks under a
server-only HKDF key. A client creates an ephemeral X25519 key pair, proves its
Celestial license through the existing license evaluator, and receives a
short-lived session. Each chunk is revalidated against the current license and
re-encrypted to that session key. The loader uses the existing global
``script_key`` and License Client HWID APIs; it does not introduce new globals.

Legacy v1 whole-artifact fetches remain available for already-issued loaders.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from . import config

LEGACY_ARTIFACT_VERSION = 1
ARTIFACT_VERSION = 3
ARTIFACT_ID_RE = re.compile(r"^[0-9a-f]{40}$")
BUILD_VALUE_RE = re.compile(r"^[0-9a-f]{32}$")
HEX_32_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_ARTIFACT_SOURCE_BYTES = 32 * 1024 * 1024
MAX_MANIFEST_BYTES = 2 * 1024 * 1024
CHUNK_SIZE = 128 * 1024
ARTIFACT_HTTP_TIMEOUT_SECONDS = 25
SESSION_TTL_SECONDS = 300
MAX_ACTIVE_SESSIONS = 256
_RATE_LOCK = threading.Lock()
_RATE_EVENTS: dict[tuple[str, str], deque[float]] = defaultdict(deque)
_SESSION_LOCK = threading.RLock()
_SESSIONS: dict[str, dict[str, Any]] = {}
_RATE_WINDOW_SECONDS = 60.0
_MAX_BUILD_REQUESTS = 2400
_MAX_REMOTE_REQUESTS = 3600
_MAX_LICENSE_CHUNKS = 1200


class ProtectedArtifactError(RuntimeError):
    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = int(status)
        self.reason = str(reason)


def _master_key() -> bytes:
    value = str(getattr(config, "CELESTIAL_ARTIFACT_MASTER_KEY", "") or "").strip()
    if len(value) < 32:
        raise ProtectedArtifactError(503, "artifact_protection_not_configured")
    return hashlib.sha256(value.encode("utf-8")).digest()


def _bucket() -> str:
    value = str(getattr(config, "SUPABASE_PROTECTED_ARTIFACTS_BUCKET", "protected-artifacts") or "").strip()
    if not value or "/" in value:
        raise ProtectedArtifactError(503, "artifact_storage_not_configured")
    return value


def _storage_url(object_path: str) -> str:
    bucket = quote(_bucket(), safe="")
    path = "/".join(quote(part, safe="") for part in object_path.split("/"))
    return f"{config.SUPABASE_URL.rstrip('/')}/storage/v1/object/{bucket}/{path}"


def _storage_headers(*, content_type: str | None = None) -> dict[str, str]:
    secret = str(getattr(config, "SUPABASE_SECRET_KEY", "") or "").strip()
    if not secret or not str(getattr(config, "SUPABASE_URL", "") or "").strip():
        raise ProtectedArtifactError(503, "artifact_storage_not_configured")
    headers = {
        "Authorization": f"Bearer {secret}",
        "apikey": secret,
        "Accept": "application/json, application/octet-stream",
        "User-Agent": "CelestialProtectedArtifacts/3.0",
    }
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _upload_object(path: str, data: bytes, content_type: str) -> None:
    headers = _storage_headers(content_type=content_type)
    headers.update({"Content-Length": str(len(data)), "x-upsert": "false"})
    req = Request(_storage_url(path), data=data, headers=headers, method="POST")
    try:
        with urlopen(req, timeout=ARTIFACT_HTTP_TIMEOUT_SECONDS) as response:
            if not 200 <= int(getattr(response, "status", 200)) < 300:
                raise ProtectedArtifactError(503, "artifact_storage_unavailable")
    except HTTPError as exc:
        if exc.code == 409:
            raise ProtectedArtifactError(503, "artifact_id_collision") from exc
        if exc.code in (408, 425, 429, 500, 502, 503, 504):
            raise ProtectedArtifactError(503, "artifact_storage_unavailable") from exc
        raise ProtectedArtifactError(503, "artifact_storage_rejected_upload") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ProtectedArtifactError(503, "artifact_storage_unavailable") from exc


def _download_object(path: str, maximum: int) -> bytes:
    req = Request(_storage_url(path), headers=_storage_headers(), method="GET")
    try:
        with urlopen(req, timeout=ARTIFACT_HTTP_TIMEOUT_SECONDS) as response:
            data = response.read(maximum + 1)
    except HTTPError as exc:
        if exc.code == 404:
            raise ProtectedArtifactError(404, "artifact_not_found") from exc
        if exc.code in (408, 425, 429, 500, 502, 503, 504):
            raise ProtectedArtifactError(503, "artifact_storage_unavailable") from exc
        raise ProtectedArtifactError(503, "artifact_storage_unavailable") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ProtectedArtifactError(503, "artifact_storage_unavailable") from exc
    if not data or len(data) > maximum:
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response")
    return data


def _derive_build_key(master_key: bytes, build_id: str, game_id: str, salt: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt,
        info=(b"Celestial/game-bound-protected-artifact/v3/" + game_id.encode("ascii") + b"/" + build_id.encode("ascii")),
    ).derive(master_key)


def _chunk_aad(build_id: str, game_id: str, index: int, count: int) -> bytes:
    return f"Celestial/artifact-storage/v{ARTIFACT_VERSION}/{build_id}/{game_id}/{index}/{count}".encode("ascii")


def _build_storage_path(build_id: str, *parts: str) -> str:
    """Return the canonical object path beneath the bucket's builds/ folder.

    The protocol can evolve independently of the Supabase folder layout;
    version markers belong in the manifest/AAD, not in the storage prefix.
    """
    if not ARTIFACT_ID_RE.fullmatch(str(build_id)):
        raise ProtectedArtifactError(400, "invalid_artifact_id")
    if any(not part or part in {".", ".."} or "/" in part or "\\" in part for part in parts):
        raise ProtectedArtifactError(400, "invalid_artifact_path")
    return "/".join(("builds", build_id, *parts))


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(value: Any, max_chars: int) -> bytes:
    if not isinstance(value, str) or not value or len(value) > max_chars:
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeEncodeError, ValueError) as exc:
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response") from exc


def create_protected_artifact(source: bytes, *, game_id: str) -> dict[str, str | int]:
    """Store a game-bound VM wrapper as independently authenticated chunks."""
    game_id = str(game_id or "").strip()
    if not game_id.isdigit():
        raise ProtectedArtifactError(400, "invalid_game")
    if not isinstance(source, (bytes, bytearray)) or not source:
        raise ProtectedArtifactError(400, "empty_artifact")
    payload = bytes(source)
    if len(payload) > MAX_ARTIFACT_SOURCE_BYTES:
        raise ProtectedArtifactError(413, "artifact_too_large")

    _bucket()
    _storage_headers()
    master = _master_key()
    build_id = secrets.token_hex(20)
    build_value = secrets.token_hex(16)
    salt = secrets.token_bytes(32)
    key = _derive_build_key(master, build_id, game_id, salt)
    chunks = [payload[i:i + CHUNK_SIZE] for i in range(0, len(payload), CHUNK_SIZE)]
    if not chunks:
        raise ProtectedArtifactError(400, "empty_artifact")

    chunk_hashes: list[str] = []
    encrypted_objects: list[tuple[str, bytes]] = []
    aead = ChaCha20Poly1305(key)
    for index, plaintext in enumerate(chunks, 1):
        nonce = secrets.token_bytes(12)
        encrypted = aead.encrypt(nonce, plaintext, _chunk_aad(build_id, game_id, index, len(chunks)))
        chunk_hashes.append(hashlib.sha256(plaintext).hexdigest())
        encrypted_objects.append((_build_storage_path(build_id, "chunks", f"{index:05d}.bin"), nonce + encrypted))

    # Upload chunks concurrently, then publish the manifest last. A build is not
    # discoverable until every encrypted chunk has been persisted successfully.
    try:
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="celestial-artifact-upload") as pool:
            futures = [pool.submit(_upload_object, path, blob, "application/octet-stream") for path, blob in encrypted_objects]
            for future in futures:
                future.result()
        manifest = {
            "version": ARTIFACT_VERSION,
            "build_id": build_id,
            "game_id": game_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "build_value_sha256": hashlib.sha256(build_value.encode("ascii")).hexdigest(),
            "salt": _b64(salt),
            "chunk_size": CHUNK_SIZE,
            "chunk_count": len(chunks),
            "payload_size": len(payload),
            "payload_sha256": hashlib.sha256(payload).hexdigest(),
            "chunk_sha256": chunk_hashes,
        }
        manifest_bytes = json.dumps(manifest, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        if len(manifest_bytes) > MAX_MANIFEST_BYTES:
            raise ProtectedArtifactError(413, "artifact_manifest_too_large")
        _upload_object(_build_storage_path(build_id, "manifest.json"), manifest_bytes, "application/json")
    except ProtectedArtifactError:
        raise
    except Exception as exc:
        raise ProtectedArtifactError(503, "artifact_storage_unavailable") from exc

    return {
        "build_id": build_id,
        "build_value": build_value,
        "game_id": game_id,
        "chunk_count": len(chunks),
        "payload_sha256": manifest["payload_sha256"],
    }


def _read_manifest(build_id: str) -> dict[str, Any]:
    raw = _download_object(_build_storage_path(build_id, "manifest.json"), MAX_MANIFEST_BYTES)
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response") from exc
    if not isinstance(value, dict):
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response")
    count = value.get("chunk_count")
    size = value.get("payload_size")
    if (
        value.get("version") != ARTIFACT_VERSION
        or value.get("build_id") != build_id
        or not str(value.get("game_id") or "").isdigit()
        or not isinstance(count, int) or not 1 <= count <= 256
        or not isinstance(size, int) or not 1 <= size <= MAX_ARTIFACT_SOURCE_BYTES
        or not isinstance(value.get("chunk_sha256"), list) or len(value["chunk_sha256"]) != count
        or not HEX_32_RE.fullmatch(str(value.get("payload_sha256") or ""))
    ):
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response")
    return value


def _consume_rate(scopes: tuple[tuple[str, str], ...], limits: tuple[int, ...]) -> bool:
    now = time.monotonic()
    with _RATE_LOCK:
        for scope, limit in zip(scopes, limits):
            events = _RATE_EVENTS[scope]
            while events and now - events[0] > _RATE_WINDOW_SECONDS:
                events.popleft()
            if len(events) >= limit:
                return False
        for scope in scopes:
            _RATE_EVENTS[scope].append(now)
        if len(_RATE_EVENTS) > 20_000:
            for scope in list(_RATE_EVENTS):
                events = _RATE_EVENTS[scope]
                while events and now - events[0] > _RATE_WINDOW_SECONDS:
                    events.popleft()
                if not events:
                    _RATE_EVENTS.pop(scope, None)
    return True


def start_artifact_session(payload: Any, remote: str, authorization: dict[str, Any]) -> dict[str, Any]:
    """Perform ephemeral X25519 exchange after existing license authorization."""
    if not isinstance(payload, dict):
        raise ProtectedArtifactError(400, "malformed_request")
    build_id = str(payload.get("artifact_id") or "").strip().lower()
    build_value = str(payload.get("build_value") or "").strip().lower()
    game_id = str(payload.get("game_id") or "").strip()
    client_public_hex = str(payload.get("client_public_key") or "").strip().lower()
    if (
        not ARTIFACT_ID_RE.fullmatch(build_id)
        or not BUILD_VALUE_RE.fullmatch(build_value)
        or not game_id.isdigit()
        or not HEX_32_RE.fullmatch(client_public_hex)
    ):
        raise ProtectedArtifactError(400, "malformed_request")
    identifier = str(authorization.get("identifier") or "").strip()
    key_hash = str(authorization.get("key_sha256") or "").strip()
    hwid = str(authorization.get("hwid") or "").strip().lower()
    if not identifier or not HEX_32_RE.fullmatch(key_hash) or not HEX_32_RE.fullmatch(hwid):
        raise ProtectedArtifactError(403, "license_authorization_failed")

    manifest = _read_manifest(build_id)
    if str(manifest.get("game_id")) != game_id:
        raise ProtectedArtifactError(404, "artifact_not_found")
    expected_build_hash = str(manifest.get("build_value_sha256") or "")
    actual_build_hash = hashlib.sha256(build_value.encode("ascii")).hexdigest()
    if not hmac.compare_digest(expected_build_hash, actual_build_hash):
        raise ProtectedArtifactError(404, "artifact_not_found")
    if not _consume_rate(
        (("build", build_id), ("remote", str(remote or "unknown")), ("license", identifier)),
        (_MAX_BUILD_REQUESTS, _MAX_REMOTE_REQUESTS, _MAX_LICENSE_CHUNKS),
    ):
        raise ProtectedArtifactError(429, "rate_limited")

    try:
        client_public = X25519PublicKey.from_public_bytes(bytes.fromhex(client_public_hex))
        server_private = X25519PrivateKey.generate()
        shared = server_private.exchange(client_public)
    except Exception as exc:
        raise ProtectedArtifactError(400, "invalid_client_key") from exc
    server_public = server_private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    salt = secrets.token_bytes(32)
    session_id = secrets.token_hex(16)
    session_token = secrets.token_urlsafe(32)
    info = f"Celestial/artifact-session/v3/{session_id}/{build_id}/{game_id}".encode("ascii")
    session_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(shared)
    now = time.time()
    session = {
        "session_id": session_id,
        "session_token_sha256": hashlib.sha256(session_token.encode("ascii")).hexdigest(),
        "build_id": build_id,
        "game_id": game_id,
        "identifier": identifier,
        "key_sha256": key_hash,
        "hwid": hwid,
        "session_key": session_key,
        "manifest": manifest,
        "expires_at": now + SESSION_TTL_SECONDS,
        "created_at": now,
        "chunks_served": set(),
    }
    with _SESSION_LOCK:
        for old_id, old in list(_SESSIONS.items()):
            if float(old.get("expires_at", 0)) <= now:
                _SESSIONS.pop(old_id, None)
        if len(_SESSIONS) >= MAX_ACTIVE_SESSIONS:
            raise ProtectedArtifactError(429, "too_many_active_sessions")
        _SESSIONS[session_id] = session

    return {
        "ok": True,
        "protocol": ARTIFACT_VERSION,
        "session_id": session_id,
        "session_token": session_token,
        "server_public_key": server_public.hex(),
        "salt": salt.hex(),
        "expires_in": SESSION_TTL_SECONDS,
        "chunk_count": int(manifest["chunk_count"]),
        "chunk_size": int(manifest["chunk_size"]),
        "payload_size": int(manifest["payload_size"]),
        "payload_sha256": str(manifest["payload_sha256"]),
    }


def _session_claim(payload: Any) -> tuple[dict[str, Any], int, str, str, str]:
    if not isinstance(payload, dict):
        raise ProtectedArtifactError(400, "malformed_request")
    session_id = str(payload.get("session_id") or "").strip().lower()
    token = str(payload.get("session_token") or "").strip()
    build_id = str(payload.get("artifact_id") or "").strip().lower()
    index = payload.get("index")
    license_key = str(payload.get("license_key") or "").strip()
    hwid = str(payload.get("hwid") or "").strip().lower()
    game_id = str(payload.get("game_id") or "").strip()
    if (
        not re.fullmatch(r"[0-9a-f]{32}", session_id)
        or not 40 <= len(token) <= 128
        or not ARTIFACT_ID_RE.fullmatch(build_id)
        or not isinstance(index, int) or isinstance(index, bool) or index < 1
        or not 8 <= len(license_key) <= 256
        or not HEX_32_RE.fullmatch(hwid)
        or not game_id.isdigit()
    ):
        raise ProtectedArtifactError(400, "malformed_request")
    with _SESSION_LOCK:
        session = _SESSIONS.get(session_id)
    if not session or float(session.get("expires_at", 0)) <= time.time():
        raise ProtectedArtifactError(401, "session_expired")
    token_hash = hashlib.sha256(token.encode("ascii", errors="ignore")).hexdigest()
    if not hmac.compare_digest(str(session["session_token_sha256"]), token_hash):
        raise ProtectedArtifactError(404, "artifact_not_found")
    if (
        session["build_id"] != build_id
        or session["game_id"] != game_id
        or session["hwid"] != hwid
        or not hmac.compare_digest(session["key_sha256"], hashlib.sha256(license_key.encode("utf-8")).hexdigest())
    ):
        raise ProtectedArtifactError(403, "license_authorization_failed")
    manifest = session["manifest"]
    if index > int(manifest["chunk_count"]):
        raise ProtectedArtifactError(400, "invalid_chunk_index")
    return session, index, license_key, hwid, game_id


def fetch_artifact_chunk(payload: Any, remote: str, authorization: dict[str, Any]) -> dict[str, Any]:
    """Revalidate license, decrypt one stored chunk, and encrypt it to the client session."""
    session, index, license_key, hwid, game_id = _session_claim(payload)
    if str(authorization.get("identifier") or "") != session["identifier"]:
        raise ProtectedArtifactError(403, "license_authorization_failed")
    if not _consume_rate(
        (("session", session["session_id"]), ("remote", str(remote or "unknown")), ("license", session["identifier"])),
        (MAX_ACTIVE_SESSIONS * 8, _MAX_REMOTE_REQUESTS, _MAX_LICENSE_CHUNKS),
    ):
        raise ProtectedArtifactError(429, "rate_limited")

    manifest = session["manifest"]
    count = int(manifest["chunk_count"])
    encrypted_blob = _download_object(_build_storage_path(session["build_id"], "chunks", f"{index:05d}.bin"), CHUNK_SIZE + 64)
    if len(encrypted_blob) < 12 + 16:
        raise ProtectedArtifactError(503, "artifact_chunk_invalid")
    nonce, ciphertext = encrypted_blob[:12], encrypted_blob[12:]
    salt = _unb64(manifest.get("salt"), 256)
    if len(salt) != 32:
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response")
    build_key = _derive_build_key(_master_key(), session["build_id"], game_id, salt)
    try:
        plaintext = ChaCha20Poly1305(build_key).decrypt(
            nonce, ciphertext, _chunk_aad(session["build_id"], game_id, index, count)
        )
    except Exception as exc:
        raise ProtectedArtifactError(503, "artifact_decryption_failed") from exc
    expected_chunk_hash = manifest["chunk_sha256"][index - 1]
    if not hmac.compare_digest(hashlib.sha256(plaintext).hexdigest(), str(expected_chunk_hash)):
        raise ProtectedArtifactError(503, "artifact_integrity_failed")

    response_nonce = secrets.token_bytes(12)
    aad = f"Celestial/artifact-chunk/v3/{session['session_id']}/{session['build_id']}/{game_id}/{index}/{count}".encode("ascii")
    response_ciphertext = ChaCha20Poly1305(session["session_key"]).encrypt(response_nonce, plaintext, aad)
    with _SESSION_LOCK:
        current = _SESSIONS.get(session["session_id"])
        if current:
            current["chunks_served"].add(index)
    return {
        "ok": True,
        "index": index,
        "nonce": _b64(response_nonce),
        "ciphertext": _b64(response_ciphertext),
    }


def validate_public_endpoint(endpoint: str) -> str:
    value = str(endpoint or "").strip().rstrip("/")
    parsed = urlsplit(value)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ProtectedArtifactError(503, "public_https_artifact_endpoint_required")
    return value


# Pure-Luau Curve25519 + ChaCha20-Poly1305 implementation. The runtime only
# relies on the same crypt.hash('sha256') and base64decode APIs already required
# by the Celestial License Client. Field arithmetic is based on 16-bit limbs;
# Poly1305 uses 13-bit limbs to stay within exact IEEE-754 integer precision.
_CLIENT_CRYPTO_LUA = r'''local function _hex(s)local o={}for i=1,#s,2 do o[#o+1]=string.char(tonumber(string.sub(s,i,i+1),16))end return table.concat(o)end
local function _tohex(s)local o={}for i=1,#s do o[i]=string.format("%02x",string.byte(s,i))end return table.concat(o)end
local function _rand32(h,c)if type(c.generatebytes)=="function" then local ok,v=pcall(c.generatebytes,32);if ok and type(v)=="string" and #v==32 then return v end end;local a=string.gsub(h:GenerateGUID(false),"-","");local b=string.gsub(h:GenerateGUID(false),"-","");return _hex(a..b)end
local function _gf(v)local o={}for i=1,16 do o[i]=0 end if v then for i=1,#v do o[i]=v[i] end end return o end
local function _sel(a,b,bit)if bit==1 then for i=1,16 do a[i],b[i]=b[i],a[i] end end end
local function _car(o)for i=1,16 do o[i]=o[i]+65536;local c=math.floor(o[i]/65536);if i<16 then o[i+1]=o[i+1]+c-1 else o[1]=o[1]+38*(c-1) end;o[i]=o[i]-c*65536 end end
local function _add(o,a,b)for i=1,16 do o[i]=a[i]+b[i] end end
local function _sub(o,a,b)for i=1,16 do o[i]=a[i]-b[i] end end
local function _mul(o,a,b)local t={}for i=1,31 do t[i]=0 end;for i=1,16 do for j=1,16 do t[i+j-1]=t[i+j-1]+a[i]*b[j] end end;for i=1,15 do t[i]=t[i]+38*t[i+16] end;for i=1,16 do o[i]=t[i] end;_car(o);_car(o)end
local function _sq(o,a)_mul(o,a,a)end
local function _pack25519(n)local t=_gf(n);local m=_gf();_car(t);_car(t);_car(t);for _=1,2 do m[1]=t[1]-0xffed;for i=2,15 do m[i]=t[i]-0xffff-bit32.band(math.floor(m[i-1]/65536),1);m[i-1]=m[i-1]%65536 end;m[16]=t[16]-0x7fff-bit32.band(math.floor(m[15]/65536),1);local borrow=bit32.band(math.floor(m[16]/65536),1);m[15]=m[15]%65536;m[16]=m[16]%65536;_sel(t,m,1-borrow)end;local o={}for i=1,16 do o[2*i-1]=string.char(t[i]%256);o[2*i]=string.char(math.floor(t[i]/256)%256)end;return table.concat(o)end
local function _unpack25519(s)local o={}for i=1,16 do o[i]=string.byte(s,2*i-1)+256*string.byte(s,2*i)end;o[16]=o[16]%32768;return o end
local function _inv(o,i)local c=_gf(i);for a=253,0,-1 do _sq(c,c);if a~=2 and a~=4 then _mul(c,c,i)end end;for n=1,16 do o[n]=c[n]end end
local function _x25519(n,p)local z={}for i=1,32 do z[i]=string.byte(n,i)end;z[1]=bit32.band(z[1],248);z[32]=bit32.bor(bit32.band(z[32],127),64);local x=_unpack25519(p);local a=_gf({1});local b=_gf(x);local c=_gf();local d=_gf({1});local e=_gf();local f=_gf();local q=_gf({0xdb41,1});for i=255,1,-1 do local bit=bit32.band(bit32.rshift(z[math.floor((i-1)/8)+1],(i-1)%8),1);_sel(a,b,bit);_sel(c,d,bit);_add(e,a,c);_sub(a,a,c);_add(c,b,d);_sub(b,b,d);_sq(d,e);_sq(f,a);_mul(a,c,a);_mul(c,b,e);_add(e,a,c);_sub(a,a,c);_sq(b,a);_sub(c,d,f);_mul(a,c,q);_add(a,a,d);_mul(c,c,a);_mul(a,d,f);_mul(d,b,x);_sq(b,e);_sel(a,b,bit);_sel(c,d,bit)end;_inv(c,c);_mul(a,a,c);return _pack25519(a)end
local function _r32(s,p)return string.byte(s,p)+string.byte(s,p+1)*256+string.byte(s,p+2)*65536+string.byte(s,p+3)*16777216 end
local function _p32(x)x=x%4294967296;return string.char(x%256,math.floor(x/256)%256,math.floor(x/65536)%256,math.floor(x/16777216)%256)end
local function _qr(x,a,b,c,d)x[a]=(x[a]+x[b])%4294967296;x[d]=bit32.lrotate(bit32.bxor(x[d],x[a]),16);x[c]=(x[c]+x[d])%4294967296;x[b]=bit32.lrotate(bit32.bxor(x[b],x[c]),12);x[a]=(x[a]+x[b])%4294967296;x[d]=bit32.lrotate(bit32.bxor(x[d],x[a]),8);x[c]=(x[c]+x[d])%4294967296;x[b]=bit32.lrotate(bit32.bxor(x[b],x[c]),7)end
local function _chblock(k,n,c)local x={0x61707865,0x3320646e,0x79622d32,0x6b206574};for i=1,8 do x[4+i]=_r32(k,(i-1)*4+1)end;x[13]=c;x[14]=_r32(n,1);x[15]=_r32(n,5);x[16]=_r32(n,9);local w={}for i=1,16 do w[i]=x[i]end;for _=1,10 do _qr(w,1,5,9,13);_qr(w,2,6,10,14);_qr(w,3,7,11,15);_qr(w,4,8,12,16);_qr(w,1,6,11,16);_qr(w,2,7,12,13);_qr(w,3,8,9,14);_qr(w,4,5,10,15)end;local o={}for i=1,16 do o[i]=_p32((w[i]+x[i])%4294967296)end;return table.concat(o)end
local function _chxor(k,n,c,s)local o={}local at=1;while at<=#s do local block=_chblock(k,n,c);c=c+1;for j=1,math.min(64,#s-at+1)do o[#o+1]=string.char(bit32.bxor(string.byte(s,at+j-1),string.byte(block,j)))end;at=at+64 end;return table.concat(o)end
local _B=8192
local function _plimbs(s,one)local o={}for i=1,10 do o[i]=0 end;for i=1,#s do local bp=(i-1)*8;local li=math.floor(bp/13)+1;local off=bp%13;local v=string.byte(s,i);local cut=2^(13-off);if v<cut then o[li]=o[li]+v*2^off else o[li]=o[li]+(v%cut)*2^off;o[li+1]=o[li+1]+math.floor(v/cut)end end;if one then local bp=#s*8;local li=math.floor(bp/13)+1;o[li]=o[li]+2^(bp%13)end;return o end
local function _pcmp(a)local p={}p[1]=8187;for i=2,10 do p[i]=8191 end;for i=10,1,-1 do if a[i]>p[i] then return 1 elseif a[i]<p[i] then return -1 end end;return 0 end
local function _pnormalize(t)for _=1,6 do for i=1,9 do local c=math.floor(t[i]/_B);t[i]=t[i]-c*_B;t[i+1]=t[i+1]+c end;local c=math.floor(t[10]/_B);t[10]=t[10]-c*_B;t[1]=t[1]+c*5 end;while _pcmp(t)>=0 do local borrow=0;for i=1,10 do local p=i==1 and 8187 or 8191;local v=t[i]-p-borrow;if v<0 then t[i]=v+_B;borrow=1 else t[i]=v;borrow=0 end end end;return t end
local function _pmul(a,b)local t={}for i=1,19 do t[i]=0 end;for i=1,10 do for j=1,10 do t[i+j-1]=t[i+j-1]+a[i]*b[j]end end;for i=19,11,-1 do t[i-10]=t[i-10]+5*t[i]end;for i=1,10 do t[i]=t[i]end;return _pnormalize(t)end
local function _padd(a,b)local o={}for i=1,10 do o[i]=a[i]+b[i]end;return o end
local function _pbytes(h)local o={}for i=1,16 do local bp=(i-1)*8;local li=math.floor(bp/13)+1;local off=bp%13;local v=math.floor(h[li]/(2^off));if li<10 then v=v+h[li+1]*(2^(13-off))end;o[i]=v%256 end;return o end
local function _poly(key,msg)local rb={string.byte(key,1,16)};rb[4]=bit32.band(rb[4],15);rb[8]=bit32.band(rb[8],15);rb[12]=bit32.band(rb[12],15);rb[16]=bit32.band(rb[16],15);rb[5]=bit32.band(rb[5],252);rb[9]=bit32.band(rb[9],252);rb[13]=bit32.band(rb[13],252);local r=_plimbs(string.char(table.unpack(rb)),false);local h={}for i=1,10 do h[i]=0 end;local pos=1;while pos<=#msg do local block=string.sub(msg,pos,pos+15);local m=_plimbs(block,true);h=_pmul(_padd(h,m),r);pos=pos+16 end;local hb=_pbytes(h);local out={}local carry=0;for i=1,16 do local v=hb[i]+string.byte(key,16+i)+carry;out[i]=string.char(v%256);carry=math.floor(v/256)end;return table.concat(out)end
local function _pad16(s)local n=(16-(#s%16))%16;return n==0 and "" or string.rep("\0",n)end
local function _len64(n)local lo=n%4294967296;local hi=math.floor(n/4294967296);return _p32(lo).._p32(hi)end
local function _aeaddec(key,nonce,cipher,aad)local block=_chblock(key,nonce,0);local polykey=string.sub(block,1,32);local ciphertext=string.sub(cipher,1,-17);local tag=string.sub(cipher,-16);local mac=aad.._pad16(aad)..ciphertext.._pad16(ciphertext).._len64(#aad).._len64(#ciphertext);local expected=_poly(polykey,mac);local diff=0;if #tag~=16 then return nil end;for i=1,16 do diff=bit32.bor(diff,bit32.bxor(string.byte(tag,i),string.byte(expected,i)))end;if diff~=0 then return nil end;return _chxor(key,nonce,1,ciphertext)end
local function _rawhash(cryptApi,data)local value=cryptApi.hash(data,"sha256");if type(value)~="string" or #value~=64 then error("[Celestial] SHA-256 provider unavailable.",0)end;return _hex(string.lower(value))end
local function _hmac(cryptApi,key,msg)if #key>64 then key=_rawhash(cryptApi,key)end;key=key..string.rep("\0",64-#key);local i,o={},{};for n=1,64 do local b=string.byte(key,n);i[n]=string.char(bit32.bxor(b,0x36));o[n]=string.char(bit32.bxor(b,0x5c))end;return _rawhash(cryptApi,table.concat(o).._rawhash(cryptApi,table.concat(i)..msg))end
local function _hkdf(cryptApi,shared,salt,info)local prk=_hmac(cryptApi,salt,shared);return _hmac(cryptApi,prk,info..string.char(1))end
'''


def render_loader(endpoint: str, build_id: str, build_value: str, game_id: str) -> bytes:
    """Render a script_key-compatible loader with X25519 and encrypted chunks."""
    endpoint = validate_public_endpoint(endpoint)
    if not ARTIFACT_ID_RE.fullmatch(str(build_id or "")) or not BUILD_VALUE_RE.fullmatch(str(build_value or "")) or not str(game_id).isdigit():
        raise ProtectedArtifactError(500, "artifact_metadata_invalid")
    base = endpoint.rstrip("/")
    lua = f'''local _base="{base}";local _build="{build_id}";local _buildValue="{build_value}";local _gameId="{game_id}";local _env=getgenv();local _key=script_key
if type(_key)~="string" or #_key<8 then error("[Celestial] License key was not provided (script_key).",0)end
if tostring(game.PlaceId)~=_gameId then error("[Celestial] This protected build is for a different configured game.",0)end
local _req=_env.request;local _gethwid=_env.gethwid;local _crypt=_env.crypt;local _http=game:GetService("HttpService");local _jsonEncode=_http.JSONEncode;local _jsonDecode=_http.JSONDecode
if type(_req)~="function" or type(_gethwid)~="function" or type(_crypt)~="table" or type(_crypt.hash)~="function" or type(_crypt.base64decode)~="function" then error("[Celestial] Required request/HWID/crypt APIs are unavailable.",0)end
local _rawHwidOk,_rawHwid=pcall(_gethwid);if not _rawHwidOk or type(_rawHwid)~="string" or _rawHwid=="" then error("[Celestial] Unable to read this device's HWID.",0)end
local _hwid=string.lower(_crypt.hash(_rawHwid,"sha256"));if #_hwid~=64 then error("[Celestial] Unable to hash this device's HWID.",0)end
local function _post(path,data)local ok,response=pcall(_req,{{Url=_base..path,Method="POST",Headers={{["Content-Type"]="application/json",["Cache-Control"]="no-cache"}},Body=_jsonEncode(_http,data)}});if not ok then error("[Celestial] Protected artifact HTTP request failed: "..tostring(response),0)end;if type(response)~="table" then error("[Celestial] Protected artifact HTTP request returned "..type(response).." instead of a response.",0)end;local status=tonumber(response.StatusCode or response.Status or response.status_code or response.statusCode) or (response.Success and 200 or 0);local body=response.Body or response.body or "";local decodedOk,decoded=pcall(_jsonDecode,_http,body);if response.Success==false or status<200 or status>=300 then local reason=decodedOk and type(decoded)=="table" and decoded.reason or nil;error("[Celestial] Protected artifact request denied: "..tostring(reason or status or "HTTP error"),0)end;if not decodedOk or type(decoded)~="table" then error("[Celestial] Invalid response from protected artifact service.",0)end;return decoded end
local _challenge=_post("/whitelist/challenge",{{}});if type(_challenge.nonce)~="string" then error("[Celestial] License challenge failed.",0)end
local _private=_rand32(_http,_crypt);local _public=_x25519(_private,string.char(9)..string.rep("\\0",31));local _ts=os.time()
local _session=_post("/obfuscator/session",{{license_key=_key,hwid=_hwid,game_id=_gameId,artifact_id=_build,build_value=_buildValue,client_public_key=_tohex(_public),nonce=_challenge.nonce,timestamp=_ts,executor=(type(_env.identifyexecutor)=="function" and _env.identifyexecutor() or "Unknown"),job_id=tostring(game.JobId or "Unknown")}})
if _session.ok~=true or _session.protocol~=3 or type(_session.chunk_count)~="number" or _session.chunk_count<1 or _session.chunk_count>256 or _session.chunk_count%1~=0 or type(_session.payload_size)~="number" or _session.payload_size<1 or _session.payload_size>33554432 or type(_session.payload_sha256)~="string" or #_session.payload_sha256~=64 or type(_session.session_id)~="string" or #_session.session_id~=32 or type(_session.session_token)~="string" or #_session.session_token<40 or type(_session.server_public_key)~="string" or #_session.server_public_key~=64 or type(_session.salt)~="string" or #_session.salt~=64 then error("[Celestial] Protected artifact key exchange failed.",0)end
local _serverPublic=_hex(_session.server_public_key);local _salt=_hex(_session.salt);local _shared=_x25519(_private,_serverPublic);_private=nil
local _sessionKey=_hkdf(_crypt,_shared,_salt,"Celestial/artifact-session/v3/".._session.session_id.."/".._build.."/".._gameId);_shared=nil
local _decodedChunks={{}}
for _index=1,_session.chunk_count do
 local _part=_post("/obfuscator/chunk",{{session_id=_session.session_id,session_token=_session.session_token,artifact_id=_build,license_key=_key,hwid=_hwid,game_id=_gameId,index=_index}})
 if _part.ok~=true or _part.index~=_index then error("[Celestial] Protected artifact chunk delivery failed at index "..tostring(_index)..".",0)end
 local _nonce=_crypt.base64decode(_part.nonce);local _cipher=_crypt.base64decode(_part.ciphertext);if type(_nonce)~="string" or #_nonce~=12 or type(_cipher)~="string" or #_cipher<16 then error("[Celestial] Protected artifact chunk encoding is invalid.",0)end
 local _aad="Celestial/artifact-chunk/v3/".._session.session_id.."/".._build.."/".._gameId.."/"..tostring(_index).."/"..tostring(_session.chunk_count)
 local _plain=_aeaddec(_sessionKey,_nonce,_cipher,_aad);if type(_plain)~="string" then error("[Celestial] Protected artifact chunk authentication failed.",0)end
 _decodedChunks[_index]=_plain
end
local _source=table.concat(_decodedChunks);if #_source~=_session.payload_size or string.lower(_crypt.hash(_source,"sha256"))~=_session.payload_sha256 then error("[Celestial] Protected artifact integrity verification failed.",0)end
local _originalRequest=_req;local _originalHash=_crypt.hash;local _originalBase64=_crypt.base64decode
if _env.request~=_originalRequest or _crypt.hash~=_originalHash or _crypt.base64decode~=_originalBase64 then error("[Celestial] Runtime API integrity check failed.",0)end
local _loader,_compileError=loadstring(_source,"@CelestialProtectedVM");if type(_loader)~="function" then error("[Celestial] VM initialization failed: "..tostring(_compileError),0)end
local _args=table.pack(...);return _loader(_buildValue,table.unpack(_args,1,_args.n))
'''
    # Add build-specific whitespace variation after complete statement lines.
    # The command's AST pass subsequently renames locals/encrypts literals; this
    # layout step makes repeated loader builds differ in line count as well.
    lines = (_CLIENT_CRYPTO_LUA + lua).splitlines()
    laid_out: list[str] = []
    for line in lines:
        laid_out.append(line)
        if line and secrets.randbelow(4) == 0:
            laid_out.append("" if secrets.randbelow(3) else " ")
    source = ("\n".join(laid_out) + "\n").encode("utf-8")

    # The bootstrap's helper locals are deliberately generated with an internal
    # underscore prefix for readability in this template. The general-purpose
    # local-renamer skips underscore-prefixed names, so replace every such
    # identifier token here first. String literals and external API/global
    # names (notably `script_key`) are untouched; the subsequent AST pass then
    # renames these generated bindings again with its scope-aware resolver.
    from obfuscator.lexer import scan_tokens

    tokens = scan_tokens(source)
    used_names = {
        token.text.decode("utf-8", "replace")
        for token in tokens
        if token.kind == "identifier"
    }
    identifier_map: dict[bytes, bytes] = {}
    edits: list[tuple[int, int, bytes]] = []
    for token in tokens:
        if token.kind != "identifier" or not token.text.startswith(b"_"):
            continue
        replacement = identifier_map.get(token.text)
        if replacement is None:
            while True:
                candidate = ("q" + secrets.token_hex(5)).encode("ascii")
                if candidate.decode("ascii") not in used_names:
                    used_names.add(candidate.decode("ascii"))
                    replacement = candidate
                    identifier_map[token.text] = candidate
                    break
        edits.append((token.start, token.end, replacement))
    for start, end, replacement in reversed(edits):
        source = source[:start] + replacement + source[end:]
    return source


# Legacy protocol v1 support. New builds never use this route; it remains so
# previously issued loaders can continue to retrieve their original artifacts.
def _legacy_storage_url(build_id: str) -> str:
    bucket = quote(_bucket(), safe="")
    return f"{config.SUPABASE_URL.rstrip('/')}/storage/v1/object/{bucket}/builds/{quote(build_id, safe='')}.json"


def _legacy_download(build_id: str) -> bytes:
    req = Request(_legacy_storage_url(build_id), headers=_storage_headers(), method="GET")
    try:
        with urlopen(req, timeout=ARTIFACT_HTTP_TIMEOUT_SECONDS) as response:
            data = response.read(48 * 1024 * 1024 + 1)
    except HTTPError as exc:
        if exc.code == 404:
            raise ProtectedArtifactError(404, "artifact_not_found") from exc
        raise ProtectedArtifactError(503, "artifact_storage_unavailable") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ProtectedArtifactError(503, "artifact_storage_unavailable") from exc
    if not data or len(data) > 48 * 1024 * 1024:
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response")
    return data


def fetch_protected_artifact(payload: Any, remote: str) -> bytes:
    """Legacy v1 bearer-token endpoint; retained for previously generated files."""
    if not isinstance(payload, dict):
        raise ProtectedArtifactError(400, "malformed_request")
    build_id = str(payload.get("artifact_id") or "").strip().lower()
    token = str(payload.get("token") or "").strip()
    if not ARTIFACT_ID_RE.fullmatch(build_id) or not 40 <= len(token) <= 128:
        raise ProtectedArtifactError(400, "malformed_request")
    raw = _legacy_download(build_id)
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response") from exc
    if not isinstance(envelope, dict) or envelope.get("version") != LEGACY_ARTIFACT_VERSION or envelope.get("build_id") != build_id:
        raise ProtectedArtifactError(503, "artifact_storage_invalid_response")
    supplied = hashlib.sha256(token.encode("ascii", errors="ignore")).hexdigest()
    expected = str(envelope.get("token_sha256") or "")
    if not hmac.compare_digest(expected, supplied):
        raise ProtectedArtifactError(404, "artifact_not_found")
    salt = _unb64(envelope.get("salt"), 128)
    nonce = _unb64(envelope.get("nonce"), 64)
    ciphertext = _unb64(envelope.get("ciphertext"), 96 * 1024 * 1024)
    key = HKDF(
        algorithm=hashes.SHA256(), length=32, salt=salt,
        info=b"Celestial/universal-protected-artifact/v1/" + build_id.encode("ascii"),
    ).derive(_master_key())
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, f"celestial-artifact:v1:{build_id}".encode("ascii"))
    except Exception as exc:
        raise ProtectedArtifactError(503, "artifact_decryption_failed") from exc
    return plaintext
