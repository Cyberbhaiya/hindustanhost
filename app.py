#!/usr/bin/env python3
"""
Multi-source Video Downloader API — Vercel / Flask.

Sources:
  1) snapwc  — encrypted API + auto-OCR captcha (videos/audios/muxed/images/subtitles)
  2) cobalt  — open-source multi-instance API (no captcha, 20+ platforms)
  3) btch    — no-auth REST API (TikTok, IG, YT, Spotify, X, FB, Threads...)

Default source=auto tries snapwc -> cobalt -> btch until one returns links.
"""

import os
import json
import base64
import time
import zlib
import re
from typing import Optional, Dict, Tuple, List
from urllib.parse import quote

import requests
from flask import Flask, request, jsonify
from flask_cors import CORS

from Crypto.PublicKey import RSA
from Crypto.Cipher import AES, PKCS1_v1_5
from Crypto.Hash import SHA256
from Crypto.Util.Padding import pad, unpad

app = Flask(__name__)
CORS(app)

# ─── SNAPWC CONFIG ───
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

# ─── COBALT CONFIG ───
COBALT_FALLBACK_INSTANCES = [
    "https://bergung-api.hoffnungfuerdiezukunft.net",
    "https://grapefruit.clxxped.lol",
    "https://lime.clxxped.lol",
    "https://apicobalt.girlskissing.top",
    "https://nuko-c.meowing.de",
    "https://api.cobalt.rpkiinval.id",
    "https://cobalt-omega.canine.tools",
    "https://cobalt.tame.gg",
    "https://cobalt.3kh0.net",
    "https://cobalt.cjs.nz",
]
_COBALT_CACHE: Dict[str, object] = {"list": [], "ts": 0}

# ─── BTCH CONFIG ───
BTCH_BASE = os.getenv("BTCH_BASE", "https://btch-downloader-api-green.vercel.app").rstrip("/")
_BTCH_PLATFORMS = {
    "tiktok": ["tiktok.com", "vm.tiktok.com", "vt.tiktok.com"],
    "instagram": ["instagram.com", "instagr.am"],
    "youtube": ["youtube.com", "youtu.be", "m.youtube.com"],
    "spotify": ["spotify.com", "open.spotify.com"],
    "pinterest": ["pinterest.com", "pin.it"],
    "facebook": ["facebook.com", "fb.watch", "fb.com", "m.facebook.com"],
    "twitter": ["twitter.com", "x.com", "t.co"],
    "soundcloud": ["soundcloud.com"],
    "capcut": ["capcut.com"],
    "douyin": ["douyin.com"],
    "snackvideo": ["snackvideo.com"],
    "threads": ["threads.net"],
    "kuaishou": ["kuaishou.com"],
    "xiaohongshu": ["xiaohongshu.com", "xhslink.com"],
    "google-drive": ["drive.google.com"],
    "mediafire": ["mediafire.com"],
}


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
        b64 = image_data_uri.split(",", 1)[1] if image_data_uri.startswith("data:") else image_data_uri
        img_bytes = base64.b64decode(b64)
        result = ocr.classification(img_bytes)
        result = re.sub(r"[^a-zA-Z0-9]", "", str(result)).strip()
        return result or None
    except Exception:
        return None


# ─────────────────────────────────────────────────────────
#  crypto helpers (SnapWC)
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
    encrypted_key = base64.b64encode(PKCS1_v1_5.new(server_pub).encrypt(t.encode("utf-8"))).decode("ascii")
    return {"encrypted_key": encrypted_key, "encrypted_data": encrypted_data, "client_public_key": client_pub_pem}


def _decrypt_response(resp: dict, client_priv_pem: str) -> dict:
    priv = RSA.import_key(client_priv_pem)
    t_bytes = PKCS1_v1_5.new(priv).decrypt(base64.b64decode(resp["encrypted_key"]), None)
    if not t_bytes:
        raise ValueError("RSA decrypt failed")
    key = _sha256_bytes(t_bytes.decode("utf-8"))
    raw = base64.b64decode(resp["encrypted_data"])
    iv, ct = raw[:16], raw[16:]
    padded = AES.new(key, AES.MODE_CBC, iv).decrypt(ct)
    return json.loads(unpad(padded, AES.block_size).decode("utf-8"))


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
        r = requests.get(SITE_ORIGIN + "/", headers={"user-agent": UA, "accept": "text/html,*/*"}, timeout=12)
        if r.status_code != 200:
            return None
        for m in re.finditer(r"(MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA[A-Za-z0-9+/=]{300,})", r.text or ""):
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


def _b64z(raw: bytes) -> str:
    return base64.urlsafe_b64encode(zlib.compress(raw)).decode("ascii").rstrip("=")


def _unb64z(s: str) -> bytes:
    return zlib.decompress(base64.urlsafe_b64decode(s + "=" * (-len(s) % 4)))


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
                    self.session.cookies.set(ck.get("name", ""), ck.get("value", ""),
                                             domain=ck.get("domain") or None, path=ck.get("path") or "/")
                except Exception:
                    pass

    def cookies_list(self) -> list:
        return [{"name": c.name, "value": c.value, "domain": c.domain, "path": c.path} for c in self.session.cookies]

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
            "captcha_token": token, "captcha_code": code, "token": token, "code": code,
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
                if data.get("captcha_required") or (data.get("status") is False and "captcha" in low):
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
#  SnapWC helpers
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
        image = f"data:{_detect_mime(str(image))};base64,{image}"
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


def _try_auto_captcha_parse(client: SnapWCClient, url: str, max_attempts: int = 2):
    last_manual = None
    for _ in range(max_attempts):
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
            continue
        try:
            raw = client.parse_encrypted(url)
            return raw, None, None
        except SnapWCError as e:
            if str(e) == "captcha_required":
                continue
            return None, str(e), last_manual
        except Exception as e:
            return None, f"{type(e).__name__}: {e}", last_manual
    return None, "captcha_failed", last_manual


# ─────────────────────────────────────────────────────────
#  NEW SOURCE 1: COBALT (multi-instance, no captcha)
# ─────────────────────────────────────────────────────────
def _cobalt_instances() -> List[str]:
    now = time.time()
    if _COBALT_CACHE["list"] and now - _COBALT_CACHE["ts"] < 600:
        return list(_COBALT_CACHE["list"])
    instances: List[str] = []
    try:
        r = requests.get("https://cobalt.directory/api/working?type=api",
                         headers={"accept": "application/json", "user-agent": UA}, timeout=10)
        if r.status_code == 200:
            data = r.json()
            items = data if isinstance(data, list) else (data.get("instances") if isinstance(data, dict) else [])
            for item in items or []:
                api = None
                if isinstance(item, str):
                    api = item
                elif isinstance(item, dict):
                    api = item.get("api") or item.get("url")
                if isinstance(api, str) and api.startswith("http"):
                    api = api.rstrip("/")
                    if api not in instances:
                        instances.append(api)
    except Exception:
        pass
    for fb in COBALT_FALLBACK_INSTANCES:
        if fb not in instances:
            instances.append(fb)
    _COBALT_CACHE["list"] = instances
    _COBALT_CACHE["ts"] = now
    return instances


def _cobalt_call_instance(instance: str, url: str) -> Optional[dict]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": UA,
    }
    attempts = [
        (f"{instance}/", {
            "url": url,
            "videoQuality": "max",
            "downloadMode": "auto",
            "audioFormat": "best",
            "filenameStyle": "basic",
        }),
        (f"{instance}/api/json", {
            "url": url,
            "vQuality": "max",
            "aFormat": "best",
            "isAudioOnly": False,
        }),
    ]
    for endpoint, body in attempts:
        try:
            r = requests.post(endpoint, json=body, headers=headers, timeout=25)
        except requests.RequestException:
            continue
        if r.status_code not in (200, 400, 429):
            continue
        try:
            data = r.json()
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        st = data.get("status")
        if st in ("tunnel", "redirect", "stream", "success", "picker"):
            return data
        if st == "error":
            # rate-limit / auth / unsupported — skip this instance
            return {"status": "error", "error": data.get("error") or data.get("text")}
    return None


def _normalize_cobalt(data: dict, url: str) -> Optional[dict]:
    if not isinstance(data, dict) or data.get("status") == "error":
        return None
    status = data.get("status")
    out = {
        "title": data.get("title"),
        "cover": data.get("thumbnail") or data.get("cover"),
        "videos": [], "audios": [], "muxed": [], "images": [], "subtitles": [],
        "source": "cobalt",
    }
    if status in ("tunnel", "redirect", "stream", "success"):
        u = data.get("url") or data.get("audio")
        if u:
            out["muxed"].append({"url": u, "quality": "best", "label": "best"})
    if status == "picker":
        picker = data.get("picker") or []
        if isinstance(picker, list):
            for item in picker:
                if not isinstance(item, dict):
                    continue
                iu = item.get("url")
                if not iu:
                    continue
                t = str(item.get("type") or "").lower()
                it = {
                    "url": iu,
                    "quality": str(item.get("quality") or item.get("label") or ""),
                    "label": str(item.get("label") or item.get("type") or ""),
                    "thumb": item.get("thumb"),
                }
                if t == "video" or "video" in t:
                    out["videos"].append(it)
                elif t == "audio" or "audio" in t:
                    out["audios"].append(it)
                elif t == "image" or "image" in t or "photo" in t:
                    out["images"].append(it)
                else:
                    out["videos"].append(it)
    if not (out["muxed"] or out["videos"] or out["audios"] or out["images"]):
        return None
    out["best_muxed"] = out["muxed"][0]["url"] if out["muxed"] else None
    out["best_video"] = out["videos"][0]["url"] if out["videos"] else None
    out["best_audio"] = out["audios"][0]["url"] if out["audios"] else None
    out["best_image"] = out["images"][0]["url"] if out["images"] else None
    return out


def fetch_cobalt(url: str, max_instances: int = 6) -> Tuple[Optional[dict], Optional[str]]:
    instances = _cobalt_instances()
    last_err = None
    for inst in instances[:max_instances]:
        data = _cobalt_call_instance(inst, url)
        if data is None:
            last_err = f"{inst}: no response"
            continue
        if data.get("status") == "error":
            last_err = f"{inst}: error {str(data.get('error'))[:120]}"
            continue
        norm = _normalize_cobalt(data, url)
        if norm:
            return norm, None
        last_err = f"{inst}: empty result"
    return None, f"cobalt failed: {last_err}"


# ─────────────────────────────────────────────────────────
#  NEW SOURCE 2: BTCH-DOWNLOADER (no-auth REST, 16 platforms)
# ─────────────────────────────────────────────────────────
def _detect_btch_platform(url: str) -> Optional[str]:
    host = re.sub(r"^https?://", "", url.lower()).split("/")[0].split(":")[0]
    for plat, domains in _BTCH_PLATFORMS.items():
        for d in domains:
            if host == d or host.endswith("." + d):
                return plat
    return None


def _deep_collect_media(obj, out: dict, depth: int = 0):
    if depth > 9:
        return
    if isinstance(obj, dict):
        u = (obj.get("url") or obj.get("download_url") or obj.get("downloadUrl")
             or obj.get("link") or obj.get("src"))
        if isinstance(u, str) and u.startswith("http"):
            label = str(obj.get("quality") or obj.get("label") or obj.get("type")
                        or obj.get("format") or obj.get("resolution") or "")
            ext = ""
            m = re.search(r"\.(mp4|webm|m4a|mp3|jpg|jpeg|png|webp)(\?|$)", u.lower())
            if m:
                ext = m.group(1)
            kind_hint = str(obj.get("type") or obj.get("kind") or obj.get("mime") or "").lower()
            item = {
                "url": u,
                "quality": label,
                "label": str(obj.get("label") or label),
                "ext": str(obj.get("ext") or ext or ""),
                "size": obj.get("size") or obj.get("filesize") or "",
                "thumb": obj.get("thumb") or obj.get("thumbnail"),
            }
            if "audio" in kind_hint or ext in ("mp3", "m4a"):
                out["audios"].append(item)
            elif ext in ("jpg", "jpeg", "png", "webp") or "image" in kind_hint:
                out["images"].append(item)
            else:
                out["videos"].append(item)
        for v in obj.values():
            _deep_collect_media(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            _deep_collect_media(v, out, depth + 1)


def _dedupe_items(items: list) -> list:
    seen = set()
    out = []
    for it in items:
        u = it.get("url")
        if u and u not in seen:
            seen.add(u)
            out.append(it)
    return out


def fetch_btch(url: str) -> Tuple[Optional[dict], Optional[str]]:
    platform = _detect_btch_platform(url)
    if not platform:
        return None, "btch: platform not supported"

    endpoint = f"{BTCH_BASE}/api/download/{platform}"
    headers = {"accept": "application/json", "user-agent": UA}
    try:
        r = requests.get(endpoint, params={"url": url}, headers=headers, timeout=25)
    except requests.RequestException as e:
        return None, f"btch: {e}"

    if r.status_code != 200:
        return None, f"btch: HTTP {r.status_code}"

    try:
        data = r.json()
    except Exception:
        return None, "btch: non-JSON"

    out = {"title": None, "cover": None, "videos": [], "audios": [], "muxed": [],
           "images": [], "subtitles": [], "source": "btch"}
    # find title if present at top level
    if isinstance(data, dict):
        out["title"] = data.get("title") or data.get("caption") or data.get("description")
        out["cover"] = data.get("thumbnail") or data.get("cover") or data.get("thumb")
    _deep_collect_media(data, out)

    out["videos"] = _dedupe_items(out["videos"])
    out["audios"] = _dedupe_items(out["audios"])
    out["images"] = _dedupe_items(out["images"])

    if not (out["videos"] or out["audios"] or out["images"]):
        return None, "btch: no media found"

    out["best_video"] = out["videos"][0]["url"] if out["videos"] else None
    out["best_audio"] = out["audios"][0]["url"] if out["audios"] else None
    out["best_muxed"] = out["videos"][0]["url"] if out["videos"] else None
    out["best_image"] = out["images"][0]["url"] if out["images"] else None
    return out, None


# ─────────────────────────────────────────────────────────
#  unified dispatcher
# ─────────────────────────────────────────────────────────
def download_unified(url: str, source: str = "auto") -> Tuple[Optional[dict], Optional[str], Optional[dict]]:
    """
    Returns: (normalized_result, error_string, captcha_manual_dict)
    captcha_manual_dict is set only when source=snapwc and OCR failed (manual solve needed).
    """
    source = (source or "auto").strip().lower()

    if source in ("auto", "snapwc"):
        # SnapWC full flow (visitor init -> captcha check -> auto OCR / manual)
        client = SnapWCClient()
        try:
            client.visitor_init()
        except Exception as e:
            if source == "snapwc":
                return None, f"snapwc: visitor init failed: {e}", None
        else:
            need_captcha = False
            try:
                req = client.captcha_is_required(url)
                need_captcha = _captcha_required(req)
            except Exception:
                need_captcha = False

            if not need_captcha:
                try:
                    raw = client.parse_encrypted(url)
                    res = normalize_result(raw)
                    res["source"] = "snapwc"
                    return res, None, None
                except SnapWCError as e:
                    if str(e) == "captcha_required":
                        need_captcha = True
                    elif source == "snapwc":
                        return None, f"snapwc: {e}", None
                except Exception as e:
                    if source == "snapwc":
                        return None, f"snapwc: {e}", None

            if need_captcha:
                raw, err, manual = _try_auto_captcha_parse(client, url, max_attempts=2)
                if raw is not None:
                    res = normalize_result(raw)
                    res["source"] = "snapwc"
                    res["captcha_auto_solved"] = True
                    return res, None, None
                if manual:
                    image, token = manual
                    manual_payload = {
                        "success": False,
                        "captcha_required": True,
                        "source": "snapwc",
                        "session_token": _encode_state(client.cookies_list(), url, token),
                        "captcha_token": token,
                        "captcha_image": image,
                        "error": err or "ocr_failed",
                        "hint": "SnapWC OCR failed — solve manually and resend url + session_token + captcha_token + captcha_code, OR use ?source=cobalt / auto without snapwc.",
                    }
                    if source == "snapwc":
                        return None, err or "captcha_failed", manual_payload
                    # auto mode: fall through to cobalt instead of forcing captcha
                # if auto, continue below to cobalt

        if source == "snapwc":
            return None, "snapwc: unavailable", None

    if source in ("auto", "cobalt"):
        norm, err = fetch_cobalt(url)
        if norm:
            return norm, None, None
        if source == "cobalt":
            return None, err or "cobalt failed", None

    if source in ("auto", "btch"):
        norm, err = fetch_btch(url)
        if norm:
            return norm, None, None
        if source == "btch":
            return None, err or "btch failed", None

    return None, "all sources failed", None


# ─────────────────────────────────────────────────────────
#  URL extraction (fix for ?si=... truncation)
# ─────────────────────────────────────────────────────────
_KNOWN_SPLIT_PARAMS = (
    "si", "v", "list", "feature", "t", "ab_channel", "pp",
    "index", "start_radio", "playnext", "start", "fbclid", "igsh",
)


def _extract_url_from_get() -> str:
    url = (request.args.get("url") or "").strip()
    if not url:
        return ""
    if "?" in url:
        return url
    raw_qs = request.query_string.decode("utf-8", errors="ignore")
    idx = raw_qs.find("url=")
    if idx < 0:
        return url
    tail = raw_qs[idx + 4:]
    parts = tail.split("&")
    extra = [p for p in parts[1:] if p.split("=", 1)[0] in _KNOWN_SPLIT_PARAMS]
    if extra:
        return url + "?" + "&".join(extra)
    return url


# ─────────────────────────────────────────────────────────
#  routes
# ─────────────────────────────────────────────────────────
@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "service": "Multi-Source Video Downloader API",
        "status": "ok",
        "sources": ["snapwc", "cobalt", "btch"],
        "default": "auto (snapwc -> cobalt -> btch)",
        "supports": ["videos", "audios", "muxed", "images", "subtitles"],
        "ocr_available": _get_ocr() is not None,
        "ocr_error": _OCR_STATE.get("error"),
        "endpoints": [
            "POST /api/download  body: {url, [source: auto|snapwc|cobalt|btch, session_token, captcha_token, captcha_code]}",
            "GET  /api/download?url=<video-url>[&source=auto|cobalt|btch]",
            "GET  /api/sources",
            "GET  /api/captcha-debug?url=<url>",
            "GET  /health",
        ],
        "captcha_session_ttl": SESSION_TTL,
    })


@app.route("/api/sources", methods=["GET"])
def api_sources():
    return jsonify({
        "success": True,
        "sources": {
            "snapwc": {
                "description": "Encrypted API + auto-OCR captcha",
                "supports": ["videos", "audios", "muxed", "images", "subtitles"],
                "captcha": "auto (ddddocr) + manual fallback",
                "ocr_available": _get_ocr() is not None,
            },
            "cobalt": {
                "description": "Open-source multi-instance API (no captcha)",
                "instances_count": len(_cobalt_instances()),
                "supports": ["tunnel/redirect links", "picker (multi-media)"],
            },
            "btch": {
                "description": "No-auth REST wrapper for 16 platforms",
                "platforms": sorted(list(_BTCH_PLATFORMS.keys())),
                "base": BTCH_BASE,
            },
        },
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
        source = (request.args.get("source") or "auto").strip().lower()
        session_token = request.args.get("session_token")
        captcha_token = request.args.get("captcha_token")
        captcha_code = request.args.get("captcha_code")
    else:
        body = request.get_json(silent=True) or {}
        url = (body.get("url") or "").strip()
        source = (body.get("source") or "auto").strip().lower()
        session_token = body.get("session_token")
        captcha_token = body.get("captcha_token")
        captcha_code = body.get("captcha_code")

    if not url:
        return jsonify({"success": False, "error": "url required"}), 400

    # ─── manual captcha continuation (snapwc only) ───
    if session_token:
        state = _decode_state(session_token)
        if not state:
            return jsonify({"success": False, "captcha_required": True, "error": "session expired — start again"}), 400

        client = SnapWCClient(cookies=state.get("cookies"))
        url = state.get("url") or url
        cap_token = captcha_token or state.get("captcha_token")

        if not captcha_code:
            return jsonify({
                "success": False, "captcha_required": True,
                "session_token": session_token, "captcha_token": cap_token,
                "error": "captcha_code required",
            }), 400

        try:
            vres = client.captcha_verify(cap_token, captcha_code, url)
            ok = not (isinstance(vres, dict) and (vres.get("status") is False or vres.get("success") is False))
        except Exception as ve:
            return jsonify({
                "success": False, "captcha_required": True,
                "session_token": _encode_state(client.cookies_list(), url, cap_token),
                "captcha_token": cap_token,
                "error": f"captcha verify failed: {ve}",
            }), 502

        if not ok:
            try:
                gen = client.captcha_generate()
                image, new_token = _extract_captcha(gen)
                return jsonify({
                    "success": False, "captcha_required": True,
                    "session_token": _encode_state(client.cookies_list(), url, new_token),
                    "captcha_token": new_token, "captcha_image": image,
                    "error": "invalid captcha — solve new one",
                }), 400
            except Exception:
                return jsonify({
                    "success": False, "captcha_required": True,
                    "session_token": _encode_state(client.cookies_list(), url, cap_token),
                    "captcha_token": cap_token, "error": "invalid captcha",
                }), 400

        try:
            raw = client.parse_encrypted(url)
            res = normalize_result(raw)
            res["source"] = "snapwc"
            return jsonify({"success": True, **res})
        except SnapWCError as e:
            return jsonify({"success": False, "error": str(e)}), 502
        except Exception as e:
            return jsonify({"success": False, "error": f"{type(e).__name__}: {e}"}), 500

    # ─── unified dispatcher ───
    result, err, manual = download_unified(url, source=source)

    if result is not None:
        return jsonify({"success": True, **result})

    if manual is not None:
        return jsonify(manual), 400

    return jsonify({"success": False, "error": err or "failed", "source": source}), 502


@app.errorhandler(404)
def nf(_):
    return jsonify({"success": False, "error": "endpoint_not_found"}), 404


@app.errorhandler(500)
def se(_):
    return jsonify({"success": False, "error": "internal_server_error"}), 500


app = app

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=True)
