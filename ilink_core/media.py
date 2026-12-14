"""Encrypted CDN media download/upload (streaming AES-128-ECB) and retention pruning.

Fixes:
  * R-10: streaming chunked AES-128-ECB decryption & encryption via temp files
    so peak memory stays O(chunk_size) (~128 KB) instead of 2x MEDIA_MAX_BYTES
    (~200 MB) on small containers/VPS hosts.
  * Preserves `_http_get_range`, `_aes_ecb_decrypt`, `_aes_ecb_encrypt`,
    `_parse_aes_key`, `_upload_media`, and `_media_item` signatures for full
    backward compatibility.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import random
import re
import sys
import tempfile
import urllib.request
from http.client import IncompleteRead
from urllib.parse import quote

from .config import cfg, get_time, hook
from .ledger import _load_quote_cache

_CHUNK_SIZE = 64 * 1024  # multiple of 16 bytes (AES block size)


def _aes_ecb_decrypt(ciphertext: bytes, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    cipher = Cipher(algorithms.AES(key), modes.ECB())
    dec = cipher.decryptor()
    padded = dec.update(ciphertext) + dec.finalize()
    unpadder = PKCS7(128).unpadder()
    return unpadder.update(padded) + unpadder.finalize()


def _aes_ecb_encrypt(data: bytes, key: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    padder = PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return enc.update(padded) + enc.finalize()


def _aes_ecb_decrypt_file(src_path: str, dst_path: str, key: bytes) -> None:
    """Stream-decrypt AES-128-ECB + PKCS7 from `src_path` to `dst_path`."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    unpadder = PKCS7(128).unpadder()
    with open(src_path, "rb") as fin, open(dst_path, "wb") as fout:
        while True:
            chunk = fin.read(_CHUNK_SIZE)
            if not chunk:
                break
            plain_chunk = unpadder.update(dec.update(chunk))
            if plain_chunk:
                fout.write(plain_chunk)
        tail = unpadder.update(dec.finalize()) + unpadder.finalize()
        if tail:
            fout.write(tail)


def _aes_ecb_encrypt_file(src_path: str, dst_path: str, key: bytes) -> tuple[int, str, int]:
    """Stream-encrypt `src_path` to `dst_path`. Returns (raw_size, raw_md5, cipher_size)."""
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives.padding import PKCS7

    padder = PKCS7(128).padder()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    md5 = hashlib.md5()
    raw_size = 0
    cipher_size = 0
    with open(src_path, "rb") as fin, open(dst_path, "wb") as fout:
        while True:
            chunk = fin.read(_CHUNK_SIZE)
            if not chunk:
                break
            raw_size += len(chunk)
            md5.update(chunk)
            ct = enc.update(padder.update(chunk))
            if ct:
                fout.write(ct)
                cipher_size += len(ct)
        tail = enc.update(padder.finalize()) + enc.finalize()
        if tail:
            fout.write(tail)
            cipher_size += len(tail)
    return raw_size, md5.hexdigest(), cipher_size


def _parse_aes_key(aes_key_b64: str) -> bytes:
    raw = base64.b64decode(aes_key_b64)
    if len(raw) == 16:
        return raw
    if len(raw) == 32:
        try:
            return bytes.fromhex(raw.decode("ascii"))
        except ValueError:
            pass
    raise ValueError(f"bad aes_key length: {len(raw)}")


def _http_get_range(url: str, start: int = 0, timeout: int = 60):
    """GET url, optionally resuming from byte offset `start`.

    Returns (status, data, total_len_or_None, complete_bool).
    Reads in bounded chunks and aborts early if the payload exceeds MEDIA_MAX_BYTES.
    """
    req_headers = {"User-Agent": "Mozilla/5.0"}
    if start:
        req_headers["Range"] = f"bytes={start}-"
    req = urllib.request.Request(url, headers=req_headers)
    max_bytes = cfg("MEDIA_MAX_BYTES")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        status = r.status
        total = None
        cr = r.headers.get("Content-Range")
        if cr and "/" in cr:
            try:
                total = int(cr.rsplit("/", 1)[1])
            except ValueError:
                pass
        if total is None:
            cl = r.headers.get("Content-Length")
            if cl:
                try:
                    total = int(cl) + (start if status == 206 else 0)
                except ValueError:
                    pass
        if total is not None and total > max_bytes:
            return status, b"", total, False
        buf = bytearray()
        complete = True
        try:
            while True:
                piece = r.read(_CHUNK_SIZE)
                if not piece:
                    break
                buf.extend(piece)
                if (start if status == 206 else 0) + len(buf) > max_bytes:
                    complete = False
                    break
        except IncompleteRead as e:
            if e.partial:
                buf.extend(e.partial)
            complete = False
        actual_end = (start if status == 206 else 0) + len(buf)
        if total is not None and actual_end < total:
            complete = False
        return status, bytes(buf), total, complete


def _http_get_range_to_file(
    url: str,
    enc_path: str,
    start: int = 0,
    timeout: int = 60,
):
    """Stream one GET (with optional Range) directly to `enc_path`.

    Returns (status, written_total_bytes, total_len_or_None, complete_bool).
    """
    req_headers = {"User-Agent": "Mozilla/5.0"}
    if start:
        req_headers["Range"] = f"bytes={start}-"
    req = urllib.request.Request(url, headers=req_headers)
    max_bytes = cfg("MEDIA_MAX_BYTES")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        status = r.status
        total = None
        cr = r.headers.get("Content-Range")
        if cr and "/" in cr:
            try:
                total = int(cr.rsplit("/", 1)[1])
            except ValueError:
                pass
        if total is None:
            cl = r.headers.get("Content-Length")
            if cl:
                try:
                    total = int(cl) + (start if status == 206 else 0)
                except ValueError:
                    pass
        if total is not None and total > max_bytes:
            return status, start, total, False

        append = status == 206 and start > 0
        mode = "ab" if append else "wb"
        written = start if append else 0
        complete = True
        with open(enc_path, mode) as fout:
            try:
                while True:
                    piece = r.read(_CHUNK_SIZE)
                    if not piece:
                        break
                    written += len(piece)
                    if written > max_bytes:
                        complete = False
                        break
                    fout.write(piece)
            except IncompleteRead as e:
                if e.partial:
                    written += len(e.partial)
                    if written <= max_bytes:
                        fout.write(e.partial)
                complete = False
        if total is not None and written < total:
            complete = False
        return status, written, total, complete


def download_media_item(item: dict, item_type: int):
    """Download + stream-decrypt an IMAGE/VOICE/FILE/VIDEO item. Returns saved path or None.

    Diagnostics go to stderr only so `poll`'s JSON stdout stays clean.
    """
    key_name = cfg("ITEM_KEY").get(item_type)
    if not key_name:
        return None
    sub = item.get(key_name) or {}
    media = sub.get("media") or {}
    aes_key_b64 = media.get("aes_key")
    if not aes_key_b64:
        aes_hex = sub.get("aeskey")
        if aes_hex:
            aes_key_b64 = base64.b64encode(bytes.fromhex(aes_hex)).decode("ascii")
    if not aes_key_b64:
        print("MEDIA_ERROR:no aes_key", file=sys.stderr, flush=True)
        return None
    aes_key = _parse_aes_key(aes_key_b64)
    full_url = media.get("full_url")
    eqp = media.get("encrypt_query_param")
    if full_url:
        url = full_url
    elif eqp:
        url = f"{cfg('CDN_BASE_URL')}/download?encrypted_query_param={quote(eqp, safe='')}"
    else:
        print("MEDIA_ERROR:no download url", file=sys.stderr, flush=True)
        return None

    media_dir = cfg("MEDIA_DIR")
    max_bytes = cfg("MEDIA_MAX_BYTES")
    os.makedirs(media_dir, exist_ok=True)
    fd, enc_path = tempfile.mkstemp(prefix=".dl-", suffix=".enc", dir=media_dir)
    os.close(fd)

    get_range_fn = hook("_http_get_range", _http_get_range)
    use_stream = get_range_fn is _http_get_range
    time_mod = get_time()

    total = None
    received = 0
    last_err = "no attempt"
    try:
        for attempt in range(4):
            try:
                if use_stream:
                    status, received, total, complete = _http_get_range_to_file(
                        url, enc_path, start=received, timeout=60
                    )
                else:
                    status, chunk, total, complete = get_range_fn(
                        url, start=received, timeout=60
                    )
                    if total is not None and total > max_bytes:
                        print(
                            f"MEDIA_ERROR:too large {total}>{max_bytes}",
                            file=sys.stderr,
                            flush=True,
                        )
                        return None
                    if status == 206 and received:
                        with open(enc_path, "ab") as f:
                            f.write(chunk)
                        received += len(chunk)
                    else:
                        with open(enc_path, "wb") as f:
                            f.write(chunk)
                        received = len(chunk)
            except Exception as e:
                last_err = f"{type(e).__name__}:{str(e)[:100]}"
                time_mod.sleep(2 * (attempt + 1))
                continue

            if total is not None and total > max_bytes:
                print(
                    f"MEDIA_ERROR:too large {total}>{max_bytes}",
                    file=sys.stderr,
                    flush=True,
                )
                return None
            if received > max_bytes:
                print(
                    f"MEDIA_ERROR:too large {received}>{max_bytes}",
                    file=sys.stderr,
                    flush=True,
                )
                return None

            last_err = "ok" if complete else f"short read {received}/{total}"
            if total is not None and received >= total:
                break
            if total is None and complete and received:
                break
            time_mod.sleep(2 * (attempt + 1))

        if total is not None and received < total:
            print(
                f"MEDIA_ERROR:incomplete after retries {received}/{total} last={last_err}",
                file=sys.stderr,
                flush=True,
            )
            return None
        if received == 0:
            print(
                f"MEDIA_ERROR:empty download last={last_err}",
                file=sys.stderr,
                flush=True,
            )
            return None

        ext = {2: "jpg", 3: "silk", 4: "bin", 5: "mp4"}.get(item_type, "bin")
        if item_type == 4:
            fname = sub.get("file_name") or ""
            if "." in fname:
                raw_ext = fname.rsplit(".", 1)[-1]
                ext = re.sub(r"[^A-Za-z0-9_-]", "", raw_ext)[:8] or "bin"
        out_path = os.path.join(
            media_dir,
            f"{int(time_mod.time())}_{random.randint(0, 0xFFFFFF):06x}.{ext}",
        )
        # Decrypt into a 0o600 staging file first so plaintext media is never
        # world-readable or partially visible to concurrent readers/pruners.
        dec_fd, dec_path = tempfile.mkstemp(prefix=".dec-", suffix=f".{ext}", dir=media_dir)
        os.close(dec_fd)
        try:
            _aes_ecb_decrypt_file(enc_path, dec_path, aes_key)
            with contextlib.suppress(OSError):
                os.chmod(dec_path, 0o600)
            os.replace(dec_path, out_path)
        except Exception:
            with contextlib.suppress(OSError):
                os.remove(dec_path)
            raise
        return out_path
    finally:
        with contextlib.suppress(OSError):
            os.remove(enc_path)


def _upload_media_request(
    to_user_id: str,
    raw_size: int,
    raw_md5: str,
    cipher_size: int,
    aeskey_hex: str,
    media_type: int,
    token: str,
    cipher_body,
):
    """Shared getuploadurl + CDN POST flow for both in-memory bytes and file streams."""
    from .transport import api

    filekey = "%032x" % random.getrandbits(128)
    # Protocol trap: getuploadurl uses a different enum (1=IMG, 2=VID, 3=FILE, 4=VOICE)
    # than MessageItem.type (2=IMAGE, 3=VOICE, 4=FILE, 5=VIDEO).
    upload_type = {2: 1, 3: 4, 4: 3, 5: 2}[media_type]
    body = {
        "filekey": filekey,
        "media_type": upload_type,
        "to_user_id": to_user_id,
        "rawsize": raw_size,
        "rawfilemd5": raw_md5,
        "filesize": cipher_size,
        "aeskey": aeskey_hex,
        "no_need_thumb": True,
        "base_info": {"channel_version": cfg("CHANNEL_VERSION")},
    }
    r = hook("api", api)("POST", "ilink/bot/getuploadurl", body, token=token, timeout=20)
    upload_param = r.get("upload_param")
    full_url = r.get("upload_full_url")
    if not upload_param and not full_url:
        raise RuntimeError(f"getuploadurl no upload_param: {str(r)[:200]}")
    url = full_url or (
        f"{cfg('CDN_BASE_URL')}/upload?encrypted_query_param="
        f"{quote(upload_param, safe='')}&filekey={filekey}"
    )
    req_headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(cipher_size),
    }
    req = urllib.request.Request(url, data=cipher_body, method="POST", headers=req_headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        download_param = resp.headers.get("x-encrypted-param")
    if not download_param:
        raise RuntimeError("CDN upload: no x-encrypted-param header")
    return {
        "media": {
            "encrypt_query_param": download_param,
            # Protocol trap: getuploadurl takes raw hex; CDNMedia.aes_key takes base64(hex).
            "aes_key": base64.b64encode(aeskey_hex.encode("ascii")).decode("ascii"),
            "encrypt_type": 1,
        },
        "md5": raw_md5,
        "rawsize": raw_size,
        "cipher_size": cipher_size,
    }


def _upload_media(to_user_id: str, data: bytes, media_type: int, token: str):
    """Encrypt bytes and upload to WeChat CDN. Returns item construction dict."""
    key = os.urandom(16)
    aeskey_hex = key.hex()
    ciphertext = _aes_ecb_encrypt(data, key)
    return _upload_media_request(
        to_user_id=to_user_id,
        raw_size=len(data),
        raw_md5=hashlib.md5(data).hexdigest(),
        cipher_size=len(ciphertext),
        aeskey_hex=aeskey_hex,
        media_type=media_type,
        token=token,
        cipher_body=ciphertext,
    )


def _upload_media_file(to_user_id: str, path: str, media_type: int, token: str):
    """Stream-encrypt `path` to a disk-backed 0o600 temp file and upload."""
    key = os.urandom(16)
    aeskey_hex = key.hex()
    # Prefer MEDIA_DIR over /tmp so large uploads stay on disk instead of RAM-backed
    # container tmpfs, falling back to system tempdir when MEDIA_DIR is unavailable.
    media_dir = cfg("MEDIA_DIR")
    try:
        os.makedirs(media_dir, exist_ok=True)
        fd, enc_path = tempfile.mkstemp(prefix=".up-", suffix=".enc", dir=media_dir)
    except OSError:
        fd, enc_path = tempfile.mkstemp(prefix=".up-", suffix=".enc")
    os.close(fd)
    try:
        raw_size, raw_md5, cipher_size = _aes_ecb_encrypt_file(path, enc_path, key)
        with open(enc_path, "rb") as f_enc:
            return _upload_media_request(
                to_user_id=to_user_id,
                raw_size=raw_size,
                raw_md5=raw_md5,
                cipher_size=cipher_size,
                aeskey_hex=aeskey_hex,
                media_type=media_type,
                token=token,
                cipher_body=f_enc,
            )
    finally:
        with contextlib.suppress(OSError):
            os.remove(enc_path)


def _media_item(path: str, up: dict, media_type: int, playtime_ms: int = 0) -> dict:
    if media_type == 2:  # IMAGE
        return {
            "type": 2,
            "image_item": {"media": up["media"], "mid_size": up["cipher_size"]},
        }
    if media_type == 3:  # VOICE (experimental; channel drops outbound voice)
        return {
            "type": 3,
            "voice_item": {
                "media": up["media"],
                "encode_type": 6,
                "bits_per_sample": 16,
                "sample_rate": 24000,
                "playtime": int(playtime_ms),
            },
        }
    if media_type == 5:  # VIDEO
        return {
            "type": 5,
            "video_item": {"media": up["media"], "video_size": up["cipher_size"]},
        }
    return {
        "type": 4,
        "file_item": {
            "media": up["media"],
            "file_name": os.path.basename(path),
            "md5": up["md5"],
            "len": str(up["rawsize"]),
        },
    }


def _quote_referenced_media_paths():
    """(absolute paths, basenames) still referenced by the live quote cache."""
    try:
        cache = hook("_load_quote_cache", _load_quote_cache)()
    except Exception:
        return set(), set()
    paths = set()
    for ent in cache.get("by_id", {}).values():
        p = (ent or {}).get("media_path")
        if p:
            paths.add(os.path.abspath(p))
    return paths, {os.path.basename(p) for p in paths}


def cmd_prune_media(
    max_age_days=None,
    max_total_bytes=None,
    dry_run: bool = False,
) -> int:
    """Delete downloaded media older than max_age_days, then oldest-first down to cap."""
    if max_age_days is None:
        max_age_days = cfg("MEDIA_PRUNE_MAX_AGE_DAYS")
    if max_total_bytes is None:
        max_total_bytes = cfg("MEDIA_PRUNE_MAX_TOTAL_BYTES")
    now = int(get_time().time())
    cutoff = now - max_age_days * 86400
    ref_paths, ref_names = _quote_referenced_media_paths()
    media_dir = cfg("MEDIA_DIR")
    try:
        names = os.listdir(media_dir)
    except FileNotFoundError:
        print("PRUNE_OK deleted=0 freed=0 skipped=0")
        return 0
    files = []
    skipped = 0
    for name in names:
        path = os.path.join(media_dir, name)
        try:
            st = os.stat(path)
        except OSError:
            skipped += 1
            continue
        if not os.path.isfile(path):
            continue
        # Never prune active in-flight transfer temp files (< 1h old).
        if name.startswith((".dl-", ".dec-", ".up-")) and (now - int(st.st_mtime)) < 3600:
            continue
        files.append({"path": path, "mtime": int(st.st_mtime), "size": st.st_size})

    def _exempt(f):
        return (
            os.path.abspath(f["path"]) in ref_paths
            or os.path.basename(f["path"]) in ref_names
        )

    def _try_remove(f):
        if dry_run:
            return True
        try:
            os.remove(f["path"])
        except OSError:
            return False
        return True

    deleted = 0
    freed = 0
    kept = []
    for f in files:
        if f["mtime"] < cutoff and not _exempt(f):
            if _try_remove(f):
                deleted += 1
                freed += f["size"]
            else:
                skipped += 1
                kept.append(f)
        else:
            kept.append(f)

    total = sum(f["size"] for f in kept)
    if total > max_total_bytes:
        for f in sorted(kept, key=lambda x: x["mtime"]):
            if total <= max_total_bytes:
                break
            if _exempt(f):
                continue
            if _try_remove(f):
                deleted += 1
                freed += f["size"]
                total -= f["size"]
            else:
                skipped += 1

    print(
        f"{'PRUNE_DRY_RUN' if dry_run else 'PRUNE_OK'} "
        f"deleted={deleted} freed={freed} skipped={skipped}"
    )
    return 0
