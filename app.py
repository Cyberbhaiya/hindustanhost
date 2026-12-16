#!/usr/bin/env python3
"""
SnapWC Downloader API — Vercel / Flask (pure JSON API).

Protocol (api.snapwc.com):
  visitor/init -> captcha/is_required -> captcha/generate | captcha/verify
  -> RSA-1024 + AES-CBC encrypted parser/parse -> decrypt result.
Captcha state is carried in a stateless session_token (works on serverless).
"""

import os
import json
import base64
import time
import zlib
from typing import Optional, Dict, Tuple

import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.asymmetric import rsa, padding as asympad
from cryptography.hazmat.primitives import hashes, padding as sympad, serialization

app = Flask(__name__)
CORS(app)

API_BASE = "https://api.snapwc.com"
SITE_ORIGIN = "https://snapwc.com"

SERVER_PUBLIC_PEM = """-----BEGIN PUBLIC KEY-----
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


# ─────────────────────────────────────────────────────────
#  crypto helpers
# ─────────────────────────────────────────────────────────
def _sha256_bytes(s: str) -> bytes:
    h = hashes.Hash(hashes.SHA256())
    h.update(s.encode("utf-8"))
    return h.finalize()


def _gen_client_keypair_1024() -> Tuple[str, str]:
    priv = rsa.generate_private_key(public_exponent=65537, key_size=1024)
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = priv.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return priv_pem, pub_pem


def _encrypt_request(payload: dict, server_pub_pem: str, client_pub_pem: str) -> dict:
    t = os.urandom(16).hex()  # 32 hex chars
    key = _sha256_bytes(t)
    iv = os.urandom(16)

    plaintext = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    padder = sympad.PKCS7(128).padder()
    padded = padder.update(plaintext) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = enc.update(padded) + enc.finalize()

    encrypted_data = base64.b64encode(iv + ct).decode("ascii")

    server_pub = serialization.load_pem_public_key(server_pub_pem.encode("utf-8"))
    encrypted_key = base64.b64encode(
        server_pub.encrypt(t.encode("utf-8"), asympad.PKCS1v15())
    ).decode("ascii")

    return {
        "encrypted_key": encrypted_key,
        "encrypted_data": encrypted_data,
        "client_public_key": client_pub_pem,
    }


def _decrypt_response(resp: dict, client_priv_pem: str) -> dict:
    priv = serialization.load_pem_private_key(
        client_priv_pem.encode("utf-8"), password=None
    )
    t = priv.decrypt(
        base64.b64decode(resp["encrypted_key"]), asympad.PKCS1v15()
    ).decode("utf-8")
    key = _sha256_bytes(t)

    raw = base64.b64decode(resp["encrypted_data"])
    iv, ct = raw[:16], raw[16:]
    dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = dec.update(ct) + dec.finalize()
    unpadder = sympad.PKCS7(128).unpadder()
    plaintext = unpadder.update(padded) + unpadder.finalize()
    return json.loads(plaintext.decode("utf-8"))


# ─────────────────────────────────────────────────────────
#  stateless session token
# ─────────────────────────────────────────────────────────
def _b64z(raw: bytes) -> str:
    return base64.urlsafe_b64encode(zlib.compress(raw)).decode("ascii").rstrip("=")


def _unb64z(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return zlib.decompress(base64.urlsafe_b64decode(s + pad))


def _encode_state(cookies: list, url: str, captcha_token: str) -> str:
    state = {
        "cookies": cookies,
        "url": url,
        "captcha_token": captcha_token,
        "t": int(time.time()),
    }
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
                        ck.get("name", ""),
                        ck.get("value", ""),
                        domain=ck.get("domain") or None,
                        path=ck.get("path") or "/",
                    )
                except Exception:
                    pass

    def cookies_list(self) -> list:
        out = []
        for c in self.session.cookies:
            out.append({
                "name": c.name,
                "value": c.value,
                "domain": c.domain,
                "path": c.path,
            })
        return out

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
        r = self._post("/api.captcha/is_required", {
            "scenario": "parser",
            "data": {"url": url},
        })
        r.raise_for_status()
        return r.json()

    def captcha_generate(self) -> dict:
        r = self._post("/api.captcha/generate", {})
        r.raise_for_status()
        return r.json()

    def captcha_verify(self, token: str, code: str, url: str) -> dict:
        r = self._post("/api.captcha/verify", {
            "captcha_token": token,
            "captcha_code": code,
            "token": token,
            "code": code,
            "scenario": "parser",
            "data": {"url": url},
        })
        r.raise_for_status()
        return r.json()

    def parse_encrypted(self, url: str) -> dict:
        priv_pem, pub_pem = _gen_client_keypair_1024()
        enc_body = _encrypt_request({"url": url}, SERVER_PUBLIC_PEM, pub_pem)

        r = self._post("/api.parser/parse", enc_body, timeout=60)
        if r.status_code != 200:
            raise SnapWCError(f"parse HTTP {r.status_code}: {r.text[:300]}")

        data = r.json()

        payload = data
        if isinstance(data.get("data"), dict) and "encrypted_key" in data["data"]:
            payload = data["data"]
        if "encrypted_key" not in payload or "encrypted_data" not in payload:
            raise SnapWCError(f"unexpected parse response: {str(data)[:300]}")

        return _decrypt_response(payload, priv_pem)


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
    if isinstance(d, dict):
        if _truthy(d.get("status")) or _truthy(d.get("required")):
            return True
    return False


def _extract_captcha(gen: dict) -> Tuple[Optional[str], Optional[str]]:
    if not isinstance(gen, dict):
        return None, None
    d = gen.get("data") if isinstance(gen.get("data"), dict) else gen

    image = (
        d.get("image")
        or d.get("captcha_image")
        or d.get("img")
        or gen.get("captcha_image")
    )
    token = (
        d.get("token")
        or d.get("captcha_token")
        or gen.get("captcha_token")
        or d.get("key")
    )
    if image and not str(image).startswith("data:"):
        image = f"data:image/jpeg;base64,{image}"
    return image, (str(token) if token else None)


def _unwrap_result(obj: dict) -> dict:
    if not isinstance(obj, dict):
        return {}
    if isinstance(obj.get("data"), dict) and (
        "videos" in obj["data"]
        or "title" in obj["data"]
        or "muxed" in obj["data"]
        or "audios" in obj["data"]
    ):
        return obj["data"]
    return obj


def _num(x) -> int:
    try:
        return int(float(str(x).split()[0]))
    except Exception:
        return 0


def _sort_items(items: Optional[list]) -> list:
    if not items:
        return []
    return sorted(
        items,
        key=lambda x: (
            1 if _num(x.get("size")) == 0 else 0,
            -_num(x.get("size")),
        ),
    )


def normalize_result(raw: dict) -> dict:
    raw = _unwrap_result(raw or {})
    out = {
        "title": raw.get("title"),
        "cover": raw.get("cover"),
        "videos": _sort_items(raw.get("videos")),
        "audios": _sort_items(raw.get("audios")),
        "muxed": _sort_items(raw.get("muxed")),
        "images": raw.get("images") or [],
        "subtitles": raw.get("subtitles") or [],
    }
    if out["videos"]:
        out["best_video"] = out["videos"][0].get("url")
    if out["audios"]:
        out["best_audio"] = out["audios"][0].get("url")
    if out["muxed"]:
        out["best_muxed"] = out["muxed"][0].get("url")
    return out


# ─────────────────────────────────────────────────────────
#  routes
# ─────────────────────────────────────────────────────────
@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "service": "SnapWC Downloader API",
        "status": "ok",
        "endpoints": [
            "POST /api/download        body: {url, [session_token, captcha_token, captcha_code]}",
            "GET  /api/download?url=<video-url>",
        ],
        "captcha_session_ttl": SESSION_TTL,
    })


@app.route("/api/download", methods=["POST", "GET"])
def api_download():
    if request.method == "GET":
        body = {"url": request.args.get("url", "")}
    else:
        body = request.get_json(silent=True) or {}

    url = (body.get("url") or "").strip()
    if not url:
        return jsonify({"success": False, "error": "url required"}), 400

    session_token = body.get("session_token")
    captcha_token = body.get("captcha_token")
    captcha_code = body.get("captcha_code")

    # ─── continue captcha flow ───
    if session_token:
        state = _decode_state(session_token)
        if not state:
            return jsonify({
                "success": False,
                "captcha_required": True,
                "error": "session expired — start again",
            }), 400

        client = SnapWCClient(cookies=state.get("cookies"))
        url = state.get("url") or url
        cap_token = captcha_token or state.get("captcha_token")

        if not captcha_code:
            return jsonify({
                "success": False,
                "captcha_required": True,
                "session_token": session_token,
                "captcha_token": cap_token,
                "error": "captcha_code required",
            }), 400

        try:
            vres = client.captcha_verify(cap_token, captcha_code, url)
            if isinstance(vres, dict) and vres.get("status") is False:
                return jsonify({
                    "success": False,
                    "captcha_required": True,
                    "session_token": _encode_state(client.cookies_list(), url, cap_token),
                    "captcha_token": cap_token,
                    "error": "invalid captcha",
                }), 400
        except Exception as ve:
            return jsonify({
                "success": False,
                "captcha_required": True,
                "session_token": _encode_state(client.cookies_list(), url, cap_token),
                "captcha_token": cap_token,
                "error": f"captcha verify failed: {ve}",
            }), 502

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

    if _captcha_required(req):
        try:
            gen = client.captcha_generate()
        except Exception as e:
            return jsonify({"success": False, "error": f"captcha generate failed: {e}"}), 502

        image, token = _extract_captcha(gen)
        if not image or not token:
            return jsonify({
                "success": False,
                "error": "captcha response malformed",
                "raw": str(gen)[:300],
            }), 502

        state_token = _encode_state(client.cookies_list(), url, token)
        return jsonify({
            "success": False,
            "captcha_required": True,
            "session_token": state_token,
            "captcha_token": token,
            "captcha_image": image,
            "hint": "Send session_token + captcha_token + captcha_code back to /api/download.",
        })

    # no captcha → parse directly
    try:
        raw = client.parse_encrypted(url)
        return jsonify({"success": True, **normalize_result(raw)})
    except SnapWCError as e:
        return jsonify({"success": False, "error": str(e)}), 502
    except Exception as e:
        return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.errorhandler(404)
def nf(_):
    return jsonify({"success": False, "error": "endpoint_not_found"}), 404


@app.errorhandler(500)
def se(_):
    return jsonify({"success": False, "error": "internal_server_error"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=True)
