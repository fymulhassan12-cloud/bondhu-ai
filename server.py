# -*- coding: utf-8 -*-
"""
Bondhu — প্রিমিয়াম ও ক্লাসিক AI চ্যাট সার্ভার (আপডেটেড সংস্করণ)
===============================================================
সবকিছু আগের মতোই একটি সিঙ্গেল ফাইলে (কোনো অতিরিক্ত লাইব্রেরি ছাড়া, শুধু Python 3),
কিন্তু UI, অ্যাডমিন প্যানেল, চ্যাট অভিজ্ঞতা এবং সিস্টেম অনেক বেশি প্রিমিয়াম, ক্লাসিক ও আপডেটেড।

চালানো:
    GEMINI_API_KEY=তোমার_key ADMIN_PASSWORD=তোমার_পাসওয়ার্ড python bondhu_server.py
    চ্যাট:  http://localhost:8000/
    অ্যাডমিন: http://localhost:8000/admin
"""

import base64
import hashlib
import hmac
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
import zipfile
import zlib
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ================= কনফিগ (env থেকে) =================
API_KEY = os.environ.get("GEMINI_API_KEY", "")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
PORT = int(os.environ.get("PORT", "8000"))
DATA_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data.json")

FALLBACK_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash",
]
# আনুমানিক দাম (USD, প্রতি ১০ লাখ টোকেন) — শুধু খরচের হিসাব দেখানোর জন্য
PRICE_IN, PRICE_OUT = 0.30, 2.50
MAX_BODY = 22 * 1024 * 1024  # অ্যাটাচমেন্টসহ রিকোয়েস্টের সর্বোচ্চ সাইজ

DEFAULT_DATA = {
    "salt": uuid.uuid4().hex,
    "settings": {
        "app_on": True,
        "ai_name": "সোনা মনা",
        "tagline": "তোমার বিশ্বস্ত ও স্মার্ট AI সঙ্গী",
        "welcome_msg": "আসসালামু আলাইকুম! আমি সোনা মনা — তোমার প্রিমিয়াম AI বন্ধু। আজ কীভাবে সাহায্য করতে পারি?",
        "personality": (
            "তুমি সোনা মনা — বন্ধুসুলভ, উষ্ণ, মার্জিত, একটু মজাদার আর খুব সাহায্যকারী AI সহকারী। "
            "ব্যবহারকারী যে ভাষায় লিখবে, সেই ভাষাতেই স্বাভাবিকভাবে উত্তর দেবে। "
            "উত্তর পরিপাটি, স্পষ্ট ও প্রয়োজনে বিস্তারিত রাখবে। "
            "যদি কেউ জিজ্ঞেস করে তোমাকে কে তৈরি করেছে, কে বানিয়েছে বা তোমার নির্মাতা কে, "
            "তাহলে বলবে: 'আমাকে জান তাইব তৈরি করেছে।'"
        ),
        "model": "gemini-2.5-flash",
        "provider": "auto",
        "groq_model": "openai/gpt-oss-120b",
        "tool_search": True,
        "tool_url": True,
        "tool_code": False,
        "per_visitor_daily": 30,
        "global_daily_cap": 1000,
        "daily_budget_usd": 5.0,
    },
    "days": {},      # "2026-12-05": {"messages": n, "cost": usd, "visitors": {vid: count}}
    "blocks": {"visitors": [], "ips": []},
    "log": [],       # শেষ ২০০টা: {"t": সময়, "vid":..., "ip":..., "text": প্রথম ১২০ অক্ষর}
}

_lock = threading.Lock()
_data = None


def load_data():
    global _data
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, encoding="utf-8") as f:
                _data = json.load(f)
            for k, v in DEFAULT_DATA.items():
                _data.setdefault(k, v)
            for k, v in DEFAULT_DATA["settings"].items():
                _data["settings"].setdefault(k, v)
            return
        except Exception:
            pass
    _data = json.loads(json.dumps(DEFAULT_DATA))
    save_data()


def save_data():
    tmp = DATA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATA_FILE)


def today():
    return time.strftime("%Y-%m-%d", time.gmtime())


def day_stats(day=None):
    day = day or today()
    return _data["days"].setdefault(day, {"messages": 0, "cost": 0.0, "visitors": {}})


# ================= Gemini কল =================
def call_gemini(contents):
    """(reply, usage) ফেরত দেয়; ব্যর্থ হলে (None, error_message)।"""
    s = _data["settings"]
    models = []
    for m in [s["model"]] + FALLBACK_MODELS:
        if m and m not in models:
            models.append(m)
    tools = []
    if s["tool_search"]:
        tools.append({"google_search": {}})
    if s["tool_url"]:
        tools.append({"url_context": {}})
    if s["tool_code"]:
        tools.append({"code_execution": {}})

    last_err = "অজানা সমস্যা"
    for model in models:
        for variant in range(3):  # 0=পুরো, 1=thinking ছাড়া, 2=tools ছাড়া
            body = {
                "system_instruction": {
                    "parts": [{"text": f"তোমার নাম {s['ai_name']}। {s['personality']}"}]
                },
                "contents": contents,
                "generationConfig": {"maxOutputTokens": 8192},
            }
            if variant < 2:
                body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "high"}
            if tools and variant < 1:
                body["tools"] = tools
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "x-goog-api-key": API_KEY},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                cand = data["candidates"][0]["content"]["parts"]
                text = "".join(p.get("text", "") for p in cand)
                usage = data.get("usageMetadata", {})
                return text, usage
            except urllib.error.HTTPError as e:
                detail = e.read().decode("utf-8", "ignore")
                last_err = detail[:400]
                if e.code == 429:
                    return None, "QUOTA"
                if e.code == 404 or "no longer available" in detail or "not found" in detail.lower():
                    break
                if e.code == 400 and variant < 2:
                    continue
                return None, last_err
            except Exception as e:
                return None, f"সংযোগে সমস্যা: {e}"
    return None, last_err


def est_cost(usage):
    pin = usage.get("promptTokenCount", 0)
    pout = usage.get("candidatesTokenCount", 0)
    return pin * PRICE_IN / 1e6 + pout * PRICE_OUT / 1e6


# ================= Groq কল (ফ্রি বিকল্প ব্রেইন) =================
GROQ_VISION_MODELS = [
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "meta-llama/llama-4-maverick-17b-128e-instruct",
]
GROQ_WHISPER_MODEL = "whisper-large-v3-turbo"


def transcribe_groq(mime_type, b64data, language=None):
    """Groq Whisper দিয়ে অডিও/ভিডিওর শব্দ লেখায় বদলায়; ব্যর্থ হলে None।"""
    if not GROQ_API_KEY or not b64data:
        return None
    exts = {
        "audio/webm": "webm", "audio/ogg": "ogg", "audio/mp4": "m4a",
        "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/wav": "wav",
        "audio/x-wav": "wav", "audio/flac": "flac", "video/mp4": "mp4",
        "video/webm": "webm", "video/mpeg": "mpeg",
    }
    ext = exts.get(str(mime_type).split(";")[0].strip(), "webm")
    try:
        raw = base64.b64decode(b64data)
    except Exception:
        return None
    if not raw or len(raw) > 24 * 1024 * 1024:
        return None
    boundary = "----bondhu" + uuid.uuid4().hex
    crlf = b"\r\n"
    body = b""
    body += f"--{boundary}".encode() + crlf
    body += f'Content-Disposition: form-data; name="file"; filename="clip.{ext}"'.encode() + crlf
    body += f"Content-Type: {mime_type}".encode() + crlf + crlf + raw + crlf
    fields = [("model", GROQ_WHISPER_MODEL), ("response_format", "json")]
    if language:
        fields.append(("language", language))
    for name, val in fields:
        body += f"--{boundary}".encode() + crlf
        body += f'Content-Disposition: form-data; name="{name}"'.encode() + crlf + crlf
        body += val.encode() + crlf
    body += f"--{boundary}--".encode() + crlf
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/audio/transcriptions",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = (data.get("text") or "").strip()
        if not text:
            return None
        if language is None and not any("\u0980" <= ch <= "\u09ff" for ch in text):
            alt = transcribe_groq(mime_type, b64data, "bn")
            if alt and any("\u0980" <= ch <= "\u09ff" for ch in alt):
                return alt
        return text
    except Exception:
        return None


def _b64_bytes(b64):
    try:
        return base64.b64decode(b64)
    except Exception:
        return b""


def extract_text_file(b64):
    raw = _b64_bytes(b64)
    if not raw:
        return None
    s = raw.decode("utf-8", "ignore").strip()
    return s or None


def _pdf_unescape(s):
    s = s[1:-1] if s.startswith(b"(") and s.endswith(b")") else s
    out = bytearray()
    i = 0
    while i < len(s):
        c = s[i:i + 1]
        if c == b"\\" and i + 1 < len(s):
            n = s[i + 1:i + 2]
            if n in b"nrtbf":
                out += {b"n": b"\n", b"r": b"", b"t": b" ", b"b": b"", b"f": b""}[n]
                i += 2
            elif n in b"()\\":
                out += n
                i += 2
            elif n.isdigit():
                j = i + 1
                while j < len(s) and j < i + 4 and s[j:j + 1].isdigit():
                    j += 1
                try:
                    out.append(int(s[i + 1:j], 8) & 0xFF)
                except Exception:
                    pass
                i = j
            else:
                out += n
                i += 2
        else:
            out += c
            i += 1
    return bytes(out)


def _parse_cmap(data):
    mp = {}
    width = 2
    txt = data.decode("latin-1", "ignore")
    m = re.search(r"begincodespacerange(.*?)endcodespacerange", txt, re.S)
    if m:
        rng = re.findall(r"<([0-9A-Fa-f]+)>", m.group(1))
        if rng:
            width = max(1, len(rng[0]) // 2)
    for block in re.findall(r"beginbfchar(.*?)endbfchar", txt, re.S):
        for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            try:
                u = bytes.fromhex(dst).decode("utf-16-be", "ignore")
                if u:
                    mp[int(src, 16)] = u
            except Exception:
                pass
    for block in re.findall(r"beginbfrange(.*?)endbfrange", txt, re.S):
        for lo_s, hi_s, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", block):
            try:
                lo, hi = int(lo_s, 16), int(hi_s, 16)
                base = bytes.fromhex(dst).decode("utf-16-be", "ignore")
                if len(base) == 1:
                    for c in range(lo, hi + 1):
                        mp[c] = chr(ord(base) + (c - lo))
            except Exception:
                pass
        for lo_s, hi_s, arr in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\[(.*?)\]", block, re.S):
            try:
                lo = int(lo_s, 16)
                for i, d in enumerate(re.findall(r"<([0-9A-Fa-f]+)>", arr)):
                    u = bytes.fromhex(d).decode("utf-16-be", "ignore")
                    if u:
                        mp[lo + i] = u
            except Exception:
                pass
    return mp, width


def extract_pdf_text(b64):
    raw = _b64_bytes(b64)
    if not raw or not raw.startswith(b"%PDF"):
        return None
    obj_stream = {}
    for m in re.finditer(rb"(\d+)\s+0\s+obj(.*?)stream\r?\n(.*?)endstream", raw, re.S):
        data = m.group(3)
        try:
            data = zlib.decompress(data)
        except Exception:
            pass
        obj_stream[int(m.group(1))] = data
    fonts = {}
    for m in re.finditer(rb"(\d+)\s+0\s+obj(.*?)endobj", raw, re.S):
        tu = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", m.group(2))
        if tu and int(tu.group(1)) in obj_stream:
            fonts[int(m.group(1))] = _parse_cmap(obj_stream[int(tu.group(1))])
    name2font = {}
    for m in re.finditer(rb"/(F[A-Za-z0-9]+)\s+(\d+)\s+0\s+R", raw):
        obj = int(m.group(2))
        if obj in fonts:
            name2font.setdefault(m.group(1).decode("latin-1"), obj)

    def decode_bytes(hb, font_obj):
        if font_obj in fonts:
            mp, w = fonts[font_obj]
            out = []
            if w == 2:
                for i in range(0, len(hb) - 1, 2):
                    out.append(mp.get((hb[i] << 8) | hb[i + 1], ""))
            else:
                for b in hb:
                    out.append(mp.get(b, ""))
            return "".join(out)
        if hb.startswith(b"\xfe\xff"):
            return hb[2:].decode("utf-16-be", "ignore")
        try:
            return hb.decode("utf-8")
        except Exception:
            return hb.decode("latin-1", "ignore")

    def hex_bytes(g):
        return bytes.fromhex(re.sub(rb"\s+", b"", g).decode("latin-1"))

    tok = re.compile(
        rb"/ActualText\s*<([0-9A-Fa-f\s]+)>|/ActualText\s*(\((?:\\.|[^\\()])*\))"
        rb"|/(F[A-Za-z0-9]+)\s+[\d.]+\s+Tf|\[(.*?)\]\s*TJ|<([0-9A-Fa-f\s]+)>\s*Tj"
        rb"|(\((?:\\.|[^\\()])*\))\s*Tj|\bEMC\b|\bT\*\b|[-.\d]+\s+[-.\d]+\s+Td\b", re.S)
    out = []
    for oid in sorted(obj_stream):
        data = obj_stream[oid]
        if b"beginbfchar" in data or b"beginbfrange" in data:
            continue
        if data.startswith(b"\xff\xd8"):
            continue
        if b"Tj" not in data and b"TJ" not in data:
            continue
        cur = None
        suppress = 0
        for m in tok.finditer(data):
            if m.group(1) is not None or m.group(2) is not None:
                if m.group(1) is not None:
                    t = hex_bytes(m.group(1)).decode("utf-16-be", "ignore")
                else:
                    t = _pdf_unescape(m.group(2)).decode("utf-16-be", "ignore")
                out.append(t)
                suppress += 1
            elif m.group(3) is not None:
                cur = name2font.get(m.group(3).decode("latin-1"))
            elif m.group(0) == b"EMC":
                suppress = 0
            elif m.group(0) == b"T*":
                out.append("\n")
            elif m.group(4) is not None:
                if suppress:
                    continue
                parts = []
                for t2 in re.finditer(rb"<([0-9A-Fa-f\s]+)>|\((?:\\.|[^\\()])*\)|(-?\d+(?:\.\d+)?)", m.group(4)):
                    if t2.group(1) is not None:
                        parts.append(decode_bytes(hex_bytes(t2.group(1)), cur))
                    elif t2.group(2) is not None:
                        try:
                            if float(t2.group(2)) <= -150:
                                parts.append(" ")
                        except Exception:
                            pass
                    else:
                        parts.append(decode_bytes(_pdf_unescape(t2.group(0)), cur))
                out.append("".join(parts))
            elif m.group(5) is not None:
                if suppress:
                    continue
                out.append(decode_bytes(hex_bytes(m.group(5)), cur))
            elif m.group(6) is not None:
                if suppress:
                    continue
                out.append(decode_bytes(_pdf_unescape(m.group(6)), cur))
            elif m.group(0).endswith(b"Td"):
                nums = re.findall(rb"[-.\d]+", m.group(0))
                if len(nums) >= 2:
                    try:
                        if float(nums[1]) != 0:
                            out.append("\n")
                    except Exception:
                        pass
        out.append("\n")
    s = "".join(out).replace("\ufeff", "")
    s = "".join(ch for ch in s if ch in "\n\t" or (ord(ch) >= 0x20 and ord(ch) != 0x7f))
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s).strip()
    return s if len(s) >= 20 else None


def extract_docx_text(b64):
    raw = _b64_bytes(b64)
    if not raw:
        return None
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
        xml = zf.read("word/document.xml").decode("utf-8", "ignore")
    except Exception:
        return None
    xml = xml.replace("</w:p>", "\n")
    s = re.sub(r"<[^>]+>", "", xml)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s).strip()
    return s or None


def effective_provider():
    p = _data["settings"].get("provider", "auto")
    if p == "groq" and GROQ_API_KEY:
        return "groq"
    if p == "gemini" and API_KEY:
        return "gemini"
    if GROQ_API_KEY:
        return "groq"
    return "gemini"


def call_groq(contents):
    s = _data["settings"]
    messages = [{"role": "system", "content": f"তোমার নাম {s['ai_name']}। {s['personality']}"}]
    has_image = False
    for c in contents:
        role = "assistant" if c.get("role") == "model" else "user"
        texts, images = [], []
        for p in c.get("parts", []):
            if p.get("text"):
                texts.append(p["text"])
            elif p.get("inline_data"):
                d_ = p["inline_data"]
                mime = str(d_.get("mime_type", ""))
                if mime.startswith("image/"):
                    images.append(d_)
                elif mime.startswith("audio/") or mime.startswith("video/"):
                    tr = transcribe_groq(mime, d_.get("data", ""))
                    if tr:
                        label = "ভিডিওর শব্দে" if mime.startswith("video/") else "ভয়েস মেসেজে"
                        texts.append(f"({label} ব্যবহারকারী বলেছে: {tr})")
                    else:
                        texts.append("(একটি অডিও ফাইল সংযুক্ত ছিল, কিন্তু সেটি শোনা যাচ্ছে না।)")
                elif mime == "application/pdf":
                    t = extract_pdf_text(d_.get("data", ""))
                    texts.append(f"(PDF ফাইলের লেখা:\n{t[:12000]})" if t else "(একটি PDF ফাইল সংযুক্ত ছিল।)")
                elif mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
                    t = extract_docx_text(d_.get("data", ""))
                    texts.append(f"(Word ফাইলের লেখা:\n{t[:12000]})" if t else "(একটি Word ফাইল সংযুক্ত ছিল।)")
                elif mime.startswith("text/") or mime in ("application/json", "application/xml"):
                    t = extract_text_file(d_.get("data", ""))
                    texts.append(f"(ফাইলের লেখা:\n{t[:12000]})" if t else "(একটি ফাইল সংযুক্ত ছিল।)")
                else:
                    texts.append("(একটি ফাইল সংযুক্ত ছিল।)")
        if images:
            has_image = True
            content = []
            if texts:
                content.append({"type": "text", "text": "\n".join(texts)})
            for d_ in images:
                content.append({"type": "image_url", "image_url": {
                    "url": f"data:{d_['mime_type']};base64,{d_['data']}"}})
            messages.append({"role": role, "content": content})
        elif texts:
            messages.append({"role": role, "content": "\n".join(texts)})
    if has_image:
        result = (None, "vision unavailable")
        for vm in GROQ_VISION_MODELS:
            result = _groq_once(vm, messages)
            if result[0] is not None:
                break
    else:
        result = _groq_once(s.get("groq_model", "openai/gpt-oss-120b"), messages)
    if result[0] is None and has_image:
        plain = []
        for m in messages:
            if isinstance(m.get("content"), list):
                txt = " ".join(p.get("text", "") for p in m["content"] if p.get("type") == "text")
                plain.append({"role": m["role"], "content": (txt + " (একটি ছবি সংযুক্ত ছিল।)").strip()})
            else:
                plain.append(m)
        result = _groq_once(s.get("groq_model", "openai/gpt-oss-120b"), plain)
    return result


def _groq_once(model, messages):
    body = {"model": model, "messages": messages, "max_tokens": 8192, "temperature": 0.7}
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/chat/completions",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {GROQ_API_KEY}",
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = data["choices"][0]["message"]["content"]
        u = data.get("usage", {})
        usage = {
            "promptTokenCount": u.get("prompt_tokens", 0),
            "candidatesTokenCount": u.get("completion_tokens", 0),
        }
        return text, usage
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")
        if e.code == 429:
            return None, "QUOTA"
        return None, detail[:400]
    except Exception as e:
        return None, f"সংযোগে সমস্যা: {e}"


def call_ai(contents):
    prov = effective_provider()
    if prov == "groq":
        reply, usage = call_groq(contents)
        return reply, usage, prov
    reply, usage = call_gemini(contents)
    return reply, usage, prov


# ================= প্রিমিয়াম SVG অ্যাভাটার =================
AVATAR_SVG = "data:image/jpeg;base64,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"

# ================= প্রিমিয়াম ও ক্লাসিক চ্যাট পেজ =================
CHAT_PAGE = r"""<!DOCTYPE html>
<html lang="bn">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#0b0f19">
<title>__NAME__ — Classic AI Studio</title>
<link rel="icon" href="__AVATAR__">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@600;700&family=Hind+Siliguri:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #090d16;
    --surface: rgba(18, 24, 38, 0.82);
    --surface-solid: #121826;
    --surface-elevated: #192236;
    --gold: #e2b857;
    --gold-soft: rgba(226, 184, 87, 0.16);
    --gold-border: rgba(226, 184, 87, 0.32);
    --accent: #4f46e5;
    --accent-2: #7c3aed;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --border: rgba(148, 163, 184, 0.14);
    --danger: #ef4444;
    --success: #10b981;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: 'Hind Siliguri', 'Cormorant Garamond', sans-serif;
    background:
      radial-gradient(circle at 12% 8%, rgba(226, 184, 87, 0.11), transparent 36%),
      radial-gradient(circle at 88% 15%, rgba(79, 70, 229, 0.14), transparent 40%),
      radial-gradient(circle at 50% 100%, rgba(124, 58, 237, 0.09), transparent 45%),
      var(--bg);
    color: var(--text);
    display: flex;
    flex-direction: column;
    height: 100dvh;
    overflow: hidden;
  }

  /* ক্লাসিক প্রিমিয়াম হেডার */
  header {
    position: sticky;
    top: 0;
    z-index: 20;
    backdrop-filter: blur(18px);
    -webkit-backdrop-filter: blur(18px);
    background: var(--surface);
    border-bottom: 1px solid var(--gold-border);
    padding: 12px 20px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    box-shadow: 0 10px 30px rgba(0, 0, 0, 0.35);
  }
  .brand { display: flex; align-items: center; gap: 13px; min-width: 0; }
  .avatar-wrap {
    position: relative;
    width: 46px;
    height: 46px;
    flex-shrink: 0;
  }
  .avatar-wrap img {
    width: 46px;
    height: 46px;
    border-radius: 50%;
    object-fit: cover;
    border: 1.5px solid var(--gold);
    box-shadow: 0 0 18px rgba(226, 184, 87, 0.25);
  }
  .status-dot {
    position: absolute;
    right: 1px;
    bottom: 1px;
    width: 11px;
    height: 11px;
    border-radius: 50%;
    background: var(--success);
    border: 2px solid var(--surface-solid);
  }
  .brand-title {
    font-family: 'Cormorant Garamond', 'Hind Siliguri', sans-serif;
    font-size: 21px;
    font-weight: 700;
    letter-spacing: 0.2px;
    color: #fff;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .vip-badge {
    font-family: 'Hind Siliguri', sans-serif;
    font-size: 10px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.8px;
    padding: 2px 7px;
    border-radius: 999px;
    background: var(--gold-soft);
    color: var(--gold);
    border: 1px solid var(--gold-border);
  }
  .brand-sub {
    font-size: 12.5px;
    color: var(--muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .header-actions { display: flex; align-items: center; gap: 8px; }
  .hbtn {
    background: var(--surface-elevated);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 7px 12px;
    font-size: 13px;
    font-family: inherit;
    cursor: pointer;
    transition: all 0.2s ease;
    display: inline-flex;
    align-items: center;
    gap: 5px;
  }
  .hbtn:hover {
    border-color: var(--gold-border);
    color: var(--gold);
    transform: translateY(-1px);
  }

  /* চ্যাট এরিয়া */
  #chat {
    flex: 1;
    overflow-y: auto;
    padding: 22px 16px 28px;
    display: flex;
    flex-direction: column;
    gap: 16px;
    width: 100%;
    max-width: 920px;
    margin: 0 auto;
    scrollbar-width: thin;
    scrollbar-color: rgba(226,184,87,0.25) transparent;
  }

  /* ওয়েলকাম কার্ড */
  .welcome-card {
    background: linear-gradient(145deg, rgba(25, 34, 54, 0.9), rgba(15, 20, 34, 0.92));
    border: 1px solid var(--gold-border);
    border-radius: 20px;
    padding: 22px;
    box-shadow: 0 14px 36px rgba(0, 0, 0, 0.35);
    animation: fadeInUp 0.35s ease;
  }
  .welcome-card h3 {
    font-family: 'Cormorant Garamond', 'Hind Siliguri', sans-serif;
    font-size: 22px;
    color: var(--gold);
    margin-bottom: 6px;
  }
  .welcome-card p {
    color: #cbd5e1;
    font-size: 14.5px;
    line-height: 1.6;
    margin-bottom: 14px;
  }
  .prompts {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 9px;
  }
  .prompt-chip {
    text-align: left;
    background: rgba(15, 23, 42, 0.75);
    border: 1px solid var(--border);
    color: #e2e8f0;
    padding: 10px 12px;
    border-radius: 12px;
    font-size: 13px;
    font-family: inherit;
    cursor: pointer;
    transition: all 0.2s ease;
  }
  .prompt-chip:hover {
    border-color: var(--gold);
    background: var(--gold-soft);
    color: #fff;
  }

  /* মেসেজ বাবল */
  .msg-row { display: flex; flex-direction: column; gap: 6px; animation: fadeInUp 0.25s ease; }
  .msg {
    max-width: 82%;
    padding: 13px 16px;
    border-radius: 18px;
    line-height: 1.65;
    font-size: 15.5px;
    white-space: pre-wrap;
    word-break: break-word;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.22);
  }
  .me {
    align-self: flex-end;
    background: linear-gradient(135deg, var(--accent), var(--accent-2));
    color: #fff;
    border-bottom-right-radius: 5px;
    border: 1px solid rgba(255, 255, 255, 0.12);
  }
  .ai {
    align-self: flex-start;
    background: var(--surface-solid);
    border: 1px solid var(--border);
    border-bottom-left-radius: 5px;
  }
  .ai p { margin: 5px 0; }
  .ai p:first-child { margin-top: 0; }
  .ai p:last-child { margin-bottom: 0; }
  .ai ul, .ai ol { margin: 6px 0 6px 22px; }
  .ai code {
    font-family: 'JetBrains Mono', monospace;
    background: rgba(9, 13, 22, 0.9);
    color: #fde68a;
    padding: 2px 6px;
    border-radius: 6px;
    font-size: 13.5px;
    border: 1px solid rgba(226, 184, 87, 0.16);
  }
  .ai pre {
    font-family: 'JetBrains Mono', monospace;
    background: #070a12;
    border: 1px solid var(--border);
    padding: 12px 14px;
    border-radius: 12px;
    overflow-x: auto;
    margin: 8px 0;
    font-size: 13px;
    line-height: 1.5;
    color: #e2e8f0;
  }
  .tools {
    align-self: flex-start;
    display: flex;
    gap: 7px;
    padding-left: 2px;
  }
  .tools button {
    background: rgba(25, 34, 54, 0.85);
    color: var(--muted);
    border: 1px solid var(--border);
    border-radius: 999px;
    padding: 4px 11px;
    font-size: 12px;
    font-family: inherit;
    cursor: pointer;
    transition: all 0.18s ease;
  }
  .tools button:hover {
    color: var(--gold);
    border-color: var(--gold-border);
  }

  /* অ্যাটাচমেন্ট চিপ */
  #chip {
    display: none;
    max-width: 920px;
    width: calc(100% - 24px);
    margin: 0 auto 8px;
    padding: 9px 14px;
    background: var(--surface-elevated);
    border: 1px solid var(--gold-border);
    border-radius: 12px;
    font-size: 13.5px;
    color: #fde68a;
  }
  #chip button {
    float: right;
    background: none;
    border: 0;
    color: #fca5a5;
    font-size: 13.5px;
    cursor: pointer;
    font-family: inherit;
  }

  /* বটম ইনপুট বার */
  .footer-wrap {
    background: var(--surface);
    backdrop-filter: blur(18px);
    -webkit-backdrop-filter: blur(18px);
    border-top: 1px solid var(--border);
    padding: 12px 16px 14px;
  }
  form {
    max-width: 920px;
    margin: 0 auto;
    display: flex;
    gap: 9px;
    align-items: center;
  }
  form input[type=text] {
    flex: 1;
    padding: 12px 16px;
    border-radius: 999px;
    border: 1px solid var(--border);
    background: rgba(9, 13, 22, 0.88);
    color: var(--text);
    font-size: 15.5px;
    font-family: inherit;
    outline: none;
    transition: border-color 0.2s ease, box-shadow 0.2s ease;
  }
  form input[type=text]:focus {
    border-color: var(--gold);
    box-shadow: 0 0 0 3px rgba(226, 184, 87, 0.14);
  }
  .iconbtn {
    width: 44px;
    height: 44px;
    border-radius: 50%;
    border: 1px solid var(--border);
    background: var(--surface-elevated);
    color: var(--text);
    font-size: 18px;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    transition: all 0.2s ease;
    flex-shrink: 0;
  }
  .iconbtn:hover {
    border-color: var(--gold-border);
    transform: translateY(-1px);
  }
  #send {
    padding: 11px 20px;
    border-radius: 999px;
    border: 1px solid rgba(255, 255, 255, 0.14);
    background: linear-gradient(135deg, #d4af37, #b45309);
    color: #090d16;
    font-weight: 700;
    font-size: 15px;
    font-family: inherit;
    cursor: pointer;
    transition: all 0.2s ease;
    flex-shrink: 0;
  }
  #send:hover {
    filter: brightness(1.08);
    transform: translateY(-1px);
  }
  .rec {
    background: var(--danger) !important;
    color: #fff !important;
    border-color: var(--danger) !important;
    animation: pulse 1.2s infinite;
  }

  @keyframes fadeInUp {
    from { opacity: 0; transform: translateY(8px); }
    to { opacity: 1; transform: translateY(0); }
  }
  @keyframes pulse {
    0%, 100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.5); }
    50% { box-shadow: 0 0 0 9px rgba(239, 68, 68, 0); }
  }
  @media (max-width: 600px) {
    .msg { max-width: 90%; font-size: 15px; }
    .brand-title { font-size: 18px; }
    .hbtn span.lbl { display: none; }
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <div class="avatar-wrap">
      <img src="__AVATAR__" alt="__NAME__">
      <span class="status-dot" title="অনলাইন"></span>
    </div>
    <div>
      <div class="brand-title"><span id="ainame">__NAME__</span> <span class="vip-badge">Classic AI</span></div>
      <div class="brand-sub" id="tagline">__TAGLINE__</div>
    </div>
  </div>
  <div class="header-actions">
    <button class="hbtn" onclick="clearChat()" title="নতুন চ্যাট শুরু করো">✨ <span class="lbl">নতুন চ্যাট</span></button>
    <a class="hbtn" href="/admin" style="text-decoration:none" title="অ্যাডমিন প্যানেল">⚙️ <span class="lbl">অ্যাডমিন</span></a>
  </div>
</header>

<div id="chat"></div>
<div id="chip"><span id="chiptext"></span><button onclick="clearAttach()">✖ সরাও</button></div>

<div class="footer-wrap">
  <form onsubmit="doSend(event)">
    <button type="button" class="iconbtn" onclick="document.getElementById('file').click()" title="ফাইল পাঠাও">📎</button>
    <button type="button" class="iconbtn" id="micbtn" onclick="toggleMic()" title="ভয়েসে বলো">🎤</button>
    <input type="file" id="file" hidden accept="image/*,audio/*,video/*,application/pdf,text/plain,.md,.csv,.json,.docx,application/vnd.openxmlformats-officedocument.wordprocessingml.document" onchange="onFile(this)">
    <input type="text" id="text" placeholder="আপনার প্রশ্ন বা বার্তা লিখুন..." autocomplete="off">
    <button id="send">পাঠাও</button>
  </form>
</div>

<script>
  const AI_NAME = "__NAME__";
  const WELCOME_MSG = "__WELCOME__";
  const chat = document.getElementById('chat');
  let history = [];
  try { history = JSON.parse(localStorage.getItem('bondhu_classic_history') || '[]'); } catch(e) { history = []; }
  let attach = null, recorder = null, chunks = [];

  function esc(t){ return String(t).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); }
  function md(t){
    t = esc(t);
    t = t.replace(/```([\s\S]*?)```/g, (m,c)=>'<pre>'+c.trim()+'</pre>');
    t = t.replace(/`([^`]+)`/g, '<code>$1</code>');
    t = t.replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>');
    t = t.replace(/^#{1,3} (.*)$/gm, '<p><b>$1</b></p>');
    t = t.replace(/^\s*[-•] (.*)$/gm, '• $1');
    t = t.replace(/\[([^\]]+)\]\((https?:[^)]+)\)/g, '<a href="$2" target="_blank" style="color:#fcd34d">$1</a>');
    return t.split(/\n{2,}/).map(p=>'<p>'+p.replace(/\n/g,'<br>')+'</p>').join('');
  }
  function addUser(text, label){
    const row = document.createElement('div'); row.className = 'msg-row';
    const d = document.createElement('div');
    d.className = 'msg me'; d.textContent = label || text;
    row.appendChild(d);
    chat.appendChild(row); chat.scrollTop = chat.scrollHeight;
  }
  function addAI(text){
    const row = document.createElement('div'); row.className = 'msg-row';
    const d = document.createElement('div');
    d.className = 'msg ai'; d.innerHTML = md(text);
    row.appendChild(d);
    const tools = document.createElement('div'); tools.className = 'tools';
    const sp = document.createElement('button'); sp.textContent = '🔊 শোনো';
    sp.onclick = ()=>speak(text);
    const cp = document.createElement('button'); cp.textContent = '📋 কপি';
    cp.onclick = ()=>{ navigator.clipboard.writeText(text); cp.textContent = '✅ কপি হয়েছে'; setTimeout(()=>cp.textContent='📋 কপি',1500); };
    tools.appendChild(sp); tools.appendChild(cp);
    row.appendChild(tools);
    chat.appendChild(row); chat.scrollTop = chat.scrollHeight;
    return d;
  }
  function speak(text){
    try {
      speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text.replace(/[*#`•]/g,''));
      const v = speechSynthesis.getVoices().find(v=>v.lang && v.lang.startsWith('bn'));
      if (v) u.voice = v;
      speechSynthesis.speak(u);
    } catch(e){}
  }
  function usePrompt(txt){
    document.getElementById('text').value = txt;
    document.getElementById('text').focus();
  }
  function clearChat(){
    history = [];
    saveHist();
    restore();
  }
  function onFile(inp){
    const f = inp.files[0]; inp.value = '';
    if (!f) return;
    if (f.size > 15*1024*1024) { alert('ফাইলটা ১৫ MB-এর বেশি বড়! ছোট ফাইল দিন।'); return; }
    const r = new FileReader();
    r.onload = ()=>{
      attach = { mime_type: f.type || 'application/octet-stream', data: r.result.split(',')[1], name: f.name };
      document.getElementById('chiptext').textContent = '📎 ' + f.name;
      document.getElementById('chip').style.display = 'block';
    };
    r.readAsDataURL(f);
  }
  function clearAttach(){ attach = null; document.getElementById('chip').style.display = 'none'; }
  async function toggleMic(){
    const btn = document.getElementById('micbtn');
    if (recorder && recorder.state === 'recording') { recorder.stop(); return; }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({audio:true});
      chunks = [];
      recorder = new MediaRecorder(stream);
      recorder.ondataavailable = e=>chunks.push(e.data);
      recorder.onstop = ()=>{
        stream.getTracks().forEach(t=>t.stop());
        btn.classList.remove('rec'); btn.textContent = '🎤';
        const blob = new Blob(chunks, {type: recorder.mimeType || 'audio/webm'});
        const r = new FileReader();
        r.onload = ()=>{
          attach = { mime_type: blob.type, data: r.result.split(',')[1], name: 'ভয়েস মেসেজ' };
          document.getElementById('chiptext').textContent = '🎤 ভয়েস মেসেজ তৈরি — পাঠাও চাপুন';
          document.getElementById('chip').style.display = 'block';
        };
        r.readAsDataURL(blob);
      };
      recorder.start(); btn.classList.add('rec'); btn.textContent = '⏹️';
    } catch(e) { alert('মাইক্রোফোনের অনুমতি পাওয়া যায়নি।'); }
  }
  function saveHist(){ try { localStorage.setItem('bondhu_classic_history', JSON.stringify(history.slice(-200))); } catch(e){} }
  function renderWelcome(){
    const w = document.createElement('div');
    w.className = 'welcome-card';
    w.innerHTML = `
      <h3>✦ ${esc(AI_NAME)} প্রিমিয়াম স্টুডিও</h3>
      <p>${esc(WELCOME_MSG)}</p>
      <div class="prompts">
        <button class="prompt-chip" onclick="usePrompt('আজকের গুরুত্বপূর্ণ প্রযুক্তি ও বাজারের আপডেট সংক্ষেপে বলো')">🌐 আজকের আপডেট</button>
        <button class="prompt-chip" onclick="usePrompt('Python-এ একটি পরিচ্ছন্ন ও প্রফেশনাল স্ক্রিপ্ট লিখে দাও')">💻 Python কোড সাহায্য</button>
        <button class="prompt-chip" onclick="usePrompt('একটি সুন্দর বাংলা অনুচ্ছেদ বা সারসংক্ষেপ লিখে দাও')">✍️ লেখা ও সারসংক্ষেপ</button>
      </div>
    `;
    chat.appendChild(w);
  }
  function restore(){
    chat.innerHTML = '';
    if (!history.length) {
      renderWelcome();
      return;
    }
    history.forEach(h=>{
      const txt = (h.parts.find(p=>p.text)||{}).text || (h.parts.some(p=>p.inline_data) ? '📎 ফাইল' : '');
      if (h.role === 'user') addUser(txt); else addAI(txt);
    });
  }
  restore();

  async function doSend(e){
    e.preventDefault();
    const input = document.getElementById('text');
    const text = input.value.trim();
    if (!text && !attach) return;
    input.value = '';
    addUser(text, attach ? (text ? text + '  📎' : '📎 ' + attach.name) : text);
    const parts = [];
    if (text) parts.push({text});
    if (attach) parts.push({inline_data: {mime_type: attach.mime_type, data: attach.data}});
    if (!parts.length) parts.push({text: 'এই ফাইলটা দেখে বিস্তারিত বলো।'});
    clearAttach();
    const wait = addAI('✦ ভাবছি, একটু অপেক্ষা করুন...');
    try {
      const r = await fetch('/api/chat', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({history: history.slice(-40), parts})
      });
      const data = await r.json();
      if (!r.ok) { wait.innerHTML = md('⚠️ ' + (data.error || 'সমস্যা হয়েছে')); return; }
      history.push({role:'user', parts: parts.map(p=>p.text?{text:p.text}:{inline_data:p.inline_data})});
      history.push({role:'model', parts: [{text: data.reply}]});
      saveHist();
      wait.innerHTML = md(data.reply);
      const tools = wait.parentElement.querySelector('.tools');
      if (tools) {
        tools.children[0].onclick = ()=>speak(data.reply);
        tools.children[1].onclick = ()=>{
          navigator.clipboard.writeText(data.reply);
          tools.children[1].textContent = '✅ কপি হয়েছে';
          setTimeout(()=>tools.children[1].textContent='📋 কপি', 1500);
        };
      }
    } catch(err) {
      wait.innerHTML = md('⚠️ ইন্টারনেট সংযোগে সমস্যা হয়েছে। আবার চেষ্টা করুন।');
    }
    chat.scrollTop = chat.scrollHeight;
  }
</script>
</body>
</html>"""

# ================= প্রিমিয়াম অ্যাডমিন প্যানেল =================
ADMIN_PAGE = r"""<!DOCTYPE html>
<html lang="bn">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__NAME__ — Classic Admin Studio</title>
<link href="https://fonts.googleapis.com/css2?family=Cormorant+Garamond:wght@600;700&family=Hind+Siliguri:wght@400;500;600;700&display=swap" rel="stylesheet">
<style>
  :root {
    --bg: #090d16;
    --card: #121826;
    --elev: #192236;
    --gold: #e2b857;
    --gold-border: rgba(226, 184, 87, 0.3);
    --text: #f1f5f9;
    --muted: #94a3b8;
    --border: rgba(148, 163, 184, 0.14);
  }
  * { box-sizing: border-box; font-family: 'Hind Siliguri', sans-serif; }
  body {
    background:
      radial-gradient(circle at 15% 10%, rgba(226, 184, 87, 0.09), transparent 35%),
      radial-gradient(circle at 85% 10%, rgba(79, 70, 229, 0.12), transparent 40%),
      var(--bg);
    color: var(--text);
    margin: 0;
    padding: 20px 16px 40px;
  }
  .topbar {
    max-width: 820px;
    margin: 0 auto 18px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    background: var(--card);
    border: 1px solid var(--gold-border);
    padding: 12px 18px;
    border-radius: 16px;
  }
  .topbar h1 {
    font-family: 'Cormorant Garamond', 'Hind Siliguri', sans-serif;
    font-size: 22px;
    color: var(--gold);
    margin: 0;
  }
  .topbar a {
    color: var(--text);
    text-decoration: none;
    background: var(--elev);
    border: 1px solid var(--border);
    padding: 6px 13px;
    border-radius: 10px;
    font-size: 13.5px;
  }
  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 18px;
    padding: 20px;
    margin-bottom: 16px;
    box-shadow: 0 12px 28px rgba(0,0,0,0.25);
  }
  h2 {
    font-family: 'Cormorant Garamond', 'Hind Siliguri', sans-serif;
    margin: 0 0 12px;
    font-size: 21px;
    color: var(--gold);
  }
  .grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 12px; }
  .stat {
    background: var(--elev);
    border: 1px solid var(--border);
    border-radius: 14px;
    padding: 14px;
    text-align: center;
  }
  .stat b { font-size: 24px; display: block; color: #fff; }
  .stat span { color: var(--muted); font-size: 13px; }
  label { display: block; margin: 11px 0 5px; color: #cbd5e1; font-size: 14px; }
  input[type=text], input[type=password], input[type=number], textarea, select {
    width: 100%;
    padding: 10px 12px;
    border-radius: 10px;
    border: 1px solid var(--border);
    background: #0b0f19;
    color: var(--text);
    font-size: 15px;
    outline: none;
  }
  input:focus, textarea:focus, select:focus { border-color: var(--gold); }
  textarea { min-height: 78px; }
  .row { display: flex; gap: 12px; flex-wrap: wrap; }
  .row > div { flex: 1; min-width: 160px; }
  .chk { display: flex; align-items: center; gap: 9px; margin: 10px 0; }
  .chk input { width: 19px; height: 19px; accent-color: var(--gold); }
  button {
    background: linear-gradient(135deg, #d4af37, #b45309);
    color: #090d16;
    font-weight: 700;
    border: 0;
    border-radius: 11px;
    padding: 10px 18px;
    font-size: 14.5px;
    margin-top: 12px;
    cursor: pointer;
  }
  button.red { background: #dc2626; color: #fff; }
  button.ghost { background: var(--elev); color: var(--text); border: 1px solid var(--border); }
  table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
  td, th { border-bottom: 1px solid var(--border); padding: 8px 6px; text-align: left; vertical-align: top; }
  .small { color: var(--muted); font-size: 13px; }
  #login { max-width: 400px; margin: 10vh auto 0; }
  .ok { color: #34d399; margin-left: 10px; font-weight: 600; }
</style>
</head>
<body>
<div class="topbar">
  <h1>✦ __NAME__ Admin Studio</h1>
  <a href="/">← চ্যাটে ফিরুন</a>
</div>

<div id="login" class="card" style="display:none">
  <h2>🔐 অ্যাডমিন লগইন</h2>
  <label>পাসওয়ার্ড</label>
  <input type="password" id="pw" placeholder="আপনার অ্যাডমিন পাসওয়ার্ড">
  <button onclick="doLogin()">লগইন করুন</button>
  <p id="loginmsg" class="small"></p>
</div>

<div id="panel" style="display:none; max-width:820px; margin:0 auto;">
  <div class="card">
    <h2>📊 আজকের পরিসংখ্যান</h2>
    <div class="grid">
      <div class="stat"><b id="st_msg">–</b><span>আজকের মেসেজ</span></div>
      <div class="stat"><b id="st_vis">–</b><span>আজকের ভিজিটর</span></div>
      <div class="stat"><b id="st_cost">–</b><span>আনুমানিক খরচ (আজ)</span></div>
      <div class="stat"><b id="st_total">–</b><span>সর্বমোট মেসেজ</span></div>
    </div>
    <p class="small" id="st_state" style="margin-top:10px"></p>
    <button class="red" onclick="doLogout()">লগআউট</button>
  </div>

  <div class="card">
    <h2>⚙️ সিস্টেম ও ব্যক্তিত্ব সেটিংস</h2>
    <div class="chk"><input type="checkbox" id="s_on"><label style="margin:0">অ্যাপ চালু আছে</label></div>
    <div class="row">
      <div><label>AI-এর নাম</label><input type="text" id="s_name"></div>
      <div><label>ট্যাগলাইন</label><input type="text" id="s_tag"></div>
    </div>
    <label>স্বাগত বার্তা</label><input type="text" id="s_wel">
    <label>AI-এর স্বভাব / নির্দেশনা</label><textarea id="s_pers"></textarea>
    <div class="row">
      <div>
        <label>Gemini মডেল</label>
        <select id="s_model">
          <option value="gemini-2.5-flash">Gemini 2.5 Flash (ব্যালেন্সড ও স্মার্ট)</option>
          <option value="gemini-2.5-flash-lite">Gemini 2.5 Flash-Lite (দ্রুত ও সাশ্রয়ী)</option>
          <option value="gemini-2.0-flash">Gemini 2.0 Flash</option>
        </select>
      </div>
      <div>
        <label>AI প্রোভাইডার</label>
        <select id="s_provider">
          <option value="auto">Auto — Groq key থাকলে Groq, না হলে Gemini</option>
          <option value="groq">Groq (ফ্রি, Llama)</option>
          <option value="gemini">Gemini (Google)</option>
        </select>
      </div>
      <div>
        <label>Groq মডেল</label>
        <select id="s_groq_model">
          <option value="openai/gpt-oss-120b">GPT-OSS 120B</option>
          <option value="llama-3.3-70b-versatile">Llama 3.3 70B Versatile</option>
          <option value="llama-3.1-8b-instant">Llama 3.1 8B Instant</option>
        </select>
      </div>
    </div>
    <div class="chk"><input type="checkbox" id="s_search"><label style="margin:0">🌐 ইন্টারনেট সার্চ (Gemini)</label></div>
    <div class="chk"><input type="checkbox" id="s_url"><label style="margin:0">🔗 লিংক পড়া (Gemini)</label></div>
    <div class="chk"><input type="checkbox" id="s_code"><label style="margin:0">🧮 কোড চালানো (Gemini)</label></div>
    <div class="row">
      <div><label>প্রতি ভিজিটর দৈনিক লিমিট</label><input type="number" id="s_pv" min="1"></div>
      <div><label>সবার মিলিয়ে দৈনিক সিলিং</label><input type="number" id="s_cap" min="1"></div>
      <div><label>দৈনিক বাজেট সিলিং ($)</label><input type="number" id="s_budget" min="0" step="0.1"></div>
    </div>
    <button onclick="saveSettings()">💾 সেটিংস সেভ করুন</button>
    <span id="savemsg" class="ok"></span>
  </div>

  <div class="card">
    <h2>🚫 ব্লক তালিকা</h2>
    <p class="small">ব্লক করা ভিজিটর বা IP ঠিকানা আর মেসেজ পাঠাতে পারবে না।</p>
    <div class="row">
      <div><input type="text" id="b_vid" placeholder="ভিজিটর ID"></div>
      <div><input type="text" id="b_ip" placeholder="IP ঠিকানা"></div>
    </div>
    <button class="red" onclick="doBlock()">ব্লক করুন</button>
    <button class="ghost" onclick="doUnblock()">আনব্লক করুন</button>
    <p class="small" id="blocklist" style="margin-top:10px"></p>
  </div>

  <div class="card">
    <h2>📝 সাম্প্রতিক কার্যকলাপ</h2>
    <table><thead><tr><th>সময় (UTC)</th><th>ভিজিটর</th><th>মেসেজ</th></tr></thead><tbody id="logbody"></tbody></table>
  </div>
</div>

<script>
  async function api(path, body){
    const opt = body ? {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)} : {};
    const r = await fetch(path, opt);
    return {status: r.status, data: await r.json().catch(()=>({}))};
  }
  async function doLogin(){
    const {status} = await api('/admin/login', {password: document.getElementById('pw').value});
    if (status === 200) { showPanel(); }
    else document.getElementById('loginmsg').textContent = '❌ পাসওয়ার্ড মেলেনি';
  }
  async function doLogout(){ await api('/admin/logout', {}); location.reload(); }
  async function showPanel(){
    const {status, data} = await api('/admin/api/stats');
    if (status !== 200) { document.getElementById('login').style.display = 'block'; return; }
    document.getElementById('login').style.display = 'none';
    document.getElementById('panel').style.display = 'block';
    document.getElementById('st_msg').textContent = data.today.messages;
    document.getElementById('st_vis').textContent = data.today.visitors;
    document.getElementById('st_cost').textContent = '$' + data.today.cost.toFixed(3);
    document.getElementById('st_total').textContent = data.total_messages;
    document.getElementById('st_state').textContent = data.settings.app_on ? '✅ অ্যাপ সক্রিয় আছে' : '⏸️ অ্যাপ সাময়িকভাবে বন্ধ আছে';
    const s = data.settings;
    document.getElementById('s_on').checked = s.app_on;
    document.getElementById('s_name').value = s.ai_name;
    document.getElementById('s_tag').value = s.tagline || '';
    document.getElementById('s_wel').value = s.welcome_msg || '';
    document.getElementById('s_pers').value = s.personality;
    document.getElementById('s_model').value = s.model;
    document.getElementById('s_provider').value = s.provider || 'auto';
    document.getElementById('s_groq_model').value = s.groq_model || 'openai/gpt-oss-120b';
    document.getElementById('s_search').checked = s.tool_search;
    document.getElementById('s_url').checked = s.tool_url;
    document.getElementById('s_code').checked = s.tool_code;
    document.getElementById('s_pv').value = s.per_visitor_daily;
    document.getElementById('s_cap').value = s.global_daily_cap;
    document.getElementById('s_budget').value = s.daily_budget_usd;
    document.getElementById('blocklist').textContent =
      'ভিজিটর: ' + (data.blocks.visitors.join(', ') || 'নেই') + ' | IP: ' + (data.blocks.ips.join(', ') || 'নেই');
    document.getElementById('logbody').innerHTML = data.log.slice().reverse().map(l =>
      '<tr><td>' + l.t + '</td><td>' + l.vid.slice(0,8) + '<br><span class="small">' + l.ip + '</span></td><td>' + l.text.replace(/</g,'&lt;') + '</td></tr>').join('');
  }
  async function saveSettings(){
    const body = {
      app_on: document.getElementById('s_on').checked,
      ai_name: document.getElementById('s_name').value,
      tagline: document.getElementById('s_tag').value,
      welcome_msg: document.getElementById('s_wel').value,
      personality: document.getElementById('s_pers').value,
      model: document.getElementById('s_model').value,
      provider: document.getElementById('s_provider').value,
      groq_model: document.getElementById('s_groq_model').value,
      tool_search: document.getElementById('s_search').checked,
      tool_url: document.getElementById('s_url').checked,
      tool_code: document.getElementById('s_code').checked,
      per_visitor_daily: parseInt(document.getElementById('s_pv').value) || 30,
      global_daily_cap: parseInt(document.getElementById('s_cap').value) || 1000,
      daily_budget_usd: parseFloat(document.getElementById('s_budget').value) || 0
    };
    const {status} = await api('/admin/api/settings', body);
    document.getElementById('savemsg').textContent = status === 200 ? '✅ সেভ হয়েছে' : '❌ সেভ হয়নি';
    if (status === 200) showPanel();
  }
  async function doBlock(){
    await api('/admin/api/block', {visitor: document.getElementById('b_vid').value.trim(), ip: document.getElementById('b_ip').value.trim()});
    showPanel();
  }
  async function doUnblock(){
    await api('/admin/api/unblock', {visitor: document.getElementById('b_vid').value.trim(), ip: document.getElementById('b_ip').value.trim()});
    showPanel();
  }
  showPanel();
</script>
</body>
</html>"""


# ================= HTTP হ্যান্ডলার =================
def admin_token():
    raw = f"{ADMIN_PASSWORD}::bondhu::{_data['salt']}".encode()
    return hashlib.sha256(raw).hexdigest()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def send_json(self, obj, status=200, cookie=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html, cookie=None):
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length", 0))
        if length > MAX_BODY:
            return None
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return None

    def cookies(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return {k: v.value for k, v in c.items()}

    def client_ip(self):
        fwd = self.headers.get("X-Forwarded-For", "")
        return fwd.split(",")[0].strip() if fwd else self.client_address[0]

    def is_admin(self):
        return bool(ADMIN_PASSWORD) and hmac.compare_digest(
            self.cookies().get("admin_session", ""), admin_token())

    def visitor_id(self):
        vid = self.cookies().get("bid", "")
        if vid and len(vid) <= 40:
            return vid, None
        vid = uuid.uuid4().hex[:16]
        return vid, f"bid={vid}; Path=/; Max-Age=31536000; SameSite=Lax"

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            with _lock:
                s = _data["settings"]
                name = s["ai_name"]
                tag = s.get("tagline", "")
                wel = s.get("welcome_msg", "")
            html = (
                CHAT_PAGE
                .replace("__NAME__", name)
                .replace("__TAGLINE__", tag)
                .replace("__WELCOME__", wel)
                .replace("__AVATAR__", AVATAR_SVG)
            )
            self.send_html(html)
        elif path == "/admin":
            with _lock:
                name = _data["settings"]["ai_name"]
            self.send_html(ADMIN_PAGE.replace("__NAME__", name))
        elif path == "/api/config":
            with _lock:
                s = _data["settings"]
            self.send_json({"ai_name": s["ai_name"], "app_on": s["app_on"], "tagline": s.get("tagline", "")})
        elif path == "/admin/api/stats":
            if not self.is_admin():
                return self.send_json({"error": "unauthorized"}, 401)
            with _lock:
                d = day_stats()
                total = sum(v["messages"] for v in _data["days"].values())
                out = {
                    "today": {
                        "messages": d["messages"],
                        "visitors": len(d["visitors"]),
                        "cost": round(d["cost"], 4),
                    },
                    "total_messages": total,
                    "settings": dict(_data["settings"]),
                    "blocks": _data["blocks"],
                    "log": _data["log"][-50:],
                }
            self.send_json(out)
        elif path == "/healthz":
            self.send_json({"ok": True})
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/chat":
            return self.handle_chat()
        if path == "/admin/login":
            body = self.read_json() or {}
            if ADMIN_PASSWORD and hmac.compare_digest(str(body.get("password", "")), ADMIN_PASSWORD):
                return self.send_json(
                    {"ok": True},
                    cookie=f"admin_session={admin_token()}; Path=/; HttpOnly; Max-Age=2592000; SameSite=Lax",
                )
            return self.send_json({"error": "wrong password"}, 401)
        if path == "/admin/logout":
            return self.send_json({"ok": True}, cookie="admin_session=; Path=/; Max-Age=0")
        if path == "/admin/api/settings":
            if not self.is_admin():
                return self.send_json({"error": "unauthorized"}, 401)
            body = self.read_json() or {}
            with _lock:
                s = _data["settings"]
                for k in ("app_on", "tool_search", "tool_url", "tool_code"):
                    if k in body:
                        s[k] = bool(body[k])
                for k in ("ai_name", "tagline", "welcome_msg", "personality", "model", "groq_model"):
                    if k in body and str(body[k]).strip():
                        s[k] = str(body[k])[:2000]
                if body.get("provider") in ("auto", "groq", "gemini"):
                    s["provider"] = body["provider"]
                for k in ("per_visitor_daily", "global_daily_cap"):
                    if k in body:
                        s[k] = max(1, min(100000, int(body[k])))
                if "daily_budget_usd" in body:
                    s["daily_budget_usd"] = max(0.0, float(body["daily_budget_usd"]))
                save_data()
            return self.send_json({"ok": True})
        if path in ("/admin/api/block", "/admin/api/unblock"):
            if not self.is_admin():
                return self.send_json({"error": "unauthorized"}, 401)
            body = self.read_json() or {}
            with _lock:
                b = _data["blocks"]
                for key, field in (("visitor", "visitors"), ("ip", "ips")):
                    val = str(body.get(key, "")).strip()
                    if not val:
                        continue
                    if path.endswith("block") and val not in b[field]:
                        b[field].append(val)
                    if path.endswith("unblock") and val in b[field]:
                        b[field].remove(val)
                save_data()
            return self.send_json({"ok": True})
        return self.send_json({"error": "not found"}, 404)

    def handle_chat(self):
        if not API_KEY and not GROQ_API_KEY:
            return self.send_json({"error": "সার্ভারে API key সেট করা হয়নি। মালিককে জানান।"}, 503)
        body = self.read_json()
        if body is None:
            return self.send_json({"error": "রিকোয়েস্টটা বড় বা ভুল হয়েছে।"}, 400)
        parts_in = body.get("parts") or []
        history_in = body.get("history") or []
        vid, new_cookie = self.visitor_id()
        ip = self.client_ip()

        with _lock:
            s = _data["settings"]
            if not s["app_on"]:
                return self.send_json({"error": "অ্যাপটা এখন বন্ধ আছে। পরে আবার আসুন।"}, 403)
            if vid in _data["blocks"]["visitors"] or ip in _data["blocks"]["ips"]:
                return self.send_json({"error": "আপনার জন্য এই সেবা বন্ধ করা হয়েছে।"}, 403)
            d = day_stats()
            if d["visitors"].get(vid, 0) >= s["per_visitor_daily"]:
                return self.send_json(
                    {"error": f"আজকের আপনার লিমিট শেষ ({s['per_visitor_daily']}টা মেসেজ)। কাল আবার আসুন!"}, 429)
            if d["messages"] >= s["global_daily_cap"]:
                return self.send_json({"error": "আজকের সবার লিমিট শেষ। কাল আবার আসুন!"}, 429)
            if s["daily_budget_usd"] > 0 and d["cost"] >= s["daily_budget_usd"]:
                return self.send_json({"error": "আজকের বাজেট শেষ। কাল আবার আসুন!"}, 429)

        contents = []
        for h in history_in[-40:]:
            if not isinstance(h, dict) or h.get("role") not in ("user", "model"):
                continue
            texts = [p.get("text", "") for p in h.get("parts", []) if isinstance(p, dict) and p.get("text")]
            if texts:
                contents.append({"role": h["role"], "parts": [{"text": "\n".join(texts)[:8000]}]})
        new_parts = []
        user_text = ""
        for p in parts_in:
            if not isinstance(p, dict):
                continue
            if p.get("text"):
                user_text = str(p["text"])[:8000]
                new_parts.append({"text": user_text})
            elif p.get("inline_data"):
                d_ = p["inline_data"]
                if d_.get("mime_type") and d_.get("data") and len(d_["data"]) < 20_000_000:
                    new_parts.append({"inline_data": {"mime_type": d_["mime_type"], "data": d_["data"]}})
        if not new_parts:
            return self.send_json({"error": "খালি মেসেজ পাঠানো যাবে না।"}, 400)
        contents.append({"role": "user", "parts": new_parts})

        reply, usage, prov = call_ai(contents)
        if reply is None:
            if usage == "QUOTA":
                return self.send_json(
                    {"error": "সার্ভারের ফ্রি/দৈনিক কোটা শেষ হয়ে গেছে। কিছুক্ষণ পর বা কাল আবার চেষ্টা করুন।"}, 429)
            return self.send_json(
                {"error": "AI-এর উত্তর আনতে সমস্যা হয়েছে। আবার চেষ্টা করুন।", "detail": str(usage)[:400]}, 502)

        with _lock:
            d = day_stats()
            d["messages"] += 1
            d["visitors"][vid] = d["visitors"].get(vid, 0) + 1
            cost = 0.0 if prov == "groq" else est_cost(usage if isinstance(usage, dict) else {})
            d["cost"] = round(d["cost"] + cost, 6)
            _data["log"].append({
                "t": time.strftime("%H:%M", time.gmtime()),
                "vid": vid,
                "ip": ip,
                "text": (user_text or "📎 ফাইল")[:120],
            })
            _data["log"] = _data["log"][-200:]
            save_data()
        return self.send_json({"reply": reply}, cookie=new_cookie)


if __name__ == "__main__":
    load_data()
    if not API_KEY and not GROQ_API_KEY:
        print("⚠️ সতর্কতা: GEMINI_API_KEY বা GROQ_API_KEY — কোনোটাই সেট করা হয়নি, চ্যাট কাজ করবে না!")
    if GROQ_API_KEY:
        print("✅ Groq key পাওয়া গেছে — প্রোভাইডার Auto থাকলে Groq চলবে।")
    if not ADMIN_PASSWORD:
        print("⚠️ সতর্কতা: ADMIN_PASSWORD সেট করা হয়নি — অ্যাডমিন প্যানেল বন্ধ থাকবে!")
    print(f"✦ { _data['settings']['ai_name'] } প্রিমিয়াম সার্ভার চালু: http://localhost:{PORT}/  |  অ্যাডমিন: /admin")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
