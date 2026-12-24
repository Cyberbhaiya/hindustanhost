import os
import re
import httpx
from flask import Flask, request, jsonify

app = Flask(__name__)

# ---------------------------------------------------------------------------
# CONFIG
# ---------------------------------------------------------------------------
# Paste your Truecaller installation ID here so the API works even without
# Vercel env vars. Get one locally with:
#     pip install truecallerpy
#     python get_installation_id.py
FALLBACK_INSTALLATION_ID = ""

TRUECALLER_SEARCH_URL = "https://search5-noneu.truecaller.com/v2/search"
TRUECALLER_UA = "Truecaller/13.0.6 (Android;13)"

# Dialing code -> ISO 3166-1 alpha-2. Used when the number starts with "+".
DIAL_CODE_MAP = {
    "1": "US", "7": "RU", "20": "EG", "27": "ZA", "30": "GR", "31": "NL",
    "32": "BE", "33": "FR", "34": "ES", "36": "HU", "39": "IT", "40": "RO",
    "41": "CH", "43": "AT", "44": "GB", "45": "DK", "46": "SE", "47": "NO",
    "48": "PL", "49": "DE", "51": "PE", "52": "MX", "53": "CU", "54": "AR",
    "55": "BR", "56": "CL", "57": "CO", "58": "VE", "60": "MY", "61": "AU",
    "62": "ID", "63": "PH", "64": "NZ", "65": "SG", "66": "TH", "81": "JP",
    "82": "KR", "84": "VN", "86": "CN", "90": "TR", "91": "IN", "92": "PK",
    "93": "AF", "94": "LK", "95": "MM", "98": "IR", "212": "MA", "213": "DZ",
    "216": "TN", "218": "LY", "220": "GM", "221": "SN", "234": "NG",
    "254": "KE", "255": "TZ", "256": "UG", "880": "BD", "886": "TW",
    "960": "MV", "961": "LB", "962": "JO", "963": "SY", "964": "IQ",
    "965": "KW", "966": "SA", "967": "YE", "968": "OM", "971": "AE",
    "972": "IL", "973": "BH", "974": "QA", "977": "NP",
}


# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------
def normalize_number(raw: str):
    """Returns (iso_country, national_number, original). Defaults to IN."""
    raw = raw.strip().replace(" ", "").replace("-", "")
    if raw.startswith("+"):
        digits = raw[1:]
        for length in (3, 2, 1):
            prefix = digits[:length]
            if prefix in DIAL_CODE_MAP:
                return DIAL_CODE_MAP[prefix], digits[length:], raw
        return "IN", digits, raw
    return "IN", raw, raw


def as_list(value):
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def flatten_name(value):
    if isinstance(value, dict):
        parts = [value.get("first"), value.get("last")]
        return " ".join(p for p in parts if p) or None
    return value


def resolve_installation_id():
    """Priority: ?installation_id= -> env var -> hardcoded fallback."""
    return (
        (request.args.get("installation_id") or "").strip()
        or os.getenv("TRUECALLER_INSTALLATION_ID", "").strip()
        or FALLBACK_INSTALLATION_ID.strip()
    )


def extract_result(record: dict, original_number: str):
    phones = as_list(record.get("phones"))
    phone = phones[0] if phones else {}

    addresses = as_list(record.get("addresses"))
    address = addresses[0] if addresses else {}

    internet = as_list(record.get("internetAddresses"))
    email = next(
        (ia.get("id") for ia in internet if ia.get("type") == "email"),
        None,
    )

    name = flatten_name(record.get("name")) or phone.get("name")

    return {
        "number": original_number,
        "e164": phone.get("e164Format"),
        "name": name,
        "carrier": phone.get("carrier"),
        "number_type": phone.get("numberType"),
        "country_code": phone.get("countryCode") or address.get("countryCode"),
        "email": email,
        "address": {
            "street": address.get("street"),
            "city": address.get("city"),
            "state": address.get("state"),
            "zipcode": address.get("zipcode"),
            "country_code": address.get("countryCode"),
            "timezone": address.get("timezone"),
            "latitude": address.get("latitude"),
            "longitude": address.get("longitude"),
        },
        "score": record.get("score"),
        "spam": record.get("spam"),
        "tags": as_list(record.get("tags")),
        "badges": as_list(record.get("badges")),
    }


def call_truecaller(national_number, iso_code, installation_id, use_http2):
    params = {
        "q": national_number,
        "countryCode": iso_code,
        "type": 4,
        "locAddr": "",
        "placement": "SEARCHRESULTS,HISTORY,DETAILS",
        "encoding": "json",
    }
    headers = {
        "Authorization": f"Bearer {installation_id}",
        "User-Agent": TRUECALLER_UA,
        "Accept": "application/json",
    }
    timeout = httpx.Timeout(connect=5.0, read=15.0, write=10.0, pool=5.0)
    with httpx.Client(http2=use_http2, timeout=timeout, follow_redirects=True) as client:
        return client.get(TRUECALLER_SEARCH_URL, params=params, headers=headers)


def fetch_truecaller(national_number, iso_code, installation_id):
    """HTTP/2 first, fall back to HTTP/1.1 on transport error or 426."""
    last_error = None
    try:
        response = call_truecaller(national_number, iso_code, installation_id, use_http2=True)
        if response.status_code != 426:
            return response, None
    except httpx.HTTPError as e:
        last_error = e

    try:
        response = call_truecaller(national_number, iso_code, installation_id, use_http2=False)
        return response, last_error
    except httpx.HTTPError as e:
        return None, e


# ---------------------------------------------------------------------------
# ROUTES
# ---------------------------------------------------------------------------
@app.route('/')
def home():
    return jsonify({
        "message": "Truecaller Number Info API",
        "usage": "/info?number=+919876543210",
        "optional_params": {
            "country": "ISO 2-letter code; auto-detected from + prefix when omitted",
            "installation_id": "Override installation ID for testing (prefer env var in prod)"
        }
    })


@app.route('/health')
def health():
    iid = resolve_installation_id()
    return jsonify({
        "ok": True,
        "installation_id_configured": bool(iid),
        "source": (
            "query" if request.args.get("installation_id")
            else "env" if os.getenv("TRUECALLER_INSTALLATION_ID")
            else "fallback" if FALLBACK_INSTALLATION_ID
            else "none"
        ),
    })


@app.route('/info', methods=['GET'])
def number_info():
    phone_number = request.args.get('number')
    if not phone_number:
        return jsonify({"success": False, "error": "Please provide ?number= parameter"}), 400

    normalized = phone_number.strip().replace(" ", "").replace("-", "")
    if not re.fullmatch(r"\+?\d{6,15}", normalized):
        return jsonify({
            "success": False,
            "error": "Invalid phone number format. Use E.164 (+919876543210) or plain digits."
        }), 400

    installation_id = resolve_installation_id()
    if not installation_id:
        return jsonify({
            "success": False,
            "error": "Truecaller installation ID not configured.",
            "fix": [
                "1) Run: pip install truecallerpy && truecallerpy login",
                "2) Get the ID: python get_installation_id.py",
                "3) Paste it into FALLBACK_INSTALLATION_ID in main.py, or",
                "   set TRUECALLER_INSTALLATION_ID in Vercel env vars and redeploy."
            ]
        }), 500

    iso_code, national_number, original = normalize_number(normalized)

    country_override = request.args.get("country")
    if country_override and re.fullmatch(r"[A-Za-z]{2}", country_override):
        iso_code = country_override.upper()

    if len(national_number) < 6:
        return jsonify({
            "success": False,
            "error": "Could not extract a valid national number."
        }), 400

    response, transport_error = fetch_truecaller(national_number, iso_code, installation_id)

    if response is None:
        return jsonify({
            "success": False,
            "error": f"Truecaller unreachable: {transport_error}"
        }), 502

    if response.status_code in (401, 403):
        return jsonify({
            "success": False,
            "error": "Invalid or expired Truecaller installation ID. Re-login and update it."
        }), 401
    if response.status_code == 429:
        return jsonify({
            "success": False,
            "error": "Truecaller rate limit reached. Try again later."
        }), 429
    if response.status_code != 200:
        return jsonify({
            "success": False,
            "error": f"Truecaller returned HTTP {response.status_code}.",
            "body": response.text[:300]
        }), 502

    try:
        payload = response.json()
    except ValueError:
        return jsonify({
            "success": False,
            "error": "Truecaller returned a non-JSON response."
        }), 502

    records = as_list(payload.get("data"))
    if not records:
        return jsonify({
            "success": False,
            "error": "No Truecaller record found for this number."
        }), 404

    record = records[0]
    if not isinstance(record, dict):
        return jsonify({
            "success": False,
            "error": "Unexpected Truecaller response shape."
        }), 502

    result = extract_result(record, original)
    return jsonify({"success": True, "source": "truecaller", "data": result})


if __name__ == '__main__':
    port = int(os.getenv('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)