#!/usr/bin/env python3
"""
SnapWC Downloader API — Vercel / Flask (pure JSON).
Auto-OCR captcha solving via ddddocr. Falls back to manual captcha if OCR fails.
"""

import os
import json
import base64
import time
import zlib
import re
from typing import Optional, Dict, Tuple, List
from urllib.parse import unquote_plus

import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

from Crypto.PublicKey import RSA
from Crypto.Cipher import AES, PKCS1_v1_5
from Crypto.Hash import SHA256
from Crypto.Util.Padding import pad, unpad

app = Flask(__name__)
CORS(app)

API_BASE = os.getenv("SNAPWC_API_BASE", "https://api.snapwc.com").rstrip("/")
SITE_ORIGIN = "https://snapwc.com"

BUILTIN_PUBKEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAvDU+dR2bSews55172x4Ls/ja+Dxt9ViZcj/nY0YodYo7l4jEKtEiCNV28lpFj3CkP4HKRCjL/jYkQNKGPwVggUCGr/jBF1FpDLsqa0kg+dtfkm5Xm9QAyMBeG/jPdl5BEPOVh33A1UkPO/Xw6kSHrfghOUwBMzRBtXeYuJiYs5sKrf+Wy5sv708TI6G4hAPJG/69W4NNFJi/ipBNxntGdAoUHpEy4iYsvBgiccE7U0MBDnSHSqBBtIdMMFRHARn/tc+jXaadS0a4YmhTygiNeAJU4QuqAE25CsvkzIYIVEmlRXVcC0afw76XcwDpKBMVR5bEPzd3tMEfA+R34L1DfQIDAQAB
-----END PUBLIC KEY-----"""

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "accept": "*/*",
    "accept-language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "content-type": "application/json",
    "origin": SITE_ORIGIN,
    "referer": "https://snapwc.com/",
    "sec-fetch-site": "same-site",
    "sec-fetch-mode": "cors",
    "sec-fetch-dest": "empty",
    "user-agent": UA,
    "x-locale": "zh-CN",
    "priority": "u=1, i",
    "sec-ch-ua": '"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

SESSION_TTL = 900
_PK_CACHE: Dict[str, object] = {"keys": None, "ts": 0, "working": None}
_OCR_STATE: Dict[str, object] = {"instance": None, "tried": False, "error": None}


# ─────────────────────────────────────────────────────────
#  OCR (ddddocr lazy-load)
# ─────────────────────────────────────────────────────────
def _get_ocr():
    if _OCR_STATE["instance"] is not None:
        return _OCR_STATE["instance"]
    if _OCR_STATE["tried"]:
        return None
    _OCR_STATE["tried"] = True
    try:
        import ddddocr
        _OCR_STATE["instance"] = ddddocr.DdddOcr(show_ad=False)
        return _OCR_STATE["instance"]
    except Exception as e:
        _OCR_STATE["error"] = f"{type(e).__name__}: {e}"
        return None


def _solve_captcha_image(image_data_uri: str) -> Optional[str]:
    ocr = _get_ocr()
    if ocr is None:
        return None
    try:
        if image_data_uri.startswith("data:"):
            b64 = image_data_uri.split(",", 1)[1]
        else:
            b64 = image_data_uri
        img_bytes = base64.b64decode(b64)
        result = ocr.classification(img_bytes)
        result = re.sub(r"[^a-zA-Z0-9]", "", str(result)).strip()
        return result or None
    except Exception:
        return None


# ─────────────────────────────────────────────────────────
#  crypto helpers
# ─────────────────────────────────────────────────────────
def _sha256_bytes(s: str) -> bytes:
    return SHA256.new(s.encode("utf-8")).digest()


def _gen_client_keypair_1024() -> Tuple[str, str]:
    key = RSA.generate(1024)
    priv_pem = key.export_key(format="PEM", pkcs=8).decode("utf-8")
    pub_pem = key.publickey().export_key(format="PEM").decode("utf-8")
    return priv_pem, pub_pem


def _encrypt_request(payload: dict, server_pub_pem: str, client_pub_pem: str) -> dict:
    t = os.urandom(16).hex()
    key = _sha256_bytes(t)
    iv = os.urandom(16)
    plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ct = AES.new(key, AES.MODE_CBC, iv).encrypt(pad(plaintext, AES.block_size))
    encrypted_data = base64.b64encode(iv + ct).decode("ascii")
    server_pub = RSA.import_key(server_pub_pem)
    cipher_rsa = PKCS1_v1_5.new(server_pub)
    encrypted_key = base64.b64encode(cipher_rsa.encrypt(t.encode("utf-8"))).decode("ascii")
    return {
        "encrypted_key": encrypted_key,
        "encrypted_data": encrypted_data,
        "client_public_key": client_pub_pem,
    }


def _decrypt_response(resp: dict, client_priv_pem: str) -> dict:
    priv = RSA.import_key(client_priv_pem)
    t_bytes = PKCS1_v1_5.new(priv).decrypt(base64.b64decode(resp["encrypted_key"]), None)
    if not t_bytes:
        raise ValueError("RSA decrypt failed")
    t = t_bytes.decode("utf-8")
    key = _sha256_bytes(t)
    raw = base64.b64decode(resp["encrypted_data"])
    iv, ct = raw[:16], raw[16:]
    padded = AES.new(key, AES.MODE_CBC, iv).decrypt(ct)
    plaintext = unpad(padded, AES.block_size)
    return json.loads(plaintext.decode("utf-8"))


# ─────────────────────────────────────────────────────────
#  server public key management
# ─────────────────────────────────────────────────────────
def _wrap_pem(b64_blob: str) -> str:
    b64_blob = b64_blob.strip()
    if b64_blob.startswith("-----BEGIN"):
        return b64_blob
    lines = [b64_blob[i:i + 64] for i in range(0, len(b64_blob), 64)]
    return "-----BEGIN PUBLIC KEY-----\n" + "\n".join(lines) + "\n-----END PUBLIC KEY-----"


def _is_valid_pem(pem: str) -> bool:
    try:
        RSA.import_key(pem)
        return True
    except Exception:
        return False


def _fetch_live_pubkey() -> Optional[str]:
    try:
        r = requests.get(SITE_ORIGIN + "/",
                         headers={"user-agent": UA, "accept": "text/html,*/*"},
                         timeout=12)
        if r.status_code != 200:
            return None
        html = r.text or ""
        for m in re.finditer(r"(MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA[A-Za-z0-9+/=]{300,})", html):
            pem = _wrap_pem(m.group(1))
            if _is_valid_pem(pem):
                return pem
    except Exception:
        pass
    return None


def _server_keys() -> List[str]:
    now = time.time()
    if _PK_CACHE["keys"] and now - _PK_CACHE["ts"] < 3600:
        keys = list(_PK_CACHE["keys"])
    else:
        keys = []
        env_key = os.getenv("SNAPWC_SERVER_PUBKEY", "").strip()
        if env_key:
            pem = _wrap_pem(env_key)
            if _is_valid_pem(pem):
                keys.append(pem)
        if BUILTIN_PUBKEY not in keys:
            keys.append(BUILTIN_PUBKEY)
        live = _fetch_live_pubkey()
        if live and live not in keys:
            keys.append(live)
        _PK_CACHE["keys"] = keys
        _PK_CACHE["ts"] = now
    working = _PK_CACHE.get("working")
    if working and working in keys:
        keys.remove(working)
        keys.insert(0, working)
    return keys


# ─────────────────────────────────────────────────────────
#  stateless session token
# ─────────────────────────────────────────────────────────
def _b64z(raw: bytes) -> str:
    return base64.urlsafe_b64encode(zlib.compress(raw)).decode("ascii").rstrip("=")


def _unb64z(s: str) -> bytes:
    padn = "=" * (-len(s) % 4)
    return zlib.decompress(base64.urlsafe_b64decode(s + padn))


def _encode_state(cookies: list, url: str, captcha_token: str) -> str:
    state = {"cookies": cookies, "url": url, "captcha_token": captcha_token, "t": int(time.time())}
    return _b64z(json.dumps(state, separators=(",", ":")).encode("utf-8"))


def _decode_state(token: str) -> Optional[dict]:
    try:
        state = json.loads(_unb64z(token).decode("utf-8"))
        if time.time() - state.get("t", 0) > SESSION_TTL:
            return None
        return state
    except Exception:
        return None


# ─────────────────────────────────────────────────────────
#  SnapWC client
# ─────────────────────────────────────────────────────────
class SnapWCError(Exception):
    pass


class SnapWCClient:
    def __init__(self, cookies: Optional[list] = None):
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)
        if cookies:
            for ck in cookies:
                try:
                    self.session.cookies.set(
                        ck.get("name", ""), ck.get("value", ""),
                        domain=ck.get("domain") or None, path=ck.get("path") or "/",
                    )
                except Exception:
                    pass

    def cookies_list(self) -> list:
        return [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path}
                for c in self.session.cookies]

    def _post(self, path: str, body: Optional[dict] = None, timeout: int = 30) -> requests.Response:
        return self.session.post(f"{API_BASE}{path}", json=body or {}, timeout=timeout)

    def visitor_init(self) -> dict:
        r = self._post("/api.visitor/init", {})
        r.raise_for_status()
        try:
            return r.json()
        except Exception:
            return {}

    def captcha_is_required(self, url: str) -> dict:
        r = self._post("/api.captcha/is_required", {"scenario": "parser", "data": {"url": url}})
        r.raise_for_status()
        return r.json()

    def captcha_generate(self) -> dict:
        r = self._post("/api/captcha/generate", {})
        r.raise_for_status()
        return r.json()

    def captcha_verify(self, token: str, code: str, url: str) -> dict:
        r = self._post("/api/captcha/verify", {
            "captcha_token": token, "captcha_code": code,
            "token": token, "code": code,
            "scenario": "parser", "data": {"url": url},
        })
        r.raise_for_status()
        return r.json()

    def parse_encrypted(self, url: str) -> dict:
        last_err: Optional[Exception] = None
        for key in _server_keys():
            priv_pem, pub_pem = _gen_client_keypair_1024()
            try:
                enc_body = _encrypt_request({"url": url}, key, pub_pem)
            except Exception as e:
                last_err = e
                continue
            r = self._post("/api.parser/parse", enc_body, timeout=60)
            if r.status_code != 200:
                last_err = SnapWCError(f"parse HTTP {r.status_code}: {r.text[:200]}")
                continue
            try:
                data = r.json()
            except Exception:
                last_err = SnapWCError("parse non-JSON")
                continue
            if isinstance(data, dict):
                low = json.dumps(data).lower()
                if data.get("captcha_required") or (
                    data.get("status") is False and "captcha" in low
                ):
                    raise SnapWCError("captcha_required")
            payload = data
            if isinstance(data, dict) and isinstance(data.get("data"), dict) and "encrypted_key" in data["data"]:
                payload = data["data"]
            if not (isinstance(payload, dict) and "encrypted_key" in payload and "encrypted_data" in payload):
                last_err = SnapWCError(f"unexpected parse response: {str(data)[:200]}")
                continue
            try:
                out = _decrypt_response(payload, priv_pem)
                _PK_CACHE["working"] = key
                return out
            except Exception as e:
                last_err = e
                continue
        raise SnapWCError(f"parse failed: {last_err}")


# ─────────────────────────────────────────────────────────
#  response helpers
# ─────────────────────────────────────────────────────────
def _truthy(v) -> bool:
    if v is True:
        return True
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes")
    return False


def _captcha_required(resp: dict) -> bool:
    if not isinstance(resp, dict):
        return False
    if _truthy(resp.get("status")) or _truthy(resp.get("required")):
        return True
    d = resp.get("data")
    if isinstance(d, dict) and (_truthy(d.get("status")) or _truthy(d.get("required"))):
        return True
    return False


def _detect_mime(b64_str: str) -> str:
    try:
        head = base64.b64decode(b64_str[:80])
        if head[:4] == b"\x89PNG":
            return "image/png"
        if head[:2] == b"\xff\xd8":
            return "image/jpeg"
        if head[:4] == b"GIF8":
            return "image/gif"
        if head[:2] == b"BM":
            return "image/bmp"
    except Exception:
        pass
    return "image/png"


def _extract_captcha(gen: dict) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(gen, dict):
        return None, None
    d = gen.get("data") if isinstance(gen.get("data"), dict) else gen
    image = (d.get("image") or d.get("captcha_image") or d.get("captchaImage")
             or d.get("img") or d.get("imageBase64") or gen.get("captcha_image"))
    token = (d.get("token") or d.get("captcha_token") or d.get("captchaToken")
             or gen.get("captcha_token") or d.get("key"))
    if image and not str(image).startswith("data:"):
        mime = _detect_mime(str(image))
        image = f"data:{mime};base64,{image}"
    return image, (str(token) if token else None)


def _unwrap_result(obj: dict) -> dict:
    if not isinstance(obj, dict):
        return {}
    if isinstance(obj.get("data"), dict):
        d = obj["data"]
        if any(k in d for k in ("videos", "audios", "muxed", "images", "subtitles", "title")):
            return d
    return obj


def _num(x) -> int:
    try:
        return int(float(str(x).split()[0]))
    except Exception:
        return 0


def _norm_item(it) -> dict:
    if not isinstance(it, dict):
        return {"url": str(it)}
    out = dict(it)
    url = (it.get("url") or it.get("download_url") or it.get("downloadUrl")
           or it.get("src") or it.get("link") or it.get("file"))
    if url:
        out["url"] = url
    if not out.get("quality"):
        out["quality"] = (it.get("label") or it.get("format") or it.get("res")
                          or it.get("resolution") or it.get("quality_label") or "")
    if not out.get("size"):
        out["size"] = (it.get("filesize") or it.get("file_size") or it.get("contentLength")
                       or it.get("bytes") or "")
    if not out.get("ext"):
        out["ext"] = it.get("extension") or it.get("container") or ""
    if not out.get("label"):
        out["label"] = (it.get("lang") or it.get("language") or it.get("title")
                        or out.get("quality") or "")
    return out


def _sort_items(items: Optional[list]) -> list:
    if not items:
        return []
    return sorted(items, key=lambda x: (1 if _num(x.get("size")) == 0 else 0, -_num(x.get("size"))))


def normalize_result(raw: dict) -> dict:
    raw = _unwrap_result(raw or {})
    sections = {}
    for key in ("videos", "audios", "muxed", "images"):
        items = [_norm_item(x) for x in (raw.get(key) or [])]
        sections[key] = _sort_items(items)
    sections["subtitles"] = [_norm_item(x) for x in (raw.get("subtitles") or [])]
    out = {
        "title": raw.get("title"),
        "cover": raw.get("cover") or raw.get("thumbnail") or raw.get("thumbnail_url"),
        "duration": raw.get("duration"),
        "source": raw.get("source") or raw.get("host") or raw.get("domain"),
        **sections,
    }
    if sections["videos"]:
        out["best_video"] = sections["videos"][0].get("url")
    if sections["audios"]:
        out["best_audio"] = sections["audios"][0].get("url")
    if sections["muxed"]:
        out["best_muxed"] = sections["muxed"][0].get("url")
    if sections["images"]:
        out["best_image"] = sections["images"][0].get("url")
    if sections["subtitles"]:
        out["best_subtitle"] = sections["subtitles"][0].get("url")
    return out


# ─────────────────────────────────────────────────────────
#  auto-OCR captcha flow
# ─────────────────────────────────────────────────────────
def _try_auto_captcha_parse(client: SnapWCClient, url: str, max_attempts: int = 2):
    """
    Generate captcha → OCR → verify → parse.
    Returns: (raw_parsed, error_msg, manual_captcha_tuple_or_None)
    """
    last_manual = None  # (image, token)

    for attempt in range(max_attempts):
        try:
            gen = client.captcha_generate()
        except Exception as e:
            return None, f"captcha generate failed: {e}", last_manual

        image, token = _extract_captcha(gen)
        if not image or not token:
            return None, "captcha response malformed", None

        last_manual = (image, token)
        code = _solve_captcha_image(image)

        if not code:
            return None, "ocr_failed", last_manual

        try:
            vres = client.captcha_verify(token, code, url)
            verify_ok = not (isinstance(vres, dict) and (vres.get("status") is False or vres.get("success") is False))
        except Exception:
            verify_ok = False

        if not verify_ok:
            # wrong captcha (OCR misread) → retry with fresh captcha
            continue

        # verified — try parse
        try:
            raw = client.parse_encrypted(url)
            return raw, None, None
        except SnapWCError as e:
            if str(e) == "captcha_required":
                # captcha required again mid-parse → retry
                continue
            return None, str(e), last_manual
        except Exception as e:
            return None, f"{type(e).__name__}: {e}", last_manual

    return None, "captcha_failed", last_manual


# ─────────────────────────────────────────────────────────
#  GET URL extraction (fix for ?si=... truncation)
# ─────────────────────────────────────────────────────────
_KNOWN_SPLIT_PARAMS = (
    "si", "v", "list", "feature", "t", "ab_channel", "pp",
    "index", "start_radio", "playnext", "start", "fbclid", "igsh",
)


def _extract_url_from_get() -> str:
    """
    Handle URLs with embedded query params that Flask splits into separate args.
    e.g. ?url=https://youtube.com/shorts/abc?si=xyz
         Flask sees: url='https://youtube.com/shorts/abc', si='xyz'
    We reconstruct to: https://youtube.com/shorts/abc?si=xyz
    """
    url = (request.args.get("url") or "").strip()
    if not url:
        return ""

    # If URL already has "?", assume it was properly encoded
    if "?" in url:
        return url

    # Try reconstruction using known split params in original order
    raw_qs = request.query_string.decode("utf-8", errors="ignore")
    # Find "url=" position, take everything after
    idx = raw_qs.find("url=")
    if idx < 0:
        return url

    tail = raw_qs[idx + 4:]
    # Split by & and check for known URL params
    parts = tail.split("&")
    url_part = parts[0] if parts else ""
    extra = []
    for p in parts[1:]:
        k = p.split("=", 1)[0]
        if k in _KNOWN_SPLIT_PARAMS:
            extra.append(p)

    if extra:
        # URL might have been truncated at "?" — append restored query
        reconstructed = url + "?" + "&".join(extra)
        return reconstructed

    return url


# ─────────────────────────────────────────────────────────
#  routes
# ─────────────────────────────────────────────────────────
@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "service": "SnapWC Downloader API",
        "status": "ok",
        "supports": ["videos", "audios", "muxed", "images", "subtitles"],
        "ocr_available": _get_ocr() is not None,
        "ocr_error": _OCR_STATE.get("error"),
        "endpoints": [
            "POST /api/download  body: {url, [session_token, captcha_token, captcha_code]}",
            "GET  /api/download?url=<video-url>",
            "GET  /api/captcha-debug?url=<url>",
            "GET  /health",
        ],
        "captcha_session_ttl": SESSION_TTL,
    })


@app.route("/health", methods=["GET"])
def health():
    ocr = _get_ocr()
    return jsonify({
        "ok": True,
        "time": int(time.time()),
        "ocr": "ok" if ocr is not None else _OCR_STATE.get("error") or "not loaded",
    })


@app.route("/api/captcha-debug", methods=["GET"])
def api_captcha_debug():
    """Debug endpoint: generate a captcha, OCR it, return both."""
    client = SnapWCClient()
    try:
        client.visitor_init()
    except Exception as e:
        return jsonify({"step": "visitor_init", "error": str(e)}), 502
    try:
        gen = client.captcha_generate()
    except Exception as e:
        return jsonify({"step": "captcha_generate", "error": str(e)}), 502
    image, token = _extract_captcha(gen)
    code = _solve_captcha_image(image) if image else None
    return jsonify({
        "token": token,
        "has_image": bool(image),
        "image_preview": image[:120] + "..." if image and len(image) > 120 else image,
        "ocr_code": code,
        "ocr_available": _get_ocr() is not None,
        "ocr_error": _OCR_STATE.get("error"),
    })


@app.route("/api/download", methods=["POST", "GET"])
def api_download():
    if request.method == "GET":
        url = _extract_url_from_get()
        session_token = request.args.get("session_token")
        captcha_token = request.args.get("captcha_token")
        captcha_code = request.args.get("captcha_code")
        auto_ocr = request.args.get("auto_captcha", "1") != "0"
    else:
        body = request.get_json(silent=True) or {}
        url = (body.get("url") or "").strip()
        session_token = body.get("session_token")
        captcha_token = body.get("captcha_token")
        captcha_code = body.get("captcha_code")
        auto_ocr = body.get("auto_captcha", True)

    if not url:
        return jsonify({"success": False, "error": "url required"}), 400

    # ─── continue manual captcha flow ───
    if session_token:
        state = _decode_state(session_token)
        if not state:
            return jsonify({
                "success": False, "captcha_required": True,
                "error": "session expired — start again",
            }), 400

        client = SnapWCClient(cookies=state.get("cookies"))
        url = state.get("url") or url
        cap_token = captcha_token or state.get("captcha_token")

        if not captcha_code:
            return jsonify({
                "success": False, "captcha_required": True,
                "session_token": session_token,
                "captcha_token": cap_token,
                "error": "captcha_code required",
            }), 400

        try:
            vres = client.captcha_verify(cap_token, captcha_code, url)
            ok = not (isinstance(vres, dict) and (vres.get("status") is False or vres.get("success") is False))
        except Exception as ve:
            ok = False
            return jsonify({
                "success": False, "captcha_required": True,
                "session_token": _encode_state(client.cookies_list(), url, cap_token),
                "captcha_token": cap_token,
                "error": f"captcha verify failed: {ve}",
            }), 502

        if not ok:
            # wrong code — generate fresh captcha and return
            try:
                gen = client.captcha_generate()
                image, new_token = _extract_captcha(gen)
                return jsonify({
                    "success": False, "captcha_required": True,
                    "session_token": _encode_state(client.cookies_list(), url, new_token),
                    "captcha_token": new_token,
                    "captcha_image": image,
                    "error": "invalid captcha — solve new one",
                }), 400
            except Exception:
                return jsonify({
                    "success": False, "captcha_required": True,
                    "session_token": _encode_state(client.cookies_list(), url, cap_token),
                    "captcha_token": cap_token,
                    "error": "invalid captcha",
                }), 400

        # verified — parse
        try:
            raw = client.parse_encrypted(url)
            return jsonify({"success": True, **normalize_result(raw)})
        except SnapWCError as e:
            return jsonify({"success": False, "error": str(e)}), 502
        except Exception as e:
            return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500

    # ─── fresh flow ───
    client = SnapWCClient()

    try:
        client.visitor_init()
    except Exception as e:
        return jsonify({"success": False, "error": f"visitor init failed: {e}"}), 502

    try:
        req = client.captcha_is_required(url)
    except Exception as e:
        return jsonify({"success": False, "error": f"captcha check failed: {e}"}), 502

    need_captcha = _captcha_required(req)

    if not need_captcha:
        # try direct parse
        try:
            raw = client.parse_encrypted(url)
            return jsonify({"success": True, **normalize_result(raw)})
        except SnapWCError as e:
            if str(e) != "captcha_required":
                return jsonify({"success": False, "error": str(e)}), 502
            need_captcha = True
        except Exception as e:
            return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500

    if need_captcha:
        # Try auto-OCR first
        if auto_ocr:
            raw, err, manual = _try_auto_captcha_parse(client, url, max_attempts=2)
            if raw is not None:
                return jsonify({"success": True, "captcha_auto_solved": True, **normalize_result(raw)})

            # OCR failed — return captcha for manual solve
            if manual:
                image, token = manual
                return jsonify({
                    "success": False,
                    "captcha_required": True,
                    "session_token": _encode_state(client.cookies_list(), url, token),
                    "captcha_token": token,
                    "captcha_image": image,
                    "error": err or "ocr_failed",
                    "hint": "Auto OCR failed — solve manually and resend url + session_token + captcha_token + captcha_code.",
                })
            return jsonify({"success": False, "error": err or "captcha_failed"}), 502

        # Auto-OCR disabled — generate captcha for manual solve
        try:
            gen = client.captcha_generate()
        except Exception as e:
            return jsonify({"success": False, "error": f"captcha generate failed: {e}"}), 502
        image, token = _extract_captcha(gen)
        if not image or not token:
            return jsonify({
                "success": False, "error": "captcha response malformed",
            }), 502
        return jsonify({
            "success": False,
            "captcha_required": True,
            "session_token": _encode_state(client.cookies_list(), url, token),
            "captcha_token": token,
            "captcha_image": image,
            "hint": "Solve captcha and resend url + session_token + captcha_token + captcha_code.",
        })

    return jsonify({"success": False, "error": "unreachable"}), 500


@app.errorhandler(404)
def nf(_):
    return jsonify({"success": False, "error": "endpoint_not_found"}), 404


@app.errorhandler(500)
def se(_):
    return jsonify({"success": False, "error": "internal_server_error"}), 500


app = app

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=True)
