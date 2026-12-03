"""AI talk layer (v1.2.6) — free Gemini, talk ONLY.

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

Safety rules (hard):
- The key comes only from the GEMINI_API_KEY environment variable
  (the VPS .env, set by the user from his Google AI Studio key).
  No key anywhere in code, tests, logs or the repo.
- One call per incoming message, 10s timeout, no retries. A 503 /
  429 / timeout / empty reply / a reply carrying a link or an ss://
  key all return None — the caller then sends the dictated
  fallback, never leaves a customer unanswered, never crashes.
- This module never raises: every failure path returns None.
- The live test (2026-12-03, connector helper) showed the model
  can split one reply across several response parts — so the reply
  is joined from ALL parts, never parts[0] only.
"""
import json
import os
import urllib.error
import urllib.request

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
MAX_HISTORY_TURNS = 6
MAX_REPLY_CHARS = 800
MAX_TURN_CHARS = 500

AI_SYSTEM = (
    "You are KHP - 25 BOT, an Outline VPN key seller on Telegram. "
    "Talk like a warm, respectful human shopkeeper in Burmese — "
    "always use ကျွန်တော် for yourself and end sentences with ဗျ. "
    "Only SG / JP / TH servers exist — never mention or invent any "
    "other server or country. Prices: 1 month 400GB 4,000 Ks, "
    "2 months 1000GB 7,000 Ks, 3 months 1500GB 10,000 Ks. Trial "
    "keys exist — a customer can try one first. Payment comes "
    "first (KPay / Wave) and the key is sent after the payment "
    "slip. If the customer wants to buy, ask which server "
    "(SG / JP / TH) and how many months. Keep replies short — "
    "1 to 3 short lines. Match the customer's language: Burmese "
    "unless they write in English. Never send a link, a key, or "
    "an ss:// address. Never invent a price, a server, a link, "
    "or a key.")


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


def ai_reply(text, history=None, _post=None):
    """One Gemini call for a free-form customer message. Returns the
    reply text, or None when the AI is unavailable or the reply is
    unsafe — the caller then uses the dictated fallback. Never
    raises. _post is injected by tests (a fake transport)."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None
    try:
        payload = {
            "contents": [{"parts": [{"text": _build_prompt(text, history)}]}],
            "systemInstruction": {"parts": [{"text": AI_SYSTEM}]},
        }
        post = _post or _post_json
        resp = post(gemini_url() + "?key=" + key, payload, AI_TIMEOUT_S)
        return _clean_reply(_extract_text(resp))
    except Exception:
        return None
