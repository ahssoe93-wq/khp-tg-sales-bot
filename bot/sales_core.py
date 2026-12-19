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
import logging
import os
import random
import re
import secrets
import string
import subprocess
import unicodedata

from .config import (AMOUNT_TO_MONTHS, BOT_DISPLAY, BRAND, BRAND_OUTLINE,
                     BRAND_SHORT, GB, IS_WWW, OWNER_USERNAME,
                     PAYMENT_METHODS, PLANS, RECIPIENT_TO_PAY)

log = logging.getLogger("khp_bot")

MM = datetime.timezone(datetime.timedelta(hours=6, minutes=30))
HERE = os.path.dirname(os.path.abspath(__file__))
USED_TXNS_PATH = os.path.join(HERE, "..", "data", "used_txns.json")
# v1.2.9: the manual sales' txns, seeded from the manual loop's
# registry (~/workspace/tools/telegram/used_txns.json, 148 txns as of
# 2026-12-03). READ-ONLY, shipped with the repo: the bot never writes
# here — runtime txns go to used_txns.json only, so a `git pull`
# can never wipe live entries. The seed exists because the old
# used_txns.json was a Dec 2 snapshot (124 txns) missing every Dec 3
# manual sale — a reused Dec 3 slip sailed straight through.
USED_TXNS_SEED_PATH = os.path.join(HERE, "..", "data",
                                   "used_txns_seed.json")

# A stored plan is "live" only when its months were set within this
# window (v1.2.1). Taps/text/caption stamp months_ms when months come
# from a fresh source; older — or never stamped — is a leftover from
# an earlier session and must never declare or complete a plan.
MONTHS_FRESH_MS = 30 * 60 * 1000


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


def clean_tag_name(name, user_id=None):
    """Tag-safe name. Marzban usernames must be plain ASCII with no
    spaces — a name with spaces/emoji gets a 422 from the panel
    (v1.2, user 2026-12-03 04:45: slips #7/#9, 'K H P - 25' and
    '🎁 K H P - GIFT 🎁'). Spaces become underscores, emoji and all
    other characters are stripped; if nothing is left, fall back to
    'Customer_<user_id>'."""
    name = unicodedata.normalize("NFC", name or "")
    name = re.sub(r"\s+", "_", name)
    name = re.sub(r"[^0-9A-Za-z_]", "", name)
    name = re.sub(r"_+", "_", name).strip("_")
    if not name:
        return f"Customer_{user_id}" if user_id else "Customer"
    return name


def random_password(n=16):
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


# ---------------------------------------------------------------- slip OCR
MYA_DIGITS = str.maketrans("၀၁၂၃၄၅၆၇၈၉", "0123456789")
MYA_MONTHS = {"ဇန်နဝါရီ": 1, "ဖေဖော်ဝါရီ": 2, "မတ်": 3, "ဧပြီ": 4,
              "မေ": 5, "ဇွန်": 6, "ဇူလိုင်": 7, "သြဂုတ်": 8,
              "စက်တင်ဘာ": 9, "အောက်တိုဘာ": 10, "နိုဝင်ဘာ": 11,
              "ဒီဇင်ဘာ": 12}


def _run_tesseract(img_path, psm):
    r = subprocess.run(["tesseract", img_path, "stdout", "--psm",
                        str(psm), "-l", "mya+eng"],
                       capture_output=True, text=True, timeout=60)
    return r.stdout or ""


def _ocr_variant_texts(path):
    """Yield (name, text) for each preprocessing variant of a slip
    photo, best-first. A phone SCREENSHOT of a KBZPay/Wave slip
    (blue background, white text) is destroyed by a single hard
    threshold — light blue and white both pass 160, so the text
    vanishes — so no single variant is trusted alone (v1.2, user
    order 2026-12-03 04:27: a real blue-background screenshot
    stalled at step 6 because of exactly this). The caller stops
    early once a variant is confident, so clean slips cost nothing
    extra."""
    try:
        from PIL import Image
        im = Image.open(path).convert("L")
    except Exception:
        return
    w, h = im.size
    big = im.resize((w * 2, h * 2), Image.LANCZOS)
    variants = [
        # 1. The old behaviour: 2x + hard threshold 160, psm 6.
        ("thresh160", big.point(lambda p: 255 if p > 160 else 0)),
        # 2. No threshold at all — keeps light-blue / white contrast
        # that the hard threshold erases.
        ("gray", big),
    ]
    try:  # 3. Adaptive threshold — local contrast, uneven screenshots.
        import cv2
        import numpy as np
        arr = np.array(big)
        adapt = cv2.adaptiveThreshold(
            arr, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
            cv2.THRESH_BINARY, 31, 10)
        from PIL import Image as _Image
        variants.append(("adaptive", _Image.fromarray(adapt)))
    except Exception:
        pass
    tmp = "/tmp/khp_bot_ocr_%d.png" % os.getpid()
    try:
        for name, img in variants:
            try:
                img.save(tmp)
                yield name, _run_tesseract(tmp, 6)
            except Exception:
                continue
        # 4. Sparse-text layout on the thresholded image — screenshots
        # often scatter the amount / recipient far apart.
        try:
            variants[0][1].save(tmp)
            yield "thresh160_psm11", _run_tesseract(tmp, 11)
        except Exception:
            pass
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _parse_ocr_text(text):
    """Pull amount / date / recipient out of one OCR pass. Pure
    parsing — shared by every preprocessing variant."""
    text = text.translate(MYA_DIGITS)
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
    amount_ks = plan_amounts[0] if plan_amounts else (
        amounts[0] if amounts else None)
    date = None
    m = re.search(r"(\d{1,2}/\d{1,2}/\d{4})", norm_text)
    if m:
        date = m.group(1)
    else:
        for name, num in MYA_MONTHS.items():
            m = re.search(r"(\d{1,2})\s*" + re.escape(name) +
                          r"\s*(\d{4})", norm_text)
            if m:
                date = f"{int(m.group(1)):02d}/{num:02d}/{m.group(2)}"
                break
    low = norm_text.lower()
    recipient = None
    # Per-instance payees, in config order (WWW KPay "U Chan
    # Hlaing Soe" must win over the Wave "Chan Hlaing Soe" inside
    # it). KHP aliases/order are the v1.4.0 rules verbatim.
    for _label, _num, payee, aliases in PAYMENT_METHODS:
        if any(a in low for a in aliases):
            recipient = payee
            break
    # AYApay (WWW only): brand markers or the AYA payee. AYA slips
    # are NEVER auto-issued (no QR cross-check exists for them) —
    # handlers route them to /pending for a human /ok.
    aya = bool(IS_WWW and (RECIPIENT_TO_PAY.get(recipient) == "AYApay"
                           or "ayapay" in low or "aya pay" in low
                           or "aya bank" in low))
    return {"amount_ks": amount_ks, "date": date, "recipient": recipient,
            "aya": aya, "norm_text": norm_text}


def _score_parsed(parsed, text_len):
    """How much did one OCR variant find? A plan amount + recipient
    is a confident slip; anything less ranks below it."""
    s = 0
    if parsed["amount_ks"] in AMOUNT_TO_MONTHS:
        s += 4
    elif parsed["amount_ks"]:
        s += 2
    if parsed["recipient"]:
        s += 3
    if parsed["date"]:
        s += 1
    return s + min(text_len, 2000) / 20000.0


def ocr_slip(path):
    """OCR a slip photo with tesseract (mya+eng, preprocessed).
    Wave receipts print the amount in Myanmar digits; KBZPay in Latin.
    Returns dict with amount_ks, date, recipient, raw_text, confident,
    qr_text, qr_check, qr_date, qr_date_mismatch, aya.
    Confident = amount is a plan amount AND the recipient is one of
    this instance's payees (config PAYMENT_METHODS)."""
    out = {"amount_ks": None, "date": None, "recipient": None,
           "raw_text": "", "confident": False}
    # QR first: it must run even when OCR fails (tesseract missing etc.)
    # — the QR alone gives a txn number to check for reuse.
    out["qr_text"] = decode_qr(path)
    out["qr_check"] = "none"
    # Try the preprocessing variants in order, keeping the best result.
    # v1.2.13: NO early stop on amount+recipient alone. Live
    # 2026-12-04 01:18 the first variant read amount/date/recipient
    # fine but mangled the txn line (no 10-digit run at all) — and
    # the loop stopped there, never trying the variants that read
    # the txn whole (proven on the fragment fixture: thresh160
    # splits the txn, gray/adaptive/psm11 read it whole). Run every
    # variant, merge txn candidates across all of them, and stop
    # early ONLY when a variant is confident AND a complete txn
    # (or the QR tid, decoded before OCR) is already in hand.
    qr_tid_known = qr_tid(out.get("qr_text"))
    best = None
    best_score = -1.0
    best_text = ""
    all_cands = set()
    gen = _ocr_variant_texts(path)
    for _name, text in gen:
        parsed = _parse_ocr_text(text)
        cands = _txn_numbers_ocr(text)
        all_cands |= cands
        score = _score_parsed(parsed, len(text))
        complete_here = {c for c in cands if len(c) == 20}
        if complete_here:
            score += 6
        elif cands:
            score += 2
        if score > best_score:
            best, best_score, best_text = parsed, score, text
        if parsed["amount_ks"] in AMOUNT_TO_MONTHS \
                and parsed["recipient"] \
                and (qr_tid_known or complete_here):
            gen.close()
            break
    if best is None:
        # No variant produced anything (PIL/tesseract missing) — fall
        # back to plain tesseract on the original file, as before.
        try:
            best_text = _run_tesseract(path, 6)
            best = _parse_ocr_text(best_text)
            all_cands |= _txn_numbers_ocr(best_text)
        except Exception:
            best = {"amount_ks": None, "date": None, "recipient": None,
                    "aya": False, "norm_text": ""}
            best_text = ""
    out["amount_ks"] = best["amount_ks"]
    out["date"] = best["date"]
    out["recipient"] = best["recipient"]
    out["aya"] = bool(best.get("aya"))
    out["raw_text"] = best_text.translate(MYA_DIGITS)
    norm_text = best["norm_text"]
    # The txn union across ALL variants (v1.2.13): the fraud check
    # sees a txn if ANY variant read it — on_photo's stored
    # txns/txn_complete come from here via slip_txns/slip_txn_sets.
    out["txns"] = sorted(all_cands)
    complete_all = {c for c in all_cands if len(c) == 20}
    out["txn_complete"] = (sorted(complete_all)[0]
                           if complete_all else None)
    out["diag_line"] = _diag_line(out["raw_text"])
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
    # The txn union across variants (v1.2.13), not just the best
    # variant's text — the QR cross-check must see a txn any
    # variant read, or a matching QR is misreported as "qr_only".
    ocr_txns = _txn_numbers(norm_text) | all_cands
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
    # Diagnostic (v1.2.13): the full raw OCR text + QR result go to
    # the bot log — the next extraction failure is diagnosable
    # from the log, not guesswork. Logged here, at the end, so
    # qr_check / confident are final.
    log.info("slip ocr %s: amount=%s date=%s recip=%s qr=%s "
             "qr_check=%s txns=%s diag=%r raw=%r",
             os.path.basename(path), out["amount_ks"],
             out["date"], out["recipient"],
             bool(out.get("qr_text")), out["qr_check"],
             out["txns"], out["diag_line"], out["raw_text"][:500])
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


def load_txn_file(path):
    """Load one used-txn record file.

    Returns (txns:set[str], error:str|None). The error is LOUD by
    design — callers that must never crash (used_txns) ignore it,
    but the boot self-check reports it to the owner. A missing or
    unreadable SEED used to fail silently, so a live bot could run
    for days with no reuse protection and nobody would know
    (live 2026-12-04 00:54: a fourth key for one payment)."""
    try:
        if not os.path.exists(path):
            return set(), "missing"
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return {str(t) for t in data}, None
        if isinstance(data, list):
            return {str(t) for t in data}, None
        return set(), f"unexpected format ({type(data).__name__})"
    except Exception as exc:  # noqa: BLE001
        return set(), f"unreadable: {exc}"


def txn_counts(state):
    """How many txns each source holds — the boot self-check and
    /version report this. seed=None means the seed file is missing
    or unreadable (seed_ok False); the runtime file missing just
    means a fresh install (runtime None, not an error)."""
    seed, seed_err = load_txn_file(USED_TXNS_SEED_PATH)
    runtime, runtime_err = load_txn_file(USED_TXNS_PATH)
    return {
        "seed": len(seed) if seed_err is None else None,
        "seed_ok": seed_err is None and len(seed) > 0,
        "seed_error": seed_err if seed_err is not None
        else ("empty" if len(seed) == 0 else None),
        "runtime": len(runtime) if runtime_err is None else None,
        "runtime_error": runtime_err,
        "state": sum(1 for k in state.get("issued_keys", [])
                     if k.get("txn")),
    }


def used_txns(state):
    """Txn numbers that already paid for a key: issued_keys plus the
    durable used-txn record (data/used_txns.json) plus the seeded
    manual-sales record (data/used_txns_seed.json — 148 txns from
    the manual loop, v1.2.9). The record grows with every new paid
    txn (appended at issue time). Never raises — a bad file just
    contributes nothing (see load_txn_file / txn_counts for the
    loud version the boot check uses)."""
    out = set()
    for k in state.get("issued_keys", []):
        if k.get("txn"):
            out.add(str(k["txn"]))
    for path in (USED_TXNS_PATH, USED_TXNS_SEED_PATH):
        txns, _err = load_txn_file(path)
        out |= txns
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
    """All txn numbers found in one OCR'd slip (QR tid first).
    Includes the union of txn candidates ocr_slip collected across
    ALL OCR variants (ocr["txns"]) — a single variant's raw_text
    may have mangled the txn line while another read it whole
    (v1.2.13: the old early-stop kept only the first variant)."""
    qr = _qr_txn_numbers(ocr.get("qr_text"))
    oc = _txn_numbers_ocr(ocr.get("raw_text"))
    oc |= {str(t) for t in (ocr or {}).get("txns") or []}
    return qr, oc


def _txn_numbers(text):
    """Digit runs that look like a txn id: KBZPay 20 digits (0100...)
    or Wave 10 digits. Phone numbers (11 digits, 09...) excluded."""
    out = set()
    for d in re.findall(r"\d{10,}", text or ""):
        if len(d) in (10, 20):
            out.add(d)
    return out


def _txn_numbers_ocr(text):
    """Txn candidates from OCR text: the plain digit runs, PLUS a
    20-digit txn OCR split across a space. Live 2026-12-04 01:18:
    the clear KBZPay slip read amount/date/recipient fine but the
    txn line came back with NO 10-digit run at all — the 20-digit
    number was split into lengths other than 10+10, and the old
    run-only filter dropped every piece. Per line, the digit
    groups are joined: exactly 20 digits starting with 0100
    (KBZPay) or exactly 10 digits (Wave / KBZPay fragment) is a
    candidate. The date line joins to 14 digits and the amount
    line to 7, so neither can false-fire; the 0100 prefix guards
    the 20-digit join against a random scatter of digits."""
    out = _txn_numbers(text)
    for line in (text or "").splitlines():
        groups = re.findall(r"\d+", line)
        if not groups:
            continue
        joined = "".join(groups)
        if len(joined) == 20 and joined.startswith("0100"):
            out.add(joined)
        elif len(joined) == 10:
            out.add(joined)
    return out


def _txn_numbers_near(text):
    """Digit runs of near-txn length (18-22 digits, not 20) — a
    20-digit txn OCR-read with one digit dropped or inserted.
    Only ever used for the NEAR check (find_near): they must never
    reach find_reused, where a 19-digit prefix of a known txn
    would false-fire as a definitive reuse (two consecutive
    KBZPay payments can share 19 digits)."""
    out = set()
    for d in re.findall(r"\d{18,22}", text or ""):
        if len(d) != 20:
            out.add(d)
    return out


def _diag_line(text):
    """The raw-OCR line with the most digit characters (usually the
    txn line as the bot read it), truncated — the escalation
    caption shows it so the owner sees exactly what the bot read
    (v1.2.13 diagnostic)."""
    best_line, best_n = "", -1
    for line in (text or "").splitlines():
        n = sum(ch.isdigit() for ch in line)
        if n > best_n:
            best_line, best_n = line, n
    return best_line.strip()[:80] if best_n > 0 else ""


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


def qr_tid(qr_text):
    """The txn id from a KBZPay KPRSC QR payload ('tid'), or None.
    The authoritative txn when a QR decoded — never an OCR run."""
    payload = _qr_payload(qr_text)
    if payload and payload.get("tid"):
        return str(payload["tid"])
    return None


def slip_txn_sets(ocr):
    """(complete, fragments) txn numbers from one OCR'd slip.

    Complete = usable as the payment's txn: the QR tid (exact
    decode), a 20-digit OCR run (KBZPay), or a 10-digit OCR run
    on a Wave/AYApay slip (this instance's Wave/AYA payee).
    Fragments = 10-digit
    OCR runs on a KBZPay slip — OCR splitting the 20-digit txn
    in two (live 2026-12-03 23:31: a screenshot re-send read
    '01004354071028280707' as '0100435407' + '1028280707'; both
    passed the old exact-match reuse check and a third key was
    issued for one payment). Fragments are NEVER a payment txn —
    they are only evidence for the reuse check."""
    qr = _qr_txn_numbers(ocr.get("qr_text"))
    oc = _txn_numbers_ocr(ocr.get("raw_text"))
    oc |= {str(t) for t in (ocr or {}).get("txns") or []}
    complete = set(qr)
    fragments = set()
    for d in oc:
        if len(d) == 20:
            complete.add(d)
        elif len(d) == 10:
            if RECIPIENT_TO_PAY.get(ocr.get("recipient")) in (
                    "Wave", "AYApay"):
                complete.add(d)
            else:
                fragments.add(d)
    return complete, fragments


def find_reused(candidates, used):
    """Known txns matching any candidate: an exact match, or a
    candidate that is a contiguous part of a known txn (an OCR
    fragment of a re-sent slip), or a known txn inside a
    candidate. A 10-digit fragment matches its 20-digit parent
    with overwhelming certainty (148 known txns: a random
    10-digit collision is ~1e-7), so a fragment match is a
    DEFINITIVE reuse, not a suspicion."""
    used = {str(u) for u in used}
    out = set()
    for c in candidates or []:
        c = str(c)
        if c in used:
            out.add(c)
            continue
        if len(c) >= 10:
            for u in used:
                if c in u or u in c:
                    out.add(u)
    return out


def best_reused(candidates, used):
    """The single known txn that best explains the candidates: the
    one matching the most of them. A shared KBZPay prefix fragment
    ('0100435407') can match several known txns — the suffix
    fragment is what identifies the payment — so the txn matching
    the MOST candidates wins (ties: lowest txn first). None when
    nothing matches."""
    matched = find_reused(candidates, used)
    if not matched:
        return None

    def score(u):
        return sum(1 for c in candidates
                   if str(c) == u or (len(str(c)) >= 10 and str(c) in u)
                   or u in str(c))
    return sorted(matched, key=lambda u: (-score(u), u))[0]


def _hamming(a, b):
    return sum(1 for x, y in zip(a, b) if x != y)


def find_near(candidates, used, max_dist=2):
    """Known txns within `max_dist` digit changes of a candidate
    (same length), or one digit inserted/dropped (v1.2.13: OCR
    dropping a single digit from a 20-digit txn is common — a
    19-digit read of a known txn is a possible misread of THAT
    payment). NOT a reuse — KBZPay txn ids share long prefixes and
    sequence, so a near neighbour can be a genuinely different
    payment. A near match must ESCALATE for a human look, never
    auto-issue and never auto-reject."""
    used = {str(u) for u in used}
    out = set()
    for c in candidates or []:
        c = str(c)
        for u in used:
            if len(u) == len(c) and _hamming(c, u) <= max_dist:
                out.add(u)
            elif abs(len(u) - len(c)) == 1:
                # One digit dropped or inserted by OCR: the shorter
                # is the longer with exactly one character removed.
                long, short = (u, c) if len(u) > len(c) else (c, u)
                if any(long[:i] + long[i + 1:] == short
                       for i in range(len(long))):
                    out.add(u)
    return out


def slip_candidates(ocr):
    """Every txn number a slip OCR dict carries: the QR tid and OCR
    runs from the live text, plus the stored txn/txns a pending or
    held slip keeps after raw_text/qr_text were stripped (v1.2.9 /
    v1.2.11). The /ok path only ever sees the stored ones — without
    them its reuse check is vacuous."""
    qr, oc = slip_txns(ocr or {})
    out = set(qr) | set(oc)
    if (ocr or {}).get("txn"):
        out.add(str(ocr["txn"]))
    for t in (ocr or {}).get("txns") or []:
        out.add(str(t))
    return out


def check_slip_fraud(ocr, used):
    """The ONE fraud verdict for a slip, used by every issue path
    (on_photo gate 7, /ok, held-slip completion) — no path may
    issue a key without passing through it.

    Returns (verdict, detail):
    - "ok" — no fraud signal; a complete txn is present.
    - "reused" — a candidate IS a used txn (exact or fragment);
      detail is the known txn. DEFINITIVE: never issue, any path.
    - "qr_mismatch" / "qr_date_mismatch" / "qr_expired" — the
      QR contradicts the printed slip. DEFINITIVE: never issue.
    - "near" — a candidate is within 2 digits of a used txn;
      detail is the known txn. SUSPICION only: the owner may
      still /ok it after vision check, but it must never
      auto-issue and the approval must be warned.
    - "no_txn" — no COMPLETE txn number anywhere; detail is the
      fragments found ("" when nothing at all). SUSPICION only:
      same treatment as "near" — the reuse check could not run,
      so the owner approves on vision alone, warned.

    Live 2026-12-04 00:54: gate (6) escalated a slip whose OCR
    carried no usable txn ("checking"), and /ok then issued a
    fourth key for that one payment — because the old issue-time
    re-check was `if txn and txn in used` (v1.2.10) / skipped
    entirely when no candidates existed (v1.2.11), so a no-txn
    slip sailed through with ZERO fraud checking. The hard
    verdicts above can no longer be overridden by any approval;
    the soft ones can, but only with a loud warning."""
    ocr = ocr or {}
    if ocr.get("qr_expired"):
        return "qr_expired", str(ocr.get("qr_exp_date") or "")
    cands = slip_candidates(ocr)
    reused = find_reused(cands, used)
    if reused:
        return "reused", str(best_reused(cands, used))
    if ocr.get("qr_check") == "mismatch":
        return "qr_mismatch", ""
    if ocr.get("qr_date_mismatch"):
        return "qr_date_mismatch", ""
    near = find_near(
        cands | _txn_numbers_near(ocr.get("raw_text")), used)
    if near:
        return "near", str(sorted(near)[0])
    complete, fragments = slip_txn_sets(ocr)
    if not complete:
        return "no_txn", ",".join(sorted(fragments))
    return "ok", ""


def qr_available():
    """Whether QR decoding can run at all (OpenCV importable).
    False on the VPS means qr=none for EVERY slip, however clear
    — surfaced on /version and the boot log so it is visible from
    the chat instead of silently failing."""
    try:
        import cv2  # noqa: F401
        return True
    except ImportError:
        return False


def decode_qr(path):
    """Decode any QR code in a slip photo.
    Returns the decoded text, or None when no QR is found/decodable.
    Tries the full image, upscales, Otsu/inverted variants, bottom
    strips (where KBZPay/Wave receipts print the QR), multi-decode,
    and pyzbar when installed — the QR is small on a full receipt
    photo and the plain full-image try usually fails (live
    2026-12-04: the clear slip decoded no QR at all, qr=none,
    while OCR read the rest of the receipt fine)."""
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
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

        def _tries(frame):
            data, _pts, _ = det.detectAndDecode(frame)
            if data:
                return data
            try:
                _ok, datas, _p, _s = det.detectAndDecodeMulti(frame)
                if datas:
                    for d in datas:
                        if d:
                            return d
            except Exception:
                pass
            return None

        frames = [img, gray]
        for fx in (2, 3):
            frames.append(cv2.resize(img, None, fx=fx, fy=fx,
                                     interpolation=cv2.INTER_CUBIC))
        # Otsu threshold — JPEG artefacts on a small QR — plus its
        # inverse (a dark QR on a light receipt inverts cleanly).
        try:
            _t, otsu = cv2.threshold(gray, 0, 255,
                                     cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            frames.append(cv2.resize(otsu, None, fx=2, fy=2,
                                     interpolation=cv2.INTER_NEAREST))
            frames.append(cv2.bitwise_not(otsu))
        except Exception:
            pass
        for frac in (0.55, 0.65, 0.75):
            strip = img[int(h * frac):, :]
            for fx in (2, 3):
                frames.append(cv2.resize(strip, None, fx=fx, fy=fx,
                                         interpolation=cv2.INTER_CUBIC))
        for frame in frames:
            try:
                data = _tries(frame)
            except Exception:
                continue
            if data:
                return data
        # pyzbar (a different decoder) when installed — guarded,
        # the VPS may not have libzbar.
        try:
            from pyzbar.pyzbar import decode as _zbar_decode
            for code in _zbar_decode(gray):
                try:
                    return code.data.decode("utf-8")
                except Exception:
                    continue
        except Exception:
            pass
    except Exception:
        return None
    return None


# ---------------------------------------------------------------- photo fix
SLIP_TEXT_MARKERS = ("kbzpay", "kbz pay", "wave", "wavepay", "e-receipt",
                     "transfer", "successful", "အောင်မြင်", "transaction",
                     "txn", "receipt", "ငွေလွှဲ") + (
    ("ayapay", "aya pay") if IS_WWW else ())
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


_SLIP_BRAND_MARKERS = ("kbzpay", "kbz pay", "wavepay", "wave pay",
                       "wave money") + (
    ("ayapay", "aya pay") if IS_WWW else ())


def looks_like_slip(ocr):
    """Slip-evidence gate (v1.2, user 2026-12-03 04:41): a photo is
    only a slip candidate if it actually looks like one — a
    decodable QR, an amount-like number, a recipient-like name, or
    KBZPay/Wave brand markers. A Telegram chat screenshot or random
    photo has none of these and must never be called a slip, never
    be "checked", never reach /pending. Slip WORDS alone
    ("transaction", "successful") do not count — chat screenshots
    contain those too."""
    if not ocr:
        return False
    if ocr.get("qr_text"):
        return True
    if ocr.get("amount_ks") is not None:
        return True
    if ocr.get("recipient"):
        return True
    raw = (ocr.get("raw_text") or "").lower()
    return any(m in raw for m in _SLIP_BRAND_MARKERS)


# ---------------------------------------------------------------- intent
def _canon(s):
    """NFC + virama→asat for a keyword literal. No strip — a
    leading space in " ai" is meaningful: it must not match
    inside "NawWai" (regression caught by test_name_question
    when the first v1.2.4 attempt stripped it)."""
    return unicodedata.normalize("NFC", s or "").replace("\u1039", "\u103a")


def norm(text):
    # Killer canonicalization (v1.2.4, user 2026-12-03 18:30: "ဝယ်မယ်"
    # typed with U+1039 VIRAMA got the unknown fallback — keyboards
    # produce VIRAMA where Unicode wants ASAT (U+103A) for final
    # killers like "ယ်" / "မ်", and a killer VIRAMA can sit before
    # the next syllable's consonant ("ဝယ်မယ်"), so no local rule
    # can tell it from a real stack. Canonicalize VIRAMA to ASAT
    # for matching, and normalize keyword literals the same way
    # (see has()): stacks ("မင်္ဂလာ", "အိန္ဒိယ") canonicalize
    # identically on both sides, so they still match. norm()
    # feeds matching only — the original text is displayed.
    # (v1.2.17) Zero-width joiner/non-joiner stripped too: a ZWNJ
    # inside "အဆင်‌မပြေ" (live 2026-12-09) broke every keyword
    # spanning it — same robustness class as the virama fix.
    return _canon(text).replace("\u200c", "").replace(
        "\u200d", "").strip()


def has(text, *words):
    t = norm(text)
    return any(_canon(w) in t for w in words)


# Server-code match (v1.2.17): \b fails on glued forms — "KeyကSg",
# "SG3လစာ", "SGနဲ့" (Burmese suffix glued to the code) all returned
# None. A code counts when no Latin letter touches it; MSG / SGT /
# WITH / THAI stay blocked. Flag emoji and country names count too
# ("🇸🇬 server ပဲယူပါမယ်", "Japan တစ်လစာ"), as do spaced letters
# ("J P ထဲက").
_SERVER_CODE_RE = r"(?<![A-Za-z])(JP|TH|SG)(?![A-Za-z])"
_SERVER_FLAGS = {"\U0001F1F8\U0001F1EC": "SG",
                 "\U0001F1EF\U0001F1F5": "JP",
                 "\U0001F1F9\U0001F1ED": "TH"}
_SERVER_NAMES = (("japan", "JP"), ("ဂျပန်", "JP"),
                 ("singapore", "SG"), ("စင်ကာပူ", "SG"),
                 ("thailand", "TH"), ("ထိုင်း", "TH"))


def _server_hits(text):
    """(position, server) for every server mention, oldest first."""
    t = norm(text)
    hits = []
    for m in re.finditer(_SERVER_CODE_RE, t.upper()):
        hits.append((m.start(), m.group(1)))
    for flag, srv in _SERVER_FLAGS.items():
        start = 0
        while True:
            i = t.find(flag, start)
            if i < 0:
                break
            hits.append((i, srv))
            start = i + len(flag)
    low = t.lower()
    for name, srv in _SERVER_NAMES:
        start = 0
        while True:
            i = low.find(_canon(name), start)
            if i < 0:
                break
            hits.append((i, srv))
            start = i + len(name)
    # Spaced single letters: "J P" / "S G" / "T H" as whole tokens.
    for m in re.finditer(r"(?<![A-Za-z])([JST])\s([PGH])(?![A-Za-z])",
                         t.upper()):
        code = m.group(1) + m.group(2)
        if code in ("JP", "SG", "TH"):
            hits.append((m.start(), code))
    hits.sort()
    return hits


def detect_server_latest(text):
    """Most recent server mention in the (oldest-first) text, or None."""
    hits = _server_hits(text)
    return hits[-1][1] if hits else None


def detect_months_latest(text):
    """Most recent plan-length mention in the (oldest-first) text."""
    t = norm(text)
    hits = []
    for m in re.finditer(
            r"([၃3])\s*လ|([၂2])\s*လ|([၁1])\s*လ"
            r"|\b([123])\s*(?:months?|mo)\b"
            # (v1.2.17) "သုံး" = three, but "သုံးလို့" is the verb
            # "to use" — "သုံးလို့ရတယ်" gave a phantom 3 months.
            r"|(" "\u101e\u102f\u1036\u1038" r"(?!လို့))\s*လ|(နှစ်)\s*လ|(တစ်)\s*လ"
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
    if t in ("1", "2", "3", "4", "5", "6"):
        return int(t)
    if t in ("၁", "၂", "၃", "၄", "၅", "၆"):
        return {"၁": 1, "၂": 2, "၃": 3, "၄": 4, "၅": 5, "၆": 6}[t]
    # v1.4.0: 4/5/6-month plans.
    for n, pat in ((6, r"[၆6]\s*လ|ခြောက်\s*လ|\b6\s*(months?|mo)\b|\bsix\s+months?\b"),
                   (5, r"[၅5]\s*လ|ငါး\s*လ|\b5\s*(months?|mo)\b|\bfive\s+months?\b"),
                   (4, r"[၄4]\s*လ|လေး\s*လ|\b4\s*(months?|mo)\b|\bfour\s+months?\b")):
        if re.search(pat, t, re.I):
            return n
    if (re.search(r"[၃3]\s*လ", t)
            or re.search("\u101e\u102f\u1036\u1038" r"(?!လို့)\s*လ", t)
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
    # (v1.2.17) Glued server+months: "SG1" / "SG 2 key" (code+digit
    # is the plan length) and the "2စာ" typo for "2လစာ". Only the
    # code-anchored digit counts — "key 2 ခု" (2 keys) never does.
    m = re.search(r"(?<![A-Za-z])(?:JP|TH|SG)\s*([123])"
                  r"(?![0-9]|\s*(?:ယောက်|ခု|လုံး))", t.upper())
    if m:
        return int(m.group(1))
    m = re.search(r"(?<![0-9၃၂၁])([123])စာ", t)
    if m:
        return int(m.group(1))
    m = re.search(r"(?<![0-9၃၂၁])([၃၂၁])စာ", t)
    if m:
        return {"၃": 3, "၂": 2, "၁": 1}[m.group(1)]
    return None


def detect_server(text):
    hits = _server_hits(text)
    if not hits:
        return None
    # Historical priority JP > TH > SG when several are named
    # ("SGနဲ့ JP ဘယ်ဟာပိုကောင်း" is a comparison, not a choice —
    # the which_better reply answers it either way).
    found = {srv for _pos, srv in hits}
    for srv in ("JP", "TH", "SG"):
        if srv in found:
            return srv
    return None


# Keys are normalized (see norm()): a virama stack in a key ("အင်္ဂလန်",
# "အိန္ဒိယ") must match its canonicalized input token. Values are
# display names and stay as written.
_UNAVAILABLE_SERVERS = {norm(k): v for k, v in {
    "korea": "ကိုရီးယား", "korean": "ကိုရီးယား", "ကိုရီးယား": "ကိုရီးယား",
    "usa": "အမေရိက", "america": "အမေရိက", "အမေရိက": "အမေရိက",
    "us": "အမေရိက",
    "uk": "အင်္ဂလန်", "england": "အင်္ဂလန်", "အင်္ဂလန်": "အင်္ဂလန်",
    "vietnam": "ဗီယက်နမ်", "ဗီယက်နမ်": "ဗီယက်နမ်",
    "india": "အိန္ဒိယ", "အိန္ဒိယ": "အိန္ဒိယ",
    "australia": "သြစတြေးလျ", "သြစတြေးလျ": "သြစတြေးလျ",
    "germany": "ဂျာမနီ", "ဂျာမနီ": "ဂျာမနီ",
    "canada": "ကနေဒါ", "ကနေဒါ": "ကနေဒါ",
    "russia": "ရုရှား", "ရုရှား": "ရုရှား"}.items()}


def detect_unavailable_server(text):
    """Display name of a server country the bot does NOT sell, named
    as a whole word in the message — or None. (v1.2: "korea".)"""
    t = norm(text).lower()
    for tok in re.split(r"[\s,.;!?:/]+", t):
        if tok in _UNAVAILABLE_SERVERS:
            return _UNAVAILABLE_SERVERS[tok]
    return None


_RESERVED_NAME_TOKENS = {
    "SG", "JP", "TH", "GB", "MB", "KS", "MO", "MONTH", "MONTHS", "L",
    "လ", "လစာ", "HELLO", "HI", "HEY", "OK", "YES", "NO", "PLEASE",
    "THANKS", "THANK", "OUTLINE", "VPN", "KEY", "KEYS"}


def extract_key_name(text):
    """A key-holder name given inside an order message (SBH II pattern):
    'KyawZaw SG 2 လစာ' -> 'KyawZaw'; 'JP နာမည် NayLinZaw' -> 'NayLinZaw'.
    Only when the message also names a server AND months — otherwise a
    stray word is never treated as a name. Returns None otherwise."""
    t = norm(text)
    m = re.search(r"နာမည်\s*([A-Za-z][A-Za-z0-9_]{1,14})", t)
    if m:
        return clean_tag_name(m.group(1))
    if not (detect_server(t) and detect_months(t)):
        return None
    for tok in re.split(r"\s+", t):
        tok = tok.strip(".,!?:;")
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{1,14}", tok) \
                and tok.upper() not in _RESERVED_NAME_TOKENS:
            return clean_tag_name(tok)
    return None


def classify(text, has_photo=False):
    """Classify one customer message. Returns a set of intents."""
    t = norm(text).lower()
    out = set()
    if has_photo:
        out.add("slip")
    if not t and has_photo:
        return out
    # (v1.2.17) A "လား" question is never a refusal:
    # "လက်ဆောင် key မပေးတော့ဘူးလား" asks whether the gift key
    # stopped — the refusal reply ("keys closed, no payment
    # needed") must never answer it.
    if "လား" not in t and has(
            t, "မယူတော့ဘူး", "ပိတ်လိုက်", "မလိုတော့ဘူး", "cancel",
            "မယူဘူး", "မပေးတော့ဘူး", "မယူတော့ပါဘူး",
            "မယူတော့ပါ"):
        # A "refusal" said with a laugh is a JOKE (SBH II: "မပေးတော့ဘူးကြာ 😄",
        # "အေးး အကြွေးဝယ်လို့ရတာဘကောင်းတယ် ပိုက်ဆံမပေးတော့ဘူးပေါ့") — never
        # delete keys for a joke. A genuine refusal has no laugh in it.
        if has(t, "ဟဟ", "ဟီးဟီး", "😄", "😂", "🤣", "စတာ", "ပေါ့"):
            out.add("joke")
        else:
            out.add("refusal")
    if has(t, "မနက်ဖြန်", "နောက်နေ့") and has(t, "ထုတ်ပေး"):
        # "နောက်နေ့ ငွေလွှဲမယ် ခု ကီးထုတ်ပေးပါ" — key NOW, pay tomorrow:
        # that is a credit request (SBH II Soe Tint pattern).
        out.add("credit")
    if has(t, "တရုတ်", "china", "chinese"):
        out.add("chinese")
    if has(t, "unlimited"):
        out.add("unlimited")
    if has(t, "reseller", "ပြန်ရောင်း", "ကိုယ်စားလှယ်", "resell"):
        out.add("reseller")
    if has(t, "ဘယ်သူလဲ", "who are you", "နံမည်", "ဘယ်သူ",
           # (v1.2.17) "are you the usual seller?" / "remember me?"
           "ရောင်းနေကျ", "အရင်အကို", "အရင်လူ",
           "မှတ်မိလား", "မှတ်မိသေးလား"):
        out.add("whoami")
    if has(t, "လူလိမ်", "လိမ်လား", "လိမ်နေလား", "လိမ်ညာ", "scam"):
        out.add("scammer_ask")
    if has(t, "robot", "စက်ရုပ်", " ai", "ai လား", "aiလား",
           # (v1.2.17) "အက်မင်လား bot လား" / "Bot နဲ့ လားမသိ"
           "bot လား", "bot နဲ့", "ဘော့"):
        out.add("ai_question")
    if has(t, "အောင်မြင်ပါစေ", "အောင်မြင်ပါ",
           # (v1.2.17) "ရောင်းကောင်းပါစေ" — a well-wish, never
           # the fallback (substring covers the long thanks line).
           "ရောင်းကောင်းပါစေ"):
        out.add("blessing")
    if has(t, "good night", "အိပ်ပြီ", "အိပ်တော့မယ်"):
        out.add("goodnight")
    # A goodbye (v1.2.15, live 2026-12-03 05:16: "တာတာပါ" got the
    # unknown fallback — a farewell is not a question the bot failed
    # to understand). Warm farewell, never the fallback, never a
    # plan declaration. Bare "သွားပြီ" is deliberately NOT here:
    # "slip ပို့သွားပြီ" (sent the slip) contains it.
    if has(t, "တာတာပါ", "တာတာ", "တာ့တာ", "ဘိုင်", "bye",
           "သွားတော့မယ်"):
        out.add("goodbye")
    # A referral (v1.2.3, live test 2026-12-03 05:56:
    # "သူငယ်ချင်းတွေကို လမ်းညွှန်ပေးလိုက်ပါမယ်" got the generic
    # buy/trial menu instead of a thank-you). A referral is a
    # thank-you, never the menu.
    if has(t, "လမ်းညွှန်", "ညွှန်ပေး", "ညွှန်ပြ", "recommend", "refer"):
        out.add("referral")
    # Key change / swap — a plain "change my key" request goes straight
    # to the swap flow after the ownership check (user order 2026-12-03).
    if has(t, "ကီးချိန်း", "ကီးချိန်းချင်တယ်", "ကီးလဲပေး", "ကီးလဲ",
           "change key", "key change", "change my key"):
        out.add("change_key")
    if has(t, "လဲပေး", "ချိန်းပေး", "swap", "ပြောင်းပေး", "အစားထိုး",
           # (v1.2.17) Conditional swap: "လဲ ပေးလို့ အဆင်ပြေရင်
           # ဝယ်ဆို ထပ်ဝယ်ပါမယ်" — the swap ask must not be lost
           # to the buy price list (decide checks swap before buy).
           "လဲပေးလို့", "လဲ ပေးလို့"):
        out.add("swap_ask")
    # (v1.2.17) Swap consent: "အဆင်ပြေသလိုလုပ်ပါဗျ" / "အခြား
    # ဆာဗာ လည်း ရတယ်" — agreeing to whatever swap the bot
    # proposes. Its own intent so decide() can confirm warmly
    # instead of the fallback.
    if has(t, "အဆင်ပြေသလိုလုပ်ပါ", "အဆင်ပြေသလိုလုပ်",
           "အခြားဆာဗာလည်း ရတယ်", "အခြား ဆာဗာ လည်း ရတယ်",
           "တခြားဆာဗာလည်း ရတယ်"):
        out.add("swap_consent")
    # Renewal / extension (v1.2.3, Gloria 2026-12-02:
    # "သက်တမ်းထပ်တိုးချင်လို့ပါ" got the unknown fallback). A
    # renewal is a fresh key under the same name, so decide() mirrors
    # the buy flow with renewal wording.
    if has(t, "သက်တမ်းတိုး", "ထပ်တိုး", "renew", "extend"):
        out.add("renew")
    # Longer than 3 months (v1.2.16, live 2026-12-04 22:49: Nwe Lay
    # "3လထက်တိုးချင်လို kpy ပြန်ပေးပါအုံး ဈေးရောဘယ်လောက်လဲ" got
    # only the price list — no answer to the extension question,
    # no KPay number. One key is max 3 months; "ထက်တိုး" is the
    # beyond-3-months ask, never a plain renewal. A 4–9 month
    # number with a buy/extend word is the same ask; "လပိုင်း"
    # (a calendar month) is excluded, so "၄ လပိုင်းမှာ ယူမယ်"
    # never fires this.
    _extend = has(t, "ထက်တိုး", "ထက်ပို", "လထက်", "ပိုတိုး")
    _long_months = ("လပိုင်း" not in t
                    and bool(re.search(r"[၄၅၆၇၈၉4-9]\s*လ", t))
                    and has(t, "ယူ", "ဝယ်", "တိုး", "လို"))
    if _extend or _long_months:
        out.add("extend_beyond")
    if has(t, "လက်ဆောင်", "gift", "အလကား",
           # (v1.2.17) The WEEKLY gift key: "အပါတ် free key
           # လေးတစ်ချက်လောက်ပို့ပေးပါဦး" fired trial and would
           # have sent trial keys. Gift is checked before trial
           # in decide().
           "အပါတ် free key", "အပါတ် key", "အပါတ်စဉ် key",
           "အပတ် free key", "အပတ် key"):
        out.add("gift")
    if has(t, "GB စစ်", "GBစစ်", "gb စစ်", "ဘယ် GB", "check gb",
           "gb ကျန်",
           # (v1.2.17) "gb ကုန်သွားတာလားဗျ စစ်ကြည့်ပေးပါဦး"
           "gb ကုန်", "gb ကုန်သွား", "gb ကုန်ပြီ"):
        out.add("gb_check")
    # "Do I keep using the same code?" (v1.2.3, H Mk 2026-12-03
    # 05:00: "Code က အဲ့ code ပဲဆက်သုံးရမှာလား" got the unknown
    # fallback). A bought key is a NEW code — say so plainly.
    if has(t, "code ပဲဆက်သုံး", "code ပဲသုံး", "အဲ့ code ပဲ",
           "same code", "code အတူတူ",
           # (v1.2.17) Post-swap "ဒါကိုပြောင်းသုံးရမှာလား"
           "ပြောင်းသုံး", "ပြောင်းသုံးရမှာလား"):
        out.add("same_code_ask")
    # (v1.2.17) Guards: the idiom "ဟိုမရောက် သည်မရောက်" (neither
    # here nor there) is not a missing key, and "စမ်းရသေးဘူး"
    # (haven't tried yet) contains "ရသေးဘူး" without meaning
    # the key never arrived.
    if not has(t, "ဟိုမရောက်", "ဟီုမရောက်", "စမ်းရသေး") and has(
            t, "မရောက်", "မရသေး", "မပို့သေး", "မပေးသေး", "ရသေးဘူး",
            # (v1.2.17) Key-anchored "key မရ" / "ကီး မရ" and
            # "ကီးက ခုထိမရ" — not-received, never troubleshooting.
            # "Key ကမရဘူး" does NOT contain "key မရ" and stays
            # not_working, as does "key သုံးမရ".
            "key မရ", "ကီး မရ", "keyမရ", "ကီးမရ",
            "ခုထိမရ", "ထိမရ",
            # Whereabouts: "အဝယ်ကီးဘယ်မှာလဲ" / "ဘယ်မှာလည် key က"
            "ဘယ်မှာလဲ", "ဘယ်မှာလည်",
            # "Key လေးရရင်ပေးပါအုံးရှင်"
            "ရရင်ပေး", "ရရင် ပေးပါ"):
        out.add("key_not_received")
    if has(t, "မချိတ်", "ချိတ်မရ", "သုံးမရ", "လိုင်းမကောင်း",
           "နှေး", "slow", "not working", "doesn't work", "ချိတ်ပီးသုံးမရ",
           "ချိတ်မရဘူး",
           # (v1.2.17) "လိုင်မကောင်း" (no-း form), "လိုင်းမတတ်" /
           # "မတတ်ဘူး" / "မတက်ဘူး" (line won't come up),
           # "connected ပြနေပေမဲ့", error-screen forms.
           "လိုင်မကောင်း", "မကောင်းဘူး", "လိုင်းမတတ်",
           "မတတ်ဘူး", "မတက်ဘူး",
           "connected ပြနေ", "error ပေါ်", "ဒီလိုပေါ်နေ",
           # "ရဘူး" / "ရဘုး" (typos of မရဘူး) — guarded below
           # against the "ရဘူးလား" availability question.
           "ရဘုး"):
        out.add("not_working")
    if "ရဘူးလား" not in t and has(t, "ရဘူး"):
        out.add("not_working")
    # Bare "မရ" (doesn't work / can't) — but NOT when key_not_received
    # already claimed it ("မရသေး" / "မရောက်" = key not arrived yet),
    # and NOT on an availability question ("မရတော့တာလား" = is it
    # no longer available — v1.2.17).
    if "key_not_received" not in out and has(t, "မရ") and not has(
            t, "မရတော့တာလား", "မရတော့လား", "ရှိသေးလား",
            "ရောင်းသေးလား"):
        out.add("not_working")
    # (v1.2.17) Trial: never on "free vpn" (another app), and a
    # mere MENTION of trial keys inside a complaint ("အစမ်းkey
    # တွေသုံးလို့ရတယ် …keyကချိတ်မရလို့") is not a trial request —
    # only an explicit ask gets trial keys.
    if "free vpn" not in t and has(
            t, "စမ်းသုံး", "trial", "အခမဲ့", "free", "စမ်းကြည့်",
            "အစမ်းသုံး", "အစမ်း", "auto reply", "auto-reply",
            # (v1.2.17) "မစမ်းရသေးဘူ" / "ဘယ်ဟာ စမ်းရမှာလဲ" /
            # "ထိုင်း key ခဏသုံးချင်လို့ပါ" / "key စမ်းပြီးလို့"
            "စမ်းရသေး", "မစမ်းရသေး", "စမ်းရမှာလား", "စမ်းရမှလား",
            "စမ်းရမှာလဲ", "စမ်းရမှာ", "ခဏသုံး", "ခဏသုံးချင်",
            "စမ်းပြီး", "ပြောင်းသုံးကြည့်"):
        out.add("trial")
    # "Can't find it" (v1.2.11, live 2026-12-03 23:32: "auto reply
    # စာမတွေ့ဘူး" got the generic fallback — a "can't find X" is
    # a request for X itself, never a "don't understand").
    if has(t, "မတွေ့ဘူး", "မတွေ့ပါ", "ရှာမတွေ့", "မတွေ့သေး",
           "မတွေ့လို့"):
        out.add("cant_find")
    # "Check it for me" (v1.2.16, live 2026-12-04 22:53: Nwe Lay
    # "စစ်ကြည့်အုံးနော်" after sending a slip got the unknown
    # fallback — a check request, never "don't understand").
    if has(t, "စစ်ကြည့်", "စစ်ပေး", "စစ်ကြည့်ပေး",
           # (v1.2.17) "ကြည့်ပေးပါအုံးဗျ" / "Key ခြေနေလေးအကို"
           "ကြည့်ပေးပါဦး", "ကြည့်ပေးပါဦး", "ကြည့်ပေး", "ကြည့်ပေး",
           "ခြေနေ", "အခြေအနေ"):
        out.add("check_ask")
    # (v1.2.17) Expiry question: "သက်တမ်းကုန်ပီလားကျိပေးပါဦး" /
    # "သက်တမ်းကုန်ခါနီးကြောင့်လား" — asking whether the key has
    # expired, never a buy (the price list must not answer it).
    if has(t, "သက်တမ်းကုန်ပီလား", "သက်တမ်းကုန်ပြီလား",
           "သက်တမ်းကုန်ခါနီး", "သက်တမ်းကုန်တာလား",
           "သက်တမ်းကုန်မှာ", "ကျိပေးပါဦး", "ကျိပေး"):
        out.add("expiry_ask")
    # (v1.2.17) "အပေါ်ကkeyတွေမဟုတ်ဘူးလား" — are the keys above
    # mine? Confirm and ask which one has trouble.
    if "အပေါ်က" in t and "မဟုတ်ဘူးလား" in t:
        out.add("key_confirm")
    # Purpose questions (SBH II): what the key is FOR decides the
    # server — TikTok Japan -> JP, Thai location / games -> TH. Only
    # when the message ASKS (buy / "ရလား" / "လို့ရ") — a plain
    # statement that mentions a game is not a server question.
    _asking = has(t, "ရလား", "လား", "ဝယ်", "လို့ရ", "ရမလား")
    if _asking and has(t, "tiktok", "tik tok", "japan", "ဂျပန်"):
        out.add("purpose_jp")
    if _asking and has(t, "thai", "ထိုင်း", "thailand", "game", "ဂိမ်း",
                       "mobile legend"):
        out.add("purpose_th")
    # Buying for someone else (SBH II: "မိန်းမအတွက် SG ထုတ်ပေး") — the
    # key goes under THAT person's name, so the bot must ask for it.
    if has(t, "အတွက်") and has(t, "မိန်းမ", "သူငယ်ချင်း", "အစ်ကို",
                                "အစ်မ", "ညီ", "ညီမ", "သူ့", "မိသား",
                                # (v1.2.17) "သူများအတွက် ထက်ဝယ်ပေးတာ"
                                "သူများ"):
        out.add("buy_for_other")
    # (v1.2.17) Buy-for-someone-else + choose-for-me delegation:
    # "1 လ key အဆင်ပြေမယ်ထင်တာလေပို့ထားပေးပါအုံး iOS users
    # တစ်ဦးကိုပေးချင်လို့" fired paid_claim ("ပို့ထား") and told a
    # man who had NOT paid that payment was known. It is a
    # buy-for-other: recommend, ask the recipient's name, slip
    # first — paid_claim is suppressed for these forms below.
    if has(t, "ပေးချင်လို့", "တစ်ဦးကိုပေး", "အဆင်ပြေမယ်ထင်တာ"):
        out.add("buy_for_other")
    # Debt question (SBH II: "အကြွေးဘယ်နှစ်ကီးပေးရမလဲ" -> itemised
    # list) — NOT a new credit request.
    if has(t, "အကြွေး") and has(t, "ဘယ်လောက်", "ဘယ်နှစ်", "ပေးရ",
                                 "ပေးရမလဲ"):
        out.add("debt_ask")
    # Line quality / which server is better / key longevity (SBH II
    # Tin Myo Naing thread, 2026-11-23).
    if has(t, "လိုင်းကောင်း", "line ကောင်း", "လိုင်းကောင်းတယ်"):
        out.add("line_quality")
    if has(t, "ပိုကောင်း", "ဘယ်ဒါပိုကောင်း", "ဘယ်ဟာပိုကောင်း",
           "ဘယ်ဆာဗာပိုကောင်း"):
        out.add("which_better")
    # (v1.2.17) Server choice / recommendation: "ဆာဗာဘယ်လို
    # ရွေးရမလဲ", "SG ပဲ အကောင်းဆုံးမလား", "ဘယ်ဟာပိုအဆင်ပြေ
    # မယ်လို့ထင်လဲ", "Mytel နဲ့ဘယ်ဟာအဆင်ပြေမလဲ" (which server
    # works best on my network — never a Mytel Pay answer).
    if has(t, "ဆာဗာဘယ်လိုရွေး", "ဆာဗာရွေးရမလဲ", "ဘယ်လိုရွေးရမလဲ",
           "ဘယ်ဆာဗာကောင်း", "ဆာဗာဘယ်ဟာကောင်း",
           "အကောင်းဆုံးမလား", "အကောင်းဆုံးလား",
           "ဘယ်ဟာပိုအဆင်ပြေ", "ဘယ်ဟာပိုအစင်ပြေ",
           "ဘယ်ဟာအဆင်ပြေမလဲ", "ဘယ်ဟာအဆင်ပြေနိုင်မလဲ"):
        out.add("server_choice")
    # (v1.2.17) Deictic server answer: "အပေါ်ဆုံးက" (+ "Svr") —
    # the topmost one (SG in the trial list). Confirm before
    # treating it as SG.
    if has(t, "အပေါ်ဆုံးက", "အပေါ်ဆုံး") or t.strip() == "svr":
        out.add("deictic_server")
    if has(t, "ခဏခဏလဲ", "လဲထိ", "ဘယ်နှစ်ခါလဲ", "လဲရတာလား"):
        out.add("key_longevity")
    # "ဘာ VPN" asks what the VPN IS — not what it costs (v1.2, user
    # 2026-12-03 04:35: the bot answered a "what VPN" question with
    # the price list). Never jump straight to prices on this one.
    if has(t, "ဘာ vpn", "vpn ဆိုတာ", "ဒါ ဘာလဲ", "ဘယ်လို vpn",
           "vpn က ဘာလုပ်", "vpn ဘာလဲ", "ဘာလဲ vpn"):
        out.add("what_is_vpn")
    # "ဘယ်လိုသုံးရတာလဲ" — how do I USE it (v1.2, user 2026-12-03
    # 04:36: the checking gate swallowed this with the checking
    # line). A real question, never a checking line.
    if has(t, "ဘယ်လိုသုံး", "သုံးနည်း", "ဘယ်လိုချိတ်",
           "ဘယ်လိုစသုံး",
           # (v1.2.17) "ဘယ်လိုလုပ်ရမလဲ" (and its double-့ typo
           # "ဘယ်လိုလုပ့်ရမလဲ" — substring covers both)
           "ဘယ်လိုလုပ်"):
        out.add("how_to_use")
    # (v1.2.17) How to BUY: "အက် bot နဲ့ ဘယ်လို ဝယ်ရောင်း
    # လုပ်လို့ရလဲ" — explain the steps, not just bot identity.
    if has(t, "ဘယ်လိုဝယ်", "ဘယ်လို ဝယ်ရ", "ဝယ်နည်းလေး",
           "ဝယ်နည်းပြော"):
        out.add("how_to_buy")
    # Which APP to use (v1.2.3, Kk Kk 2026-12-02: "ဘယ် app နဲ့
    # သုံးရမလဲ" got the unknown fallback). Different from
    # how_to_use ("ဘယ်လိုသုံး" = how) — this asks WHICH app.
    if has(t, "ဘယ် app", "app ဘယ်ဟာ", "app ဘာသုံး", "what app",
           "which app",
           # (v1.2.17) "ဘယ် vpn app ကို သုံးရမလဲ" / "V2box happ
           # တို့ ရလား" — which app to USE with our key (distinct
           # from other_vpn, which asks to BUY another brand).
           "ဘယ် vpn app", "vpn app ဘယ်ဟာ", "v2box", "v2ray",
           "happ", "nekobox", "shadowrocket", "အခြား app",
           "အခြား vpn app"):
        out.add("app_ask")
    # "GB လိုလား" — do I need GB / what is GB (v1.2, user 2026-12-03
    # 04:36). NOT gb_check (that one asks how much GB is LEFT).
    if has(t, "gb လိုလား", "gb လိုတယ်", "gb က ဘာလဲ", "gb ဘာလဲ",
           "gb လိုအပ်လား", "gb ဆိုတာ"):
        out.add("gb_question")
    # A server the bot does NOT sell (v1.2, user 2026-12-03 04:41:
    # "korea" got the slip nudge) — a bare country name that is not
    # SG/JP/TH. Only whole-word matches: "usa" must not fire inside
    # another word. Japan / Singapore / Thailand map to JP/SG/TH
    # and are NOT unavailable.
    if detect_unavailable_server(t):
        out.add("server_unavailable")
    # ---- v1.2.17 new intents (Dec 5–11 teaching) ----------------
    # VLESS buyer: "Vless ပဲဝယ်နေကျလေ" — the bot must NEVER
    # auto-issue an Outline key to a VLESS buyer; admin issues
    # VLESS himself (decide escalates).
    if has(t, "vless"):
        out.add("vless_ask")
    # Other VPN brands: "Express VPN အကောင့် ဝယ်လို့ရလား" must
    # not start an Outline buy. Outline only.
    if has(t, "express", "exprss", "total vpn", "nord", "surfshark",
           "proton", "turbo vpn", "တခြား vpn", "အခြား vpn",
           "တခြား ဘယ်vpn", "အခြား ဘယ်vpn"):
        out.add("other_vpn")
    # Refund: "မရရင်လည်းငွေပြန်အမ်းပေးလိုက်တော့မယ်" — admin
    # handles refunds; never troubleshooting.
    if has(t, "ငွေပြန်အမ်း", "ငွေပြန်ပေး", "ငွေပြန်", "refund",
           "အမ်းပေး"):
        out.add("refund")
    # Admin handoff: "Admin နဲ့ ပြောချင်ပါတယ်" — a human, please.
    if has(t, "admin နဲ့ ပြော", "အက်မင် နဲ့ ပြော", "admin ပြော",
           "လူနဲ့ ပြော", "အက်မင်နဲ့ ပြော", "adminနဲ့ပြော"):
        out.add("admin_handoff")
    # Copy failure: "Copy ယူလို့မရဘူး" — long-press/copy help,
    # never connect-troubleshooting.
    if has(t, "copy ယူလို့မရ", "copy မရ", "copy ယူမရ",
           "copy ကူးမရ", "ကူးလို့မရ"):
        out.add("copy_fail")
    # Download link: "outline pc download linkလေးရမလား" /
    # "Shadowsocksဒေါင်းရမလား" — where to get the app.
    if has(t, "download link", "download လင့်", "ဒေါင်းလုပ်",
           "download", "pc download", "desktop link",
           "ဒေါင်းရမလား", "ဒေါင်းရမလဲ", "ဒေါင်းရမလာ"):
        out.add("download_link")
    # Resend my key: "Key လေး ပို့ပေးပါဗျ" / "လင့်ပို့ပေးပါဦး" —
    # re-send the bought key. Checked BEFORE paid_claim ("ပို့ထား"
    # misfire) and before buy in decide().
    if has(t, "ကီးပို", "ကီးပို့ပေး", "key ပို့ပေး", "ကီးလေး ပို့ပေး",
           "key လေး ပို့ပေး", "ပြန်ပို့ထား", "ပြန်ပို့ပေး",
           "ကီးပြန်ပို့", "key ပြန်ပို့", "လင့်က", "လင့်လေး",
           "အမြန်လေးပို့ပေး", "အမြန်ပို့ပေး",
           "လင့်ပို့", "လင့်ပို့ပေး", "key လေးပို့", "ကီးလေးပို့",
           "ကီးလေးပို့ပေး"):
        out.add("resend_key")
    # Send-the-key ask: "keyပို့ပေးပါဦး" / "TH key ပို့ပေးဖို့
    # ပြောတာပါ" (key-anchored; bare "ပို့ပေးပါဦး" stays
    # ambiguous with trial).
    if has(t, "keyပို့ပေး", "ကီးပို့ပေး", "ကီး ပို့ပေး",
           "key ပို့ပေးဖို့", "ကီးပို့ပေးဖို့", "keyပို့ပေးဖို့"):
        out.add("send_key_ask")
    # Multi-key order: "Key 2 ခုလေ" / "SG key ၂ခု" — ask for
    # the names + plan. Key-anchored only.
    if has(t, "2key", "2 key", "key 2 ခု", "ကီး 2 ခု", "ကီး ၂ ခု",
           "key ၂ ခု", "key ၂ခု", "key၂ခု", "ကီး၂ခု", "key2ခု",
           "ကီး2ခု", "key 2ခု", "ကီး 2ခု"):
        out.add("multi_key")
    # Delegation: "အဆင်ပြေတဲ့နာမည်နဲ့ရပါတယ်" / "ဘယ်ဟာဖြစ်ဖြစ်
    # ပို့ခဲ့ပါ" — you choose. Handler defaults SG / display name.
    if has(t, "အဆင်ပြေတဲ့နာမည်", "အဆင်ပြေတာပေး", "ဘယ်ဟာဖြစ်ဖြစ်",
           "ဘယ်နာမည်ဖြစ်ဖြစ်", "အဆင်ပြေတာပို့"):
        out.add("any_ok")
    # Service / guarantee: "၃ လ အတွင်း key အဆင်မပြေရင် ဘယ်လို
    # service ရှိလဲ" / "အာမခံ ရှိလား" — free check + free swap.
    if has(t, "service", "အာမခံ", "service ရှိလဲ"):
        out.add("service_ask")
    # Free-month ask: "2လ ၁လ free မရဘူးလား" — no free month;
    # never trial keys for this.
    if has(t, "လ free", "လစာ free", "free မရ", "free ရလား"):
        out.add("free_month_ask")
    # Account access: "အဲ့ key ဝယ်တဲ့ acc က ဝင်မရတော့လို့" —
    # cannot log into the buying account; verify ownership first,
    # never promise a swap unverified.
    if has(t, "acc က ဝင်မရ", "အကောင့်ဝင်မရ", "account ဝင်မရ",
           "acc ဝင်မရ", "အကောင့် ဝင်မရ"):
        out.add("account_ask")
    # Slip-note apology: "sry bro ဆုံးအောင်မဖတ်မိဘဲ outline
    # ရေးမိသွား" — reassure, owner still verifies the slip.
    if has(t, "ရေးမိသွား", "မဖတ်မိဘဲ"):
        out.add("slip_note_apology")
    # Try-then-report: "သုံးကြည့်ပြီးပြန်ပြောလို့ရမလား"
    if has(t, "ပြန်ပြောလို့ရမလား", "သုံးကြည့်ပြီး ပြန်ပြော",
           "သုံးကြည့်ပြီး ပြန်ပြော"):
        out.add("try_report")
    # Retest question: "Test ပြန်စမ်းပေးရမှာလား"
    if has(t, "ပြန်စမ်းပေးရမှာလား", "test ပြန်စမ်း"):
        out.add("retest_ask")
    if has(t, "ဝယ်မယ်", "ဝယ်ချင်တယ်", "ဝယ်ချင်လို့", "ထပ်ဝယ်", "ယူမယ်",
           "ယူပါမယ်", "ယူပါ", "လိုချင်တယ်", "buy", "ဝယ်လို့ရ", "ဝယ်မို့",
           "ဝယ်မလို့", "သက်တမ်းကုန်", "ကုန်တော့", "ကုန်တာ",
           # (v1.2.15) Polite buy forms (Thar Latt 2026-12-03 20:18:
           # "Key အသစ်ဝယ်ပါမယ်" got the unknown fallback — "ဝယ်ပါမယ်"
           # and "ဝယ်ချင်ပါတယ်" carry no "ဝယ်မယ်"/"ဝယ်ချင်တယ်"
           # substring) and the trial take (H Mk 2026-12-03 17:00:
           # "အဲ့တာယူ" after trialing — take THAT one — got the
           # fallback; the buy flow then asks server/months, since
           # the bot serves all three trial keys and cannot know
           # which one was tried).
           "ဝယ်ပါမယ်", "ဝယ်ချင်ပါတယ်",
           "အဲ့တာယူ", "အဲ့ဒါယူ", "အဲ့တာပဲယူ", "အဲ့ဒါပဲယူ",
           # (v1.2.16) Dec 4 @KHP25: "ယူချင်တယ်" (want to take)
           # and "ယူလို့ရ" (can I take it — Htet Lin Aung
           # "အခု ယူလို့ရလား") are the same buy ask.
           "ယူချင်တယ်", "ယူလို့ရ",
           # (v1.2.17) Dec 5–11 teaching: want-forms, digit-၀
           # typos ("ကီး၀ယ်မယ်" — ၀ is a digit, not ဝ), short
           # vowels, spaced forms, future forms.
           "လိုချင်လို့", "လိုချင်ပါတယ်", "လိုချင်ပါ",
           "ထက်ဝယ်", "ထက်ဝယ်ချင်",
           "၀ယ်မယ်", "၀ယ်ချင်လို့", "၀ယ်ချင်တယ်", "၀ယ်မု့",
           "၀ယ်မို့", "ထပ်၀ယ်", "ထပ်ယူ", "ကုန်သွားတာ",
           "ဝယ်ချင်လို", "ဝယ်ချငိ", "ဝယ်သုံးမှာ", "ဝယ်သုံးမယ်",
           "ဝယ်ချင်တာ", "ထပ်ရချင်",
           "ဝယ် မယ်", "ယူ မယ်", "ရောင်းပေးပါဦး"):
        out.add("buy")
    # (v1.2.17) Expiry words alone no longer imply buy when the
    # customer is ASKING ("သက်တမ်းကုန်တာလား စစ်ကြည့်သေးလား" /
    # "သက်တမ်းကုန်ပီလား") — the expiry/check reply answers.
    # A plain "သက်တမ်းကုန်တော့မယ်" (about to expire, renewing)
    # still starts the buy flow.
    if has(t, "သက်တမ်းကုန်", "ကုန်တော့", "ကုန်တာ") and not has(
            t, "စစ်", "လား", "ကုန်ပီ", "ကုန်ပြီ", "ကုန်ခါနီး"):
        out.add("buy")
    elif "expiry_ask" in out or "check_ask" in out:
        # The expiry-word buy trigger inside the main list above
        # ("သက်တမ်းကုန်" / "ကုန်တာ") must not turn a check
        # question into a sale.
        if not has(t, "ဝယ်မယ်", "ဝယ်ချင်", "ယူမယ်", "ထပ်ဝယ်",
                   "လိုချင်", "buy", "ဝယ်လို့ရ", "ဝယ်မို့",
                   "ဝယ်မလို့", "ယူပါမယ်", "ယူပါ", "ထက်ဝယ်",
                   "၀ယ်မယ်", "ထပ်၀ယ်", "ထပ်ယူ"):
            out.discard("buy")
    # (v1.2.16) Dec 4 @KHP25: "Key. လုပ်ပေးပါဦး" (Naing Htay Lin
    # 13:00 — "please make the key") and "ကီး ထုတ်ပေး" got the
    # unknown fallback — "လုပ်ပေး"/"ထုတ်ပေး" is how buyers ask for
    # a key to be issued. Guarded: with "အစမ်း" present it is a
    # trial-key ask ("အစမ်းကီး ထုတ်ပေးပါဦး"), never a purchase.
    # Bare "ထုတ်ပေးပါဦး" is deliberately NOT here at all: without
    # ကီး/key it is ambiguous with the trial ask.
    if "အစမ်း" not in t and has(t, "ကီးလုပ်ပေး", "ကီး လုပ်ပေး",
                                 "key လုပ်ပေး", "ကီးထုတ်ပေး",
                                 "ကီး ထုတ်ပေး", "key ထုတ်ပေး",
                                 "လုပ်ပေးပါဦး",
                                 # (v1.2.17) Short-vowel "ကီထုတ်ပေးဦး"
                                 "ကီထုတ်ပေး", "ကီလုပ်ပေး"):
        out.add("buy")
    # (v1.2.17) "Key ဝယ်ထားတာလေး လုပ်ပေးပါဦး" — already paid,
    # awaiting the key: key_not_received, never a fresh buy.
    if "ဝယ်ထားတာ" in t and has(t, "လုပ်ပေးပါဦး", "ထုတ်ပေး"):
        out.discard("buy")
        out.add("key_not_received")
    if has(t, "ဈေး", "စျေး", "price", "ဘယ်လောက်",
           # (v1.2.17) Typo "ဘယ်ေလာက်" and "တသောင်း" price
           # confirmation ("3 လ တသောင်းလေးရသေးတယ်မလား").
           "ဘယ်ေလာက်", "တသောင်း", "တစ်သောင်း"):
        out.add("price")
    # "How long?" — checked BEFORE price in decide(), because
    # "ဘယ်လောက်ကြာမလဲ" contains "ဘယ်လောက်" and must never return
    # the price list mid-flow (live-test bug 2026-12-03).
    if has(t, "ဘယ်လောက်ကြာ", "ကြာလိုက်တာ", "ကြာတယ်", "ဘယ်တော့ရ",
           "ကြာနေတယ်", "ကြာနေပြီ", "ဘယ်လောက်စောင့်",
           # (v1.2.17) Typo'd how-long + reply nudges
           # ("ပြန်ပြောပေးအုန်း" — the how_long apology fits).
           "ဘယ်ေလာက်ကြာ", "ပြန်ပြောပေး", "ပြန်ဖြေပေး"):
        out.add("how_long")
    # (v1.2.17) Delegation forms ("ပေးချင်လို့" / "အဆင်ပြေ
    # မယ်ထင်တာ") suppress paid_claim: "ပို့ထားပေးပါ" there is
    # "send one for them", not "I already paid".
    if not has(t, "ပေးချင်လို့", "အဆင်ပြေမယ်ထင်တာ") and has(
            t, "လွှဲပြီးပြီ", "ပို့ပြီးပြီ", "ပေးပြီးပြီ", "paid",
            "လွှဲပြီး", "လွဲထားတယ်", "လွှဲထားပါ", "လွှဲလိုက်ပြီ",
            "ပို့ထား", "လွှဲထား", "လွဲထား", "လွှဲပြီးပါ", "ပို့ပြီးပါ",
            "ပေးပြီးပါ",
            # (v1.2.17) လွဲ-spellings, ပါ-infix, double-း typo,
            # already-bought forms.
            "လွဲလိုက်", "လွဲပြီး", "လွဲလိုက်ပါပြီ", "လွှဲလိုက်ပါပြီ",
            "လွဲလိုက်ပါ", "လွှဲလိုက်ပါ", "လွှဲပြီးပါပြီ",
            "လွဲပြီးပါပြီ", "လွဲပိသား", "လွဲပြီးသား", "လွှဲပြီးသား",
            "လွဲပိပြီ", "လွှဲပိသား", "လွဲးထား", "လွှဲးထား",
            "လွဲပေးလိုက်ပီ", "လွှဲပေးလိုက်ပီ", "လွဲလိုက်ပီ",
            "လွှဲလိုက်ပီ", "ဝယ်ထားတာ", "ဝယ်ထားတယ်",
            "ဝယ်ထားပါ"):
        out.add("paid_claim")
    if has(t, "လွှဲမယ်", "ပေးမယ်", "မနက်ဖြန်", "ညနေ", "pay tomorrow",
           "will pay"):
        out.add("pay_promise")
    if has(t, "အကြွေး", "အကြွေးနဲ့", "credit", "ချေးပေး", "ခေတ္တယူ"):
        out.add("credit")
    # Credit DURATION question (v1.2.14, live 2026-12-04 01:42:
    # "အကြွေးတလအထိရတာလား" — "can credit last up to one month?" —
    # was misread as a 1-month PLAN ("1 လ ယူမယ်နော်") and the bot
    # started a sale the buyer never asked for. The "တလ" in a
    # credit question is the DURATION being asked about, never a
    # plan choice — credit words win. It fires only on a real
    # duration question: a duration word ("တလ" / "ဘယ်နှရက်" /
    # "ဘယ်လောက်ကြာ") plus a question marker ("အထိ" / "ရတာလား"),
    # or a bare duration word with no buy words ("အကြွေးတလ").
    # A buy-on-credit message ("အကြွေးနဲ့ ၁ လယူမယ်") still uses
    # it as the plan — it carries buy words, so it is not a
    # question. And "အကြွေး ၃ လရလား" is a plan question too
    # (3 months is a plan length, not a credit period), so "၂ လ" /
    # "၃ လ" are deliberately NOT duration words here.
    _credit_word = has(t, "အကြွေး", "credit")
    _duration_word = has(t, "တလ", "တစ်လ", "1 လ", "၁ လ",
                         "1လ", "၁လ", "ဘယ်နှရက်", "ဘယ်နှစ်ရက်",
                         "ဘယ်လောက်ကြာ")
    _duration_q = has(t, "အထိ", "ရတာလား", "ရလား", "ရတာလဲ",
                      "ရမလဲ", "ရလဲ")
    _buy_words = has(t, "ယူမယ်", "ဝယ်မယ်", "ဝယ်ချင်တယ်",
                     "လိုချင်တယ်", "ယူပါ", "ယူပါမယ်", "ထပ်ဝယ်",
                     "ထုတ်ပေး", "ယူချင်တယ်")
    if _credit_word and ((_duration_word and _duration_q)
                         or (_duration_word and not _buy_words)):
        out.add("credit_duration")
    # Late-payment promise (v1.2.14, live 2026-12-04 01:42: a
    # credit buyer said "လကုန်မှပေးမယ်" and the bot answered
    # "ရပါတယ်နော်" — month-end is NEVER acceptable, credit is
    # 3 days max. Needs BOTH a late date and a pay word, so a
    # plain "လကုန်" (month-end, no payment) or a tomorrow promise
    # ("မနက်ဖြန် ပေးမယ်" — within 3 days) never fires this.
    _late_date = has(t, "လကုန်", "လဆုံး", "နောက်လ", "နောက်တစ်လ",
                     "month-end", "month end", "end of month",
                     "next month", "later")
    _pay_word = has(t, "ပေးမယ်", "ပေးပါ့မယ်", "လွှဲမယ်",
                    "လွှဲပါ့မယ်", "ပေးမည်", "လွှဲမည်",
                    "ပေးတော့မယ်", "လွှဲတော့မယ်", "ပေး", "လွှဲ",
                    "pay", "will pay")
    if _late_date and _pay_word:
        out.add("late_pay")
    if has(t, "နောက်ကျ", "နောက်ကျတယ်", "စိတ်ပျက်", "မပြန်ဘူး",
           "မဖတ်ဘူး", "မဖြေဘူး", "စောင့်နေရ", "လီး", "လိုးမ",
           "အဆင်မပြေ",
           # (v1.2.17) "မေးတာတခြား ဖြေတာ တခြား" / "စိတ်ဆင်းရဲ" /
           # "စာလေးတေကိုသေချာဖတ်ပီး reply ပြန်စေချင်တာ"
           "မေးတာတခြား", "ဖြေတာတခြား", "စိတ်ဆင်းရဲ",
           "သေချာဖတ်"):
        out.add("complaint")
    # "It works now" — a customer confirming the key connects. Must
    # NOT match "အဆင်မပြေ" (guarded by the မပြေ check).
    # (v1.2.16) Dec 4 @KHP25: Closer TOme "ရပီ မှားချိတ်တာ" (got it,
    # had connected wrongly — self-resolved) got the unknown
    # fallback. The short "ရပီ"/"ရပြီ"/"ရပါပြီ" (got it) is the
    # same confirmation in fewer words; "မှားချိတ်" (connected
    # wrongly) implies it works now.
    if "မပြေ" not in t and has(t, "အဆင်ပြေတယ်", "အဆင်ပြေသွားပြီ",
                                "သုံးလို့ရတယ်", "ရသွားပြီ", "ချိတ်ရပြီ",
                                "ချိတ်သွားပြီ", "သုံးရပြီ",
                                "ရပီ", "ရပြီ", "ရပါပြီ", "မှားချိတ်",
                                # (v1.2.17) Dec 5–11 works-ok forms
                                "အဆင်ပြေပါတယ်", "အဆင်ပြေပါပြီ",
                                "ရသွားပါပီ", "ရသွားပါပြီ",
                                "ချိတ်လို့ရတယ်", "ချိတ်ရတယ်",
                                "သုံးလို့ရပါတယ်", "ပြန်ရတယ်",
                                "ပြန်ရသွားတယ်", "ချိတ်တယ်",
                                "ပြန်ရသွားပီ", "ရသွားပီ",
                                "နဲ့ဆိုရတယ်"):
        out.add("works_ok")
    # One key on two phones? (real question from Soe Tint 2026-11-22)
    # (v1.2.16) Dec 4 @KHP25: Naing Htay Lin asked for "2Device"
    # and Su Sandar Tun asked "၂ ယောက် သုံးလို့ရလား" (can two
    # people use it) — both got the unknown fallback. The same
    # reply answers both: one key, shared GB pool. "device" alone
    # is deliberately NOT a keyword — "device မှာ မပေါ်ဘူး" is a
    # not-working complaint, not a sharing question.
    if has(t, "ဖုန်း ၂ လုံး", "ဖုန်း 2 လုံး", "ဖုန်းနှစ်လုံး",
           "ဖုန်း နှစ်လုံး", "ဖုန်းဘယ်နှစ်လုံး", "ဖုန်း ဘယ်နှစ်လုံး",
           "2 device", "2device", "device 2", "device ၂", "၂ device",
           "device နှစ်",
           "၂ ယောက်", "2 ယောက်", "နှစ်ယောက်",
           # (v1.2.17) Device-count questions: "Device ဘယ်နှစ်ခု
           # သုံးလို့ရလဲ", "Devices 3ခုထိသုံးရလား", "Device
           # 10လုံးသုံးလို့ရတယ်ဆို", "ဖုန်း ၃ လုံး" (the real limit).
           "device ဘယ်နှစ်", "device ဘယ်နှစ်ခု",
           "device ဘယ်နှစ်လုံး", "devices ဘယ်နှလုံး",
           "device ဘယ်နှလုံး", "devices ဘယ်နှစ်လုံး",
           "ဘယ်နှစ်ခု သုံးလို့ရ", "ဘယ်နှစ်လုံး သုံးလို့ရ",
           "ဖုန်း ၃ လုံး", "ဖုန်း 3 လုံး", "ဖုန်းသုံးလုံး",
           "ခုထိ သုံးရလား", "ခုထိသုံးရလား", "လုံးထိ",
           "လုံးစာ"):
        out.add("multi_device")
    # (v1.2.17) device+လုံး+သုံး rule: "device 10 လုံးလောက်
    # သုံးချင်တာ" — a device-count wish, never works_ok.
    if "device" in t and "လုံး" in t and "သုံး" in t:
        out.add("multi_device")
    # Mytel Pay (v1.2.15, live 2026-12-03 05:49: "mytel ရလား" got
    # the unknown fallback once Gemini was removed — a payment
    # question must never fall to the fallback. Mytel Pay is NOT
    # accepted; only KPay + Wave. A separate intent so decide()
    # can say so plainly instead of just listing the numbers.
    # ("mytelpay" also fires payment_methods via "pay" — decide()
    # checks mytel_ask first.)
    # (v1.2.17) Payment-only guard: "Mytel နဲ့ဘယ်ဟာအဆင်ပြေမလဲ"
    # asks which server works best on the Mytel NETWORK — the
    # Mytel Pay refusal must not answer it (server_choice does).
    if has(t, "mytel") and has(t, "pay", "ပေး", "ငွေ", "လွှဲ",
                                "ပို့", "mytelpay", "ရလား"):
        out.add("mytel_ask")
    # Payment methods (v1.2.10, live 2026-12-03 23:17: "ဘာနဲ့ငွေပို့ရမလဲ"
    # mid-buy-flow got the generic fallback — "ငွေပို့" matched NO rule
    # and the AI call failed. A payment question is a core buy
    # question: it must NEVER fall to AI or the fallback. The keyword
    # set is deliberately wide — how to send money, the account
    # numbers, the word for money itself. "လွှဲပြီးပြီ" (paid_claim)
    # is NOT here: it says the money was ALREADY sent, so decide()'s
    # paid_claim branch (which runs first) answers it, never this one.
    # (v1.2.11, live 2026-12-03 23:31: "ဖေး" (pay shorthand) and a
    # bare "နံပါတ်" (number) bypassed the rule and got a vague AI
    # deflection / the fallback instead of the numbers. "ဖေး",
    # "pay", "နံပါတ်" and bare "လွှဲ" close those phrasings — the
    # only numbers this bot ever gives ARE the payment numbers.)
    if has(t, "ငွေပို့", "ငွေလွှဲ", "ဘယ်လိုပေး", "ပိုက်ဆံ", "kpay",
           "wave", "payment", "ဘာနဲ့ပေး", "ဘာနဲ့လွှဲ", "ဘယ်လိုလွှဲ",
           "ငွေပေးနည်း", "လွှဲနည်း", "ဘယ်အကောင့်", "အကောင့်နံပါတ်",
           "how to pay", "ဖေး", "pay", "နံပါတ်", "လွှဲ",
           # (v1.2.16) "kpy" — the customer's shorthand/typo for
           # KPay (Nwe Lay 2026-12-04 22:49: "kpy ပြန်ပေးပါအုံး").
           "kpy", *(("aya", "ayapay") if IS_WWW else ())):
        out.add("payment_methods")
    if has(t, "kpay", "wave", "ငွေလွှဲ", "ဘယ်လိုပေး", "how to pay",
           "payment", "slip", *(("aya", "ayapay") if IS_WWW else ())):
        out.add("pay_how")
    if has(t, "ဆာဗာတွေ", "ဘာဆာဗာ", "ဆာဗာဘာလဲ", "ဆာဗာရှိလဲ",
           # (v1.2.15) The plain "which server?" form — "ဘယ်ဆာဗာ"
           # got the unknown fallback; it asks the same question as
           # "ဘာဆာဗာတွေရလဲ".
           "ဘယ်ဆာဗာ"):
        out.add("servers_ask")
    # Key availability (v1.2.16, live 2026-12-04: Htet Lin Aung
    # "SG key ရှိသေးလား" / "key ရောင်းသေးလား" got the unknown
    # fallback — asking whether keys are available NOW, not the
    # price list). Guarded: "မရှိသေးလား" (isn't it there yet) and
    # "မရောင်းသေးလား" are key-not-received questions, never this.
    if ("မရှိ" not in t and "မရောင်း" not in t
            and has(t, "ရှိသေးလား", "ရောင်းသေးလား",
                    "ရောင်းနေသေးလား",
                    # (v1.2.17) "မရတော့တာလား" — is it no longer
                    # available (was a not_working misfire).
                    "မရတော့တာလား", "မရတော့လား")):
        out.add("availability")
    if has(t, "နေကောင်း"):
        out.add("how_are_you")
    if has(t, "ဘာတွေလဲ", "ဘာလဲကွာ", "ဘာလဲ", "ဘာတုန်း",
           "ဘာဖြစ်တာလဲ",
           # (v1.2.15) "What are you saying?" (H Mk 2026-12-03 17:00:
           # "ဘာတွေပြောနေတာလဲ" got the unknown fallback — the
           # confused apology fits it, not the buy menu).
           "ဘာတွေပြော", "ဘာပြောနေ",
           # (v1.2.17) "ဘာကိုလဲရှင့်" / "နားကို မလည်တော့ဘူး" /
           # "သေချာလေးပြောပေးပါအုံး"
           "ဘာကိုလဲ", "နားမလည်", "မလည်တော့ဘူး",
           "ဘာပြန်ပြောရမှန်း", "သေချာပြောပေး",
           "သေချာလေးပြောပေး", "ရှင်းပြပေး"):
        out.add("confused")
    # "I already told you" (v1.2.3, Koko Aung 2026-12-01 23:08:
    # "ပြောထားတယ်လေ" got the unknown fallback, which asked about
    # buying as if nothing had been said). Apologise briefly and ask
    # them to repeat it — never the buy menu, never a slip nudge.
    # (v1.2.15) The repeat frustration (Nway Oo Aung 2026-12-03
    # 15:00: "ခဏခဏ ပြန်ဖြေနေရတယ်" — having to answer again and
    # again — got the fallback; "ပြန်ဖြေနေ" / "ထပ်ဖြေ" is the same
    # complaint in other words.)
    if has(t, "ပြောထားတယ်", "ပြောပြီးသား", "ပြောထားပါ", "ပြောပြီးပြီ",
           "ပြန်ဖြေနေ", "ထပ်ဖြေ"):
        out.add("already_told")
    if has(t, "မင်္ဂလာပါ", "hello", "hi", "ဟိုင်း",
           # (v1.2.17) Bare "မင်္ဂလာ" and typo "မဂ်လာ"
           "မင်္ဂလာ", "မဂ်လာ"):
        out.add("greeting")
    # Acknowledgment (v1.2.4, user 2026-12-03 18:35, live test:
    # "thank you." got the unknown fallback — "thank you" was not
    # in the list and the trailing period broke the exact match.
    # Trailing punctuation is stripped, so "thank you." / "thanks!"
    # / "ဟုတ်ကဲ့ပါ။" all count. Mirrors the manual loop's ack list.)
    ack_words = ("hok", "ok", "okay", "yes", "yeah", "yep", "ဟုတ်",
                 "ဟုတ်ကဲ့", "ဟုတ်တယ်", "အိုကေ", "u pp bya",
                 "thanks", "thank", "thank you", "ကျေးဇူး", "ကျေးဇူးပါ",
                 "👍", "🙏", "😊", "ok ပါ", "ဟုတ်ကဲ့ပါ", "ဟုတ်ကဲ့ဗျ",
                 "ဟုတ္ကဲ့",
                 # (v1.2.10, live 2026-12-03 23:16: a bare "အေး" got the
                 # generic fallback — it was not in the list, so it
                 # went to the AI layer and the AI call failed. A bare
                 # acknowledgment is a rule, never an AI call.)
                 "အေး", "အေးပါ",
                 # (v1.2.17) Dec 5–11 ack forms: thanks variants,
                 # typo "ကျေဇူး", "ရတယ်ရှင့်" delegation-ack.
                 "ကျေးဇူးတင်ပါတယ်", "ကျေးဇူးတင်ပါတယ်ဗျ",
                 "ကျေးဇူးတင်ပါတယ်ရှင့်", "ကျေးဇူးပါဗျ",
                 "ကျေးဇူးပါရှင့်", "ကျေဇူး", "ကျေဇူးပါ",
                 "ဟုဆရာ", "ဟုကဲ့ပါ", "ဟုကဲ့ပါဗျ", "ဟုတ်ဗျ",
                 "ဟုတ်ကဲ့ပါဗျာ့", "ဟုတ်ကဲ့ပါအစ်ကို",
                 "ရတယ်", "ရတယ်ရှင့်", "ရပါတယ်ရှင့်", "ရတယ်ဗျ",
                 "ကျေဇူးအထူးပါဗျာ့", "ကျေးဇူးအထူးပါ")
    # Canonicalize BOTH sides (v1.2.10): the input is already norm()ed
    # (virama -> asat) but the literals were compared raw — so the
    # virama literal "ဟုတ္ကဲ့" above could NEVER match, and a
    # virama-typed "အေး" would miss too. has() canonicalizes its
    # literals the same way; this list now does too.
    ack_set = {_canon(w) for w in ack_words}

    def _ack_line(ln):
        # (v1.2.17) Strip what real acks carry around the ack
        # word: a leading "ဟုတ် "/"ဟုတ်ကဲ့ "/"ဟု ", trailing
        # "ဗျ"/"ရှင့်"/"နော်"/"အစ်ကို"/"အစ်မ", trailing emoji,
        # and a "သုံးကြည့်လိုက်မယ်နော်" tail ("ကျေးဇူးပါရှင့်
        # သုံးကြည့်လိုက်မယ်နော်"). Whole-line matching stays —
        # only the wrappers come off.
        s = ln.strip().lower().strip(".,!?…။၊")
        for tail in ("သုံးကြည့်လိုက်မယ်နော်", "သုံးကြည့်လိုက်မယ်နော်",
                     "သုံးကြည့်မယ်နော်", "သုံးကြည့်လိုက်မယ်"):
            if s.endswith(_canon(tail)):
                s = s[:-len(_canon(tail))].strip()
        s = re.sub(r"[\U0001F300-\U0001FAFF☀-➿️\s]+$",
                   "", s)
        for pre in ("ဟုတ်ကဲ့ ", "ဟုတ် ", "ဟု "):
            if s.startswith(_canon(pre)):
                s = s[len(_canon(pre)):].strip()
                break
        for suf in ("အစ်ကို", "အစ်မ", "ရှင့်", "ဗျ", "နော်"):
            if s.endswith(_canon(suf)) and len(s) > len(_canon(suf)):
                s = s[:-len(_canon(suf))].strip()
                break
        return s.strip(".,!?…။၊ ")

    lines = [_ack_line(ln) for ln in norm(text).split("\n")
             if ln.strip()]
    if lines and all(_canon(ln) in ack_set for ln in lines):
        out.add("ack")
    # (v1.2.17) Mixed-message guards: a complaint/not-working
    # message must never get the glad-it-works reply, and a trial
    # MENTION inside one is not a trial request.
    if "not_working" in out:
        out.discard("works_ok")
    if ("not_working" in out or "complaint" in out) and not has(
            t, "အစမ်းကီးပေး", "အစမ်းကီးပို့", "trial ပေး",
            "အစမ်းပေး", "အစမ်းကီးယူ"):
        out.discard("trial")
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


def myanmar_digits(n):
    """1234 -> ၁၂၃၄ (Myanmar digits, for customer-facing numbers)."""
    return str(n).translate(str.maketrans("0123456789", "၀၁၂၃၄၅၆၇၈၉"))


def _plan_gb(months):
    return PLANS[months][0] // GB


def _plan_price_mm(months):
    return myanmar_digits(f"{PLANS[months][1]:,}")


def price_short():
    # First three tiers, as v1.4.0 (KHP 4/5/6 and WWW 6 live in
    # the menu price list, not in these short replies).
    lines = [f"{myanmar_digits(m)} လ {_plan_gb(m)}GB က "
             f"{_plan_price_mm(m)} ကျပ်"
             for m in sorted(PLANS)[:3]]
    return "\n".join(lines) + " ပါ။"


def pay_methods_line():
    """'KPay / Wave' (KHP) / 'KPay / Wave / AYApay' (WWW)."""
    return " / ".join(label for label, _n, _p, _a in PAYMENT_METHODS)


# The payment numbers block — ONE source of truth (v1.2.10):
# payment_methods_reply and the Mytel answer share it, so the
# numbers can never drift between two copies.
PAYMENT_DETAILS = (
    "\n".join(f"💳 {label} — {num} ({payee})"
              for label, num, payee, _a in PAYMENT_METHODS)
    + "\n\nလွဲပြီးရင် slip လေး ပို့ပေးပါဗျ 🙏\n\n"
    "Note မှာ \"Payment\" ပဲ ရေးပေးပါနော်။")


def payment_methods_reply(head):
    """The payment details (v1.2.10): KPay + Wave numbers, slip
    request, note "Payment". ONE source of truth for the
    payment_methods and pay_how rule replies — the numbers must
    never drift between two copies."""
    return (pick(f"{head}၊ ရပါတယ်ဗျ 😊\n\n",
                 f"{head}၊ ဟုတ်ကဲ့ဗျ 😊\n\n")
            + PAYMENT_DETAILS)


# Greeting introduction (v1.2.4, user 2026-12-03 18:28, live test:
# a bare "hi" got only "ရပါတယ်ဗျ 😊 တစ်ခုခု လိုရင် ပြောပေးပါနော်။"
# — no introduction at all. His order: "hi လာရင် မိတ်ဆက်ကို
# ကောင်းကောင်းပြောရမယ်လေ"). Every greeting gets this ONE message:
# who the bot is, what it sells, the three servers, the prices,
# trial keys, and what to do next. No trial-key links — /start
# already shows them.
GREETING_INTRO = (
    f"မင်္ဂလာပါဗျ 😊 ကျွန်တော် {BOT_DISPLAY} ပါဗျ — Outline VPN "
    "ကီးလေးတွေ ရောင်းပေးပါတယ်ဗျ။\n\n"
    "SG 🇸🇬 / JP 🇯🇵 / TH 🇹🇭 ၃ ခုရှိပါတယ်ဗျ။\n"
    + price_short() + "\n\n"
    "အစမ်းကီးလေးလည်း အရင် စမ်းကြည့်လို့ရပါတယ်ဗျ 😊 "
    "ဝယ်ချင်ရင် 'ကီးဝယ်ချင်လို့' လို့ ပြောပေးပါနော်။")


# How-to for a FIRST-TIME buyer (SBH II pattern: the key goes alone,
# the how-to follows as its own message). TG-adapted from the user's
# SBH how-to template: COPY CODE instead of long-press, because the
# key arrives in a code block. ONE message, steps in order — the KHP
# thread taught that a split how-to with skipped steps reads like a
# robot (2026-11-22 21:30).
HOW_TO_TG = (
    "❤️ Outline app ထဲ ကီးထည့်နည်း ❤️\n\n"
    "၁။ အပေါ်က ကီးလေးကို COPY CODE နှိပ်ပြီး ကူးပါဗျ\n"
    "၂။ Outline VPN app ကို ဖွင့်ပါ (မရှိသေးရင် Play Store / App Store ကနေ "
    "Outline VPN လို့ ရိုက်ရှာပြီး download လုပ်ပါဗျ)\n"
    "၃။ အပေါ်ညာဘက်ထောင့်က + ကို နှိပ်ပါ\n"
    "၄။ ကျလာတဲ့ အကွက်ကို ဖိပြီး Paste ကို နှိပ်ပါ\n"
    "၅။ CONFIRM ကို နှိပ်ပါ\n"
    "၆။ CONNECT ကို နှိပ်ပါ — အလယ်က အဝိုင်းလေး အစိမ်းရောင် ပြောင်းသွားရင် "
    "သုံးလို့ရပါပြီ 😊\n\n"
    "နီနေတယ်ဆိုရင် ကီး copy ကူးတာ အကုန်မပါလာလို့ပါဗျ — COPY CODE ကနေ "
    "ပြန်ကူးကြည့်ပါနော်။")


def pick(*variants):
    """Pick one reply variant at random so repeated replies don't read
    like a recording. Meaning is identical across variants."""
    return random.choice(variants)


def thank_you(form, server, months, named, old_slip=False):
    f = form_of(form)
    head = f"{f} ရေ၊" if f else ""
    # Plain delay apology only (v1.2.4, user 2026-12-03 18:34: the
    # Tazaungdaing festival excuse was removed — it ended about
    # 2 weeks ago. No reason is invented.)
    apology = ("စောင့်နေရတာ တောင်းပန်ပါတယ်နော် 🙏"
               if old_slip else "")
    blocks = [b for b in (head, apology) if b]
    blocks.append(f"အပေါ်က {server} ကီးလေးက {months} လ အပြည့် "
                  f"({named} အထိ) ပေးထားပါတယ်နော်။")
    blocks.append(pick("တစ်ခုခုအဆင်မပြေတာရှိရင် အချိန်မရွေး ပြောပါဗျ၊ "
                       "အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်၊ လိုအပ်ရင် "
                       "ကီးလည်း ပြောင်းပေးပါ့မယ်နော်။",
                       "တစ်ခုခုအဆင်မပြေရင် အချိန်မရွေး ပြောပေးနော်၊ "
                       "အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်ဗျ။",
                       "ကီးလေး သုံးလို့ အဆင်မပြေရင် ပြောပါဗျ၊ "
                       "အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်နော်။"))
    blocks.append(pick("ကျေးဇူးတင်ပါတယ်ဗျ 🙏", "ကျေးဇူးပါနော် 🙏", "ကျေးဇူးတင်ပါတယ်နော် 🙏"))
    return "\n\n".join(blocks)


CREDIT_DAYS = 3


def credit_deadline_str(ctx):
    """The payment deadline (dd/mm/yyyy) of the buyer's oldest
    unpaid credit entry, or None when there is none — the late-pay
    reply names the date when it is known, else the 3-day rule."""
    unpaid = (ctx or {}).get("unpaid_credit") or []
    days = [e.get("day3_ms") for e in unpaid if e.get("day3_ms")]
    if not days:
        return None
    try:
        return fmt_date_mm(datetime.datetime.fromtimestamp(
            min(days) / 1000, tz=MM))
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def credit_thank_you(form, server, months, named, price,
                     deadline_dt=None):
    f = form_of(form)
    head = f"{f} ရေ၊" if f else ""
    # (v1.2.14) The deadline IS the message. Credit is CREDIT_DAYS
    # max — the old line ("အဆင်ပြေတဲ့အချိန်မှ လွှဲပေးပါ") let a
    # buyer promise month-end (live 2026-12-04 01:42). The date is
    # the same day3 the credit tracker enforces (issue + 3 days);
    # callers pass it in, and the fallback computes it the same way.
    deadline_dt = deadline_dt or (now_mm() + datetime.timedelta(
        days=CREDIT_DAYS))
    blocks = [b for b in (head,) if b]
    blocks.append(f"အပေါ်က {server} {months} လ ကီးလေးက အကြွေးနဲ့ "
                  f"ပေးထားပါတယ်ဗျ 😊")
    blocks.append(f"{price:,} ကျပ်လေး ၃ ရက်အတွင်း "
                  f"({fmt_date_mm(deadline_dt)} နောက်ဆုံးထား) "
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
    blocks.append(f"အပေါ်က {server} ကီးလေးနဲ့ ပြောင်းပေးလိုက်ပါပြီ "
                  f"({named} အထိ) — အရင် ကီးလေးအစား ဒီကီးလေးပဲ သုံးပေးပါနော်။")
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
        # (v1.2.11: the bot chat has NO auto-reply — the old line
        # pointed customers at one that does not exist here. The
        # trial keys themselves follow in the next message; see
        # handlers on_photo server-down guard.)
        trial_line = (f"အခု ခဏတော့ {trials} အစမ်းကီးလေးတွေ "
                      f"သုံးကြည့်ပါဗျ 🙏 — ကီးလေးတွေ နောက်မက်ဆေ့ချ်မှာ "
                      f"ပို့ပေးပါ့မယ်။")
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
        ("၁ လ ၄၀၀၀ ကျပ် / ၂ လ ၇၀၀၀ ကျပ် / ၃ လ ၁၀၀၀ ကျပ်။"
         if not IS_WWW else
         " / ".join(f"{myanmar_digits(m)} လ "
                    f"{myanmar_digits(PLANS[m][1])} ကျပ်"
                    for m in sorted(PLANS)[:3]) + "။"),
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
      swap_ask / swap_issue / ai_reply / ai_reply_then_ask /
      reply_then_ask / trial_keys / none.
    trial_keys (v1.2.11): the bot's OWN trial keys — handlers send
    TRIAL_LINKS as code blocks. Never a pointer to an auto-reply.
    ai_reply (v1.2.5, pure rules since v1.2.12 — Gemini REMOVED
    2026-12-04 by user order): the pure-unknown fallback — handlers
    send replies[0] (the dictated fallback) verbatim, no AI call.
    The action name is historical. plan_hint = (months, server)
    when an issue/swap is decided.
    ai_reply_then_ask (v1.2.6, pure rules since v1.2.12): pure-
    unknown while a buy choice (server/months) is pending —
    handlers send a brief ack, then replies[1] (the pending
    question) once. replies[0] is the dictated fallback, used
    only when no buy choice is pending. The buy-flow state is
    kept.
    reply_then_ask (v1.2.10): the RULE-based twin — a real question
    (payment methods) while a buy choice is pending. handlers send
    replies[0] (the rule answer) first, then replies[1] (the pending
    question) once. No AI call is ever made for this action, so it
    can never fall back to the generic "don't understand" wording.
    The buy-flow state is kept."""
    form = customer.get("form")
    f = form_of(form)
    head = f"{f} ရေ" if f else ""
    slip_amount_months = None
    if slip_ocr and slip_ocr.get("amount_ks") in AMOUNT_TO_MONTHS:
        slip_amount_months = AMOUNT_TO_MONTHS[slip_ocr["amount_ks"]]
    has_slip = "slip" in intents
    # Freshness (v1.1.1, tightened v1.2.1): a stored months/server
    # from an earlier, finished flow is STALE — the bot once declared
    # "2 လ (SG) ယူမယ်နော်" from a months value left over from a
    # previous test session when the customer had only typed "SG",
    # and a stale awaiting_slip made it demand a slip for a plan the
    # customer never confirmed in this flow. A stored piece counts
    # ONLY when the bot just asked for the OTHER piece and the
    # customer answered it (expecting match), or the name answer
    # completed the plan in THIS flow (plan_fresh), or — for a held
    # verified slip — the stored plan was set FRESH in this flow
    # (plan_live: months stamped within MONTHS_FRESH_MS, e.g. the
    # buy:m: -> buy:s: taps minutes before the slip photo). A held
    # verified slip otherwise contributes only its amount (months
    # implied by what was paid) — never the stored months/server.
    # Everything below declares plans from the FRESH values only.
    text_months = ctx.get("text_months")
    text_server = ctx.get("text_server")
    expecting = ctx.get("expecting")
    # (v1.2.1) A stored plan counts only when it was set FRESH in
    # this flow — months stamped within MONTHS_FRESH_MS. Older, or
    # never stamped, is a leftover from an earlier session.
    plan_live = False
    _ms = ctx.get("months_ms")
    if _ms:
        try:
            plan_live = (int(now_mm().timestamp() * 1000) - int(_ms)
                         < MONTHS_FRESH_MS)
        except (TypeError, ValueError):
            plan_live = False
    if ctx.get("slip_verified"):
        fresh_months = text_months or slip_amount_months
        fresh_server = text_server
        if plan_live and months and server:
            # The stored plan was set fresh in THIS flow (a tap or
            # text minutes ago — e.g. buy:m: -> buy:s: -> slip
            # photo): it is the live plan the slip pays for, not a
            # leftover, so it may complete the verified slip.
            fresh_months = fresh_months or months
            fresh_server = fresh_server or server
    else:
        fresh_months = text_months
        fresh_server = text_server
    if expecting == "server" and text_server and months:
        fresh_months = months
    if expecting == "months" and text_months and server:
        fresh_server = server
    if ctx.get("plan_fresh") and months and server:
        # The name answer completed the plan (buy-for-other): the
        # stored months/server were confirmed in THIS flow.
        fresh_months = months
        fresh_server = server
    eff_months = fresh_months or slip_amount_months

    if "refusal" in intents:
        return ("reply_only",
                ["ဟုတ်ကဲ့ဗျ၊ ရပါတယ်နော်။\n\n"
                 "ကီးလေးတွေ ပိတ်ပေးလိုက်ပါပြီဗျ၊ "
                 "ငွေပေးစရာ မလိုတော့ပါဘူးနော်။\n\n"
                 "ကျေးဇူးတင်ပါတယ်ဗျ 🙏"],
                None)
    if "joke" in intents:
        # A refusal said as a joke (SBH II) — light reply, and the
        # keys stay exactly as they are. Never delete for a joke.
        return ("reply_only",
                [pick(f"{head}၊ ဟဟ 😄 စတာမှန်းသိပါတယ်နော် — ငွေလေးက "
                      f"အဆင်ပြေတဲ့အခါမှ လွှဲပေးပါနော်၊ အလျင်မလိုပါဘူးဗျ 🙏",
                      f"{head}၊ ဟီးဟီး စတာမှန်းသိပါတယ်နော် 😊 အဆင်ပြေတဲ့အခါမှ "
                      f"လွှဲပေးပါနော် — ကီးလေး သုံးလို့ အဆင်ပြေရဲ့လားဗျ 🙏")],
                None)
    if "blessing" in intents:
        return "reply_only", ["ကျေးဇူးတင်ပါတယ်ဗျ 🙏"], None
    if "goodnight" in intents:
        return "reply_only", ["ကောင်းသောညလေးဖြစ်ပါစေ"], None
    if "goodbye" in intents:
        # (v1.2.15) A farewell is a farewell — never the unknown
        # fallback, never a slip nudge, never a plan declaration.
        return ("reply_only",
                [pick("တာတာပါဗျ 😊 လိုအပ်ရင် အချိန်မရွေး လာပြောနော် 🙏",
                      "တာတာပါဗျ 😊 ကျေးဇူးတင်ပါတယ်နော် 🙏")],
                None)
    if "referral" in intents:
        # A referral is a thank-you, never the buy/trial menu.
        return ("reply_only",
                [f"{head}၊ ကျေးဇူးတင်ပါတယ်ဗျ 🙏 သူငယ်ချင်းတွေ လာဝယ်ရင် "
                 f"အဆင်ပြေအောင် ကူညီပေးပါ့မယ်နော် 😊"],
                None)
    if "scammer_ask" in intents:
        # An accusation needs a real human answer — deny calmly,
        # reassure, offer help. Never the slip nudge (v1.1.1).
        # (v1.2, user 2026-12-03 04:40) invite them to verify in
        # the official channels — every link below was resolved
        # live and is real: TG group t.me/khpgcpgroup, @KHP25, and
        # the two FB pages by Graph page id. The other CUS groups
        # have no public username, so they are named without a link
        # — never invent a URL.
        if IS_WWW:
            return ("reply_only",
                    ["မဟုတ်ပါဘူးဗျ 😊 ကျွန်တော်တို့က လူလိမ်မဟုတ်ပါဘူးနော် — "
                     f"{BRAND} ကို ရောင်းနေတာပါ၊ ဝယ်သူတွေ "
                     "အများကြီး ရှိပါတယ်ဗျ 🙏\n\n"
                     f"မယုံသေးရင် Admin @{OWNER_USERNAME} ဆီ "
                     "တိုက်ရိုက် မေးလို့ရပါတယ်ဗျ။\n\n"
                     "စိတ်ပူတာကို နားလည်ပါတယ်နော် — ကီးလေး သုံးလို့ "
                     "အဆင်မပြေတာ၊ ငွေနဲ့ ပတ်သက်ပြီး မေးချင်တာ ရှိရင် "
                     "ပြောပေးပါဗျ၊ သေသေချာချာ ရှင်းပြပေးပါ့မယ်နော်။"],
                    None)
        return ("reply_only",
                ["မဟုတ်ပါဘူးဗျ 😊 ကျွန်တော်တို့က လူလိမ်မဟုတ်ပါဘူးနော် — "
                 "KHP Outline VPN ကို နှစ်နဲ့ချီပြီး ရောင်းနေတာပါ၊ ဝယ်သူတွေ "
                 "အများကြီး ရှိပါတယ်ဗျ 🙏\n\n"
                 "မယုံသေးရင် Official Channel တွေမှာ သွားကြည့်လို့ရပါတယ်ဗျ — "
                 "Telegram Group: https://t.me/khpgcpgroup (KHP - OUTLINE KEY)၊ "
                 "KHP CUS GROUP နဲ့ အခြား CUS Group တွေမှာလည်း ဝယ်သူတွေ "
                 "အများကြီး ရှိပါတယ်ဗျ။ Telegram: https://t.me/KHP25\n"
                 "Facebook Page: https://www.facebook.com/114908534546345 "
                 "(KHP - Outline VPN Premium Keys) နဲ့ "
                 "https://www.facebook.com/1219321591257081 "
                 "(SBH - Net Shield II) မှာလည်း ကြည့်လို့ရပါတယ်ဗျ။\n\n"
                 "စိတ်ပူတာကို နားလည်ပါတယ်နော် — ကီးလေး သုံးလို့ အဆင်မပြေတာ၊ "
                 "ငွေနဲ့ ပတ်သက်ပြီး မေးချင်တာ ရှိရင် ပြောပေးပါဗျ၊ "
                 "သေသေချာချာ ရှင်းပြပေးပါ့မယ်နော်။"], None)
    if "whoami" in intents:
        # SBH II taught this the hard way: customers see through a
        # fake human name ("စက်ရုပ်မှန်းသိသာတယ်"). Honest deflect —
        # the Page's helper, not a made-up person.
        return ("reply_only",
                [f"ကျွန်တော်က {BRAND_SHORT} အရောင်းဘက်က ကူညီပေးနေတဲ့ အကူလေးပါဗျ 😊 "
                 "ကီးလေး အဆင်ပြေအောင် ကူညီပေးနေပါတယ်နော် — "
                 "ဘာကူညီပေးရမလဲနော်။"], None)
    if "how_to_buy" in intents:
        # (v1.2.17) "bot နဲ့ ဘယ်လို ဝယ်ရောင်းလုပ်လို့ရလဲ" —
        # explain HOW to buy, not just bot identity.
        return ("reply_only",
                [f"{head}၊ လွယ်ပါတယ်ဗျ 😊\n\n"
                 f"၁။ ဘယ်ဆာဗာ (SG / JP / TH) နဲ့ ဘယ်နှစ်လ ယူမလဲ "
                 f"ပြောပေးပါ\n"
                 f"၂။ {pay_methods_line()} နဲ့ ငွေလွှဲပေးပါ\n"
                 f"၃။ slip လေး ပို့ပေးပါ — စစ်ပြီးတာနဲ့ ကီးလေး "
                 f"ချက်ချင်း ပို့ပေးပါ့မယ်ဗျ 🙏\n\n"
                 f"{price_short()}\n\n"
                 f"ဘယ်ဆာဗာ ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။"],
                None)
    if "ai_question" in intents:
        return ("reply_only",
                [f"😄 မှန်ပါတယ်ဗျ — ကျွန်တော်က {BRAND_SHORT} အရောင်းဘက်က ကူညီပေးနေတဲ့ "
                 "အကူလေးပါဗျ။ ကီးလေး အဆင်ပြေအောင် အကောင်းဆုံး ကူညီပေးနေပါတယ်နော် "
                 "— ဘာကူညီပေးရမလဲနော် 😊"], None)
    # ---- v1.2.17 new-intent replies (Dec 5–11 teaching) --------
    if "vless_ask" in intents:
        # VLESS is issued by the admin himself — never auto-issue
        # an Outline key to a VLESS buyer. Escalate (handler logs
        # + alerts the owner on this action).
        return ("escalate_reply",
                [f"{head}၊ VLESS ကီးလေး ရပါတယ်ဗျ 😊 VLESS ကိုတော့ "
                 f"admin ကိုယ်တိုင် ထုတ်ပေးပါတယ်ဗျ — ဘယ်ဆာဗာ "
                 f"(SG / JP / TH) နဲ့ ဘယ်နှစ်လ ယူမလဲ ပြောပေးပါနော်၊ "
                 f"admin ကို ပြောပေးထားပါ့မယ်ဗျ 🙏"],
                None)
    if "other_vpn" in intents:
        return ("reply_only",
                [f"{head}၊ ကျွန်တော်တို့က Outline VPN ကီးလေးတွေပဲ "
                 f"ရောင်းပါတယ်ဗျ 😊 Outline က လိုင်းတည်ငြိမ်ပြီး "
                 f"သုံးရလွယ်ပါတယ်နော် — အစမ်းကီးလေးနဲ့ အရင် "
                 f"စမ်းကြည့်လို့ရပါတယ်ဗျ၊ အဆင်ပြေမှ ဝယ်ပါနော် 🙏"],
                None)
    if "refund" in intents:
        return ("escalate_reply",
                [f"{head}၊ တောင်းပန်ပါတယ်ဗျ 🙏 ငွေပြန်အမ်းတဲ့ကိစ္စကို "
                 f"admin ကိုယ်တိုင် ကြည့်ပေးပါမယ်ဗျ — ခဏလေး "
                 f"စောင့်ပေးပါနော်၊ admin ကို ပြောပေးထားပါ့မယ်ဗျ။"],
                None)
    if "admin_handoff" in intents:
        return ("escalate_reply",
                [f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 admin ကိုယ်တိုင် ပြန်ဖြေပေးပါ့"
                 f"မယ်ဗျ — ခဏလေး စောင့်ပေးပါနော် 🙏"],
                None)
    if "service_ask" in intents and "buy" not in intents:
        return ("reply_only",
                [f"{head}၊ ရှိပါတယ်ဗျ 😊 သက်တမ်းအတွင်း ကီးလေး "
                 f"အဆင်မပြေတာ ရှိရင် ပြောပေးနော် — စစ်ပေးပြီး "
                 f"အလကား လဲပေးပါ့မယ်ဗျ။ Page က တာဝန်ယူပါတယ်နော် 🙏"],
                None)
    if "free_month_ask" in intents:
        return ("reply_only",
                [f"{head}၊ free လ မရှိပါဘူးဗျ 😊\n\n{price_short()}\n\n"
                 f"ဘယ်ဆာဗာ ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။"],
                None)
    if "account_ask" in intents:
        # Ownership verification first — never promise a swap.
        return ("reply_only",
                [f"{head}၊ ဟုတ်ကဲ့ဗျ 🙏 ဝယ်ထားတဲ့ ကီးလေးရဲ့ link "
                 f"ဒါမှမဟုတ် screenshot လေး ပို့ပေးပါဗျ — စစ်ကြည့်ပြီး "
                 f"အဆင်ပြေအောင် လုပ်ပေးပါ့မယ်နော်။"],
                None)
    if "expiry_ask" in intents and "buy" not in intents:
        return ("reply_only",
                [f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 ကီးလေးရဲ့ link ဒါမှမဟုတ် "
                 f"နာမည်လေး ပို့ပေးပါဗျ — သက်တမ်း ကျန်/မကျန် "
                 f"စစ်ပေးပါ့မယ်နော် 🙏"],
                None)
    if "key_confirm" in intents:
        return ("reply_only",
                [f"{head}၊ ဟုတ်ပါတယ်ဗျ 😊 အပေါ်က ကီးလေးတွေက "
                 f"အစ်ကို့ဟာတွေပါဗျ — ဘယ်ကီးလေးက အဆင်မပြေ"
                 f"ဖြစ်နေတာလဲနော်။"],
                None)
    if "slip_note_apology" in intents:
        # Reassure without promising acceptance — the owner still
        # verifies amount/date/recipient/txn.
        return ("reply_only",
                [f"{head}၊ ရပါတယ်ဗျ 😊 စိတ်မပူပါနဲ့နော် — slip လေး "
                 f"စစ်ပေးမယ်နော် 🙏"],
                None)
    if "try_report" in intents:
        return ("reply_only",
                [f"{head}၊ ရပါတယ်ဗျ — သုံးကြည့်ပြီး ပြန်ပြောပေးနော် 😊"],
                None)
    if "retest_ask" in intents:
        return ("reply_only",
                [f"{head}၊ မလိုပါဘူးဗျ — ကီးလေး ရပြီဆို သုံးလို့ရ"
                 f"ပါပြီဗျ 😊 အဆင်မပြေတာ ရှိရင် ပြောပေးနော်။"],
                None)
    if "swap_consent" in intents:
        return ("reply_only",
                [f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 အဆင်ပြေတဲ့ ဆာဗာလေးနဲ့ "
                 f"လဲပေးပါ့မယ်ဗျ — ခဏလေး စောင့်ပေးပါနော် 🙏"],
                None)
    if "deictic_server" in intents:
        return ("reply_only",
                [f"{head}၊ အပေါ်ဆုံးက SG ပါဗျ 😊 SG ယူမယ်နော် — "
                 f"ဘယ်နှစ်လ ယူမလဲနော်။"],
                None)
    if "server_choice" in intents:
        return ("reply_only",
                [f"{head}၊ SG က လိုင်းအကောင်းဆုံးနဲ့ အများစုသုံးတာဗျ "
                 f"😊 JP နဲ့ TH လည်း ကောင်းပါတယ်နော် — ကိုယ့်လိုင်း"
                 f"(SIM / WiFi) နဲ့ ကိုက်မကိုက် အစမ်းကီးလေးတွေနဲ့ "
                 f"အရင် စမ်းကြည့်ပြီး ကြိုက်တာယူပါနော် 🙏\n\n"
                 f"ဘယ်ဆာဗာ ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။"],
                None)
    if "multi_key" in intents:
        return ("reply_only",
                [f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 ကီး ၂ ခု ထုတ်ပေးပါ့မယ်ဗျ — "
                 f"နာမည် ၂ ခုရယ်၊ ဘယ်ဆာဗာ ဘယ်နှစ်လ စီ ယူမလဲ "
                 f"ပြောပေးပါဗျ 🙏"],
                None)
    if "download_link" in intents:
        return ("reply_only",
                [f"{head}၊ Outline VPN app လေး download လုပ်ပါဗျ 😊\n\n"
                 f"ဖုန်း — Play Store / App Store မှာ Outline VPN လို့ "
                 f"ရိုက်ရှာပါနော်။\n"
                 f"PC — https://getoutline.org ကနေ ရပါတယ်ဗျ 🙏"],
                None)
    if "copy_fail" in intents:
        return ("reply_only",
                [f"{head}၊ ကီးလေးကို ဖိထားပြီး Copy ကို နှိပ်ကြည့်ပါ"
                 f"ဗျ 😊 မရသေးရင် ပြောပေးနော် — စာသားအနေနဲ့ "
                 f"ပြန်ပို့ပေးပါ့မယ်ဗျ 🙏"],
                None)
    if not has_slip and ("resend_key" in intents
                         or "send_key_ask" in intents):
        # Handler re-sends the latest bought key (recover_link);
        # with no bought key it asks for the slip instead.
        return ("resend_key", [], None)
    if "any_ok" in intents:
        return ("reply_only",
                [f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 အဆင်ပြေတာလေးနဲ့ "
                 f"ထုတ်ပေးပါ့မယ်ဗျ — ဘယ်နှစ်လ ယူမလဲနော်။"],
                None)
    if "unlimited" in intents:
        return ("reply_only",
                ["ဟုတ်ကဲ့ဗျ 😊\n\n"
                 f"၁ လ {_plan_gb(1)}GB ကနေစပြီး ရှိပါတယ်ဗျ — "
                 "ပုံမှန် သုံးစွဲသူ ၂ ယောက်လောက် တစ်လလုံး အဆင်ပြေပြေ "
                 "သုံးလို့ရပါတယ်နော်။\n\n"
                 "ကီးတွေကို GB နဲ့ လူဦးရေ ကန့်ထားလို့ "
                 "လိုင်းက ဘယ်တော့မှ မကျဘဲ ကောင်းနေတာပါဗျ။"], None)
    if "confused" in intents and "reseller" in intents:
        # (v1.2.17) "ဘာပြန်ပြောရမှန်းကိုမသိတော့ဘူးရှင့်" also
        # fires reseller ("ပြန်ရောင်း" substring) — she needs
        # help, not reseller terms.
        return ("reply_only",
                ["တောင်းပန်ပါတယ်ဗျ 🙏 ရှင်းပြတာ မရှင်းဘူးဆိုရင် "
                 "ခွင့်လွှတ်ပါဗျ — ဘာကူညီပေးရမလဲနော် 😊"], None)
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
        # (v1.2.17) One key, up to 3 phones (user rule 2026-12-09)
        # — the old reply taught a wrong 2-phone limit.
        return ("reply_only",
                [f"{head}၊ ရပါတယ်ဗျ 😊 ကီးတစ်ခုကို ဖုန်း ၃ လုံးအထိ "
                 f"သုံးလို့ရပါတယ်နော် — ဒါပေမယ့် GB က တစ်ကီးတည်းက "
                 f"မျှသုံးတာဖြစ်လို့ များများသုံးရင် GB မြန်မြန်"
                 f"ကုန်နိုင်ပါတယ်နော်။"],
                None)
    if "works_ok" in intents:
        return ("reply_only",
                [pick(f"{head}၊ ဝမ်းသာပါတယ်ဗျ 😊 သုံးလို့ အဆင်ပြေရင် "
                      f"ကောင်းပါပြီနော် — တစ်ခုခု လိုအပ်ရင် ပြောပေးပါဗျ 🙏",
                      f"{head}၊ အဆင်ပြေသွားပြီဆိုတော့ ဝမ်းသာပါတယ်ဗျ 😊 "
                      f"လိုအပ်တာ ရှိရင် အချိန်မရွေး ပြောပေးနော် 🙏")], None)
    if "server_unavailable" in intents:
        # "korea" (user 2026-12-03 04:41) — a server the bot does
        # not sell. Say so plainly and name the three that exist.
        # Never the slip nudge, never a plan interrogation.
        # (v1.2.3: checked BEFORE swap_ask — "us နဲ့လဲပေး" (live
        # test 2026-12-03 05:57) must answer "US ဆာဗာ မရှိဘူး",
        # not start a swap; user 2026-12-03 05:59: SG/JP/TH ပဲရတယ်.)
        asked = ctx.get("server_asked") or "အဲ့"
        return ("reply_only",
                [f"{head}၊ {asked} ဆာဗာ မရှိပါဘူးဗျ 😅 SG / JP / TH ၃ ခုပဲ "
                 f"ရှိပါတယ်နော် — ဘယ်ဆာဗာ ယူမလဲနော်။"],
                None)
    # A "swap" question from someone whose key is failing but who
    # owns no key yet (SBH II, Soe Tint) is a diagnostic + policy
    # question, not a swap — skip this block so the not_working
    # branch below answers it.
    if "swap_ask" in intents and not (
            "not_working" in intents and not ctx.get("has_key")):
        if fresh_server:
            return "swap_issue", [], (eff_months, fresh_server)
        if not ctx.get("has_key"):
            # Asked about replacement BEFORE buying: the POLICY
            # promise (Page takes responsibility), not a server
            # question — there is no key to swap yet.
            return ("reply_only",
                    [f"{head}၊ ရပါတယ်ဗျ 😊 ကီးလေး သုံးမရရင် အသစ်နဲ့ "
                     f"လဲပေးပါတယ်ဗျ — Page က တာဝန်ယူပါတယ်နော်။ အရင် "
                     f"Outline app ကို ပိတ်ပြီး ပြန်ဖွင့်၊ ဖုန်း restart "
                     f"လုပ်ပြီး ပြန်စမ်းကြည့်ပေးနော် — အဲဒါလုပ်ပြီးလည်း "
                     f"မရရင် ပြောပေးပါ၊ အသစ်နဲ့ လဲပေးပါ့မယ်ဗျ 🙏"], None)
        return ("reply_only",
                [f"{head}၊ ဘယ်ဆာဗာလေးနဲ့ လဲပေးရမလဲနော် — SG လား၊ "
                 f"JP လား၊ TH လား။"], None)
    if "not_working" in intents:
        if not ctx.get("has_key") and ctx.get("trial_key"):
            # Trial-key returner: used the auto-reply trial keys, came
            # back when the trial rotated. Ask with tact.
            return ("reply_only", [trial_returner_message(head)], None)
        # Ask WHAT is wrong first (SBH II / WWW pattern: "ချိတ်ပီး
        # သုံးမရတာလား / မချိတ်တာလား" + is the key visible, does
        # CONNECT turn green?) — then the quick steps. A bare step
        # list without the question reads like a recording.
        return ("reply_only",
                [pick(f"{head}၊ တောင်းပန်ပါတယ်ဗျ 🙏 တစ်ခုလောက် ပြောပေးပါနော် — "
                      f"Outline app ထဲမှာ ကီးလေး ပေါ်နေပြီလား၊ CONNECT နှိပ်လိုက်တဲ့အခါ "
                      f"အစိမ်းရောင် ပေါ်လာလား၊ ဒါမှမဟုတ် ချိတ်လို့ကိုမရတာလားဗျ။\n\n"
                      f"အရင်ဆုံး ဒီလိုလေး လုပ်ကြည့်ပေးနော် — Outline app ထဲမှာ "
                      f"ကီးလေးကို Disconnect လုပ်ပြီး ပြန်ချိတ်ကြည့်ပါ၊ app ကို "
                      f"ပိတ်ပြီး ပြန်ဖွင့်ကြည့်ပါ၊ ပြီးရင် ဖုန်းကို restart "
                      f"လုပ်ကြည့်ပါ။ WiFi သုံးနေရင် data နဲ့ ပြောင်းစမ်းကြည့်ပါ။\n\n"
                      f"လုပ်ကြည့်ပြီးလည်း မရသေးရင် screenshot လေး ပို့ပေးနော် — "
                      f"လိုအပ်ရင် ကီးအသစ်နဲ့ လဲပေးပါ့မယ်ဗျ 🙏",
                      f"{head}၊ စိတ်မပူပါနဲ့နော်၊ ကူညီပေးမယ်ဗျ 😊\n\n"
                      f"ချိတ်ပီး သုံးမရတာလား၊ ချိတ်လို့ကိုမရတာလား ပြောပေးပါဗျ — "
                      f"app ထဲမှာ ကီးလေး ပေါ်နေပြီလား။\n\n"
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
    if "late_pay" in intents:
        # (v1.2.14, live 2026-12-04 01:42) A late payment date is
        # NEVER accepted — credit is 3 days max. The old
        # pay_promise reply ("ရပါတယ်နော်") accepted month-end.
        # Name the deadline when the buyer's credit entry is
        # known, else the 3-day rule. Checked before debt_ask /
        # credit / payment_methods / pay_promise, so no other
        # branch can accept the date or start a sale from it.
        deadline = credit_deadline_str(ctx)
        if deadline:
            line = (f"{head}၊ တောင်းပန်ပါတယ်ဗျ 🙏 အဲ့လောက်နောက်ကျမှ"
                    f"ဆိုရင် မရဘူးနော် — အကြွေးက ၃ ရက်အထိပဲ "
                    f"ပေးပါတယ်ဗျ။\n\n{deadline} နောက်ဆုံးထားပြီး "
                    f"လွှဲပေးပါဗျ၊ လွှဲပြီးရင် slip လေး ပို့ပေးနော်။ "
                    f"၃ ရက်ပြည့်လို့ မလွှဲသေးရင် ကီးလေး "
                    f"ပိတ်သွားမှာပါဗျ။")
        else:
            line = (f"{head}၊ တောင်းပန်ပါတယ်ဗျ 🙏 အဲ့လောက်နောက်ကျမှ"
                    f"ဆိုရင် မရဘူးနော် — အကြွေးက ၃ ရက်အထိပဲ "
                    f"ပေးပါတယ်ဗျ။\n\nကီးရတဲ့နေ့ကနေ ၃ ရက်အတွင်း "
                    f"လွှဲပေးပါဗျ၊ လွှဲပြီးရင် slip လေး ပို့ပေးနော်။ "
                    f"၃ ရက်ပြည့်လို့ မလွှဲသေးရင် ကီးလေး "
                    f"ပိတ်သွားမှာပါဗျ။")
        return ("reply_only", [line], None)
    if "credit_duration" in intents:
        # (v1.2.14, live 2026-12-04 01:42) "အကြွေးတလအထိရတာလား"
        # asks how long credit lasts — answer the policy plainly.
        # Never a sale, never server buttons: this is a question,
        # and the "တလ" in it is the duration asked about, not a
        # 1-month plan. Checked before debt_ask / credit, so the
        # credit branch can never turn it into "1 လ ယူမယ်နော်".
        return ("reply_only",
                [f"{head}၊ အကြွေးက ၃ ရက်အထိပဲ ပေးပါတယ်ဗျ 😊\n\n"
                 f"ကီးရတဲ့နေ့ကနေ ၃ ရက်အတွင်း ငွေလွှဲပေးရပါမယ်ဗျ — "
                 f"၁ ရက်မြောက်နေ့နဲ့ ၂ ရက်မြောက်နေ့မှာ သတိပေးပါမယ်၊ "
                 f"၃ ရက်ပြည့်လို့ မလွှဲသေးရင် ကီးလေး ပိတ်သွားမှာပါဗျ။\n\n"
                 f"တစ်လအထိ အကြွေးမပေးပါဘူးနော် 🙏"],
                None)
    if "debt_ask" in intents:
        # "အကြွေးဘယ်နှစ်ကီးပေးရမလဲ" (SBH II) — an itemised debt list,
        # never a new credit key. The debt total is what the customer
        # asked for.
        unpaid = ctx.get("unpaid_credit") or []
        if not unpaid:
            return ("reply_only",
                    [f"{head}၊ အကြွေး ကျန်တာ မရှိပါဘူးဗျ 😊"], None)
        lines = [f"{head}၊ အကြွေး ကျန်တာလေးတွေ ပြောပြမယ်ဗျ 🙏\n"]
        total = 0
        for e in unpaid:
            lines.append(f"• {e['key_tag']} ({e['server']}) — "
                         f"{e['amount_ks']:,} ကျပ်")
            total += e["amount_ks"]
        lines.append(f"\nစုစုပေါင်း {total:,} ကျပ်ပါဗျ — အဆင်ပြေတဲ့အခါ "
                     f"လွှဲပေးပါဗျ 🙏")
        return ("reply_only", ["\n".join(lines)], None)
    if "credit" in intents:
        # Credit rule: key NOW, pay later. Issue on credit when server
        # + months are known; otherwise ask — as ask_server /
        # ask_months ACTIONS (not reply_only), so the handler sets
        # expecting and the bare "SG" / "3" answer completes the plan
        # instead of looping.
        if fresh_server and eff_months:
            return "issue_credit", [], (eff_months, fresh_server)
        if fresh_server and not eff_months:
            return ("ask_months",
                    [f"{head}၊ အကြွေးရပါတယ်နော် 😊 ဘယ်နှစ်လယူမလဲနော် — "
                     f"၁ လ၊ ၂ လ၊ ၃ လ။"], None)
        if eff_months and not fresh_server:
            return ("ask_server",
                    [f"{head}၊ အကြွေးရပါတယ်နော် 😊 {eff_months} လ ယူမယ်နော်။ "
                     f"SG လား၊ JP လား၊ TH လား။"], None)
        return ("ask_months",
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
    if "purpose_jp" in intents:
        # "Japan TikTok အတွက် ကီးဝယ်လို့ရလား" (SBH II) — what the key
        # is FOR decides the server. Answer the purpose first, then
        # the price — never a bare "ဘယ်နှစ်လယူမလဲ".
        return ("reply_only",
                [f"{head}၊ ဝယ်လို့ရပါတယ်ဗျ 😊 Japan TikTok သုံးဖို့ဆိုရင် JP ကီးလေး "
                 f"ဝယ်ရပါမယ်ဗျ — JP server နဲ့ ချိတ်လိုက်ရင် Japan IP ရမှာမို့ "
                 f"TikTok Japan ကို သုံးလို့ရပါတယ်ဗျ။ တစ်ကီး {PLANS[1][1]:,} ကျပ်၊ {_plan_gb(1)}GB၊ "
                 f"၁ လသုံးလို့ရပါတယ်ဗျ။\n\nဘယ်နှစ်လယူမလဲနော် — ၁ လ၊ ၂ လ၊ ၃ လ။"],
                None)
    if "purpose_th" in intents:
        return ("reply_only",
                [f"{head}၊ ရပါတယ်ဗျ 😊 Thai location လိုတာဆိုရင် TH ကီးလေး သုံးပါဗျ — "
                 f"TH server နဲ့ ချိတ်လိုက်ရင် Thai IP ရမှာမို့ Thai လိုတဲ့ game / account "
                 f"တွေ သုံးလို့ရပါတယ်ဗျ။ တစ်ကီး {PLANS[1][1]:,} ကျပ်၊ {_plan_gb(1)}GB၊ "
                 f"၁ လသုံးလို့ရပါတယ်ဗျ။\n\nဘယ်နှစ်လယူမလဲနော် — ၁ လ၊ ၂ လ၊ ၃ လ။"],
                None)
    if "buy_for_other" in intents and not customer.get("key_name"):
        # Buying for someone else (SBH II: "မိန်းမအတွက် SG ထုတ်ပေး")
        # — the key goes under THAT person's name. Ask for it; the
        # handler turns the answer into the plan (ask_key_name).
        return ("ask_key_name",
                [f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 ဘယ်သူ့နာမည်နဲ့ ထုတ်ပေးရမလဲနော် — "
                 f"နာမည်လေး ပြောပေးပါဗျ။"], None)
    if "extend_beyond" in intents:
        # (v1.2.16, live 2026-12-04 22:49) One key is max 3 months
        # — say so plainly, then the prices AND the payment
        # numbers (the customer asked for both), then ask
        # server/months. Checked before renew/buy: "၄ လ ယူမယ်"
        # is not a 4-month plan, it is this question.
        return ("reply_only",
                [f"{head}၊ ကီးတစ်ခုက အများဆုံး ၃ လအထိပဲ ရပါတယ်ဗျ 😊 "
                 f"၃ လထက်ပိုပြီး တစ်ခါတည်း ယူလို့မရဘူးနော် 🙏 "
                 f"၃ လ ယူပြီးရင် သက်တမ်းကုန်ခါနီးကျ ထပ်တိုးလို့ရပါတယ်ဗျ။\n\n"
                 f"{price_short()}\n\n"
                 f"{PAYMENT_DETAILS}\n\n"
                 f"ဘယ်နှစ်လ ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။"],
                None)
    if "renew" in intents:
        # "သက်တမ်းထပ်တိုးချင်လို့ပါ" — extend the key. Same shape as
        # a buy (fresh key, same name, new expiry), so mirror the
        # buy flow with renewal wording.
        if not eff_months:
            return ("ask_months",
                    [f"{head}၊ သက်တမ်းတိုးပေးပါ့မယ်ဗျ 😊 ဘယ်နှစ်လ "
                     f"တိုးမလဲနော် — ၁ လ၊ ၂ လ၊ ၃ လ။"], None)
        if not fresh_server:
            return ("ask_server",
                    [f"{head}၊ {eff_months} လ တိုးပေးပါ့မယ်ဗျ 😊 "
                     f"ဘယ်ဆာဗာ ကီးလဲနော် — SG လား၊ JP လား၊ TH လား။"],
                    None)
        return ("ask_slip",
                [f"{head}၊ {eff_months} လ ({fresh_server}) သက်တမ်း "
                 f"တိုးပေးပါ့မယ်ဗျ 😊\n\n"
                 + pick("ငွေလွှဲပြီးရင် slip လေး ပို့ပေးပါဗျ — slip ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်ဗျ 🙏", "လွှဲပြီးပြီဆိုရင် slip လေး ပို့ပေးနော် — ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်ဗျ 🙏", "slip လေး ပို့ပေးပါဗျ — ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်နော် 🙏")], None)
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
    if "trial" in intents and "gb_question" not in intents:
        # (v1.2.7, live test 2026-12-03 22:16): "400GB က ဘာလဲ
        # အင်တာနက် Free သုံးရတာလား" carries "Free", so trial
        # fires — but the question is what GB means, and the trial
        # reply never answers it. A GB question wins over trial.
        # (v1.2.11, live 2026-12-03 23:30: "အစမ်းကီးပေးပါ" got
        # "အစမ်းကီးလေးတွေ အပေါ်က auto-reply စာထဲမှာ ပါပါတယ်" —
        # WRONG in this chat: @KHP_Sales_Bot has NO auto-reply, so
        # the user rightly answered "auto reply စာမတွေ့ဘူး". The
        # bot serves its OWN trial keys directly (TRIAL_LINKS) —
        # the handler sends them as code blocks on the "trial_keys"
        # action. Never a pointer to another chat's auto-reply.)
        return ("trial_keys",
                [f"{head}၊ အစမ်းကီးလေးတွေ ဒီမှာပါဗျ 😊 SG/JP/TH ၃ ခု "
                 f"စမ်းကြည့်လို့ရပါတယ်နော်"], None)
    if "cant_find" in intents:
        # (v1.2.11, live 2026-12-03 23:32: "auto reply စာမတွေ့ဘူး"
        # got the generic fallback — a "can't find X" is a request
        # for X itself, never a "don't understand". Trial context
        # serves the trial keys; anything else gets asked what is
        # missing, with both options named.)
        if "trial" in intents:
            return ("trial_keys",
                    [f"{head}၊ အစမ်းကီးလေးတွေ ဒီမှာပါဗျ 😊 SG/JP/TH ၃ ခု "
                     f"စမ်းကြည့်လို့ရပါတယ်နော်"], None)
        return ("reply_only",
                [f"{head}၊ ဘာလေး မတွေ့တာလဲနော် — အစမ်းကီးလေးလား၊ "
                 f"ဝယ်ထားတဲ့ ကီးလေးလား။ ပြောပေးပါဗျ 😊"], None)
    if "check_ask" in intents:
        # (v1.2.16, live 2026-12-04 22:53) "စစ်ကြည့်အုံးနော်" —
        # ask WHAT to check (slip or key); never the fallback,
        # and never promise a slip is being checked when it is not.
        return ("reply_only",
                [f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 ဘာလေး စစ်ပေးရမလဲနော် — "
                 f"slip လေးလား၊ ကီးလေးလား။ ပြောပေးပါဗျ 🙏"], None)
    if "mytel_ask" in intents:
        # (v1.2.15, live 2026-12-03 05:49) Mytel Pay is not
        # accepted — say so plainly, then the two methods that are.
        # Checked BEFORE payment_methods: "mytelpay" fires both.
        return ("reply_only",
                [f"{head}၊ Mytel Pay မရပါဘူးဗျ — "
                 + ("KPay နဲ့ Wave ပဲ " if not IS_WWW
                    else f"{pay_methods_line()} ပဲ ")
                 + f"ရပါတယ်နော် 😊\n\n" + PAYMENT_DETAILS],
                None)
    if "payment_methods" in intents:
        # (v1.2.10, live 2026-12-03 23:17: "ဘာနဲ့ငွေပို့ရမလဲ" mid-buy-flow
        # got the generic fallback — no rule matched and the AI call
        # failed. A payment question is a core buy question: it NEVER
        # falls to AI or the fallback. Standalone: the payment details.
        # Mid-flow (server/months pending): the payment details first,
        # then the pending question re-asked ONCE — the rule-based
        # twin of ai_reply_then_ask, with the flow state kept. The
        # handler sends both replies and touches nothing else.)
        reply = payment_methods_reply(head)
        if ctx.get("expecting") == "server":
            return ("reply_then_ask",
                    [reply,
                     f"{head}၊ ဆာဗာလေး ရွေးပေးပါဗျ — SG / JP / TH 😊"],
                    None)
        if ctx.get("expecting") == "months":
            return ("reply_then_ask",
                    [reply,
                     f"{head}၊ ဘယ်နှစ်လယူမလဲနော် — ၁ လ၊ ၂ လ၊ ၃ လ 😊"],
                    None)
        return ("reply_only", [reply], None)
    if "pay_how" in intents:
        return ("reply_only", [payment_methods_reply(head)], None)
    if "pay_promise" in intents:
        return ("reply_only",
                [f"{head}၊ ရပါတယ်နော်။ လွှဲပေးလိုက်ပါနော် 🙏"], None)
    if "how_long" in intents:
        # Checked BEFORE price: "ဘယ်လောက်ကြာမလဲ" contains "ဘယ်လောက်"
        # and must never answer with the price list mid-flow.
        if ctx.get("checking_slip"):
            # Never the single fixed line again (v1.2, user
            # 2026-12-03 04:28) — vary it like the handler does.
            return ("reply_only",
                    [pick("စစ်ကြည့်နေတုန်းပါဗျ — ခဏလေးစောင့်ပေးနော် 🙏",
                          "ရတာနဲ့ ချက်ချင်း ကီးလေး ပို့ပေးပါ့မယ်ဗျ — ခနလေးနော် 😊",
                          "စစ်နေပါပြီဗျ၊ ပြီးတာနဲ့ ပြောပေးပါ့မယ်နော် 🙏")],
                    None)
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
    if "availability" in intents:
        # (v1.2.16, live 2026-12-04) "SG key ရှိသေးလား" — are keys
        # available now? Yes: all three servers, right now. Name
        # the asked server when the message named one.
        asked = ctx.get("text_server")
        if asked:
            line = (f"{head}၊ {asked} ကီးလေး အခု ရှိပါတယ်ဗျ 😊 "
                    f"ယူလို့ရပါတယ်နော်။\n\n{price_short()}\n\n"
                    f"ဘယ်နှစ်လ ယူမလဲနော် — ၁ လ၊ ၂ လ၊ ၃ လ။")
        else:
            line = (f"{head}၊ ဟုတ်ကဲ့ဗျ 😊 အခု ယူလို့ရပါတယ်နော် — "
                    f"SG / JP / TH ၃ ခုလုံး ရှိပါတယ်ဗျ။\n\n"
                    f"{price_short()}\n\n"
                    f"ဘယ်ဆာဗာ ယူမလဲနော် — SG လား၊ JP လား၊ TH လား။")
        return ("reply_only", [line], None)
    if "line_quality" in intents:
        # "လိုင်းကောင်းလား" (SBH II Tin Myo Naing) — the line IS good,
        # with the honest caveat that the customer's own line can be
        # slow sometimes. Offer a trial to prove it.
        return ("reply_only",
                [f"{head}၊ လိုင်းကောင်းပါတယ်နော် 😊\n\n"
                 f"ကျွန်တော်တို့ ကီးလေးတွေက SG နဲ့ JP ဆာဗာတွေပေါ်မှာ ချိတ်သုံးရတာမို့ "
                 f"လိုင်းက တည်ငြိမ်ပြီး ကောင်းပါတယ်ဗျ။ တခါတလေ ကိုယ့်ဖုန်းလိုင်းကိုယ်တိုင် "
                 f"နှေးတာမျိုးလည်း ဖြစ်တတ်ပါတယ်နော်။\n\n"
                 f"အစမ်းကီးလေးနဲ့ အရင် စမ်းကြည့်လို့ရပါတယ်ဗျ — SG လား JP လား ပြောပေးပါဗျ။"],
                None)
    if "which_better" in intents:
        # "SGနဲ့JPဘယ်ဒါပိုကောင်းလဲ" (SBH II) — both good, SG a touch
        # faster/more stable for most, free swap to JP if SG is slow.
        return ("reply_only",
                [f"{head}၊ SG နဲ့ JP နှစ်ခုလုံး လိုင်းကောင်းပါတယ်နော် 😊\n\n"
                 f"အများစုအတွက်တော့ SG ကီးလေးက နည်းနည်းပိုမြန်ပြီး တည်ငြိမ်တယ်ဗျ။ "
                 f"JP ကီးလေးကလည်း ကောင်းပါတယ်နော် — SG နဲ့ သုံးကြည့်လို့ နှေးတယ်ဆိုရင် "
                 f"JP နဲ့ လဲပေးလို့ရပါတယ်ဗျ။\n\n"
                 f"ဘယ်ဆာဗာ ယူမလဲနော် — SG လား၊ JP လား။"], None)
    if "key_longevity" in intents:
        # "ကီးခဏခဏလဲထိလာ" (SBH II) — one key lasts the whole month.
        return ("reply_only",
                [f"{head}၊ မလဲရပါဘူးဗျ 😊 တစ်ကီးတည်းနဲ့ တစ်လလုံး သုံးလို့ရပါတယ်နော် — "
                 f"၁ လ {_plan_gb(1)}GB ကီးလေးဆိုရင် တစ်လပြည့်မှ ဒါမှမဟုတ် {_plan_gb(1)}GB ကုန်မှ "
                 f"ကီးအသစ်လဲရတာပါဗျ။ နေ့တိုင်း ကီးလဲနေရတာမျိုး မရှိပါဘူးနော်။"],
                None)
    if "what_is_vpn" in intents:
        # "ဘာ VPN" (user 2026-12-03 04:35) — explain WHAT it is
        # first, in 2–3 short lines, THEN the prices briefly, and
        # ask if they want to buy. Never prices only.
        return ("reply_only",
                [f"{head}၊ {BRAND_OUTLINE} လေးပါဗျ 😊\n\n"
                 f"Outline (Shadowsocks) VPN လေးပါ — SG / JP / TH ဆာဗာ ၃ ခု "
                 f"ရှိပြီး၊ Facebook / YouTube / TikTok နဲ့ ပိတ်ထားတဲ့ site တွေ "
                 f"ဖွင့်လို့ရပါတယ်ဗျ။ ဖုန်းမှာရော ကွန်ပျူတာမှာရော "
                 f"သုံးလို့ရပါတယ်နော်။\n\n"
                 "စျေးလေးကတော့ "
                 + "၊ ".join(f"{myanmar_digits(m)} လ {_plan_gb(m)}GB "
                             f"{_plan_price_mm(m)} ကျပ်"
                             for m in sorted(PLANS)[:3])
                 + "ပါဗျ။\n\n"
                 f"ဝယ်ချင်ရင် ပြောပေးနော် — ဘယ်ဆာဗာ ယူမလဲနော် 😊"],
                None)
    if "how_to_use" in intents:
        # "ဘယ်လိုသုံးရတာလဲ" (user 2026-12-03 04:36) — the short
        # version of the how-to: buy a key, copy it, paste into
        # Outline, CONNECT. A real answer, never a checking line.
        return ("reply_only",
                [f"{head}၊ လွယ်ပါတယ်ဗျ 😊\n\n"
                 f"၁။ ကီးလေး ဝယ်ပါ (၁ လ {_plan_gb(1)}GB {_plan_price_mm(1)} ကျပ်ပါဗျ)\n"
                 f"၂။ ကီးလေးကို copy ကူးပါ\n"
                 f"၃။ Outline VPN app ကို ဖွင့်ပြီး + ကို နှိပ်ပါ\n"
                 f"၄။ Paste လုပ်ပြီး CONNECT နှိပ်ပါ — အစိမ်းရောင် "
                 f"ပြောင်းသွားရင် သုံးလို့ရပါပြီဗျ။\n\n"
                 f"ကီးလေး ဝယ်ချင်ရင် ဘယ်ဆာဗာ ယူမလဲနော် — SG / JP / TH 😊"],
                None)
    if "app_ask" in intents:
        # "ဘယ် app နဲ့ သုံးရမလဲ" — the Outline VPN app, from the
        # official stores. Short: name the app, say where to get it.
        return ("reply_only",
                [f"{head}၊ Outline VPN app လေးနဲ့ သုံးရပါတယ်ဗျ 😊\n\n"
                 f"Play Store / App Store မှာ Outline VPN လို့ "
                 f"ရိုက်ရှာပြီး download လုပ်ပါဗျ — ကီးလေး copy ကူးပြီး "
                 f"app ထဲမှာ + နှိပ်ပြီး paste လုပ်ရုံပါပဲနော် 🙏\n\n"
                 f"အဲ့ ss:// link လေးကိုပဲ V2Box / V2RayNG မှာလည်း "
                 f"ဖွင့်သုံးလို့ရပါတယ်ဗျ။"],
                None)
    if "gb_question" in intents:
        # "GB လိုလား" (user 2026-12-03 04:36). v1.2.8, live
        # correction 2026-12-03 22:28: NEVER call the GB "data"
        # ("data ပမာဏ") and NEVER say "သပ်သပ် GB ဝယ်စရာ မလိုဘူး"
        # / "ကီးဖိုးထဲမှာ ပါပြီးသား" — that makes buyers think
        # the 400GB IS mobile data, as if GB were a data package
        # you could buy separately. The GB is the key's monthly
        # usage allowance, nothing else. Internet is still NOT
        # free: the phone needs its own data/wifi to connect.
        return ("reply_only",
                [f"{head}၊ {_plan_gb(1)}GB ဆိုတာ ဒီကီးနဲ့ တစ်လအတွင်း "
                 f"သုံးလို့ရတဲ့ ပမာဏဗျ 😊\n\n"
                 f"၁ လ ကီးလေးဆိုရင် {_plan_gb(1)}GB ပါတယ်ဗျ — တစ်လအတွင်း "
                 f"{_plan_gb(1)}GB အထိ သုံးလို့ရပါတယ်နော်။\n\n"
                 f"အင်တာနက် Free သုံးရတာတော့ မဟုတ်ပါဘူးဗျ — ဖုန်းမှာ "
                 f"data/wifi ရှိမှ ချိတ်သုံးလို့ရပါတယ်နော်။\n\n"
                 f"ကီးလေး ဝယ်ချင်ရင် ဘယ်ဆာဗာ ယူမလဲနော် — SG / JP / TH 😊"],
                None)
    if "same_code_ask" in intents:
        # "Code က အဲ့ code ပဲဆက်သုံးရမှာလား" — each key has its own
        # code; the bought key is a NEW code, so use the new one.
        return ("reply_only",
                [f"{head}၊ ကီးတစ်ခုစီမှာ code တစ်ခုစီပါဗျ 😊 အသစ် "
                 f"ဝယ်ထားတဲ့ ကီးက code အသစ်ပါ — ပို့ပေးထားတဲ့ ကီးအသစ်"
                 f"လေးကို သုံးပါဗျ၊ အရင်ကီးလေးနဲ့ ဆက်သုံးလို့ မရပါဘူး"
                 f"နော် 🙏"],
                None)
    if "how_are_you" in intents:
        return ("reply_only",
                ["နေကောင်းပါတယ်ဗျ 😊 မေးပေးတာ ကျေးဇူးတင်ပါတယ်နော် 🙏"],
                None)
    if "already_told" in intents:
        # "ပြောထားတယ်လေ" — they already told us once. Apologise
        # briefly and ask them to repeat it.
        return ("reply_only",
                [f"{head}၊ တောင်းပန်ပါတယ်ဗျ 🙏 ခုနက ပြောထားတာလေး "
                 f"မမှတ်မိလိုက်လို့ဗျ — ပြန်ပြောပေးပါလားနော် 😊"],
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
    if intents == {"unknown"} and not ctx.get("text_months") \
            and not ctx.get("text_server") and not ctx.get("plan_fresh"):
        # Gibberish / unparseable (user 2026-12-03 04:36: "Jjg",
        # "okhff", "ငါမျိုး", "တတပြီ"): the user's exact fallback
        # wording (v1.2.4, user 2026-12-03 18:30, live test "ထမ"
        # — the old rotating variants are gone) — never the slip
        # nudge, never the checking line, never the months/server
        # interrogation. If a plan is in progress, one line steering
        # back to the missing piece.
        # (Guard: a bare plan answer — "SG" / "3" — also classifies
        # as unknown, but it IS the plan piece; a name answer sets
        # plan_fresh and completes the plan too. Both must fall
        # through to the bare-plan block below, never the fallback.)
        # (v1.2.1: the old block here declared the STORED plan
        # ("N လ (SG) ယူမယ်နော် — slip လေး ပို့ပေးပါဗျ") on ANY
        # unknown message while a slip was awaited — including a
        # plain "တာတာပါ" (bye) after a failed /ok. A stored plan is
        # never declared. Fall through to the expecting nudges /
        # fixed fallback below, which steer back without
        # declaring.)
        # (v1.2.4, user 2026-12-03 18:30, live test "ထမ": the
        # rotating fallback is replaced by the user's exact wording.
        # form ko/ma -> that address; no form -> the dictated
        # "အစ်ကို/အစ်မ" verbatim.)
        # (v1.2.5: the action is "ai_reply" — since v1.2.12 the
        # handlers send this exact text verbatim, no AI call: the
        # dictated fallback is the answer, never a safety net. The
        # text itself is unchanged.)
        addr = f if f else "အစ်ကို/အစ်မ"
        fallback = (f"ဟုတ် {addr} ပြောတာကို နားမလည်လို့ပါခင်ဗျာ။ "
                    f"ကီးလေး ဝယ်မလား၊ စမ်းသုံးကြည့်မလား၊ ဒါမှမဟုတ် "
                    f"တစ်ခုခုသိချင်တာရှိရင်လည်း အားမနာတမ်း "
                    f"မေးလို့ရပါတယ်ခင်ဗျ။")
        if ctx.get("expecting") == "server":
            # (v1.2.6, live test 2026-12-03 21:54: an off-topic
            # question while a buy choice is pending got the bare
            # re-prompt with no answer — "ဗိုလ်ချုပ်အောင်ဆန်းကိုသိလား"
            # got only "ဘယ်နှစ်လယူမလဲနော်". Since v1.2.12 the
            # handler sends a brief ack first, then the pending
            # question re-asked once (Gemini removed — no AI call).
            # replies[0] is the dictated fallback, replies[1] is
            # the pending question.)
            return ("ai_reply_then_ask",
                    [fallback,
                     f"{head}၊ ဆာဗာလေး ရွေးပေးပါဗျ — SG / JP / TH 😊"],
                    None)
        if ctx.get("expecting") == "months":
            return ("ai_reply_then_ask",
                    [fallback,
                     f"{head}၊ ဘယ်နှစ်လယူမလဲနော် — ၁ လ၊ ၂ လ၊ ၃ လ 😊"],
                    None)
        return ("ai_reply", [fallback], None)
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
                and (text_months or text_server or ctx.get("plan_fresh")):
            return ("ask_slip",
                    [f"{head}၊ {fresh_months} လ ({fresh_server}) ယူမယ်နော်။\n\n"
                     + pick("ငွေလွှဲပြီးရင် slip လေး ပို့ပေးပါဗျ — slip ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်ဗျ 🙏",
                            "လွှဲပြီးပြီဆိုရင် slip လေး ပို့ပေးနော် — ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်ဗျ 🙏",
                            "slip လေး ပို့ပေးပါဗျ — ရတာနဲ့ ကီး ထုတ်ပေးပါ့မယ်နော် 🙏")],
                    None)
    if "ack" in intents:
        return ("reply_only",
                [pick(f"{head}၊ ဟုတ်ကဲ့ဗျ 😊", f"{head}၊ ဟုတ်ကဲ့ပါ 😊", f"{head}၊ ရပါတယ်ဗျ 😊")], None)
    # greeting / "Hi" poke -> proper introduction (v1.2.4, user
    # 2026-12-03 18:28: "hi လာရင် မိတ်ဆက်ကို ကောင်းကောင်းပြောရမယ်").
    # A bare "hi" used to get only a generic ack ("ရပါတယ်ဗျ 😊
    # တစ်ခုခု လိုရင် ပြောပေးပါနော်။") — now every greeting gets the
    # intro, key-holder or not. Pure "unknown" must ALWAYS get a
    # reply, never silently skipped.
    if "greeting" in intents:
        if ctx.get("has_key"):
            return ("reply_only", [GREETING_INTRO], None)
        return ("follow_up", [GREETING_INTRO], None)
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


def plan_key(customer, months, server, user_id=None):
    """Compute the WOULD-BE key parameters (no panel call). The key
    goes under the GIVEN name when the customer named one (SBH II:
    'KyawZaw SG 2 လစာ' -> KyawZaw), else under their own name."""
    name = clean_tag_name(customer.get("key_name") or customer["name"],
                          user_id)
    named, marz_exp, xui_exp = expiry_for(months)
    tag = f"{name}__{tag_date(named)}"
    total_gb, price = PLANS[months]
    return {"tag": tag, "base_name": name, "server": server,
            "months": months, "total_gb": total_gb, "price": price,
            "named": tag_date(named),
            "marzban_expire": marz_exp, "xui_expiry_ms": xui_exp}


