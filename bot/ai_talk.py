"""AI talk layer (v1.2.11) — free Gemini, talk ONLY.

The bot is a keyword machine; the user wants it to talk like a human
(user 2026-12-03 18:37: "bot က လူလို သဘာဝကျအောင် ပြောနိုင်တဲ့ ai").
This module is the ONE place the AI plugs in: when classify() returns
unknown, handlers ask Gemini for a natural reply. Everything else —
key issue, swap, prices, slips, credit, troubleshooting, trials —
stays 100% rule-based and never reaches this module.

v1.2.6: the model moved from gemini-3.5-flash-lite to
gemini-flash-lite-latest — 3.5-flash-lite stopped answering live
(verified 2026-12-03: no reply within 30s from this VM, and the
bot fell back to the dictated wording on a live "အေးပါ" test).
gemini-flash-lite-latest answers the same prompt in ~1.5s with
natural Burmese. The model is now env-configurable (GEMINI_MODEL)
so the next switch is a VPS .env edit, not a rebuild.

v1.2.7 (SPEED — user 2026-12-03 22:15: "အမြန်ဆုံး reply
ပြန်အောင်လုပ်"): the plain prompt answers in ~1.5s but the bot's
real call (full system prompt + 6-turn history) took 9.1s live
(2026-12-03) — the prompt is the cost. So the system prompt is
cut to its shortest form that keeps every rule, and history is
3 turns instead of 6. The 10s timeout stays (fast fallback, no
longer waits — raising it was considered and dropped at the
user's order). AI failures now log ONE line (reason + elapsed
ms) so journalctl shows why a fallback happened.

v1.2.8 (GB wording — user correction 2026-12-03 22:28): the
v1.2.7 GB reply ("GB ဆိုတာ ကီးထဲမှာ ပါတဲ့ data ပမာဏ", "သပ်သပ်
GB ဝယ်စရာ မလိုဘူး") made buyers think the 400GB IS mobile
data. The GB is the key's monthly usage limit — never call it
"data", never say GB can be bought separately. Same rule in
AI_SYSTEM and in the gb_question rule reply (sales_core.py).

v1.2.9 (duplicate-slip fraud hole — live 2026-12-03 22:39 +
22:45): one KBZPay slip got TWO keys because (a) the bot's
used-txn registry was a Dec 2 snapshot missing every Dec 3 manual
sale, and (b) the slip's txn was never extracted from the re-sent
photo, so every reuse check was vacuous. The registry is now
seeded with all 148 manual txns (data/used_txns_seed.json,
read-only), and a slip with NO txn number is never auto-issued —
it goes to the owner for vision check. See sales_core.used_txns
and handlers.on_photo check (6).

v1.2.10 (payment questions + bare acks + mid-flow AI failure —
live 2026-12-03 23:16-23:17): "ဘာနဲ့ငွေပို့ရမလဲ" mid-buy-flow got
the generic fallback ("ငွေပို့" matched no rule, AI failed) and a
bare "အေး" got it too (not an ack word, AI failed). So: a new
rule intent payment_methods (wide keywords, payment details
first + pending question re-asked once, never AI); bare
acknowledgments ("အေး", "အေးပါ" added, ack comparison now
canonicalizes both sides so virama variants match) are a short
rule reply with NO AI call; and a mid-flow AI failure now sends
a brief ack + the pending question once — the generic fallback
is only for no-pending-question + no-rule-matched + AI-failed.
See sales_core.decide (reply_then_ask) and handlers
(_ai_answer_or_none, MID_FLOW_AI_FAIL_ACK).

v1.2.10 (AI retry — user 2026-12-03 23:19, live feedback:
"Gemini is useless too, the bot is just templates" — and he is
right: when the Gemini call failed, the bot fell back to canned
template lines. The call now RETRIES ONCE on timeout or server
error (5xx/503) before giving up — one retry only, same 10s
timeout per attempt, only on timeout/server-error, never on a
bad/empty reply. Typical replies stay fast (1.5–2.6s); the retry
only costs time when the first call actually failed, and it is
what turns a template fallback into a natural reply. See
ai_reply + _retryable below.

v1.2.11 (fragmented-txn fraud hole + trial dead-pointer + payment
bypasses — live 2026-12-03 23:30-23:32): the v1.2.9 fix FAILED live —
a screenshot re-send of the Kyaw Myo Lynn slip issued a THIRD key.
Root cause (proven by replaying the bot's own OCR on a degraded
copy of the slip): OCR splits the 20-digit KBZPay txn into two
10-digit runs ('0100435407' + '1028280707'), which the old
exact-match reuse check never matched — and the issue-time re-check
used the same fragment. Fix: fragment-aware reuse matching
(substring), a no-COMPLETE-txn gate (fragments only = escalate,
never auto-issue), a near-match (Hamming ≤2) escalate, and the
issue-time re-check over EVERY extracted candidate. Also: trial
asks now serve the bot's OWN trial keys (the "auto-reply" pointer
was dead in this chat), "can't find X" never gets the fallback,
"ဖေး"/"pay"/bare "နံပါတ်"/bare "လွှဲ" are payment keywords, and
the payment numbers are in AI_SYSTEM so even an AI answer gives
them. See sales_core.slip_txn_sets/find_reused/find_near and
handlers.on_photo gates (3)/(6) + _issue_flow.

Safety rules (hard):
- The key comes only from the GEMINI_API_KEY environment variable
  (the VPS .env, set by the user from his Google AI Studio key).
  No key anywhere in code, tests, logs or the repo.
- One call per incoming message (plus ONE retry on timeout/5xx,
  v1.2.10), 10s timeout per attempt. A 503 / 429 / timeout /
  empty reply / a reply carrying a link or an ss:// key all return
  None — the caller then sends the dictated fallback, never leaves
  a customer unanswered, never crashes.
- This module never raises: every failure path returns None.
- The live test (2026-12-03, connector helper) showed the model
  can split one reply across several response parts — so the reply
  is joined from ALL parts, never parts[0] only.
"""
import json
import logging
import os
import time
import urllib.error
import urllib.request

log = logging.getLogger("khp_bot")

DEFAULT_GEMINI_MODEL = "gemini-flash-lite-latest"
# DO NOT use gemini-2.5-flash / gemini-2.5-flash-lite: Google returns
# 404 "no longer available to new users" for this key (verified
# 2026-12-03). DO NOT use gemini-3.5-flash-lite either: it was the
# v1.2.5 default and verified working, then stopped answering
# (2026-12-03: no reply within 30s, live fallback on "အေးပါ").
# gemini-flash-lite-latest is verified fast (~1.5s) from this VM.
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models/"


def gemini_model():
    """The model to call: GEMINI_MODEL from the VPS .env, or the
    default. Read at call time (never import time) so tests can
    override it and the value always matches the live env. (A
    .env edit itself still needs a bot restart to be re-read.)"""
    return os.environ.get("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL


def gemini_url():
    """Full generateContent endpoint for the configured model."""
    return GEMINI_API_BASE + gemini_model() + ":generateContent"
AI_TIMEOUT_S = 10
MAX_HISTORY_TURNS = 3
MAX_REPLY_CHARS = 800
MAX_TURN_CHARS = 500

# v1.2.8: GB wording (user correction 2026-12-03 22:28) — the
# GB is the key's monthly usage limit. NEVER call it "data" and
# NEVER say GB can be bought separately: the v1.2.7 reply ("data
# ပမာဏ", "သပ်သပ် GB ဝယ်စရာ မလိုဘူး") made buyers think the
# 400GB IS mobile data. Same rule here as in the rule layer.
AI_SYSTEM = (
    "You are KHP - 25 BOT, an Outline VPN seller on Telegram. "
    "Reply in warm, respectful Burmese as ကျွန်တော်, ending sentences "
    "with ဗျ. Only SG, JP, TH servers exist — never mention another. "
    "Prices: 1 month 400GB 4,000 Ks; 2 months 1000GB 7,000 Ks; "
    "3 months 1500GB 10,000 Ks. Trial keys exist. Payment "
    "(KPay/Wave) comes first, key after the slip. Payment numbers: "
    "KPay 09763423467 (U Aung Hein Soe), Wave 09668560403 (Than Zaw "
    "Oo), note 'Payment' — if asked how to pay, ALWAYS give these "
    "numbers, never a vague deflection. If they want to "
    "buy, ask server and months. Keep it 1–3 short lines. Match "
    "their language (Burmese unless English). Never send or invent "
    "a link, key, price, or server. GB is the key's usage limit "
    "for the month — never call it 'data' and never say GB can be "
    "bought separately; not free internet; the phone still needs "
    "its own internet to connect. If asked what GB means, say "
    "that — don't offer trial keys.")


def ai_enabled():
    """True when a Gemini key is configured (VPS .env)."""
    return bool(os.environ.get("GEMINI_API_KEY"))


def _build_prompt(text, history):
    """One prompt: the last few turns, then this message. History
    is a list of {"role": "user"/"bot", "text": str} dicts."""
    lines = []
    for turn in (history or [])[-MAX_HISTORY_TURNS:]:
        role = "Customer" if turn.get("role") == "user" else "Bot"
        lines.append(f"{role}: {(turn.get('text') or '')[:MAX_TURN_CHARS]}")
    lines.append(f"Customer: {(text or '')[:MAX_TURN_CHARS]}")
    return "\n".join(lines)


def _post_json(url, payload, timeout):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def _extract_text(resp):
    """Join ALL response parts into one reply (see module docstring:
    the model can split a reply across parts)."""
    try:
        parts = resp["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts).strip()
    except (AttributeError, IndexError, KeyError, TypeError):
        return ""


def _clean_reply(text):
    """None when the reply is unusable — the caller falls back to
    the dictated wording. A link or an ss:// key in an AI reply is
    never sent to a customer: the AI must never invent links/keys."""
    if not text:
        return None
    t = text.strip()
    if not t:
        return None
    low = t.lower()
    if ("ss://" in low or "http://" in low or "https://" in low
            or "t.me" in low or "www." in low):
        return None
    if len(t) > MAX_REPLY_CHARS:
        return None
    return t


def _short_reason(exc):
    """Failure reason without the "failed: " prefix — shared by
    _exc_reason (the final-failure log line) and the retry log line."""
    if isinstance(exc, urllib.error.HTTPError):
        return "HTTP %s" % exc.code
    return type(exc).__name__


def _exc_reason(exc):
    """Short failure reason for the log line — the exception class
    (or the HTTP status), never the message: it could carry a URL
    with the key in it."""
    return "failed: %s" % _short_reason(exc)


def _retryable(exc):
    """Timeout or server error only (v1.2.10): a first call that
    timed out or got a 5xx deserves ONE retry — free-tier
    flakiness, not a dead key — and the retry is what turns a
    template fallback into a natural reply. A bad/empty reply is
    NEVER retried (it is not a transport failure: the call
    succeeded, the reply was unusable), and neither is a 4xx
    (the request itself is wrong — retrying it changes nothing).
    A URLError counts only when its reason is a timeout."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError):
        return isinstance(exc.reason, TimeoutError)
    return False


def _drop_reason(text):
    """Why a returned reply was unusable — mirrors _clean_reply."""
    if not text or not text.strip():
        return "dropped: empty"
    low = text.strip().lower()
    if ("ss://" in low or "http://" in low or "https://" in low
            or "t.me" in low or "www." in low):
        return "dropped: link"
    if len(text.strip()) > MAX_REPLY_CHARS:
        return "dropped: too_long"
    return "dropped: unknown"


def _log_fail(reason, start):
    """ONE log line per failed AI call (v1.2.7): reason + elapsed ms,
    so journalctl shows why a fallback happened. No key, no reply
    text, no prompt — nothing sensitive."""
    log.warning("ai_reply %s (%.0f ms)",
                reason, (time.monotonic() - start) * 1000)


def ai_reply(text, history=None, _post=None):
    """One Gemini call for a free-form customer message. Returns the
    reply text, or None when the AI is unavailable or the reply is
    unsafe — the caller then uses the dictated fallback. Never
    raises. _post is injected by tests (a fake transport).
    (v1.2.10) ONE retry on timeout / server error (5xx) only: the
    first attempt fails, the second is tried with the same 10s
    timeout; a bad/empty reply is never retried. Both call sites
    (main on_text ai_reply and the mid-flow ai_reply_then_ask path)
    go through here, so both get the retry."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    start = time.monotonic()
    payload = {
        "contents": [{"parts": [{"text": _build_prompt(text, history)}]}],
        "systemInstruction": {"parts": [{"text": AI_SYSTEM}]},
    }
    post = _post or _post_json
    url = gemini_url() + "?key=" + key
    for attempt in (1, 2):
        try:
            resp = post(url, payload, AI_TIMEOUT_S)
            raw = _extract_text(resp)
            reply = _clean_reply(raw)
            if reply is None:
                _log_fail(_drop_reason(raw), start)
            return reply
        except Exception as exc:  # noqa: BLE001
            if attempt == 1 and _retryable(exc):
                # Free-tier flakiness, not a dead key — one retry
                # is what saves this reply from a template line.
                log.warning("ai_reply retrying after %s (%.0f ms)",
                            _short_reason(exc),
                            (time.monotonic() - start) * 1000)
                continue
            _log_fail(_exc_reason(exc), start)
            return None
