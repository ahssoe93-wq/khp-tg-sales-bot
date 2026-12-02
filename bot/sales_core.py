"""Pure sales logic for the KHP Telegram sales bot — no Telegram API
dependency, so it can be unit-tested on its own.

Ported from ~/workspace/tools/telegram/tg_sales.py (Muse's sales loop):
same rules, same messages, same fraud checks. The bot's handlers call
into this module; the loop's Telethon/dialog code is NOT reused — the
bot is event-driven (one update at a time) instead of polling dialogs.
"""
import calendar
import datetime
import json
import os
import random
import re
import secrets
import string
import subprocess
import unicodedata

from .config import AMOUNT_TO_MONTHS, GB, PLANS

MM = datetime.timezone(datetime.timedelta(hours=6, minutes=30))
HERE = os.path.dirname(os.path.abspath(__file__))
USED_TXNS_PATH = os.path.join(HERE, "..", "data", "used_txns.json")


# ---------------------------------------------------------------- dates
def now_mm():
    return datetime.datetime.now(MM)


def fmt_mm(dt):
    return dt.strftime("%d-%m-%Y %H:%M")


def fmt_time_mm(dt):
    """Myanmar 12-hour time, e.g. 'မနက် ၁၀:၀၀' — never 24-hour."""
    h = dt.hour
    if h < 12:
        part = "မနက်"
        hh = h if h else 12
    elif h < 17:
        part = "နေ့လယ်"
        hh = h - 12 if h > 12 else 12
    elif h < 19:
        part = "ညနေ"
        hh = h - 12
    else:
        part = "ည"
        hh = h - 12
    return f"{part} {hh}:{dt.minute:02d}"


def fmt_date_mm(dt):
    return dt.strftime("%d/%m/%Y")


def tag_date(dt):
    # User convention: D_M_YYYY, NO zero-padding (e.g. 25_2_2027).
    return f"{dt.day}_{dt.month}_{dt.year}"


def expiry_for(months, from_dt=None):
    """Named date = issue date + months.
    Returns (named datetime, marzban_expire_sec, xui_expiry_ms)."""
    from_dt = from_dt or now_mm()
    y, m = from_dt.year, from_dt.month + months
    while m > 12:
        y += 1
        m -= 12
    last = calendar.monthrange(y, m)[1]
    named = from_dt.replace(year=y, month=m, day=min(from_dt.day, last))
    marzban_exp = int(named.replace(hour=23, minute=59, second=0,
                                    microsecond=0).timestamp())
    xui_exp = int(((named + datetime.timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)).timestamp() * 1000)
    return named, marzban_exp, xui_exp


def clean_tag_name(name):
    """Tag-safe name. Marzban usernames must be ASCII — strip anything
    non-ASCII; fall back to 'Customer' when nothing is left."""
    name = unicodedata.normalize("NFC", name or "Customer")
    name = re.sub(r"\s+", "", name)
    name = re.sub(r"[^0-9A-Za-z_]", "", name)
    return name or "Customer"


def random_password(n=16):
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


# ---------------------------------------------------------------- slip OCR
MYA_DIGITS = str.maketrans("၀၁၂၃၄၅၆၇၈၉", "0123456789")
MYA_MONTHS = {"ဇန်နဝါရီ": 1, "ဖေဖော်ဝါရီ": 2, "မတ်": 3, "ဧပြီ": 4,
              "မေ": 5, "ဇွန်": 6, "ဇူလိုင်": 7, "သြဂုတ်": 8,
              "စက်တင်ဘာ": 9, "အောက်တိုဘာ": 10, "နိုဝင်ဘာ": 11,
              "ဒီဇင်ဘာ": 12}


def ocr_slip(path):
    """OCR a slip photo with tesseract (mya+eng, preprocessed).
    Wave receipts print the amount in Myanmar digits; KBZPay in Latin.
    Returns dict with amount_ks, date, recipient, raw_text, confident,
    qr_text, qr_check, qr_date, qr_date_mismatch.
    Confident = amount is a plan amount (4000/7000/10000) AND the
    recipient is U Aung Hein Soe or Than Zaw Oo."""
    out = {"amount_ks": None, "date": None, "recipient": None,
           "raw_text": "", "confident": False}
    # QR first: it must run even when OCR fails (tesseract missing etc.)
    # — the QR alone gives a txn number to check for reuse.
    out["qr_text"] = decode_qr(path)
    out["qr_check"] = "none"
    text = ""
    try:
        from PIL import Image
        im = Image.open(path).convert("L")
        w, h = im.size
        im = im.resize((w * 2, h * 2), Image.LANCZOS)
        im = im.point(lambda p: 255 if p > 160 else 0)
        tmp = "/tmp/khp_bot_ocr_%d.png" % os.getpid()
        im.save(tmp)
        r = subprocess.run(["tesseract", tmp, "stdout", "--psm", "6",
                            "-l", "mya+eng"],
                           capture_output=True, text=True, timeout=60)
        text = r.stdout or ""
        try:
            os.remove(tmp)
        except OSError:
            pass
    except Exception:
        try:
            r = subprocess.run(["tesseract", path, "stdout", "--psm", "6",
                                "-l", "mya+eng"],
                               capture_output=True, text=True, timeout=60)
            text = r.stdout or ""
        except Exception:
            # OCR unavailable — fall through with empty text; the QR
            # check below still runs (qr_only, never a false mismatch).
            text = ""
    text = text.translate(MYA_DIGITS)
    out["raw_text"] = text
    # normalize: "4, 000.00" -> "4,000.00"; "4: 000.00" -> "4,000.00"
    norm_text = re.sub(r"(\d)\s*,\s*(\d)", r"\1,\2", text)
    norm_text = re.sub(r"(\d)\s*:\s*(\d)", r"\1,\2", norm_text)
    amounts = []
    for m in re.finditer(r"-?\s*(\d[\d,]{2,}\.?\d*)\s*(Ks|ကျပ်|ကျပ|ကပ်)",
                         norm_text):
        try:
            amounts.append(int(float(m.group(1).replace(",", ""))))
        except ValueError:
            pass
    if not amounts:
        for m in re.finditer(r"(\d,\d{3}\.\d{2})", norm_text):
            try:
                amounts.append(int(float(m.group(1).replace(",", ""))))
            except ValueError:
                pass
    amounts = [a for a in amounts if a >= 1000]
    plan_amounts = [a for a in amounts if a in AMOUNT_TO_MONTHS]
    out["amount_ks"] = plan_amounts[0] if plan_amounts else (
        amounts[0] if amounts else None)
    m = re.search(r"(\d{1,2}/\d{1,2}/\d{4})", norm_text)
    if m:
        out["date"] = m.group(1)
    else:
        for name, num in MYA_MONTHS.items():
            m = re.search(r"(\d{1,2})\s*" + re.escape(name) +
                          r"\s*(\d{4})", norm_text)
            if m:
                out["date"] = f"{int(m.group(1)):02d}/{num:02d}/{m.group(2)}"
                break
    low = norm_text.lower()
    if "aung hein soe" in low or "u aung hein" in low:
        out["recipient"] = "U Aung Hein Soe"
    elif "than zaw oo" in low:
        out["recipient"] = "Than Zaw Oo"
    out["confident"] = (out["amount_ks"] in AMOUNT_TO_MONTHS
                        and out["recipient"] is not None)
    # ---- QR cross-check (user order 2026-12-03 01:40) ----
    # KBZPay/Wave receipts carry a QR encoding the transaction. Decode
    # it and compare its txn number with the printed one from OCR.
    # match = consistent only (a whole QR can be copied from a real
    # slip, so it is NOT proof of payment). mismatch = the QR's txn
    # differs from the printed txn -> possible forgery: NEVER issue
    # on this slip alone, queue it for vision check.
    qr_text = out.get("qr_text")
    qr_txns = _qr_txn_numbers(qr_text)
    ocr_txns = _txn_numbers(norm_text)
    if qr_text is None:
        out["qr_check"] = "none"
    elif qr_txns and ocr_txns:
        out["qr_check"] = ("match" if qr_txns & ocr_txns else "mismatch")
    elif qr_txns:
        out["qr_check"] = "qr_only"
    else:
        out["qr_check"] = "no_txn"
    if out["qr_check"] == "mismatch":
        out["confident"] = False
    # ---- QR date check (user order 2026-12-03 02:40) ----
    # Fraud pattern: an OLD genuine slip's QR is re-sent with only the
    # printed date edited. The QR embeds the ORIGINAL transaction time
    # (ts), so it cannot be edited — if the QR's date differs from the
    # printed date, the slip was doctored: never auto-issue, queue it.
    out["qr_ts_ms"] = None
    out["qr_date"] = None
    out["qr_date_mismatch"] = False
    payload = _qr_payload(qr_text)
    if payload and payload.get("ts"):
        try:
            ts_ms = int(payload["ts"])
            out["qr_ts_ms"] = ts_ms
            out["qr_date"] = datetime.datetime.fromtimestamp(
                ts_ms / 1000, tz=MM).strftime("%d/%m/%Y")
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    if out["qr_date"] and out.get("date"):
        # Compare as dates, not strings: OCR may read "3/12/2026"
        # while the QR date is zero-padded "03/12/2026" — same day,
        # must NOT flag a genuine slip.
        try:
            qd = datetime.datetime.strptime(
                out["qr_date"], "%d/%m/%Y").date()
            pd = datetime.datetime.strptime(
                out["date"], "%d/%m/%Y").date()
            if qd != pd:
                out["qr_date_mismatch"] = True
                out["confident"] = False
        except ValueError:
            pass
    # ---- QR expiry check (Slip Checker rule, user order 2026-12-03) ----
    # A QR whose exp passed is a dead receipt — an old slip re-sent
    # long after payment. Never auto-issue on it.
    out["qr_exp_ms"] = None
    out["qr_exp_date"] = None
    out["qr_expired"] = False
    expired, exp_date = qr_expired(qr_text)
    if exp_date:
        out["qr_exp_date"] = exp_date
        payload = _qr_payload(qr_text)
        if payload and payload.get("exp"):
            try:
                out["qr_exp_ms"] = int(payload["exp"])
            except (ValueError, TypeError):
                pass
    if expired:
        out["qr_expired"] = True
        out["confident"] = False
    return out


def qr_expired(qr_text, now_dt=None):
    """(expired, exp_date_str) for a KPRSC QR's exp field — the Slip
    Checker rule ported into the bot: a QR whose expiry passed is a
    dead receipt, never a payment. (False, None) when the QR has no
    exp field (not a KPRSC QR)."""
    payload = _qr_payload(qr_text)
    if not payload or not payload.get("exp"):
        return False, None
    try:
        exp_ms = int(payload["exp"])
    except (ValueError, TypeError):
        return False, None
    exp_date = datetime.datetime.fromtimestamp(
        exp_ms / 1000, tz=MM).strftime("%d/%m/%Y")
    now = now_dt or now_mm()
    return exp_ms < int(now.timestamp() * 1000), exp_date


def _qr_payload(qr_text):
    """Decoded JSON payload of a KBZPay KPRSC QR, or None."""
    if not qr_text:
        return None
    parts = qr_text.strip().split(".")
    if len(parts) >= 2 and parts[0] == "KPRSC":
        try:
            import base64
            p = parts[1] + "=" * (-len(parts[1]) % 4)
            return json.loads(base64.urlsafe_b64decode(p))
        except Exception:
            return None
    return None


def used_txns(state):
    """Txn numbers that already paid for a key: issued_keys plus the
    durable used-txn record (data/used_txns.json — 124 old txns built
    from every saved slip photo + daily logs, user order 2026-12-03).
    The record grows with every new paid txn (appended at issue time)."""
    out = set()
    for k in state.get("issued_keys", []):
        if k.get("txn"):
            out.add(str(k["txn"]))
    try:
        if os.path.exists(USED_TXNS_PATH):
            with open(USED_TXNS_PATH, encoding="utf-8") as fh:
                out |= {str(t) for t in json.load(fh)}
    except Exception:
        pass
    return out


def record_used_txn(txn, info=None):
    """Append a newly paid txn to the durable record (atomic)."""
    if not txn:
        return
    try:
        rec = {}
        if os.path.exists(USED_TXNS_PATH):
            rec = json.load(open(USED_TXNS_PATH))
        if str(txn) not in rec:
            rec[str(txn)] = info or {"source": "issued"}
            tmp = USED_TXNS_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(rec, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, USED_TXNS_PATH)
    except Exception:
        pass


# ---------------------------------------------------------------- learning logs
# Continuous learning (user order 2026-12-03): the bot logs what it
# could NOT handle, so the daily teaching job can learn from real
# experience. Logs are TEXT ONLY and anonymized — no names, user ids,
# phone/txn numbers or photos. A failed write must NEVER break a
# customer reply, so every helper swallows its own errors. Nothing
# here auto-updates the bot's replies; teaching happens repo-side.
_UNKNOWN_MAX = 500
_ESCALATION_MAX = 1000


def _scrub_text(text):
    """Strip anything identifying from a log line: URLs (incl. ss://
    key links) and digit runs of 7+ (phone numbers, txn numbers)."""
    t = text or ""
    t = re.sub(r"\S+://\S+", "[link]", t)
    t = re.sub(r"\d{7,}", "[number]", t)
    return t.strip()


def _append_jsonl(path, obj, max_lines):
    """Append one JSON object per line, keeping only the newest
    max_lines. Crash-proof: returns False instead of raising."""
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        lines = []
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                lines = fh.readlines()
        lines.append(json.dumps(obj, ensure_ascii=False) + "\n")
        lines = lines[-max_lines:]
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


def log_unknown_phrase(text, data_dir, now_dt=None):
    """Log one customer message classify() could not handle."""
    scrubbed = _scrub_text(text)
    if not scrubbed:
        return False
    now = now_dt or now_mm()
    return _append_jsonl(
        os.path.join(data_dir, "unknown_phrases.jsonl"),
        {"text": scrubbed, "at": now.strftime("%d/%m/%Y %H:%M"),
         "at_ms": int(now.timestamp() * 1000)},
        _UNKNOWN_MAX)


def log_escalation(reason, decision, data_dir, now_dt=None):
    """Log one escalation outcome: decision is 'approved' (/ok) or
    'rejected' (/no). No slip data — reason only, scrubbed."""
    now = now_dt or now_mm()
    return _append_jsonl(
        os.path.join(data_dir, "escalations.jsonl"),
        {"reason": _scrub_text(reason), "decision": decision,
         "at": now.strftime("%d/%m/%Y %H:%M"),
         "at_ms": int(now.timestamp() * 1000)},
        _ESCALATION_MAX)


def read_new_unknowns(data_dir, since_ms, limit=20):
    """Unknown phrases logged after since_ms (epoch ms), oldest first,
    capped at limit — the daily digest's input."""
    path = os.path.join(data_dir, "unknown_phrases.jsonl")
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if e.get("at_ms", 0) > since_ms and e.get("text"):
                    out.append(e["text"])
    except Exception:
        pass
    return out[-limit:]


def count_escalations_today(data_dir, today_ddmmyyyy):
    """(approved, rejected) escalation decisions dated today
    (today_ddmmyyyy = 'DD/MM/YYYY' in Myanmar time)."""
    path = os.path.join(data_dir, "escalations.jsonl")
    approved = rejected = 0
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except Exception:
                    continue
                if (e.get("at") or "").startswith(today_ddmmyyyy):
                    if e.get("decision") == "approved":
                        approved += 1
                    elif e.get("decision") == "rejected":
                        rejected += 1
    except Exception:
        pass
    return approved, rejected


def slip_txns(ocr):
    """All txn numbers found in one OCR'd slip (QR tid first)."""
    qr = _qr_txn_numbers(ocr.get("qr_text"))
    oc = _txn_numbers(ocr.get("raw_text"))
    return qr, oc


def _txn_numbers(text):
    """Digit runs that look like a txn id: KBZPay 20 digits (0100...)
    or Wave 10 digits. Phone numbers (11 digits, 09...) excluded."""
    out = set()
    for d in re.findall(r"\d{10,}", text or ""):
        if len(d) in (10, 20):
            out.add(d)
    return out


def _qr_txn_numbers(qr_text):
    """Txn numbers inside a QR payload. KBZPay receipts use
    KPRSC.<base64 JSON>.<signature> with the txn id in 'tid' —
    decode that first; fall back to plain digit runs (other
    QR formats, e.g. a bare txn number or a URL)."""
    out = set()
    if not qr_text:
        return out
    payload = _qr_payload(qr_text)
    if payload and payload.get("tid"):
        out.add(str(payload["tid"]))
    out |= _txn_numbers(qr_text)
    return out


def decode_qr(path):
    """Decode any QR code in a slip photo with OpenCV.
    Returns the decoded text, or None when no QR is found/decodable.
    Tries the full image, then a 2x upscale, then the bottom strip
    (where KBZPay/Wave receipts print the QR) at 2x/3x — the QR is
    small on a full receipt photo and the plain full-image try
    usually fails."""
    try:
        import cv2
    except ImportError:
        return None
    try:
        img = cv2.imread(path)
        if img is None:
            return None
        det = cv2.QRCodeDetector()
        h, _w = img.shape[:2]
        frames = [img,
                  cv2.resize(img, None, fx=2, fy=2,
                             interpolation=cv2.INTER_CUBIC)]
        for frac in (0.60, 0.70):
            strip = img[int(h * frac):, :]
            for fx in (2, 3):
                frames.append(cv2.resize(strip, None, fx=fx, fy=fx,
                                         interpolation=cv2.INTER_CUBIC))
        for frame in frames:
            data, _pts, _ = det.detectAndDecode(frame)
            if data:
                return data
    except Exception:
        return None
    return None


# ---------------------------------------------------------------- photo fix
SLIP_TEXT_MARKERS = ("kbzpay", "kbz pay", "wave", "wavepay", "e-receipt",
                     "transfer", "successful", "အောင်မြင်", "transaction",
                     "txn", "receipt", "ငွေလွှဲ")
APP_SCREENSHOT_MARKERS = ("outline", "test", "connected", "socks",
                          "internet unavailable", "0 b", "ss://", "vpn",
                          "disconnected", "connecting")


def classify_photo(ocr):
    """Classify one OCR'd photo: 'slip' | 'screenshot' | 'unclear'.
    'slip' = OCR found payment evidence (amount / recipient /
    confident / slip words). 'screenshot' = OCR shows Outline-app
    markers and NO slip evidence at all. Anything else is 'unclear'
    (e.g. a blurry real slip) and keeps the old safe behaviour:
    queue for operator vision check."""
    if not ocr:
        return "unclear"
    if ocr.get("confident") or ocr.get("amount_ks") is not None \
            or ocr.get("recipient"):
        return "slip"
    raw = (ocr.get("raw_text") or "").lower()
    if any(mk in raw for mk in SLIP_TEXT_MARKERS):
        return "slip"
    if any(mk in raw for mk in APP_SCREENSHOT_MARKERS):
        return "screenshot"
    return "unclear"


# ---------------------------------------------------------------- intent
def norm(text):
    return unicodedata.normalize("NFC", text or "").strip()


def has(text, *words):
    t = norm(text)
    return any(w in t for w in words)


def detect_server_latest(text):
    """Most recent server mention in the (oldest-first) text, or None."""
    t = norm(text).upper()
    hits = re.findall(r"\b(JP|TH|SG)\b", t)
    return hits[-1] if hits else None


def detect_months_latest(text):
    """Most recent plan-length mention in the (oldest-first) text."""
    t = norm(text)
    hits = []
    for m in re.finditer(
            r"([၃3])\s*လ|([၂2])\s*လ|([၁1])\s*လ"
            r"|\b([123])\s*(?:months?|mo)\b"
            r"|(" "\u101e\u102f\u1036\u1038" r")\s*လ|(နှစ်)\s*လ|(တစ်)\s*လ"
            r"|\b(three)\s+months?\b|\b(two)\s+months?\b"
            r"|\b(one)\s+months?\b", t):
        for i in (1, 2, 3, 4):
            if m.group(i):
                hits.append((m.start(), int(m.group(i))))
                break
        else:
            for i, val in ((5, 3), (6, 2), (7, 1),
                           (8, 3), (9, 2), (10, 1)):
                if m.group(i):
                    hits.append((m.start(), val))
                    break
    hits.sort()
    return hits[-1][1] if hits else None


def detect_months(text):
    t = norm(text)
    # A bare digit IS the plan choice: "3" / "၃" = 3 months (v1.1.1
    # loop fix — a bare "3" used to return None, so the bot kept
    # re-asking "ဘယ်နှစ်လယူမလဲ" forever). Only when the WHOLE
    # message is the digit, so "3 ယောက်" etc. cannot false-fire.
    if t in ("1", "2", "3"):
        return int(t)
    if t in ("၁", "၂", "၃"):
        return {"၁": 1, "၂": 2, "၃": 3}[t]
    if (re.search(r"[၃3]\s*လ", t) or re.search("\u101e\u102f\u1036\u1038" r"\s*လ", t)
            or re.search(r"\b3\s*(months?|mo)\b", t, re.I)
            or re.search(r"\bthree\s+months?\b", t, re.I)):
        return 3
    if (re.search(r"[၂2]\s*လ", t) or re.search(r"နှစ်\s*လ", t)
            or re.search(r"\b2\s*(months?|mo)\b", t, re.I)
            or re.search(r"\btwo\s+months?\b", t, re.I)):
        return 2
    if (re.search(r"[၁1]\s*လ", t) or re.search(r"တစ်\s*လ", t)
            or re.search(r"\b1\s*(months?|mo)\b", t, re.I)
            or re.search(r"\bone\s+months?\b", t, re.I)):
        return 1
    return None


def detect_server(text):
    t = norm(text).upper()
    if re.search(r"\bJP\b", t):
        return "JP"
    if re.search(r"\bTH\b", t):
        return "TH"
    if re.search(r"\bSG\b", t):
        return "SG"
    return None


def classify(text, has_photo=False):
    """Classify one customer message. Returns a set of intents."""
    t = norm(text).lower()
    out = set()
    if has_photo:
        out.add("slip")
    if not t and has_photo:
        return out
    if has(t, "မယူတော့ဘူး", "ပိတ်လိုက်", "မလိုတော့ဘူး", "cancel", "မယူဘူး"):
        out.add("refusal")
    if has(t, "တရုတ်", "china", "chinese"):
        out.add("chinese")
    if has(t, "unlimited"):
        out.add("unlimited")
    if has(t, "reseller", "ပြန်ရောင်း", "ကိုယ်စားလှယ်", "resell"):
        out.add("reseller")
    if has(t, "ဘယ်သူလဲ", "who are you", "နံမည်", "ဘယ်သူ"):
        out.add("whoami")
    if has(t, "လူလိမ်", "လိမ်လား", "လိမ်နေလား", "လိမ်ညာ", "scam"):
        out.add("scammer_ask")
    if has(t, "robot", "စက်ရုပ်", " ai", "ai လား", "aiလား"):
        out.add("ai_question")
    if has(t, "အောင်မြင်ပါစေ", "အောင်မြင်ပါ"):
        out.add("blessing")
    if has(t, "good night", "အိပ်ပြီ", "အိပ်တော့မယ်"):
        out.add("goodnight")
    # Key change / swap — a plain "change my key" request goes straight
    # to the swap flow after the ownership check (user order 2026-12-03).
    if has(t, "ကီးချိန်း", "ကီးချိန်းချင်တယ်", "ကီးလဲပေး", "ကီးလဲ",
           "change key", "key change", "change my key"):
        out.add("change_key")
    if has(t, "လဲပေး", "ချိန်းပေး", "swap", "ပြောင်းပေး", "အစားထိုး"):
        out.add("swap_ask")
    if has(t, "လက်ဆောင်", "gift", "အလကား"):
        out.add("gift")
    if has(t, "GB စစ်", "GBစစ်", "gb စစ်", "ဘယ် GB", "check gb",
           "gb ကျန်"):
        out.add("gb_check")
    if has(t, "မရောက်", "မရသေး", "မပို့သေး", "မပေးသေး", "ရသေးဘူး"):
        out.add("key_not_received")
    if has(t, "မချိတ်", "ချိတ်မရ", "သုံးမရ", "လိုင်းမကောင်း",
           "နှေး", "slow", "not working", "doesn't work", "ချိတ်ပီးသုံးမရ",
           "ချိတ်မရဘူး"):
        out.add("not_working")
    # Bare "မရ" (doesn't work / can't) — but NOT when key_not_received
    # already claimed it ("မရသေး" / "မရောက်" = key not arrived yet).
    if "key_not_received" not in out and has(t, "မရ"):
        out.add("not_working")
    if has(t, "စမ်းသုံး", "trial", "အခမဲ့", "free", "စမ်းကြည့်",
           "အစမ်းသုံး"):
        out.add("trial")
    if has(t, "ဝယ်မယ်", "ဝယ်ချင်တယ်", "ဝယ်ချင်လို့", "ထပ်ဝယ်", "ယူမယ်",
           "ယူပါမယ်", "ယူပါ", "လိုချင်တယ်", "buy", "ဝယ်လို့ရ", "ဝယ်မို့",
           "ဝယ်မလို့", "သက်တမ်းကုန်", "ကုန်တော့", "ကုန်တာ"):
        out.add("buy")
    if has(t, "ဈေး", "စျေး", "price", "ဘယ်လောက်"):
        out.add("price")
    # "How long?" — checked BEFORE price in decide(), because
    # "ဘယ်လောက်ကြာမလဲ" contains "ဘယ်လောက်" and must never return
    # the price list mid-flow (live-test bug 2026-12-03).
    if has(t, "ဘယ်လောက်ကြာ", "ကြာလိုက်တာ", "ကြာတယ်", "ဘယ်တော့ရ",
           "ကြာနေတယ်", "ကြာနေပြီ", "ဘယ်လောက်စောင့်"):
        out.add("how_long")
    if has(t, "လွှဲပြီးပြီ", "ပို့ပြီးပြီ", "ပေးပြီးပြီ", "paid",
           "လွှဲပြီး", "လွဲထားတယ်", "လွှဲထားပါ", "လွှဲလိုက်ပြီ",
           "ပို့ထား", "လွှဲထား", "လွဲထား", "လွှဲပြီးပါ", "ပို့ပြီးပါ",
           "ပေးပြီးပါ"):
        out.add("paid_claim")
    if has(t, "လွှဲမယ်", "ပေးမယ်", "မနက်ဖြန်", "ညနေ", "pay tomorrow",
           "will pay"):
        out.add("pay_promise")
    if has(t, "အကြွေး", "အကြွေးနဲ့", "credit", "ချေးပေး", "ခေတ္တယူ"):
        out.add("credit")
    if has(t, "နောက်ကျ", "နောက်ကျတယ်", "စိတ်ပျက်", "မပြန်ဘူး",
           "မဖတ်ဘူး", "မဖြေဘူး", "စောင့်နေရ", "လီး", "လိုးမ",
           "အဆင်မပြေ"):
        out.add("complaint")
    # "It works now" — a customer confirming the key connects. Must
    # NOT match "အဆင်မပြေ" (guarded by the မပြေ check).
    if "မပြေ" not in t and has(t, "အဆင်ပြေတယ်", "အဆင်ပြေသွားပြီ",
                                "သုံးလို့ရတယ်", "ရသွားပြီ", "ချိတ်ရပြီ",
                                "ချိတ်သွားပြီ", "သုံးရပြီ"):
        out.add("works_ok")
    # One key on two phones? (real question from Soe Tint 2026-11-22)
    if has(t, "ဖုန်း ၂ လုံး", "ဖုန်း 2 လုံး", "ဖုန်းနှစ်လုံး",
           "ဖုန်း နှစ်လုံး", "ဖုန်းဘယ်နှစ်လုံး", "ဖုန်း ဘယ်နှစ်လုံး"):
        out.add("multi_device")
    if has(t, "kpay", "wave", "ငွေလွှဲ", "ဘယ်လိုပေး", "how to pay",
           "payment", "slip"):
        out.add("pay_how")
    if has(t, "ဆာဗာတွေ", "ဘာဆာဗာ", "ဆာဗာဘာလဲ", "ဆာဗာရှိလဲ"):
        out.add("servers_ask")
    if has(t, "နေကောင်း"):
        out.add("how_are_you")
    if has(t, "ဘာတွေလဲ", "ဘာလဲကွာ", "ဘာလဲ", "ဘာတုန်း",
           "ဘာဖြစ်တာလဲ"):
        out.add("confused")
    if has(t, "မင်္ဂလာပါ", "hello", "hi", "ဟိုင်း"):
        out.add("greeting")
    ack_words = ("hok", "ok", "okay", "yes", "yeah", "yep", "ဟုတ်",
                 "ဟုတ်ကဲ့", "ဟုတ်တယ်", "အိုကေ", "u pp bya",
                 "thanks", "thank", "ကျေးဇူး", "ကျေးဇူးပါ",
                 "👍", "🙏", "😊", "ok ပါ", "ဟုတ်ကဲ့ပါ", "ဟုတ်ကဲ့ဗျ",
                 "ဟုတ္ကဲ့")
    lines = [ln.strip().lower() for ln in norm(text).split("\n")
             if ln.strip()]
    if lines and all(ln in ack_words for ln in lines):
        out.add("ack")
    return out or {"unknown"}


def looks_like_question(text):
    """Does the message ask a question (Burmese question words)?
    Used while a slip is awaited: a real question gets an answer,
    only acks / plain small talk get the slip nudge."""
    t = norm(text)
    return any(w in t for w in (
        "ဘာ", "ဘယ်", "လား", "လဲ", "?", "ဘာလို့", "ဘာကြောင့်",
        "ဘယ်လို", "ဘယ်သူ", "ဘယ်တုန်း", "ဘယ်နှစ်", "ဘယ်အချိန်"))


# ---------------------------------------------------------------- replies
def form_of(form):
    if form == "ko":
        return "အစ်ကို"
    if form == "ma":
        return "အစ်မ"
    return ""


def price_short():
    return ("၁ လ 400GB က ၄,၀၀၀ ကျပ်\n"
            "၂ လ 1000GB က ၇,၀၀၀ ကျပ်\n"
            "၃ လ 1500GB က ၁၀,၀၀၀ ကျပ် ပါ။")


def pick(*variants):
    """Pick one reply variant at random so repeated replies don't read
    like a recording. Meaning is identical across variants."""
    return random.choice(variants)


def thank_you(form, server, months, named, old_slip=False):
    f = form_of(form)
    head = f"{f} ရေ၊" if f else ""
    apology = ("စောင့်နေရတာ တောင်းပန်ပါတယ်နော် 🙏\n\n"
               "တန်ဆောင်တိုင် အလှူပွဲတွေနဲ့ အလုပ်ရှုပ်သွားလို့ "
               "အခုမှ ပြန်ဖြေပေးရတာပါ။" if old_slip else "")
    blocks = [b for b in (head, apology) if b]
    blocks.append(f"အပေါ်က {server} ကီးလေးက {months} လ အပြည့် "
                  f"({named} အထိ) ပေးထားပါတယ်နော်။")
    blocks.append(pick("တစ်ခုခုအဆင်မပြေတာရှိရင် အချိန်မရွေး ပြောပါဗျ၊ "
                       "အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်၊ လိုအပ်ရင် "
                       "ကီးလည်း ချိန်းပေးပါ့မယ်နော်။",
                       "တစ်ခုခုအဆင်မပြေရင် အချိန်မရွေး ပြောပေးနော်၊ "
                       "အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်ဗျ။",
                       "ကီးလေး သုံးလို့ အဆင်မပြေရင် ပြောပါဗျ၊ "
                       "အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်နော်။"))
    blocks.append(pick("ကျေးဇူးတင်ပါတယ်ဗျ 🙏", "ကျေးဇူးပါနော် 🙏", "ကျေးဇူးတင်ပါတယ်နော် 🙏"))
    return "\n\n".join(blocks)


def credit_thank_you(form, server, months, named, price):
    f = form_of(form)
    head = f"{f} ရေ၊" if f else ""
    blocks = [b for b in (head,) if b]
    blocks.append(f"အပေါ်က {server} {months} လ ကီးလေးက အကြွေးနဲ့ "
                  f"ပေးထားပါတယ်ဗျ 😊")
    blocks.append(f"{price:,} ကျပ်လေး အဆင်ပြေတဲ့အချိန်မှ "
                  f"လွှဲပေးပါဗျ၊ လွှဲပြီးရင် slip လေး ပို့ပေးနော် 🙏")
    blocks.append(pick("ကီးလေး သုံးလို့ အဆင်ပြေရဲ့လားဗျ။ တစ်ခုခုအဆင်မပြေရင် "
                       "ပြောပေးနော်၊ အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်ဗျ။",
                       "ကီးလေး သုံးကြည့်ပြီး အဆင်ပြေရဲ့လား ပြောပေးပါဗျ — "
                       "အဆင်မပြေရင် ကူညီပေးပါ့မယ်နော်။"))
    return "\n\n".join(blocks)


def swap_thank_you(form, server, named):
    f = form_of(form)
    head = f"{f} ရေ၊" if f else ""
    blocks = [b for b in (head,) if b]
    blocks.append(f"အပေါ်က {server} ကီးလေးနဲ့ ချိန်းပေးလိုက်ပါပြီ "
                  f"({named} အထိ) — အရင် ကီးလေးကို ပိတ်လိုက်ပါပြီနော်။")
    blocks.append(pick("တစ်ခုခုအဆင်မပြေတာရှိရင် အချိန်မရွေး ပြောပါဗျ၊ "
                       "အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်။",
                       "တစ်ခုခုအဆင်မပြေရင် ပြောပေးနော်၊ "
                       "အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်ဗျ။"))
    blocks.append(pick("ကျေးဇူးတင်ပါတယ်ဗျ 🙏", "ကျေးဇူးပါနော် 🙏", "ကျေးဇူးတင်ပါတယ်နော် 🙏"))
    return "\n\n".join(blocks)


def server_down_message(form, down_server, up_servers):
    """The update message (user's wording — NEVER 'down/broken').
    Points the customer at the WORKING servers' trial keys for now."""
    f = form_of(form)
    head = f"{f} ရေ၊" if f else ""
    if up_servers:
        trials = "၊ ".join(up_servers)
        trial_line = (f"အခု ခဏတော့ အပေါ်က auto-reply ထဲက {trials} "
                      f"အစမ်းကီးလေးတွေ သုံးကြည့်ပါဗျ 🙏")
    else:
        trial_line = "အခု ခဏတော့ စောင့်ပေးပါဗျ 🙏"
    blocks = [b for b in (head,) if b]
    blocks.append("အဝယ်ဆာဗာလေးက အခု Update လုပ်နေလို့ ပြီးတာနဲ့ "
                  "အကြောင်းကြားပေးပါမယ်။")
    blocks.append("အဲ့ခါ အရင်ကိုယ်၀ယ်ထားတဲ့ကီးတွေကို "
                  "ပြန်သုံးနိုင်ပါမယ်။")
    blocks.append(trial_line)
    return "\n\n".join(blocks)


def server_fixed_message(form, server):
    f = form_of(form)
    head = f"{f} ရေ၊" if f else ""
    blocks = [b for b in (head,) if b]
    blocks.append(f"{server} ဆာဗာလေး Update ပြီးသွားပါပြီ — အရင် "
                  f"ကိုယ်၀ယ်ထားတဲ့ ကီးလေးကို ပြန်သုံးလို့ရပါပြီနော် 😊")
    blocks.append("တစ်ခုခုအဆင်မပြေတာရှိရင် ပြောပေးပါဗျ၊ "
                  "ကျေးဇူးတင်ပါတယ်ဗျ 🙏")
    return "\n\n".join(blocks)


def trial_returner_message(head):
    """User's scripted reply (2026-11-28 20:46) for trial-key
    returners: people who used the auto-reply trial keys, then come
    back when the trial key rotated and no longer connects."""
    lines = [
        f"{head}၊ အစမ်းကီးလေးသုံးပြီးပြီထင်တယ်နော် 😊",
        "",
        "ဘယ်ကီးလေး ဝယ်မလဲ — အစ်ကို့နာမည်နဲ့ ကီးထုတ်ပေးပါမယ်။",
        "၁ လ ၄၀၀၀ ကျပ် / ၂ လ ၇၀၀၀ ကျပ် / ၃ လ ၁၀၀၀ ကျပ်။",
        "",
        "ဒီနေ့ အစမ်းကီးလေးတွေကို ည ၁၂:၀၀ မတိုင်ခင် စမ်းသုံးပြီး "
        "အဆင်ပြေတဲ့ ဆာဗာ (SG/JP/TH) ကို ဝယ်ယူနိုင်ပါတယ်ဗျ — "
        "ဘယ်ဆာဗာ ယူမလဲဗျ?",
    ]
    return chr(10).join(lines)


def decide(customer, intents, months, server, slip_ocr, ctx):
    """Decide what to do for one customer.
    Returns (action, replies, plan_hint) where action is one of:
      issue / ask_server / ask_months / ask_slip / reply_only / follow_up /
      swap_ask / swap_issue / none.
    plan_hint = (months, server) when an issue/swap is decided."""
    form = customer.get("form")
    f = form_of(form)
    head = f"{f} ရေ" if f else ""
    slip_amount_months = None
    if slip_ocr and slip_ocr.get("amount_ks") in AMOUNT_TO_MONTHS:
        slip_amount_months = AMOUNT_TO_MONTHS[slip_ocr["amount_ks"]]
    has_slip = "slip" in intents
    # Freshness (v1.1.1): a stored months/server from an earlier,
    # finished flow is STALE — the bot once declared
    # "2 လ (SG) ယူမယ်နော်" from a months value left over from a
    # previous test session when the customer had only typed "SG",
    # and a stale awaiting_slip made it demand a slip for a plan the
    # customer never confirmed in this flow. A stored piece counts
    # only when a verified slip is held, or when the bot just asked
    # for the OTHER piece and the customer answered it (expecting
    # match). Everything below declares plans from the FRESH values
    # only.
    text_months = ctx.get("text_months")
    text_server = ctx.get("text_server")
    expecting = ctx.get("expecting")
    if ctx.get("slip_verified"):
        fresh_months = text_months or slip_amount_months or months
        fresh_server = text_server or server
    else:
        fresh_months = text_months
        fresh_server = text_server
        if expecting == "server" and text_server and months:
            fresh_months = months
        if expecting == "months" and text_months and server:
            fresh_server = server
    eff_months = fresh_months or slip_amount_months

    if "refusal" in intents:
        return ("reply_only",
                ["ဟုတ်ကဲ့ဗျ၊ ရပါတယ်နော်။\n\n"
                 "ကီးလေးတွေ ပိတ်ပေးလိုက်ပါပြီဗျ၊ "
                 "ငွေပေးစရာ မလိုတော့ပါဘူးနော်။\n\n"
                 "ကျေးဇူးတင်ပါတယ်ဗျ 🙏"],
                None)
    if "blessing" in intents:
        return "reply_only", ["ကျေးဇူးတင်ပါတယ်ဗျ 🙏"], None
    if "goodnight" in intents:
        return "reply_only", ["ကောင်းသောညလေးဖြစ်ပါစေ"], None
    if "scammer_ask" in intents:
        # An accusation needs a real human answer — deny calmly,
        # reassure, offer help. Never the slip nudge (v1.1.1).
        return ("reply_only",
                ["မဟုတ်ပါဘူးဗျ 😊 ကျွန်တော်တို့က လူလိမ်မဟုတ်ပါဘူးနော် — "
                 "KHP Outline VPN ကို နှစ်နဲ့ချီပြီး ရောင်းနေတာပါ၊ ဝယ်သူတွေ "
                 "အများကြီး ရှိပါတယ်ဗျ 🙏\n\n"
                 "စိတ်ပူတာကို နားလည်ပါတယ်နော် — ကီးလေး သုံးလို့ အဆင်မပြေတာ၊ "
                 "ငွေနဲ့ ပတ်သက်ပြီး မေးချင်တာ ရှိရင် ပြောပေးပါဗျ၊ "
                 "သေသေချာချာ ရှင်းပြပေးပါ့မယ်နော်။"], None)
    if "whoami" in intents:
        return ("reply_only",
                ["ကျွန်တော် ထက်လင်းအောင်ပါဗျ၊ အရောင်း၀န်ထမ်းပါ 😊"], None)
    if "ai_question" in intents:
        return ("reply_only",
                ["လူပါဗျ၊ အရောင်း၀န်ထမ်းပါ 😊\n\n"
                 "ကီးလေးနဲ့ ပတ်သက်ပြီး ဘာကူညီပေးရမလဲနော်။"], None)
    if "unlimited" in intents:
        return ("reply_only",
                ["ဟုတ်ကဲ့ဗျ 😊\n\n"
                 "၁ လ 400GB ကနေစပြီး ရှိပါတယ်ဗျ — "
                 "ပုံမှန် သုံးစွဲသူ ၂ ယောက်လောက် တစ်လလုံး အဆင်ပြေပြေ "
                 "သုံးလို့ရပါတယ်နော်။\n\n"
                 "ကီးတွေကို GB နဲ့ လူဦးရေ ကန့်ထားလို့ "
                 "လိုင်းက ဘယ်တော့မှ မကျဘဲ ကောင်းနေတာပါဗျ။"], None)
    if "reseller" in intents:
        return ("reply_only",
                ["ပြန်ရောင်းလို့ရပါတယ်ဗျ — လျှော့ဈေးတော့ မရှိဘူးနော်။ "
                 "ကီး ၅ ခုရောင်းရင် ၁ ခု အလကားရပါတယ်ဗျ "
                 "(အတူတူ plan ပဲ)။\n\nတစ်လကို ဘယ်နှစ်ခုလောက် "
                 "ရောင်းမယ်လို့ မှန်းထားလဲနော်။"], None)
    if "chinese" in intents:
        return ("reply_only",
                ["တရုတ်လိုင်းအတွက်လည်း Outline ကီးလေး သုံးလို့ရပါတယ်ဗျ။\n\n"
                 "ဒါပေမယ့် တရုတ်လိုင်းက DPI စစ်တာ တင်းကျပ်တော့ တခါတလေ "
                 "လိုင်းနှေးတာမျိုး၊ ညနဲ့နေ့ အမြန်နှုန်း မတူတာမျိုး "
                 "ဖြစ်တတ်ပါတယ်နော်။\n\n"
                 "အခု ပို့ထားတဲ့ SG ကီးလေးနဲ့ အရင် "
                 "စမ်းသုံးကြည့်ပါဗျ — ချိတ်လို့ရတယ်၊ လိုင်းကောင်းတယ်ဆိုရင် "
                 "အဆင်ပြေပါပြီ။ SG နဲ့ မကောင်းရင် JP ကီးလေးနဲ့ "
                 "ပြောင်းစမ်းကြည့်လို့လည်း ရပါတယ်နော်။"], None)
    if "gift" in intents:
        return ("reply_only",
                [f"{head}၊ လက်ဆောင်ကီးလေးက တစ်ပတ်တစ်ခါ ပို့ပေးပါတယ်ဗျ — "
                 f"ပေးတဲ့ အချိန်ကျ ပို့ပေးပါ့မယ်နော် 😊"], None)
    if "gb_check" in intents:
        return ("reply_only",
                [f"{head}၊ Outline app ထဲမှာ ကီးလေးကို နှိပ်ကြည့်ရင် "
                 f"သုံးထားတဲ့ GB လေး မြင်ရပါတယ်ဗျ 😊"], None)
    if "multi_device" in intents:
        return ("reply_only",
                [f"{head}၊ ရပါတယ်ဗျ 😊 ကီးတစ်ခုကို ဖုန်း ၂ လုံးမှာပါ "
                 f"သုံးလို့ရပါတယ်နော် — ဒါပေမယ့် GB က တစ်ကီးတည်းက "
                 f"မျှသုံးတာဖြစ်လို့ ၂ လုံး သုံးရင် GB မြန်မြန်ကုန်နိုင်ပါတယ်နော်။"],
                None)
    if "works_ok" in intents:
        return ("reply_only",
                [pick(f"{head}၊ ဝမ်းသာပါတယ်ဗျ 😊 သုံးလို့ အဆင်ပြေရင် "
                      f"ကောင်းပါပြီနော် — တစ်ခုခု လိုအပ်ရင် ပြောပေးပါဗျ 🙏",
                      f"{head}၊ အဆင်ပြေသွားပြီဆိုတော့ ဝမ်းသာပါတယ်ဗျ 😊 "
                      f"လိုအပ်တာ ရှိရင် အချိန်မရွေး ပြောပေးနော် 🙏")], None)
    if "swap_ask" in intents:
        if fresh_server:
            return "swap_issue", [], (eff_months, fresh_server)
        return ("reply_only",
                [f"{head}၊ ဘယ်ဆာဗာလေးနဲ့ လဲပေးရမလဲနော် — SG လား၊ "
                 f"JP လား၊ TH လား။"], None)
    if "not_working" in intents:
        if not ctx.get("has_key") and ctx.get("trial_key"):
            # Trial-key returner: used the auto-reply trial keys, came
            # back when the trial rotated. Ask with tact.
            return ("reply_only", [trial_returner_message(head)], None)
        return ("reply_only",
                [pick(f"{head}၊ စိတ်မပူပါနဲ့နော်၊ ကူညီပေးမယ်ဗျ 😊\n\n"
                      f"အရင်ဆုံး ဒီလိုလေး လုပ်ကြည့်ပေးနော် — Outline app ထဲမှာ "
                      f"ကီးလေးကို Disconnect လုပ်ပြီး ပြန်ချိတ်ကြည့်ပါ၊ app ကို "
                      f"ပိတ်ပြီး ပြန်ဖွင့်ကြည့်ပါ၊ ပြီးရင် ဖုန်းကို restart "
                      f"လုပ်ကြည့်ပါ။ WiFi သုံးနေရင် data နဲ့ ပြောင်းစမ်းကြည့်ပါ။\n\n"
                      f"လုပ်ကြည့်ပြီးလည်း မရသေးရင် screenshot လေး ပို့ပေးနော် — "
                      f"လိုအပ်ရင် ကီးအသစ်နဲ့ လဲပေးပါ့မယ်ဗျ 🙏",
                      f"{head}၊ တောင်းပန်ပါတယ်နော် 🙏 ကီးလေး မချိတ်တာကို "
                      f"ကူညီပေးမယ်ဗျ။\n\n"
                      f"Outline app ကို ပိတ်ပြီး ပြန်ဖွင့်၊ ကီးလေးကို "
                      f"Disconnect လုပ်ပြီး ပြန်ချိတ်၊ ဖုန်း restart လုပ်ပြီး "
                      f"ပြန်စမ်းကြည့်ပေးနော် — WiFi နဲ့ မရရင် data နဲ့ "
                      f"စမ်းကြည့်ပါ။\n\n"
                      f"အဲဒါလုပ်ပြီးလည်း မရရင် screenshot လေး ပို့ပေးနော်၊ "
                      f"လိုအပ်ရင် ကီးအသစ်နဲ့ လဲပေးပါ့မယ်ဗျ။")], None)
    if "key_not_received" in intents:
        # Never claim a slip is being checked here — this fires when
        # NOTHING is being verified (v1.1.1).
        return ("reply_only",
                [pick(f"{head}၊ စောင့်ခိုင်းမိလို့ တောင်းပန်ပါတယ်နော်။\n\n"
                      f"ခဏလေးစောင့်ပေးနော် — ရတာနဲ့ ပို့ပေးပါ့မယ်နော်။",
                      f"{head}၊ တောင်းပန်ပါတယ်ဗျ 🙏\n\n"
                      f"ခဏလေးပဲ စောင့်ပေးနော်၊ ရတာနဲ့ ပို့ပေးပါ့မယ်နော်။")], None)
    if has_slip:
        if slip_ocr and not slip_ocr.get("confident"):
            # slip unreadable by OCR — queue for operator verification
            return ("reply_only",
                    [f"{head}၊ slip လေး လက်ခံရရှိပါပြီ၊ ကျေးဇူးတင်ပါတယ်ဗျ 🙏"],
                    None)
        if slip_ocr and slip_ocr.get("amount_ks") not in AMOUNT_TO_MONTHS:
            return ("reply_only",
                    [f"{head}၊ slip လေး လက်ခံရရှိပါပြီ 🙏 ဒါပေမယ့် "
                     f"ငွေပမာဏ ({slip_ocr.get('amount_ks')} ကျပ်) က "
                     f"plan နဲ့ မကိုက်လို့ ဘယ်နှစ်လယူမလဲ ပြောပေးပါဗျ။"],
                    None)
        if not fresh_server:
            return ("ask_server",
                    [f"{head}၊ ငွေလွှဲ {slip_ocr['amount_ks']:,} ကျပ် "
                     f"({slip_amount_months} လစာ) ရပြီဗျ ✅\n\n"
                     + pick("ဘယ်ဆာဗာ ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။", "ဘယ်ကီးလေး ယူမလဲနော် — SG၊ JP၊ TH။", "SG ကီးလား JP ကီးလား TH ကီးလား။ ဘယ်ကီးယူမလဲနော်။")
                     + "\n\nပြောပေးရင် ကီး ထုတ်ပေးပါ့မယ်ဗျ 🙏"],
                    None)
        return "issue", [], (slip_amount_months, fresh_server)
    if "paid_claim" in intents:
        # NEVER issue on a text claim alone: a key is issued only
        # against a VERIFIED slip photo (held in verified_slip, set by
        # on_photo). A bare "လွှဲပြီးပြီ" with a plan but no slip
        # photo gets asked for the photo instead.
        if fresh_server and ctx.get("slip_verified"):
            return "issue", [], (eff_months or 1, fresh_server)
        if fresh_server:
            return ("reply_only",
                    [f"{head}၊ ငွေလွှဲပြီးပြီဆိုတာ သိပါပြီဗျ ✅\n\n"
                     f"slip ပုံ မရောက်သေးဘူးဗျ — ပုံလေး ထပ်ပို့ပေးပါလား 🙏"],
                    None)
        return ("ask_server",
                [f"{head}၊ ငွေလွှဲပြီးပြီဆိုတာ သိပါပြီဗျ ✅ ဘယ်ဆာဗာ "
                 f"ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။"], None)
    if "credit" in intents:
        # Credit rule: key NOW, pay later. Issue on credit when server
        # + months are known; otherwise ask.
        if fresh_server and eff_months:
            return "issue_credit", [], (eff_months, fresh_server)
        if fresh_server and not eff_months:
            return ("reply_only",
                    [f"{head}၊ အကြွေးရပါတယ်နော် 😊 ဘယ်နှစ်လယူမလဲနော် — "
                     f"၁ လ၊ ၂ လ၊ ၃ လ။"], None)
        if eff_months and not fresh_server:
            return ("reply_only",
                    [f"{head}၊ အကြွေးရပါတယ်နော် 😊 {eff_months} လ ယူမယ်နော်။ "
                     f"SG လား၊ JP လား၊ TH လား။"], None)
        return ("reply_only",
                [f"{head}၊ အကြွေးရပါတယ်နော် 😊 ဘယ်ဆာဗာလေး ယူမလဲ၊ "
                 f"ဘယ်နှစ်လယူမလဲနော် — SG / JP / TH၊ ၁ လ / ၂ လ / ၃ လ။"],
                None)
    if "complaint" in intents:
        # The "checking" apology fires ONLY while a slip photo is
        # genuinely being verified (v1.1.1): swearing / frustration
        # with nothing in flight gets a short apology + "what can I
        # do for you" — never a false checking claim.
        if ctx.get("checking_slip"):
            return ("reply_only",
                    [pick(f"{head}၊ စောင့်ခိုင်းမိလို့ တကယ်တောင်းပန်ပါတယ်နော် 🙏\n\n"
                          f"ကီးလေး စစ်ပေးနေပါပြီဗျ၊ ခဏလေးစောင့်ပေးနော်။\n\n"
                          f"အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်ဗျ။",
                          f"{head}၊ တောင်းပန်ပါတယ်ဗျ 🙏 စောင့်နေရတာ အားနာပါတယ်နော်။\n\n"
                          f"ကီးလေးကို စစ်ပေးနေပါပြီဗျ၊ ခဏလေးပဲ စောင့်ပေးနော်။\n\n"
                          f"အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်နော်။")], None)
        return ("reply_only",
                [f"{head}၊ တောင်းပန်ပါတယ်ဗျ 🙏 စိတ်ဆိုးနေတာ နားလည်ပါတယ်နော် — "
                 f"ဘာကူညီပေးရမလဲနော် 😊"], None)
    if "buy" in intents:
        # Same plan repeated while a slip is already awaited: never
        # re-send the full plan prompt — one short nudge only.
        if ctx.get("awaiting_slip") and eff_months and fresh_server \
                and eff_months == customer.get("months") \
                and fresh_server == customer.get("server"):
            return ("reply_only", ["slip လေး ပို့ပေးနော် 🙏"], None)
        if not eff_months:
            return ("ask_months",
                    [f"{head} 😊\n{price_short()}\n\n"
                     + pick("ဘယ်နှစ်လယူမလဲနော်။", "ဘယ်နှစ်လယူမလဲ ပြောပေးပါဗျ။", "၁ လ၊ ၂ လ၊ ၃ လ — ဘယ်နှစ်လယူမလဲနော်။")],
                    None)
        if not fresh_server:
            return ("ask_server",
                    [f"{head}၊ {eff_months} လ ယူမယ်နော်။\n\n"
                     + pick("SG ကီးလား JP ကီးလား TH ကီးလား။ ဘယ်ကီးယူမလဲနော်။", "SG ကီးလား၊ JP ကီးလား၊ TH ကီးလား — ဘယ်ကီးလေး ယူမလဲနော်။", "ဘယ်ကီးလေး ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။")],
                    None)
        return ("ask_slip",
                [f"{head}၊ {eff_months} လ ({fresh_server}) ယူမယ်နော်။\n\n"
                 + pick("လွဲပြီးရင် slip လေး ပို့ပေးပါဗျ — slip ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်ဗျ 🙏", "ငွေလွှဲပြီးရင် slip လေး ပို့ပေးနော် — slip လေး ရတာနဲ့ ကီးလေး ထုတ်ပေးပါ့မယ်ဗျ 🙏", "slip လေး ပို့ပေးပါဗျ — ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်နော် 🙏")], None)
    if "trial" in intents:
        return ("reply_only",
                [pick(f"{head}၊ အစမ်းကီးလေးတွေ အပေါ်က auto-reply စာထဲမှာ "
                      f"ပါပါတယ်ဗျ — SG/JP/TH ၃ ခု စမ်းကြည့်လို့ရပါတယ်နော် 😊 "
                      f"စမ်းပြီးရင် ဘယ်ဆာဗာ ကောင်းလဲ ပြောပေးပါဗျ",
                      f"{head}၊ အစမ်းကီးလေးတွေက အပေါ်က auto-reply ထဲမှာ "
                      f"ပါပါတယ်နော် 😊 SG/JP/TH ၃ ခုလုံး စမ်းကြည့်လို့ရပါတယ် — "
                      f"စမ်းပြီးရင် ဘယ်ဟာ လိုင်းကောင်းလဲ ပြောပေးပါဗျ")], None)
    if "pay_how" in intents:
        return ("reply_only",
                [pick(f"{head}၊ ရပါတယ်ဗျ 😊\n\n",
                      f"{head}၊ ဟုတ်ကဲ့ဗျ 😊\n\n")
                 + f"💳 KPay — 09763423467 (U Aung Hein Soe)\n"
                 f"💳 Wave — 09668560403 (Than Zaw Oo)\n\n"
                 f"လွဲပြီးရင် slip လေး ပို့ပေးပါဗျ 🙏\n\n"
                 f"Note မှာ \"Payment\" ပဲ ရေးပေးပါနော်။"], None)
    if "pay_promise" in intents:
        return ("reply_only",
                [f"{head}၊ ရပါတယ်နော်။ လွှဲပေးလိုက်ပါနော် 🙏"], None)
    if "how_long" in intents:
        # Checked BEFORE price: "ဘယ်လောက်ကြာမလဲ" contains "ဘယ်လောက်"
        # and must never answer with the price list mid-flow.
        if ctx.get("checking_slip"):
            return ("reply_only", ["စစ်နေတုန်းဗျ၊ ခနလေးဗျ 🙏"], None)
        if ctx.get("awaiting_slip"):
            return ("reply_only",
                    ["slip လေး ပို့ပေးရင် ချက်ချင်းထုတ်ပေးပါ့မယ်ဗျ 🙏"],
                    None)
        return ("reply_only",
                [pick(f"{head}၊ စောင့်ခိုင်းမိလို့ တောင်းပန်ပါတယ်နော် 🙏\n\n"
                      f"ခဏလေးစောင့်ပေးနော် — ဘာကူညီပေးရမလဲနော် 😊",
                      f"{head}၊ တောင်းပန်ပါတယ်ဗျ 🙏 စောင့်နေရတာ အားနာပါတယ်နော်။\n\n"
                      f"ခဏလေးပဲ စောင့်ပေးနော်၊ အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်ဗျ။")],
                None)
    if "servers_ask" in intents:
        return ("reply_only",
                [f"{head}၊ ဆာဗာ ၃ ခု ရှိပါတယ်ဗျ 😊\n\n"
                 f"🇸🇬 SG — လိုင်းအကောင်းဆုံး၊ အများစုသုံးတာ\n"
                 f"🇯🇵 JP — လိုင်းကောင်းတယ်\n"
                 f"🇹🇭 TH — လိုင်းကောင်းတယ်\n\n"
                 f"ဘယ်ဆာဗာ ယူမလဲနော်။"], None)
    if "how_are_you" in intents:
        return ("reply_only",
                ["နေကောင်းပါတယ်ဗျ 😊 မေးပေးတာ ကျေးဇူးတင်ပါတယ်နော် 🙏"],
                None)
    if "confused" in intents:
        return ("reply_only",
                ["တောင်းပန်ပါတယ်ဗျ 🙏 ရှင်းပြတာ မရှင်းဘူးဆိုရင် "
                 "ခွင့်လွှတ်ပါဗျ — ဘာကူညီပေးရမလဲနော် 😊"], None)
    if "price" in intents:
        # A plan already in progress: answer prices in one short line
        # and KEEP the plan — never reset the flow with a fresh
        # server question, and never append a slip push (v1.1.1):
        # the price answer is just the prices.
        if ctx.get("awaiting_slip") or ctx.get("checking_slip"):
            return ("reply_only",
                    [f"{head} 😊\n{price_short()}"], None)
        return ("reply_only",
                [f"{head} 😊\n{price_short()}\n\n"
                 + pick("SG ကီးလား JP ကီးလား TH ကီးလား။ ဘယ်ကီးယူမလဲနော်။", "SG ကီးလား၊ JP ကီးလား၊ TH ကီးလား — ဘယ်ကီးလေး ယူမလဲနော်။", "ဘယ်ကီးလေး ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။")],
                None)
    # Bare plan answers — answer from WHAT IS MISSING, not from the
    # expecting flag (v1.1.1 loop fix): the old final fallback re-asked
    # BOTH questions without ever setting expecting, so a bare "SG"
    # or "3" looped forever. Only FRESH pieces count (see above): a
    # stored plan from an earlier flow never declares a plan here.
    if intents in ({"unknown"}, {"ack"}):
        if fresh_months and not fresh_server:
            return ("ask_server",
                    [f"{head}၊ {fresh_months} လ ယူမယ်နော်။\n\n"
                     + pick("SG ကီးလား JP ကီးလား TH ကီးလား။ ဘယ်ကီးယူမလဲနော်။", "SG ကီးလား၊ JP ကီးလား၊ TH ကီးလား — ဘယ်ကီးလေး ယူမလဲနော်။", "ဘယ်ကီးလေး ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။")],
                    None)
        if fresh_server and not fresh_months:
            return ("ask_months",
                    [f"{head}၊ {fresh_server} ယူမယ်နော် 😊\n{price_short()}\n\n"
                     + pick("ဘယ်နှစ်လယူမလဲနော်။", "ဘယ်နှစ်လယူမလဲ ပြောပေးပါဗျ။", "၁ လ၊ ၂ လ၊ ၃ လ — ဘယ်နှစ်လယူမလဲနော်။")],
                    None)
        if fresh_months and fresh_server \
                and (text_months or text_server):
            return ("ask_slip",
                    [f"{head}၊ {fresh_months} လ ({fresh_server}) ယူမယ်နော်။\n\n"
                     + pick("ငွေလွှဲပြီးရင် slip လေး ပို့ပေးပါဗျ — slip ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်ဗျ 🙏",
                            "လွှဲပြီးပြီဆိုရင် slip လေး ပို့ပေးနော် — ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်ဗျ 🙏",
                            "slip လေး ပို့ပေးပါဗျ — ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်နော် 🙏")],
                    None)
    if "ack" in intents:
        return ("reply_only",
                [pick(f"{head}၊ ဟုတ်ကဲ့ဗျ 😊", f"{head}၊ ဟုတ်ကဲ့ပါ 😊", f"{head}၊ ရပါတယ်ဗျ 😊")], None)
    # greeting / "Hi" poke -> short follow-up. Pure "unknown" must
    # ALWAYS get a reply, never silently skipped.
    if "greeting" in intents:
        if ctx.get("has_key"):
            return ("reply_only",
                    [pick(f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 တစ်ခုခု လိုအပ်ရင် ပြောပေးပါနော်။",
                          f"{head}၊ ဟုတ်ကဲ့ပါ 😊 လိုအပ်တာ ရှိရင် ပြောပေးနော်။",
                          f"{head}၊ ရပါတယ်ဗျ 😊 တစ်ခုခု လိုရင် ပြောပေးပါနော်။")], None)
        return ("follow_up",
                [pick(f"{head}၊ ဘယ်ဆာဗာလေး ဝယ်မလဲ၊ စမ်းပြီးလားဗျ 😊",
                      f"{head}၊ အစမ်းကီး စမ်းပြီးပြီလား — ဘယ်ဆာဗာ ယူမလဲနော် 😊",
                      f"{head}၊ ဘယ်ဆာဗာလေး ဝယ်မလဲနော် 😊 စမ်းပြီးရင် ပြောပေးပါဗျ")], None)
    if ctx.get("has_key"):
        return ("reply_only",
                [pick(f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 တစ်ခုခု လိုအပ်ရင် ပြောပေးပါနော်။",
                      f"{head}၊ ဟုတ်ကဲ့ပါ 😊 လိုအပ်တာ ရှိရင် ပြောပေးနော်။",
                      f"{head}၊ ရပါတယ်ဗျ 😊 တစ်ခုခု လိုရင် ပြောပေးပါနော်။")], None)
    # Final fallback (v1.1.1): NEVER re-ask "which server, how many
    # months" — that question set no expecting and looped forever.
    # A plan that is complete but has no fresh piece in this message
    # (e.g. after a refusal) gets one neutral line, never a
    # re-declared plan. Otherwise ask MONTHS first (with prices), so
    # the handler sets expecting="months" and the answer is
    # recognised.
    if fresh_months and fresh_server:
        return ("reply_only",
                [f"{head}၊ " + pick("ဟုတ်ကဲ့ဗျ 😊 ဘာကူညီပေးရမလဲနော်။",
                                     "ဟုတ်ကဲ့ဗျ၊ ပြောပြပေးပါဗျ — ကူညီပေးပါ့မယ်နော် 😊")],
                None)
    return ("ask_months",
            [f"{head} 😊\n{price_short()}\n\n"
             + pick("ဘယ်နှစ်လယူမလဲနော်။", "ဘယ်နှစ်လယူမလဲ ပြောပေးပါဗျ။", "၁ လ၊ ၂ လ၊ ၃ လ — ဘယ်နှစ်လယူမလဲနော်။")],
            None)


def plan_key(customer, months, server):
    """Compute the WOULD-BE key parameters (no panel call)."""
    name = clean_tag_name(customer["name"])
    named, marz_exp, xui_exp = expiry_for(months)
    tag = f"{name}__{tag_date(named)}"
    total_gb, price = PLANS[months]
    return {"tag": tag, "base_name": name, "server": server,
            "months": months, "total_gb": total_gb, "price": price,
            "named": tag_date(named),
            "marzban_expire": marz_exp, "xui_expiry_ms": xui_exp}


def myanmar_digits(n):
    """1234 -> ၁၂၃၄ (Myanmar digits, for customer-facing numbers)."""
    return str(n).translate(str.maketrans("0123456789", "၀၁၂၃၄၅၆၇၈၉"))
