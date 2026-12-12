"""Telegram handlers for the KHP sales bot (python-telegram-bot v21).

Flows: buy (slip -> verify -> issue), key change / swap (ownership
checked), credit (reminders + day-3 delete), troubleshooting,
trial keys, "My keys", expiry reminders, owner tools
(/sales /pending /ok /no /credit /swaps /serverfixed /broadcast).

Rules mirrored from the sales loop:
- Send ONLY the key link, then a thank-you. Pin the key message.
- React ❤️ to customer messages. Never use 👍.
- Burmese, warm and polite, "ကျွန်တော်" never "ငါ".
- AI talk layer REMOVED in v1.2.12 (user order 2026-12-04
  ~01:05: "Gemini ဖြုတ်ပေးတော့" — since Gemini, everything
  went wrong). The bot is pure rules again, like before
  v1.2.5: a PURE-unknown message gets the dictated fallback
  verbatim, and an off-topic message mid-buy gets a brief ack
  + the pending question re-asked once. NO Gemini API call
  is made anywhere; GEMINI_API_KEY is unread and unused.
  The decide() actions are still named "ai_reply" /
  "ai_reply_then_ask" for history — they now mean
  "pure-unknown" / "pure-unknown mid-buy", answered by rules.
- Times in Myanmar 12-hour (မနက်/နေ့လယ်/ညနေ/ည), never 24-hour.
- A down server is "being UPDATED" — never "down/broken" to customers.
- Never log full key links or passwords (tags only).
"""
import asyncio
import datetime
import logging
import os
import re
import time

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, Update)
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from . import panels, state as state_mod
from .config import (AMOUNT_TO_MONTHS, GB, OWNER_ID, PANEL_PASSWORD,
                     PLANS, TRIAL_LINKS, VERSION)
from .sales_core import (MM, CREDIT_DAYS, HOW_TO_TG, MONTHS_FRESH_MS, check_slip_fraud,
                         classify, classify_photo,
                         clean_tag_name, count_escalations_today, decide,
                         detect_months, detect_server, detect_server_latest,
                         detect_unavailable_server, extract_key_name,
                         find_near, find_reused, best_reused, fmt_date_mm,
                         fmt_time_mm, log_escalation, log_unknown_phrase,
                         looks_like_slip, myanmar_digits,
                         norm, now_mm,
                         ocr_slip, plan_key, read_new_unknowns,
                         record_used_txn, slip_txn_sets, slip_txns,
                         swap_thank_you,
                         thank_you, credit_thank_you, server_down_message,
                         server_fixed_message, txn_counts, used_txns,
                         _txn_numbers_near,
                         qr_available, qr_tid)

log = logging.getLogger("khp_bot")

KNOWN_FORMS = {"Khin Hnin Phyu": "ma", "Maung Wi": "ko", "Soe Tint": "ko",
               "Aung Hein Soe": "ko"}

MAIN_MENU = InlineKeyboardMarkup([
    [InlineKeyboardButton("🛒 ကီးဝယ်မယ်", callback_data="menu:buy"),
     InlineKeyboardButton("🔑 ကျွန်တော့်ကီးများ", callback_data="menu:mykeys")],
    [InlineKeyboardButton("🔄 ကီးချိန်းမယ်", callback_data="menu:change"),
     InlineKeyboardButton("❓ အကူအညီ", callback_data="menu:help")],
])

MONTHS_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("၁ လ — ၄,၀၀၀ ကျပ်", callback_data="buy:m:1"),
     InlineKeyboardButton("၂ လ — ၇,၀၀၀ ကျပ်", callback_data="buy:m:2")],
    [InlineKeyboardButton("၃ လ — ၁၀,၀၀၀ ကျပ်", callback_data="buy:m:3")],
])

SERVER_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("🇸🇬 SG", callback_data="buy:s:SG"),
     InlineKeyboardButton("🇯🇵 JP", callback_data="buy:s:JP"),
     InlineKeyboardButton("🇹🇭 TH", callback_data="buy:s:TH")],
])

WELCOME = ("မင်္ဂလာပါဗျ 😊\n\n"
           "၁ လ 400GB က ၄,၀၀၀ ကျပ်\n"
           "၂ လ 1000GB က ၇,၀၀၀ ကျပ်\n"
           "၃ လ 1500GB က ၁၀,၀၀၀ ကျပ် ပါ။\n\n"
           "အစမ်းကီးလေးတွေ အရင်စမ်းကြည့်လို့ရပါတယ်ဗျ 👇\n\n"
           "SG 🇸🇬\n<pre>{sg}</pre>\n\n"
           "JP 🇯🇵\n<pre>{jp}</pre>\n\n"
           "TH 🇹🇭\n<pre>{th}</pre>\n\n"
           "စမ်းပြီးရင် ဘယ်ဆာဗာ ကောင်းလဲ ပြောပေးပါဗျ — "
           "ဝယ်ယူလိုရင် အောက်က ခလုတ်လေးတွေ နှိပ်လို့ရပါတယ်ဗျ 😊")


def _customer(st, user):
    rec = st["customers"].setdefault(str(user.id), {})
    rec.setdefault("name", user.first_name or "Customer")
    # Username (user 2026-12-03 04:42: owner messages must show it):
    # refresh whenever the user HAS one — setdefault alone froze the
    # first-seen value (None) forever, so older entries never gained
    # a username.
    if getattr(user, "username", None):
        rec["username"] = user.username
    else:
        rec.setdefault("username", None)
    if not rec.get("form"):
        rec["form"] = KNOWN_FORMS.get(rec["name"])
    return rec


def _owner_who(customer, user_id):
    """Owner-facing identity (user 2026-12-03 04:42 — 'username
    ပါထည့်ပို့ခိုင်း'): 'Name (@username, id 123)' when the customer
    has a username, else 'Name (id 123)'. Accepts a customer record
    or a plain name string."""
    if isinstance(customer, str):
        name, username = customer, None
    else:
        customer = customer or {}
        name = customer.get("name", "") or "Customer"
        username = customer.get("username")
    if username:
        return f"{name} (@{username}, id {user_id})"
    return f"{name} (id {user_id})"


def _owned_keys(st, user_id):
    return [k for k in st.get("issued_keys", [])
            if k.get("buyer_user_id") == user_id]


def _has_key(st, user_id):
    return bool(_owned_keys(st, user_id))


def _is_owner(user_id):
    return user_id == OWNER_ID


async def _react(message):
    try:
        await message.set_reaction("❤️")
    except Exception:
        pass


def _strip_head(text):
    # decide() builds replies as f"{head}၊ ..." — head is "" when the
    # form is unknown, leaving a stray Myanmar comma at the start.
    return text[2:] if text.startswith("၊ ") else text


async def _send(update, context, text, reply_markup=None, parse_mode=None):
    text = _strip_head(text)
    await context.bot.send_message(chat_id=update.effective_chat.id,
                                   text=text, reply_markup=reply_markup,
                                   parse_mode=parse_mode)


PASTE_LINE = "ကူးပြီး Outline app ထဲ paste လုပ်ပါဗျ 🙏"


async def _send_key(context, chat_id, link):
    """Send a key as a one-tap-copy code block plus the paste
    instruction. Telegram does NOT hand ss:// links to Outline, so a
    plain link cannot be tapped open — the customer copies it from
    the code block and pastes it into the Outline app. Returns the
    sent message (for pinning)."""
    return await context.bot.send_message(
        chat_id=chat_id,
        text=f"<pre>{link}</pre>\n\n{PASTE_LINE}",
        parse_mode="HTML")


# ---------------------------------------------------------------- buy flow
async def _refuse_fraud_issue(update, context, st, user, customer,
                              slip_ocr, verdict, detail, cands,
                              already_pending=False):
    """Refuse a proven-fraud slip at issue time (v1.2.12). The
    customer gets the EXACT reason; the owner gets an alert. When
    the slip is already pending (the /ok path), no NEW pending
    entry is made — the owner is deciding on it right now.
    Returns (False, verdict) so cmd_ok can drop the pending as
    decided instead of leaving it open."""
    reasons = {
        "reused": (
            f"REUSED TXN {detail} (extracted "
            f"{','.join(sorted(cands))})",
            "ဒီ slip နံပါတ်လေးနဲ့ ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ — "
            "slip အသစ်လေး ပို့ပေးပါဗျ 🙏",
            "fraud_reused"),
        "qr_mismatch": (
            "QR TXN MISMATCH",
            "QR နံပါတ် မကိုက်ဘူးဗျ — slip ပုံအပြည့်လေး "
            "ပြန်ပို့ပေးပါဗျ 🙏",
            "fraud_mismatch"),
        "qr_date_mismatch": (
            "QR DATE MISMATCH",
            "QR ရက်စွဲနဲ့ ပုံပေါ်က ရက်စွဲ မကိုက်ဘူးဗျ — "
            "slip အသစ်လေး ပြန်ပို့ပေးပါဗျ 🙏",
            "fraud_date_mismatch"),
        "qr_expired": (
            f"EXPIRED QR (exp {detail})",
            "QR သက်တမ်းကုန်နေပါတယ်ဗျ — slip အသစ်လေး "
            "ပို့ပေးပါဗျ 🙏",
            "fraud_expired_qr"),
    }
    reason, customer_line, kind = reasons[verdict]
    log.warning("issue refused: %s user %s", reason, user.id)
    if already_pending:
        await _send(update, context, customer_line)
        await _alert_owner(context, st, user.id, customer, kind,
                           f"/ok ပေးတဲ့ slip ကို ငြင်းလိုက်ပါပြီ — {reason}",
                           "ဒီ slip ကို /no နဲ့ ပိတ်ပေးပါဗျ — ကီးမထုတ်ပေးပါဘူး")
    else:
        await _fraud_reject(update, context, st, user, customer,
                            slip_ocr, None, kind, reason, customer_line)
    return False, verdict


async def _issue_flow(update, context, st, user, customer, months, server,
                      slip_ocr=None, is_credit=False, already_pending=False):
    """Create + test-connect + send a key.

    Returns (ok, note): ok True on success; note is "ok" when the
    slip was clean, "near"/"no_txn" when issued on a warned
    approval (no complete txn to verify), a fraud verdict
    ("reused"/"qr_mismatch"/"qr_date_mismatch"/"qr_expired")
    when refused, or "issue_failed" when the panel/test failed.
    Callers that ignore the return still get the customer messaged
    (key, rejection, or escalation) — no slip ever ends silent."""
    pw = PANEL_PASSWORD
    plan = plan_key(customer, months, server, user.id)
    # Every txn candidate the slip carries — the /ok path only has
    # the stored txn (the pending strips raw_text/qr_text), and the
    # stored txn may be an OCR fragment, so ALL of them are checked.
    cands = set()
    if slip_ocr:
        if slip_ocr.get("date"):
            plan["slip_date"] = slip_ocr["date"]
        qr, oc = slip_txns(slip_ocr)
        complete, _frags = slip_txn_sets(slip_ocr)
        cands |= set(qr) | set(oc)
        if slip_ocr.get("txn"):
            cands.add(slip_ocr["txn"])
        if slip_ocr.get("txns"):
            cands |= set(slip_ocr["txns"])
        # The recorded payment txn: the QR payload tid first, then
        # the complete txn stored at check time, then any complete
        # txn here — NEVER an OCR fragment (live 2026-12-03 23:31:
        # a fragment was recorded as the txn and the next re-send
        # sailed past the exact-match check).
        tid = qr_tid(slip_ocr.get("qr_text"))
        if tid:
            plan["slip_txn"] = tid
        elif slip_ocr.get("txn_complete"):
            plan["slip_txn"] = slip_ocr["txn_complete"]
        elif complete:
            plan["slip_txn"] = sorted(complete)[0]
        elif slip_ocr.get("txn"):
            plan["slip_txn"] = slip_ocr["txn"]
    txn = plan.get("slip_txn")
    # FRAUD CHOKE POINT (v1.2.12): EVERY issue path — on_photo
    # gate 7, /ok, held-slip completion — runs the FULL fraud
    # verdict here. The old check tested only a single txn with an
    # exact match, and SKIPPED the check entirely when the slip
    # carried no txn (`if txn and ...` in v1.2.10, `if cands else
    # set()` in v1.2.11). Live 2026-12-04 00:54: gate (6)
    # escalated a slip with no usable txn ("checking"), and the
    # approval then issued a fourth key for that one payment —
    # zero fraud checking on the approval path. Hard verdicts can
    # NEVER be overridden by any approval; soft verdicts (near /
    # no_txn) may be, but only with a loud warning to the owner
    # (see cmd_ok) — the owner's vision is the verification there.
    verdict = "ok"
    if slip_ocr is not None:
        verdict, detail = check_slip_fraud(slip_ocr, used_txns(st))
        if verdict in ("reused", "qr_mismatch", "qr_date_mismatch",
                       "qr_expired"):
            return await _refuse_fraud_issue(
                update, context, st, user, customer, slip_ocr,
                verdict, detail, cands,
                already_pending=already_pending)
    # The key is sent ONLY when it is created AND test-connected
    # (user 2026-12-03 04:36): no "issuing" promise before that —
    # a failed issue after a promise is a lie the customer sees.
    # And a panel/test exception must NEVER escape to on_error's
    # stall: it is an issue failure like any other (user 2026-12-03
    # 04:34 — /ok died this way, twice).
    try:
        ok, link, err = await asyncio.to_thread(
            panels.issue_key, plan, pw, False)
    except Exception as exc:  # noqa: BLE001
        ok, link, err = False, None, f"issue exception: {exc}"
    if not ok:
        log.warning("issue failed for %s: %s", plan["tag"], err)
        await _send(update, context,
                    "တောင်းပန်ပါတယ်ဗျ 🙏 ကီးလေး ထုတ်ပေးလို့ အဆင်မပြေဖြစ်နေပါတယ် — "
                    "စစ်ဆေးပြီး ပြန်ပို့ပေးပါ့မယ်နော်၊ ခဏလေးစောင့်ပေးပါဗျ။")
        await _escalate(update, context, st, user, customer,
                        f"ISSUE FAILED {plan['tag']}: {err}",
                        slip_ocr=slip_ocr)
        await _alert_owner(context, st, user.id, customer,
                           "issue_fail",
                           f"{plan['tag']} ကီးထုတ်မရဘူး — {str(err)[:120]}",
                           "ဝယ်သူကို စစ်ပြီး ပြန်ပို့ပေးမယ်လို့ ပြောပြီး "
                           "/pending ထဲ ထည့်ထားပါတယ်ဗျ")
        return False, "issue_failed"
    key_msg = await _send_key(context, update.effective_chat.id, link)
    try:
        await context.bot.pin_chat_message(
            chat_id=update.effective_chat.id, message_id=key_msg.message_id,
            disable_notification=True)
    except Exception:
        pass
    # First-time buyer (SBH II): the how-to follows the key as its own
    # message — one message, steps in order, never split. Repeat
    # buyers already know it, so they only get the paste line.
    first_time = not any(k.get("buyer_user_id") == user.id
                         for k in st.get("issued_keys", []))
    if first_time:
        await _send(update, context, HOW_TO_TG)
    # Key issued — the buy flow is over; clear the flow flags so no
    # later text re-triggers the plan prompt (v1.1 loop fix), and the
    # stored plan too (v1.1.1: a leftover plan must never declare
    # itself in a later flow).
    for k in ("awaiting_slip", "checking_slip", "verified_slip",
              "expecting", "pending_qr_tid", "months", "server",
              "troubleshooting", "orders", "swap_trial", "swap_apologize",
              "key_name", "wants_credit", "pending_owner",
              "pending_count", "checking_since_ms", "checking_count",
              "checking_pressure"):
        customer.pop(k, None)
    if is_credit:
        # (v1.2.14) The deadline the thank-you states is the SAME
        # day3 the credit tracker enforces: one issued_dt for both,
        # so the message date and the day-3 delete can never drift
        # across midnight.
        issued_dt = now_mm()
        deadline_dt = issued_dt + datetime.timedelta(
            days=CREDIT_DAYS)
        await _send(update, context, credit_thank_you(
            customer.get("form"), server, months, plan["named"],
            plan["price"], deadline_dt))
        _record_credit(st, user, customer, plan, issued_dt=issued_dt)
    else:
        old_slip = False
        if plan.get("slip_date"):
            try:
                sd = datetime.datetime.strptime(
                    plan["slip_date"], "%d/%m/%Y").date()
                old_slip = (now_mm().date() - sd).days >= 1
            except Exception:
                pass
        await _send(update, context, thank_you(
            customer.get("form"), server, months, plan["named"], old_slip))
    now_ms = int(now_mm().timestamp() * 1000)
    pay = "KPay" if (slip_ocr or {}).get("recipient") == "U Aung Hein Soe" \
        else ("Wave" if (slip_ocr or {}).get("recipient") == "Than Zaw Oo"
              else None)
    st["issued_keys"].append({
        "tag": plan["tag"], "server": server, "months": months,
        "gb": plan["total_gb"] // GB, "expiry_ms": plan["xui_expiry_ms"],
        "buyer_user_id": user.id, "buyer_name": customer.get("name", ""),
        "issued_ms": now_ms, "txn": txn, "pay": pay,
        "amount_ks": plan["price"], "credit": bool(is_credit)})
    if not is_credit:
        # (v1.2.14) A paid key settles a credit debt of the same
        # amount: the credit entry is marked paid, or the day-3
        # delete would fire on a key the customer already paid
        # for — nothing ever set paid=True before.
        _mark_credit_paid(st, user.id, plan["price"])
    if txn:
        record_used_txn(txn, {"source": "issued",
                              "buyer": plan["tag"], "server": server})
    d = state_mod.daily(st)
    d["kpay" if pay == "KPay" else "wave"] += plan["price"] \
        if not is_credit else 0
    d["sales"].append({
        "name": customer.get("name", "Customer"), "server": server,
        "months": months, "amount": plan["price"],
        "pay": pay or ("credit" if is_credit else "?"),
        "tag": plan["tag"], "credit": bool(is_credit),
        "at": fmt_time_mm(now_mm())})
    state_mod.save(st)
    log.info("issued %s on %s for user %s", plan["tag"], server, user.id)
    return True, verdict


def _mark_credit_paid(st, user_id, amount_ks):
    """Mark the oldest unpaid credit entry for this buyer whose
    amount matches a paid key as paid (v1.2.14). One payment
    settles one debt; a different amount never matches, so a paid
    purchase of something else can never clear a credit by
    accident. Returns the entry marked, or None."""
    cands = [e for e in st.get("credit_queue", [])
             if e.get("buyer_user_id") == user_id
             and not e.get("paid") and not e.get("deleted")
             and e.get("amount_ks") == amount_ks]
    if not cands:
        return None
    cands.sort(key=lambda e: e.get("issued_ms", 0))
    cands[0]["paid"] = True
    state_mod.save(st)
    log.info("credit paid: %s (%s Ks)", cands[0]["key_tag"], amount_ks)
    return cands[0]


def _record_credit(st, user, customer, plan, issued_dt=None):
    q = st.setdefault("credit_queue", [])
    if any(e.get("key_tag") == plan["tag"] for e in q):
        return
    issued_dt = issued_dt or now_mm()
    # (v1.2.14) day1/day2/day3 are computed from the SAME issued_dt
    # the thank-you message states as the deadline — one instant,
    # never two now_mm() calls that can straddle midnight.
    issued_ms = int(issued_dt.timestamp() * 1000)
    q.append({
        "buyer_user_id": user.id, "buyer_name": customer.get("name", ""),
        "buyer_username": user.username, "key_tag": plan["tag"],
        "server": plan["server"], "months": plan["months"],
        "amount_ks": plan["price"], "expiry": plan["named"],
        "issued_ms": issued_ms, "paid": False,
        "reminded1": False, "reminded2": False, "deleted": False,
        "day1_ms": int((issued_dt + datetime.timedelta(days=1)
                        ).timestamp() * 1000),
        "day2_ms": int((issued_dt + datetime.timedelta(days=2)
                        ).timestamp() * 1000),
        "day3_ms": int((issued_dt + datetime.timedelta(days=3)
                        ).timestamp() * 1000),
        "usage_log": []})
    state_mod.save(st)


async def _escalate(update, context, st, user, customer, reason,
                    slip_ocr=None, photo_path=None):
    """Forward a problem slip to the owner for a human decision."""
    existing = [p.get("id", 0) for p in st.get("pending_slips", [])]
    pid = (max(existing) + 1) if existing else 1
    st["pending_slips"].append({
        "id": pid,
        "user_id": user.id, "name": customer.get("name", ""),
        "username": customer.get("username"),
        "msg_id": update.effective_message.message_id
        if update.effective_message else None,
        "photo_path": photo_path,
        "ocr": {k: v for k, v in (slip_ocr or {}).items()
                if k not in ("raw_text", "qr_text")},
        "queued_ms": int(now_mm().timestamp() * 1000),
        "reason": reason})
    state_mod.save(st)
    caption = (f"⚠️ Slip #{pid} — {_owner_who(customer, user.id)}\n{reason}")
    if slip_ocr:
        caption += (f"\namount={slip_ocr.get('amount_ks')} "
                    f"date={slip_ocr.get('date')} "
                    f"recipient={slip_ocr.get('recipient')} "
                    f"qr={slip_ocr.get('qr_check')}")
        # (v1.2.11) The extracted txn numbers, so a duplicate that
        # slips past is diagnosable from this chat alone — no VPS
        # SSH needed to see what the bot actually read.
        if slip_ocr.get("txns"):
            caption += f"\ntxns={','.join(slip_ocr['txns'])}"
        if slip_ocr.get("txn_complete"):
            caption += f" complete={slip_ocr['txn_complete']}"
        # (v1.2.13) The OCR line as read — the owner sees exactly
        # what the bot extracted, so a mangled txn line is
        # diagnosable from this chat alone. Shown when no complete
        # txn was found.
        if slip_ocr.get("diag_line") and not slip_ocr.get("txn_complete"):
            caption += f"\ndiag: {slip_ocr['diag_line']}"
    caption += f"\n\n/ok {pid} SG 3 — ကီးထုတ်ပေးရန်\n/no {pid} — မထုတ်ပါ"
    # (v1.2.13) Neutral: the old line pushed /ok only — on a slip
    # the bot could not verify, that steered the owner into
    # approving an unverified duplicate (live 2026-12-04 01:21).
    caption += ("\n\n⏳ ဝယ်သူ စောင့်နေပါတယ် — စစ်ပြီးရင် /ok နဲ့ "
                "ထုတ်ပေးလို့ရသလို၊ /no နဲ့ မထုတ်ဘူးလို့လည်း "
                "ပြောလို့ရပါဗျ။")
    try:
        if photo_path and os.path.exists(photo_path):
            await context.bot.send_photo(chat_id=OWNER_ID, photo=open(
                photo_path, "rb"), caption=caption)
        else:
            await context.bot.send_message(chat_id=OWNER_ID, text=caption)
    except Exception as exc:  # noqa: BLE001
        log.warning("escalate to owner failed: %s", exc)
    return pid


_ALERT_WINDOW_MS = 3600 * 1000
_ALERT_MAX = 200


async def _alert_owner(context, st, user_id, customer, kind, reason, did):
    """Immediate owner alert for an unusual incident (user order
    2026-12-03): '🔴 ထူးခြားချက် — Name (@username, id 123) —
    reason — what the bot did'. Anti-spam: the same kind for the
    same customer at most once an hour. Best-effort — never breaks
    the customer reply."""
    try:
        now_ms = int(now_mm().timestamp() * 1000)
        key = f"{kind}:{user_id}"
        alerts = st.setdefault("incident_alerts", [])
        alerts[:] = [a for a in alerts
                     if now_ms - a.get("at_ms", 0) < _ALERT_WINDOW_MS]
        if any(a.get("key") == key for a in alerts):
            return False
        alerts.append({"key": key, "at_ms": now_ms})
        del alerts[:max(0, len(alerts) - _ALERT_MAX)]
        state_mod.save(st)
        await context.bot.send_message(
            chat_id=OWNER_ID,
            text=f"🔴 ထူးခြားချက် — {_owner_who(customer, user_id)} — "
                 f"{reason} — {did}")
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("owner alert failed: %s", exc)
        return False


def _note_failed_slip(st, user_id):
    """Count one customer's failed (rejected) slips in the last 24h.
    Returns the count — 3+ in a day is a possible fraudster (the
    owner gets ONE alert for it, via _alert_owner's dedup)."""
    now_ms = int(now_mm().timestamp() * 1000)
    failed = st.setdefault("failed_slips", {})
    lst = [m for m in failed.get(str(user_id), [])
           if now_ms - m < 24 * 3600 * 1000]
    lst.append(now_ms)
    failed[str(user_id)] = lst
    state_mod.save(st)
    return len(lst)


async def _fraud_reject(update, context, st, user, customer, ocr, path,
                        kind, reason, customer_line):
    """A definitively bad slip (v1.2 items 2 + 3): the customer gets
    the EXACT reason, the owner gets a /pending entry AND an
    immediate alert naming the slip and that a key waits on his /ok.
    A 3rd failed slip from the same customer in one day also alerts
    as possible fraud. Returns the pending id."""
    customer["checking_slip"] = False
    customer["awaiting_slip"] = True
    await _send(update, context, customer_line)
    pid = await _escalate(update, context, st, user, customer, reason,
                          slip_ocr=ocr, photo_path=path)
    await _alert_owner(context, st, user.id, customer,
                       kind, f"slip #{pid} — {reason}",
                       # (v1.2.13) Neutral, no /ok promise: a hard
                       # verdict cannot be /ok'd anyway (v1.2.12),
                       # and /no is the right way to close it.
                       f"/pending ထဲ ထည့်ထားတယ် — /no {pid} နဲ့ "
                       f"ပိတ်ပေးပါဗျ")
    if _note_failed_slip(st, user.id) == 3:
        await _alert_owner(context, st, user.id,
                           customer, "repeat_fail",
                           "slip ၃ ခု ဆက်တိုက် မအောင်မြင်ဘူး "
                           "(လိမ်တဲ့ slip ဖြစ်နိုင်တယ်)",
                           "/pending ထဲက slip တွေကို စစ်ပေးပါဗျ")
    state_mod.save(st)
    return pid


async def _send_trial_keys(update, context, intro, closing=None):
    """Today's trial keys as one-tap-copy code blocks (the same
    <pre> format as /start) — used when a paying customer is asked
    to try the servers before a swap. `closing` overrides the
    default swap-flavoured line (v1.2.11: a trial ASK is not a
    swap, and a server-down note is not either)."""
    await _send(update, context,
                f"{intro}\n\n"
                f"SG 🇸🇬\n<pre>{TRIAL_LINKS['SG']}</pre>\n\n"
                f"JP 🇯🇵\n<pre>{TRIAL_LINKS['JP']}</pre>\n\n"
                f"TH 🇹🇭\n<pre>{TRIAL_LINKS['TH']}</pre>\n\n"
                f"{PASTE_LINE}\n\n"
                f"{closing or 'ဘယ်ဆာဗာ လိုင်းကောင်းလဲ ပြောပေးပါဗျ — အဲ့ဆာဗာနဲ့ လဲပေးပါ့မယ်ဗျ 🙏'}",
                parse_mode="HTML")


# ---------------------------------------------------------------- change / swap
async def _start_change(update, context, st, user, customer):
    """Customer-initiated key change. Ownership is checked against
    buyer_user_id in state — nobody can change someone else's key."""
    owned = _owned_keys(st, user.id)
    if not owned:
        await _send(update, context,
                    "ဝယ်ထားတဲ့ ကီးလေး မတွေ့ဘူးဗျ 😊\n\n"
                    "ကီးဝယ်ထားတဲ့အကောင့်နဲ့ လာပြောပေးပါဗျ — "
                    "ဒါမှမဟုတ် ဝယ်ထားတဲ့ ကီးလေး အပြည့်အစုံကို "
                    "copy ကူးပြီး ပို့ပေးပါဗျ။")
        return
    if len(owned) == 1:
        await _ask_change_server(update, context, st, user, owned[0])
        return
    kb = [[InlineKeyboardButton(
        f"{k['tag']} ({k['server']})",
        callback_data=f"chg:key:{k['tag']}")] for k in owned]
    kb.append([InlineKeyboardButton("❌ မလုပ်တော့ဘူး",
                                    callback_data="chg:cancel")])
    await _send(update, context,
                "ဘယ်ကီးလေး ချိန်းပေးရမလဲနော် — ရွေးပေးပါဗျ 👇",
                reply_markup=InlineKeyboardMarkup(kb))


async def _ask_change_server(update, context, st, user, key):
    customer = _customer(st, user)
    customer["change"] = {"tag": key["tag"], "server": key["server"]}
    state_mod.save(st)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton(f"🇸🇬 SG {'(အခု)' if key['server'] == 'SG' else ''}",
                              callback_data="chg:srv:SG"),
         InlineKeyboardButton(f"🇯🇵 JP {'(အခု)' if key['server'] == 'JP' else ''}",
                              callback_data="chg:srv:JP"),
         InlineKeyboardButton(f"🇹🇭 TH {'(အခု)' if key['server'] == 'TH' else ''}",
                              callback_data="chg:srv:TH")],
        [InlineKeyboardButton("❌ မလုပ်တော့ဘူး", callback_data="chg:cancel")],
    ])
    await _send(update, context,
                f"{key['tag']} ({key['server']}) ကီးလေးကို ချိန်းပေးမယ်ဗျ။\n\n"
                "ဘယ်ဆာဗာလေးနဲ့ ချိန်းပေးရမလဲနော် — "
                "အခု ဆာဗာအတိုင်းပဲ ထားချင်ရင် အခု ဆာဗာကို နှိပ်ပါဗျ 👇",
                reply_markup=kb)


async def _do_change(update, context, st, user, customer, target_server):
    """Delete old FIRST, then issue fresh with same tag/expiry and
    remaining GB. Test-connect before sending."""
    change = customer.get("change") or {}
    tag = change.get("tag")
    if not tag:
        await _send(update, context, "ချိန်းမယ့် ကီးလေး မတွေ့ဘူးဗျ — "
                                     "/change ကနေ ပြန်စပေးပါဗျ။")
        return
    owned = [k for k in _owned_keys(st, user.id) if k["tag"] == tag]
    if not owned:
        await _send(update, context,
                    "ဒီကီးလေးက သူဌေးရဲ့ ကီးမဟုတ်ဘူးဗျ 😊\n\n"
                    "ကိုယ်ဝယ်ထားတဲ့ ကီးလေးပဲ ချိန်းလို့ရပါတယ်နော်။")
        return
    key = owned[0]
    old = await asyncio.to_thread(
        panels.find_customer_key, clean_tag_name(customer["name"]),
        PANEL_PASSWORD)
    # Prefer the exact tag match over the prefix lookup.
    if not old or old[1] != tag:
        old = (key["server"], key["tag"],
               key["expiry_ms"] if key["server"] == "JP"
               else int(key["expiry_ms"] / 1000),
               key["gb"] * GB, 0)
    ok, link, named, err = await asyncio.to_thread(
        panels.swap_key, customer, target_server, PANEL_PASSWORD, False,
        old)
    if not ok:
        log.warning("swap failed for %s: %s", tag, err)
        await _send(update, context,
                    "တောင်းပန်ပါတယ်ဗျ 🙏 ကီးလေး ချိန်းပေးလို့ အဆင်မပြေဖြစ်နေပါတယ် — "
                    "စစ်ဆေးပြီး ပြန်ပို့ပေးပါ့မယ်နော်၊ ခဏလေးစောင့်ပေးပါဗျ။")
        await _escalate(update, context, st, user, customer,
                        f"SWAP FAILED {tag} -> {target_server}: {err}")
        return
    key_msg = await _send_key(context, update.effective_chat.id, link)
    try:
        await context.bot.pin_chat_message(
            chat_id=update.effective_chat.id, message_id=key_msg.message_id,
            disable_notification=True)
    except Exception:
        pass
    # A swap that came out of troubleshooting (trial-first) carries an
    # apology — the key failed the customer, and SBH II takes
    # responsibility for that. A plain change request does not.
    apologize = bool(customer.pop("swap_apologize", None))
    thank = swap_thank_you(customer.get("form"), target_server, named)
    if apologize:
        thank = ("အဆင်မပြေခဲ့တာ တောင်းပန်ပါတယ်ဗျ 🙏\n\n" + thank)
    await _send(update, context, thank)
    now_ms = int(now_mm().timestamp() * 1000)
    st["swaps"].append({
        "old_tag": tag, "new_tag": tag, "server_old": key["server"],
        "server_new": target_server, "buyer_user_id": user.id,
        "buyer_name": customer.get("name", ""),
        "swapped_ms": now_ms, "reason": "customer requested change"})
    d = state_mod.daily(st)
    d["swaps"].append({"name": customer.get("name", ""),
                       "tag": tag, "from": key["server"],
                       "to": target_server, "at": fmt_time_mm(now_mm())})
    # The new key replaces the old one in issued_keys.
    for k in st["issued_keys"]:
        if k["tag"] == tag and k.get("buyer_user_id") == user.id:
            k["server"] = target_server
            k["swapped_ms"] = now_ms
    customer.pop("change", None)
    customer.pop("troubleshooting", None)
    customer.pop("swap_trial", None)
    customer.pop("orders", None)
    customer.pop("key_name", None)
    state_mod.save(st)
    log.info("swapped %s %s -> %s for user %s", tag, key["server"],
             target_server, user.id)


# ---------------------------------------------------------------- my keys
async def _my_keys(update, context, st, user):
    owned = _owned_keys(st, user.id)
    if not owned:
        await _send(update, context,
                    "ဝယ်ထားတဲ့ ကီးလေး မရှိသေးဘူးဗျ 😊\n\n"
                    "ကီးဝယ်ချင်ရင် /start ကနေ စလို့ရပါတယ်ဗျ။",
                    reply_markup=MAIN_MENU)
        return
    lines = ["🔑 ကျွန်တော့်ကီးများ\n"]
    for k in owned:
        status = await asyncio.to_thread(
            panels.get_key_status, k["server"], k["tag"], PANEL_PASSWORD)
        if status:
            exp_ms, total, used = status
            exp = datetime.datetime.fromtimestamp(exp_ms / 1000, MM)
            left = max(0, total - used)
            lines.append(
                f"• {k['tag']} ({k['server']})\n"
                f"  သက်တမ်း — {fmt_date_mm(exp)} အထိ\n"
                f"  သုံးပြီး — {used / GB:.1f}GB / {total / GB:.0f}GB "
                f"(ကျန် {left / GB:.1f}GB)")
        else:
            exp = datetime.datetime.fromtimestamp(
                k["expiry_ms"] / 1000, MM)
            lines.append(f"• {k['tag']} ({k['server']})\n"
                         f"  သက်တမ်း — {fmt_date_mm(exp)} အထိ")
    lines.append("\nကီးချိန်းချင်ရင် /change လို့ ရိုက်ပေးပါဗျ 😊")
    await _send(update, context, "\n".join(lines), reply_markup=MAIN_MENU)


# ---------------------------------------------------------------- commands
async def cmd_start(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    customer = _customer(st, user)
    # A fresh /start means a fresh plan (v1.1.1): clear any months /
    # server left over from an earlier flow, so a bare "SG" after
    # /start can never declare a stale "N လ (SG)".
    _clear_flow(st, user.id)
    state_mod.save(st)
    # Trial links ride in <pre> blocks (HTML) so Telegram shows a
    # one-tap copy button per key — tapping an ss:// link does NOT
    # open it in Outline, so every key the bot sends goes in a code
    # block (see _issue_flow / _do_change) with a paste instruction.
    await _send(update, context, WELCOME.format(
        sg=TRIAL_LINKS["SG"], jp=TRIAL_LINKS["JP"], th=TRIAL_LINKS["TH"]),
        reply_markup=MAIN_MENU, parse_mode="HTML")


def _clear_flow(st, user_id):
    """Clear one customer's buy-flow flags (issue done, or the owner
    resolved the escalation with /ok or /no). The stored plan
    (months/server) is cleared too (v1.1.1): a plan left over from an
    earlier, finished flow must never declare itself in a later one."""
    rec = st.get("customers", {}).get(str(user_id))
    if rec:
        for k in ("awaiting_slip", "checking_slip", "verified_slip",
                  "expecting", "pending_qr_tid", "months", "server",
                  "months_ms",
                  "troubleshooting", "orders", "swap_trial",
                  "swap_apologize", "key_name", "wants_credit",
                  "pending_owner", "pending_count", "checking_since_ms",
                  "checking_count", "checking_pressure"):
            rec.pop(k, None)


async def cmd_help(update, context):
    await _send(update, context,
                "အကူအညီ ❓\n\n"
                "/start — စျေးနဲ့ အစမ်းကီးတွေ ပြန်ကြည့်ရန်\n"
                "/mykeys — ကျွန်တော့်ကီးများ ကြည့်ရန်\n"
                "/change — ကီးချိန်းရန်\n\n"
                "ကီးဝယ်ချင်ရင် — ဆာဗာရွေးပြီး ငွေလွှဲ၊ slip ပို့ပေးပါဗျ။\n"
                "ကီးမချိတ်ရင် — ဖုန်း restart လုပ်ပြီး Outline app ကို "
                "ပိတ်ပြန်ဖွင့်ကြည့်ပါဗျ။\n\n"
                "တစ်ခုခုအဆင်မပြေရင် ဒီမှာပဲ ပြောပေးပါဗျ 😊",
                reply_markup=MAIN_MENU)


async def cmd_mykeys(update, context):
    st = context.bot_data["state"]
    await _my_keys(update, context, st, update.effective_user)


def _owner_only(func):
    async def wrapper(update, context):
        if not _is_owner(update.effective_user.id):
            await _send(update, context, "ဒီ command က ပိုင်ရှင်အတွက်ပါဗျ 😊")
            return
        return await func(update, context)
    return wrapper


@_owner_only
async def cmd_version(update, context):
    """Owner-only live diagnostics (v1.2.12): which code is actually
    running, and whether the fraud registry is loaded. A stale
    process on the VPS (old version after a pull) or a missing seed
    is visible from the chat alone — no VPS SSH, no terminal."""
    st = context.bot_data["state"]
    counts = txn_counts(st)
    started = context.bot_data.get("started_at")
    if started:
        secs = int(time.time() - started)
        uptime = f"{secs // 3600}နာရီ {secs % 3600 // 60}မိနစ်"
    else:
        uptime = "မသိပါ"
    seed_line = (f"{counts['seed']:,}" if counts["seed"] is not None
                 else f"❌ မရှိပါ ({counts['seed_error']})")
    runtime_line = (f"{counts['runtime']:,}"
                    if counts["runtime"] is not None else "မရှိပါ")
    await _send(update, context,
                f"🤖 KHP Sales Bot v{VERSION}\n"
                f"• seed txns: {seed_line}\n"
                f"• runtime txns: {runtime_line}\n"
                f"• state ထဲ ထုတ်ပြီးသား ကီး: {counts['state']}\n"
                # (v1.2.13) QR decoding needs OpenCV on the VPS —
                # False means qr=none for EVERY slip, however clear.
                f"• QR decode: {'✅ ရပါတယ်' if qr_available() else '❌ မရပါ (cv2 မရှိ)'}\n"
                f"• uptime: {uptime}")


async def _boot_check(app):
    """Startup self-check (v1.2.12, runs once via post_init): log
    the fraud-registry counts, and ALERT the owner at once when
    the seed is missing or empty — a bot running without the seed
    has NO reuse protection, and that used to fail silently (live
    2026-12-04 00:54: a fourth key for one payment)."""
    st = app.bot_data["state"]
    counts = txn_counts(st)
    log.info("boot: bot v%s seed=%s runtime=%s state_keys=%s qr=%s",
             VERSION, counts["seed"], counts["runtime"], counts["state"],
             "on" if qr_available() else "MISSING(cv2)")
    if not counts["seed_ok"]:
        log.error("boot: used-txn seed MISSING/EMPTY (%s) — duplicate "
                  "slips will NOT be caught", counts["seed_error"])
        try:
            await app.bot.send_message(
                chat_id=OWNER_ID,
                text="🔴 Bot စတင်တာ seed မပါဘူးဗျ — သုံးပြီးသား slip "
                     f"တွေကို စစ်လို့ မရဘူးဗျ ({counts['seed_error']}) — "
                     "အလိမ်ခံနိုင်တယ်ဗျ၊ ရောင်းတာ ရပ်ထားပြီး seed ကို "
                     "စစ်ပေးပါဗျ 🙏")
        except Exception as exc:  # noqa: BLE001
            log.warning("boot: owner seed alert failed: %s", exc)


async def cmd_change(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    customer = _customer(st, user)
    await _start_change(update, context, st, user, customer)


@_owner_only
async def cmd_sales(update, context):
    st = context.bot_data["state"]
    d = state_mod.daily(st)
    today = state_mod.today_key()
    lines = [f"📊 {today} ရောင်းရငွေ\n"]
    n = 0
    for s in d["sales"]:
        n += 1
        lines.append(f"({myanmar_digits(n)}) {s['name']} = {s['server']} "
                     f"{myanmar_digits(s['months'])} လ = "
                     f"{s['amount']:,} ကျပ် ({s['pay']})")
        lines.append("")
    lines.append("Base Line:")
    lines.append(f"• Total Kpay = {d['kpay']:,} ကျပ်")
    lines.append(f"• Total wave = {d['wave']:,} ကျပ်")
    lines.append("")
    notes = []
    for s in d["swaps"]:
        notes.append(f"ကီးချိန်း — {s['name']} {s['tag']} "
                     f"{s['from']} → {s['to']}")
    unpaid = [e for e in st.get("credit_queue", [])
              if not e.get("paid") and not e.get("deleted")]
    for e in unpaid:
        notes.append(f"အကြွေး မပေးရသေး — {e['buyer_name']} "
                     f"{e['key_tag']} {e['amount_ks']:,} ကျပ်")
    pending = st.get("pending_slips", [])
    if pending:
        notes.append(f"စစ်ဖို့ ကျန် slip — {len(pending)} ခု (/pending)")
    lines.append("• ထူးခြားချက် — " + ("; ".join(notes) if notes else "မရှိပါ"))
    await _send(update, context, "\n".join(lines))


@_owner_only
async def cmd_pending(update, context):
    st = context.bot_data["state"]
    pending = st.get("pending_slips", [])
    if not pending:
        await _send(update, context, "စစ်ဖို့ ကျန် slip မရှိပါဘူးဗျ ✅")
        return
    lines = ["⚠️ စစ်ဖို့ ကျန် slip များ\n"]
    for p in pending:
        ocr = p.get("ocr", {})
        who = _owner_who({"name": p.get("name", ""),
                          "username": p.get("username")},
                         p.get("user_id"))
        lines.append(f"#{p['id']} — {who}\n"
                     f"  {p.get('reason', '')}\n"
                     f"  amount={ocr.get('amount_ks')} "
                     f"date={ocr.get('date')} "
                     f"qr={ocr.get('qr_check')}\n"
                     f"  /ok {p['id']} SG 3  |  /no {p['id']}")
    await _send(update, context, "\n".join(lines))


@_owner_only
async def cmd_ok(update, context):
    st = context.bot_data["state"]
    args = (update.message.text or "").split()
    if len(args) < 4:
        await _send(update, context, "သုံးပုံ — /ok <id> <SG|JP|TH> <လ>")
        return
    try:
        pid, server, months = int(args[1]), args[2].upper(), int(args[3])
    except ValueError:
        await _send(update, context, "သုံးပုံ — /ok <id> <SG|JP|TH> <လ>")
        return
    if server not in ("SG", "JP", "TH") or months not in (1, 2, 3):
        await _send(update, context, "ဆာဗာ SG/JP/TH၊ လ ၁/၂/၃ ပဲ ရပါတယ်ဗျ။")
        return
    p = next((x for x in st.get("pending_slips", []) if x["id"] == pid),
             None)
    if not p:
        await _send(update, context, f"Slip #{pid} မတွေ့ဘူးဗျ။")
        return
    # Owner approved — log the decision for the teaching job.
    log_escalation(p.get("reason", ""), "approved",
                   os.path.dirname(state_mod.STATE_PATH))
    customer = {"name": p.get("name", "Customer"),
                "form": _customer(st, type("U", (), {
                    "id": p["user_id"], "first_name": p.get("name", ""),
                    "username": p.get("username")})).get("form")}
    fake_update = type("U", (), {
        "effective_chat": type("C", (), {"id": p["user_id"]})(),
        "effective_message": None})()
    # The fraud verdict BEFORE issuing (v1.2.12): a near-match or
    # no-txn slip is issued on the owner's vision alone — the
    # approval must carry a loud warning, because the reuse check
    # could not prove the slip fresh. (Computed here, because
    # after a successful issue the txn is recorded and a fresh
    # check would call the same slip "reused".)
    pre_verdict, pre_detail = check_slip_fraud(
        p.get("ocr") or {}, used_txns(st))
    ok, note = await _issue_flow(fake_update, context, st,
                                 type("U", (), {"id": p["user_id"]})(),
                                 customer, months, server,
                                 slip_ocr=p.get("ocr"),
                                 already_pending=True)
    if ok:
        st["pending_slips"] = [x for x in st["pending_slips"]
                               if x["id"] != pid]
        _clear_flow(st, p["user_id"])
        state_mod.save(st)
        reply = f"✅ Slip #{pid} — ကီးထုတ်ပေးလိုက်ပြီဗျ။"
        if pre_verdict == "near":
            reply += (
                f"\n\n⚠️ သတိပေးချက် — ဒီ slip ရဲ့ နံပါတ်က သုံးပြီးသား "
                f"slip နံပါတ် {pre_detail} နဲ့ ၁-၂ လုံးပဲ ကွာတယ်ဗျ — "
                f"OCR မှားဖတ်တာလည်း ဖြစ်နိုင်သလို၊ slip အဟောင်း "
                f"ပြန်ပို့တာလည်း ဖြစ်နိုင်တယ်ဗျ။ ပိုင်ရှင် ကိုယ်တိုင် "
                f"စစ်ပြီးမှ အတည်ပြုခဲ့တာမို့ ထုတ်ပေးလိုက်ပါပြီဗျ။")
        elif pre_verdict == "no_txn":
            reply += (
                "\n\n⚠️ သတိပေးချက် — ဒီ slip မှာ txn နံပါတ် စစ်လို့ "
                "မရခဲ့ဘူးဗျ (NO TXN) — ကီးထုတ်ပေးလိုက်ပြီ၊ ဒါပေမယ့် "
                "ဒီ slip ပြန်ပို့ရင် bot က အဟောင်းမှန်း မသိနိုင်ဘူးဗျ — "
                "ပိုင်ရှင် ကိုယ်တိုင် စစ်ပြီးမှ အတည်ပြုခဲ့တာမို့ "
                "ထုတ်ပေးလိုက်ပါပြီဗျ။")
        await _send(update, context, reply)
    elif note in ("reused", "qr_mismatch", "qr_date_mismatch",
                  "qr_expired"):
        # Proven fraud — the approval is REFUSED, never overridden.
        # Decided: drop the pending and count it rejected.
        log_escalation(p.get("reason", ""), "rejected",
                       os.path.dirname(state_mod.STATE_PATH))
        st["pending_slips"] = [x for x in st["pending_slips"]
                               if x["id"] != pid]
        _clear_flow(st, p["user_id"])
        state_mod.save(st)
        await _send(
            update, context,
            f"❌ Slip #{pid} — လိမ်တဲ့ slip ဖြစ်နေလို့ ကီးမထုတ်ပေးပါဘူးဗျ "
            f"({note}) — ဝယ်သူကို အကြောင်းကြားပြီးပါပြီဗျ။")
    else:
        await _send(update, context, f"❌ Slip #{pid} — ကီးထုတ်မရဘူးဗျ။")


@_owner_only
async def cmd_no(update, context):
    st = context.bot_data["state"]
    args = (update.message.text or "").split()
    if len(args) < 2:
        await _send(update, context, "သုံးပုံ — /no <id>")
        return
    try:
        pid = int(args[1])
    except ValueError:
        await _send(update, context, "သုံးပုံ — /no <id>")
        return
    p = next((x for x in st.get("pending_slips", []) if x["id"] == pid),
             None)
    if not p:
        await _send(update, context, f"Slip #{pid} မတွေ့ဘူးဗျ။")
        return
    # Owner rejected — log the decision for the teaching job.
    log_escalation(p.get("reason", ""), "rejected",
                   os.path.dirname(state_mod.STATE_PATH))
    st["pending_slips"] = [x for x in st["pending_slips"]
                           if x["id"] != pid]
    _clear_flow(st, p["user_id"])
    state_mod.save(st)
    try:
        await context.bot.send_message(
            chat_id=p["user_id"],
            text="တောင်းပန်ပါတယ်ဗျ 🙏 slip လေးကို စစ်ဆေးကြည့်တာ "
                 "အဆင်မပြေဖြစ်နေလို့ပါ — ငွေလွှဲတဲ့ အကောင့်ကနေ "
                 "ပြန်စစ်ပေးပါဗျ၊ ဒါမှမဟုတ် slip အသစ်လေး "
                 "ပို့ပေးပါဗျ။")
    except Exception:
        pass
    await _send(update, context, f"Slip #{pid} — မထုတ်ဘူးလို့ ပြောလိုက်ပြီဗျ။")


@_owner_only
async def cmd_credit(update, context):
    st = context.bot_data["state"]
    q = [e for e in st.get("credit_queue", [])
         if not e.get("paid") and not e.get("deleted")]
    if not q:
        await _send(update, context, "အကြွေး မပေးရသေး ကီး မရှိပါဘူးဗျ ✅")
        return
    lines = ["💳 အကြွေး မပေးရသေး ကီးများ\n"]
    for e in q:
        lines.append(f"• {e['buyer_name']} — {e['key_tag']} "
                     f"({e['server']}) {e['amount_ks']:,} ကျပ်")
    await _send(update, context, "\n".join(lines))


@_owner_only
async def cmd_swaps(update, context):
    st = context.bot_data["state"]
    swaps = st.get("swaps", [])[-10:]
    if not swaps:
        await _send(update, context, "ကီးချိန်းထားတာ မရှိသေးပါဘူးဗျ။")
        return
    lines = ["🔄 ကီးချိန်းထားတာများ (နောက်ဆုံး ၁၀ ခု)\n"]
    for s in swaps:
        when = datetime.datetime.fromtimestamp(s["swapped_ms"] / 1000, MM)
        lines.append(f"• {s['buyer_name']} — {s['old_tag']} "
                     f"{s['server_old']} → {s['server_new']} "
                     f"({fmt_date_mm(when)})")
    await _send(update, context, "\n".join(lines))


@_owner_only
async def cmd_serverfixed(update, context):
    st = context.bot_data["state"]
    args = (update.message.text or "").split()
    if len(args) < 2 or args[1].upper() not in ("SG", "JP", "TH"):
        await _send(update, context, "သုံးပုံ — /serverfixed <SG|JP|TH>")
        return
    server = args[1].upper()
    entries = [e for e in st.get("server_down_notified", [])
               if e.get("server") == server]
    if not entries:
        await _send(update, context, f"{server} အတွက် စောင့်နေသူ မရှိပါဘူးဗျ။")
        return
    sent = 0
    for e in entries:
        try:
            form = _customer(st, type("U", (), {
                "id": e["user_id"], "first_name": e.get("name", ""),
                "username": None})).get("form")
            await context.bot.send_message(
                chat_id=e["user_id"],
                text=server_fixed_message(form, server))
            sent += 1
        except Exception:
            pass
    st["server_down_notified"] = [
        e for e in st.get("server_down_notified", [])
        if e.get("server") != server]
    st.get("server_down", {}).pop(server, None)
    state_mod.save(st)
    await _send(update, context,
                f"✅ {server} ပြန်ကောင်းကြောင်း လူ {sent} ယောက်ကို "
                f"ပြောလိုက်ပြီဗျ။")


@_owner_only
async def cmd_broadcast(update, context):
    st = context.bot_data["state"]
    text = (update.message.text or "").split(" ", 1)
    if len(text) < 2 or not text[1].strip():
        await _send(update, context, "သုံးပုံ — /broadcast <စာသား>")
        return
    msg = text[1].strip()
    count = len(st.get("customers", {}))
    st["broadcast_pending"][str(OWNER_ID)] = {
        "text": msg, "count": count,
        "at_ms": int(now_mm().timestamp() * 1000)}
    state_mod.save(st)
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ ပို့မယ်", callback_data="bc:yes"),
         InlineKeyboardButton("❌ မပို့ဘူး", callback_data="bc:no")]])
    await _send(update, context,
                f"ဒီစာကို ဝယ်သူ {count} ယောက်လုံးကို ပို့မယ်ဗျ —\n\n"
                f"{msg}\n\nသေချာလားဗျ?",
                reply_markup=kb)


# ---------------------------------------------------------------- callbacks
# Months chosen in THIS flow (v1.2.1): stamped when months come from
# a fresh source (buy:m: tap, text, or slip caption). Older than
# MONTHS_FRESH_MS — or never stamped — is STALE and must never
# declare a plan: the live test declared "2 လ (SG)" from a months=2
# left over from an earlier session.


def _months_fresh(customer):
    ms = customer.get("months_ms")
    if not ms:
        return False
    try:
        return (int(now_mm().timestamp() * 1000) - int(ms)
                < MONTHS_FRESH_MS)
    except (TypeError, ValueError):
        return False


async def on_callback(update, context):
    st = context.bot_data["state"]
    query = update.callback_query
    await query.answer()
    user = query.from_user
    customer = _customer(st, user)
    data = query.data or ""
    if data == "menu:buy":
        customer["expecting"] = "months"
        state_mod.save(st)
        await query.edit_message_text(
            "ကီးဝယ်မယ်နော် 😊\n\n" + _price_text() +
            "\n\nဘယ်နှစ်လယူမလဲနော် — ရွေးပေးပါဗျ 👇",
            reply_markup=MONTHS_KB)
    elif data == "menu:mykeys":
        await _my_keys(update, context, st, user)
    elif data == "menu:change":
        await _start_change(update, context, st, user, customer)
    elif data == "menu:help":
        await _send(update, context,
                    "အကူအညီ ❓\n\n"
                    "/start — စျေးနဲ့ အစမ်းကီးတွေ\n"
                    "/mykeys — ကျွန်တော့်ကီးများ\n"
                    "/change — ကီးချိန်းရန်\n\n"
                    "ကီးဝယ်ချင်ရင် ဆာဗာရွေးပြီး ငွေလွှဲ၊ slip ပို့ပေးပါဗျ။",
                    reply_markup=MAIN_MENU)
    elif data.startswith("buy:m:"):
        months = int(data.split(":")[2])
        customer["months"] = months
        # Fresh months (v1.2.1): stamped so a later server tap can
        # tell THIS flow's months from a leftover value.
        customer["months_ms"] = int(now_mm().timestamp() * 1000)
        customer["expecting"] = "server"
        state_mod.save(st)
        await query.edit_message_text(
            f"{months} လ ယူမယ်နော် 😊\n\nဘယ်ဆာဗာလေး ယူမလဲနော် — "
            f"ရွေးပေးပါဗျ 👇", reply_markup=SERVER_KB)
    elif data.startswith("buy:s:"):
        server = data.split(":")[2]
        customer["server"] = server
        # A verified slip is held (slip-first flow): the server tap
        # completes the plan — issue at once from the slip amount,
        # never ask for the slip again.
        held = customer.get("verified_slip")
        if held:
            ocr = held.get("ocr") or {}
            m = held.get("months") or (
                AMOUNT_TO_MONTHS.get(ocr.get("amount_ks"))
                if ocr.get("amount_ks") in AMOUNT_TO_MONTHS else None)
            if m:
                customer.pop("verified_slip")
                customer.pop("awaiting_slip", None)
                customer.pop("checking_slip", None)
                customer.pop("expecting", None)
                state_mod.save(st)
                await _issue_flow(update, context, st, user, customer,
                                  m, server, slip_ocr=ocr)
                return
        months = customer.get("months")
        if not months or customer.get("expecting") != "server" \
                or not _months_fresh(customer):
            # No FRESH months chosen in THIS flow (stale or none) —
            # never declare a plan from a leftover value (v1.2.1:
            # the live test declared "2 လ (SG)" from a months=2
            # left over from an earlier session): ask months only.
            customer["expecting"] = "months"
            state_mod.save(st)
            await query.edit_message_text(
                "ဘယ်နှစ်လယူမလဲနော် — ရွေးပေးပါဗျ 👇",
                reply_markup=MONTHS_KB)
            return
        # Plan chosen — the ask_slip prompt goes out now, so the
        # customer is awaiting a slip (v1.1 flow state).
        customer["awaiting_slip"] = True
        customer["checking_slip"] = False
        customer.pop("expecting", None)
        state_mod.save(st)
        await query.edit_message_text(
            f"{months} လ ({server}) ယူမယ်နော် 😊\n\n"
            f"ငွေလွှဲရန် —\n💳 KPay — 09763423467 (U Aung Hein Soe)\n"
            f"💳 Wave — 09668560403 (Than Zaw Oo)\n\n"
            f"လွှဲပြီးရင် slip လေး ပို့ပေးပါဗျ 🙏\n"
            f"Note မှာ \"Payment\" ပဲ ရေးပေးပါနော်။")
    elif data.startswith("chg:key:"):
        tag = data.split(":", 2)[2]
        key = next((k for k in _owned_keys(st, user.id)
                    if k["tag"] == tag), None)
        if not key:
            await query.edit_message_text("အဲ့ကီးလေး မတွေ့ဘူးဗျ — "
                                          "/change ကနေ ပြန်စပေးပါဗျ။")
            return
        await _ask_change_server(update, context, st, user, key)
    elif data.startswith("chg:srv:"):
        server = data.split(":")[2]
        await _do_change(update, context, st, user, customer, server)
    elif data == "chg:cancel":
        customer.pop("change", None)
        state_mod.save(st)
        await query.edit_message_text("ဟုတ်ကဲ့ဗျ၊ မချိန်းတော့ဘူးနော် 😊",
                                      reply_markup=MAIN_MENU)
    elif data == "bc:yes":
        pending = st.get("broadcast_pending", {}).pop(str(OWNER_ID), None)
        state_mod.save(st)
        if not pending:
            await query.edit_message_text("ပို့စရာ စာ မရှိတော့ဘူးဗျ။")
            return
        sent, failed = 0, 0
        for uid in list(st.get("customers", {}).keys()):
            try:
                await context.bot.send_message(
                    chat_id=int(uid), text=pending["text"])
                sent += 1
            except Exception:
                failed += 1
            await asyncio.sleep(0.05)
        await query.edit_message_text(
            f"✅ ပို့ပြီးပြီဗျ — {sent} ယောက် ပို့ရပြီး၊ "
            f"{failed} ယောက် ပို့မရဘူးဗျ။")
    elif data == "bc:no":
        st.get("broadcast_pending", {}).pop(str(OWNER_ID), None)
        state_mod.save(st)
        await query.edit_message_text("ဟုတ်ကဲ့ဗျ၊ မပို့တော့ဘူးနော် 😊")


def _price_text():
    return ("၁ လ 400GB က ၄,၀၀၀ ကျပ်\n"
            "၂ လ 1000GB က ၇,၀၀၀ ကျပ်\n"
            "၃ လ 1500GB က ၁၀,၀၀၀ ကျပ် ပါ။")


# ---------------------------------------------------------------- text / photo
def _decide_ctx(st, user, customer, intents, text, text_months,
                text_server):
    """The decide() context: flow state + this message's fresh pieces
    + the unpaid-credit list for the debt question (SBH II)."""
    return {"has_key": _has_key(st, user.id),
            "trial_key": "trial" in intents or "TEST" in text.upper(),
            "awaiting_slip": bool(customer.get("awaiting_slip")),
            "checking_slip": bool(customer.get("checking_slip")),
            "slip_verified": bool(customer.get("verified_slip")),
            "expecting": customer.get("expecting"),
            "text_months": text_months, "text_server": text_server,
            "months_ms": customer.get("months_ms"),
            "server_asked": detect_unavailable_server(text),
            "unpaid_credit": [e for e in st.get("credit_queue", [])
                              if e.get("buyer_user_id") == user.id
                              and not e.get("paid")
                              and not e.get("deleted")],
            "plan_fresh": bool(customer.get("plan_fresh"))}


# Intents that are REAL questions with a reply_only answer in
# decide() — safe to answer while a slip is being checked or sits
# with the owner (user 2026-12-03 04:36: "ဘယ်လိုသုံးရတာလဲ",
# "GB လိုလား", "Free လား" were swallowed by the checking line).
# "how_long" is deliberately NOT here — while waiting it counts as
# pressure toward the honest reply, never a decide() answer.
_ANSWERABLE_WHILE_WAITING = {
    "how_to_use", "gb_question", "trial", "price", "servers_ask",
    "pay_how", "payment_methods", "what_is_vpn", "line_quality",
    "which_better",
    "key_longevity", "greeting", "how_are_you", "whoami",
    "ai_question", "purpose_jp", "purpose_th", "blessing",
    "goodnight", "scammer_ask", "unlimited", "reseller", "chinese",
    "gift", "gb_check", "debt_ask", "works_ok",
    # v1.2.3 teaching: real questions with a reply_only answer —
    # referral thank-you, "already told you", which app, same code,
    # and a country the bot does not sell.
    "referral", "already_told", "app_ask", "same_code_ask",
    "server_unavailable", "cant_find",
    # v1.2.11: a "can't find it" while waiting gets its answer too
    # (trial keys / what is missing), never the checking line.
    # v1.2.14: a credit-duration question or a late-pay promise
    # while waiting gets its policy answer too — both are real
    # questions with reply_only answers, never a checking line.
    "credit_duration", "late_pay",
    # v1.2.15: a farewell or a Mytel Pay question while waiting
    # gets its answer too — never the checking line, never the
    # slip nudge.
    "goodbye", "mytel_ask",
    # v1.2.16: an availability / beyond-3-months / check-request /
    # sharing question while waiting gets its answer too — all are
    # real questions with reply_only answers.
    "availability", "extend_beyond", "check_ask", "multi_device",
    # v1.2.17: VLESS / other-brand / refund / admin-handoff /
    # service / free-month / expiry / account / server-choice /
    # download / copy-fail / how-to-buy questions while waiting
    # get their answers too (escalate_reply also alerts the owner).
    "vless_ask", "other_vpn", "refund", "admin_handoff",
    "service_ask", "free_month_ask", "expiry_ask", "account_ask",
    "server_choice", "deictic_server", "download_link",
    "copy_fail", "how_to_buy", "multi_key", "key_confirm",
    "slip_note_apology", "try_report", "retest_ask",
    "swap_consent",
}


# The plain-truth line for a slip that has waited too long (used by
# the on_text honest reply AND the pending_job self-clear).
HONEST_CHECKING_LINE = (
    "တောင်းပန်ပါတယ်ဗျ 🙏 slip လေးကို ပိုင်ရှင် ကိုယ်တိုင် စစ်ပေးနေပါတယ် — "
    "အတည်ပြုပြီးတာနဲ့ ကီးလေး ချက်ချင်း ပို့ပေးပါ့မယ်ဗျ။ ခနလေး စောင့်ပေးပါနော်။")


# Brief acknowledgment for an off-topic message while a buy
# choice is pending (v1.2.6, live test 2026-12-03 21:54; made
# the ONLY path in v1.2.12 when Gemini was removed): the generic
# "don't understand" fallback must NEVER answer a customer who
# is mid-buy — it reads as if the bot forgot the conversation.
# A short ack + the pending question re-asked once is the answer;
# the flow state is kept.
MID_FLOW_ACK = "ဟုတ်ကဲ့ဗျ 😊"


async def _answer_while_waiting(update, context, st, user, customer,
                                intents, text, months, server,
                                text_months, text_server,
                                allow_unknown=True):
    """Answer a real question (or gibberish — the decide() fallback)
    while the customer is waiting on a slip check, WITHOUT touching
    the waiting state. Returns True if it answered. Only reply_only
    / follow_up answers are sent — a flow action (ask_slip, issue,
    ...) is never fired from a waiting state. 'how long' /
    complaint messages are NOT answered here — they count as
    pressure toward the honest reply in the checking branch (a
    'how long' text also carries 'price', which would otherwise
    smuggle it into decide()'s stale checking line)."""
    if "how_long" in intents or "complaint" in intents:
        return False
    if not (intents & _ANSWERABLE_WHILE_WAITING
            or (allow_unknown and intents == {"unknown"})):
        return False
    ctx = _decide_ctx(st, user, customer, intents, text, text_months,
                      text_server)
    action, replies, _hint = decide(customer, intents, months, server,
                                    None, ctx)
    if action == "ai_reply":
        # Pure unknown while waiting (v1.2.12, Gemini removed):
        # the dictated fallback verbatim — no AI call is made.
        await _send(update, context, replies[0] if replies else "")
        state_mod.save(st)
        return True
    if action == "ai_reply_then_ask":
        # (v1.2.6) While a slip is being checked, the pending buy
        # question keeps its OLD bare re-prompt — the waiting path
        # is untouched; the AI answer belongs to the main flow.
        # replies[1] is that re-prompt, replies[0] the fallback.
        if len(replies) > 1 and replies[1]:
            await _send(update, context, replies[1])
        state_mod.save(st)
        return True
    if action == "reply_then_ask":
        # (v1.2.10) A rule answer while a slip is being checked: send
        # the ANSWER only (replies[0]) — the pending buy question is
        # NOT re-asked here, and the waiting state is untouched.
        if replies:
            await _send(update, context, replies[0])
        state_mod.save(st)
        return True
    if action == "trial_keys":
        # (v1.2.11) Trial keys while a slip is being checked: serve
        # the bot's own links, waiting state untouched.
        await _send_trial_keys(
            update, context,
            replies[0] if replies else "အစမ်းကီးလေးတွေပါဗျ 😊",
            closing="စမ်းပြီးရင် ဘယ်ဆာဗာ လိုင်းကောင်းလဲ ပြောပေးပါဗျ 🙏")
        state_mod.save(st)
        return True
    if action == "escalate_reply":
        # (v1.2.17) VLESS / refund / admin-handoff while waiting:
        # answer + alert the owner, waiting state untouched.
        for r in replies:
            await _send(update, context, r)
        await _alert_owner(context, st, user.id, customer,
                           "escalate_reply",
                           f"{sorted(intents & _ANSWERABLE_WHILE_WAITING)}",
                           "ဝယ်သူကို ပြန်ဖြေထားပြီး admin ကြည့်ဖို့ "
                           "ပြောထားပါတယ်ဗျ")
        state_mod.save(st)
        return True
    if action not in ("reply_only", "follow_up") or not replies:
        return False
    for r in replies:
        await _send(update, context, r)
    state_mod.save(st)
    return True


# Intents that start a NEW flow — they break a customer OUT of the
# checking state (user 2026-12-03 04:38): a customer is never
# trapped in one state forever. A complete fresh plan in one message
# ("JP 3လစာ") counts too; a single bare piece ("3လ" / "JP" alone)
# may belong to the checked slip, so it stays.
_BREAKOUT_INTENTS = {"buy", "swap_ask", "not_working",
                     "credit", "key_not_received", "renew"}
# NOTE: "trial" is deliberately NOT a breakout — a "Free လား"
# while waiting gets the trial INFO reply (via
# _answer_while_waiting) and the checking state stays put (user
# 2026-12-03 04:36: free-trial questions need an answer, not a
# new flow). A buy / fresh plan is the escape.


async def on_text(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    message = update.effective_message
    text = message.text or ""
    customer = _customer(st, user)
    await _react(message)
    # Refusal: cancel unpaid credit keys (delete + no reminders).
    intents = classify(text)
    # The plan BEFORE this message — a new plan answer (months +
    # server) while a slip is awaited is a SECOND order (SBH II
    # multi-key), not a replacement of the first.
    old_months = customer.get("months")
    old_server = customer.get("server")
    old_key_name = customer.get("key_name")
    # A key-holder name given inside an order ("KyawZaw SG 2 လစာ").
    new_key_name = extract_key_name(text)
    if new_key_name:
        customer["key_name"] = new_key_name
    # The bot asked "ဘယ်သူ့နာမည်နဲ့ ထုတ်ပေးရမလဲ" (buying for someone
    # else): the answer IS the name. A bare Latin name (1–14 chars)
    # or "နာမည် X" completes the plan; anything else re-asks.
    if customer.get("expecting") == "key_name":
        name = new_key_name
        if not name:
            bare = norm(text).strip()
            if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{1,14}", bare):
                name = clean_tag_name(bare)
        if name:
            customer["key_name"] = name
            customer.pop("expecting", None)
            customer["plan_fresh"] = True
        else:
            await _send(update, context,
                        "နာမည်လေး English လိုလေး ရေးပေးပါဗျ 🙏 "
                        "(ကီးနာမည်က English ပဲ ရလို့ပါဗျ)")
            state_mod.save(st)
            return
    # Troubleshooting mode (v1.1.1): "key not working" means the bot
    # is about to ask for an app screenshot — a later photo is the
    # app screenshot, never a payment slip. Cleared when it works,
    # when a new purchase starts, or when the flow ends.
    was_troubleshooting = bool(customer.get("troubleshooting"))
    if "not_working" in intents:
        customer["troubleshooting"] = True
    if "works_ok" in intents or "buy" in intents:
        customer.pop("troubleshooting", None)
        customer.pop("swap_trial", None)
    if "refusal" in intents:
        await _handle_refusal(update, context, st, user, customer)
        await _send(update, context,
                    "ဟုတ်ကဲ့ဗျ၊ ရပါတယ်နော်။\n\n"
                    "ကီးလေးတွေ ပိတ်ပေးလိုက်ပါပြီဗျ၊ "
                    "ငွေပေးစရာ မလိုတော့ပါဘူးနော်။\n\n"
                    "ကျေးဇူးတင်ပါတယ်ဗျ 🙏")
        return
    # Trial-first swap (SBH II bought-customer flow): the customer
    # was troubleshooting, the bot offered today's trial keys, and
    # now they name the server that works — swap to THAT server
    # (delete old first, same name/expiry, GB = old − used).
    if customer.get("swap_trial"):
        target = detect_server_latest(text)
        if target:
            owned = _owned_keys(st, user.id)
            if owned:
                customer["change"] = {"tag": owned[0]["tag"],
                                      "server": owned[0]["server"]}
                await _do_change(update, context, st, user, customer,
                                 target)
                state_mod.save(st)
                return
    # Troubleshooting again after the first steps failed (or asking
    # for a swap while troubleshooting) -> offer today's trial keys
    # FIRST and ask which server works; swap only after they answer.
    # A plain /change is a direct order and still goes straight.
    if ("swap_ask" in intents or "not_working" in intents) \
            and was_troubleshooting and _has_key(st, user.id) \
            and not customer.get("swap_trial"):
        owned = _owned_keys(st, user.id)
        if owned:
            customer["change"] = {"tag": owned[0]["tag"],
                                  "server": owned[0]["server"]}
            customer["swap_trial"] = True
            customer["swap_apologize"] = True
            await _send_trial_keys(
                update, context,
                "အဆင်မပြေခဲ့တာ တောင်းပန်ပါတယ်ဗျ 🙏\n\n"
                "ဒီနေ့ရဲ့ အစမ်းကီးလေးတွေနဲ့ အရင် စမ်းကြည့်ပေးပါဗျ — "
                "ဘယ်ဆာဗာ လိုင်းကောင်းလဲ ပြောပေးပါနော်၊ အဲ့ဆာဗာနဲ့ "
                "လဲပေးပါ့မယ်ဗျ။")
            state_mod.save(st)
            return
    # Plain key-change request -> straight to the swap flow after the
    # ownership check (no troubleshooting first).
    if "change_key" in intents:
        await _start_change(update, context, st, user, customer)
        return
    text_months = detect_months(text)
    text_server = detect_server(text)
    # Delegation (v1.2.17): "အဆင်ပြေတာပေးပါ" while the bot is
    # asking — expecting server defaults to SG, expecting key
    # name uses the Telegram display name. The plan then flows
    # normally (slip still required before any issue).
    if "any_ok" in intents:
        if customer.get("expecting") == "server" and not text_server:
            text_server = "SG"
            customer["server"] = "SG"
            customer.pop("expecting", None)
        elif customer.get("expecting") == "key_name":
            customer["key_name"] = clean_tag_name(
                customer.get("name") or "Customer", user.id)
            customer.pop("expecting", None)
            customer["plan_fresh"] = True
    months = text_months or customer.get("months")
    server = text_server or customer.get("server")
    if months:
        customer["months"] = months
    if text_months:
        # Fresh months (v1.2.1): stamped so a later server tap can
        # tell THIS flow's months from a leftover value.
        customer["months_ms"] = int(now_mm().timestamp() * 1000)
    if server:
        customer["server"] = server
    # Credit flag: the customer asked for credit in an earlier message
    # and is now completing the plan — the completed plan issues on
    # credit instead of asking for a slip (see the ask_slip action).
    # (v1.2.14) A credit DURATION question or a late-pay promise is
    # NOT a credit ask: "အကြွေးတလအထိရတာလား" must never arm a
    # later plan to issue on credit without a slip.
    if "credit" in intents and "debt_ask" not in intents \
            and "credit_duration" not in intents \
            and "late_pay" not in intents:
        customer["wants_credit"] = True
    # Multi-key order (SBH II: "AungKaw SG 3လစာ" then "NayWin JP
    # 1လစာ"): a NEW plan while a slip is awaited for an old one is
    # a second order, not a replacement. Confirm BOTH + the combined
    # total; the combined payment is escalated manually (on_photo
    # 5c), never auto-issued.
    if text_months and text_server and customer.get("awaiting_slip") \
            and old_months and old_server \
            and (text_months, text_server) != (old_months, old_server):
        customer.setdefault("orders", []).append(
            {"months": old_months, "server": old_server,
             "name": old_key_name or customer.get("name", "")})
        total = PLANS[text_months][1] + sum(
            PLANS[o["months"]][1] for o in customer["orders"])
        lines = ["ဟုတ်ကဲ့ဗျ 😊 ၂ ခုလုံး ထုတ်ပေးပါ့မယ်ဗျ —\n"]
        for o in customer["orders"]:
            lines.append(f"• {o.get('name', '')} — {o['server']} "
                         f"{o['months']}လ — "
                         f"{PLANS[o['months']][1]:,} ကျပ်")
        lines.append(f"• {customer.get('key_name') or customer.get('name', '')} "
                     f"— {text_server} {text_months}လ — "
                     f"{PLANS[text_months][1]:,} ကျပ်")
        lines.append(f"\nစုစုပေါင်း {total:,} ကျပ်ပါဗျ — slip လေး "
                     f"ပို့ပေးပါဗျ 🙏")
        await _send(update, context, "\n".join(lines))
        state_mod.save(st)
        return
    # A verified slip is held and the server is now known -> issue at
    # once (the Hisoka case: slip first, server named later). This
    # comes BEFORE the awaiting_slip block: a "JP" answer to our
    # server question is an answer, not small talk. The server must
    # be named in THIS message (v1.1.1): a stale stored server plus
    # small talk must never issue a key on its own.
    if customer.get("verified_slip") and server and text_server:
        held = customer["verified_slip"]
        ocr = held.get("ocr") or {}
        m = months or (AMOUNT_TO_MONTHS.get(ocr.get("amount_ks"))
                       if ocr.get("amount_ks") in AMOUNT_TO_MONTHS
                       else None)
        if m:
            customer.pop("verified_slip")
            customer.pop("awaiting_slip", None)
            customer.pop("checking_slip", None)
            customer.pop("expecting", None)
            await _issue_flow(update, context, st, user, customer, m,
                              server, slip_ocr=ocr)
            state_mod.save(st)
            return
    # ---- Flow state FIRST (v1.1 loop fix) ----
    if customer.get("checking_slip"):
        # ESCAPABLE (user 2026-12-03 04:38): a new buy / new flow
        # breaks out of checking — the checked slip stays in
        # /pending for the owner's /ok; only this conversation's
        # flow state is freed. A fresh "ဝယ်မယ်" must never get the
        # checking line. Fall through to the normal flow below.
        if intents & _BREAKOUT_INTENTS or (text_months and text_server):
            for k in ("checking_slip", "checking_since_ms",
                      "checking_count", "checking_pressure",
                      "pending_owner", "pending_count"):
                customer.pop(k, None)
        else:
            # A real question (or gibberish) still gets a real
            # answer while waiting — never the checking line
            # (user 2026-12-03 04:36). The waiting state is untouched.
            if await _answer_while_waiting(
                    update, context, st, user, customer, intents, text,
                    months, server, text_months, text_server):
                return
            # v1.2 (user 2026-12-03 04:28): the old code answered
            # EVERY message with the SAME "စစ်နေတုန်းဗျ" line forever,
            # because nothing ever resolved /pending and the owner
            # was never told. So the line VARIES (round-robin, never
            # twice in a row), and if the customer presses ("how
            # long" twice) or 10 minutes pass with no owner decision,
            # the bot says plainly that the slip needs a personal
            # check — then stops answering every message with a
            # checking line at all.
            now_ms = int(now_mm().timestamp() * 1000)
            since = customer.get("checking_since_ms") or now_ms
            count = customer.get("checking_count", 0) + 1
            customer["checking_count"] = count
            if "how_long" in intents or "complaint" in intents:
                customer["checking_pressure"] = \
                    customer.get("checking_pressure", 0) + 1
            pressure = customer.get("checking_pressure", 0)
            if pressure >= 2 or now_ms - since >= 10 * 60 * 1000:
                await _send(update, context, HONEST_CHECKING_LINE)
                customer.pop("checking_slip", None)
                customer["pending_owner"] = True
                customer["pending_count"] = 0
                state_mod.save(st)
                return
            variants = ["စစ်ကြည့်နေတုန်းပါဗျ — ခဏလေးစောင့်ပေးနော် 🙏",
                        "ရတာနဲ့ ချက်ချင်း ကီးလေး ပို့ပေးပါ့မယ်ဗျ — ခနလေးနော် 😊",
                        "စစ်နေပါပြီဗျ၊ ပြီးတာနဲ့ ပြောပေးပါ့မယ်နော် 🙏"]
            await _send(update, context,
                        variants[(count - 1) % len(variants)])
            state_mod.save(st)
            return
    # The slip is with the owner for a personal check (the honest
    # reply above already told the customer so): a real question
    # still gets a real answer; small talk gets a brief rotating
    # ack, never a fresh checking loop — but a REAL new intent
    # (buy / change / not working / price) clears this and flows
    # normally.
    if customer.get("pending_owner"):
        if await _answer_while_waiting(
                update, context, st, user, customer, intents, text,
                months, server, text_months, text_server,
                allow_unknown=False):
            return
        small = {"ack", "unknown", "how_long", "greeting", "how_are_you",
                 "complaint", "blessing", "goodnight"}
        if intents <= small:
            n = customer.get("pending_count", 0) + 1
            customer["pending_count"] = n
            variants = [
                "ပိုင်ရှင် စစ်နေပါတယ်ဗျ — အတည်ပြုပြီးတာနဲ့ ကီးလေး "
                "ရောက်လာမှာပါဗျ 🙏",
                "ခနလေးနော် 😊 ပိုင်ရှင် အတည်ပြုပြီးတာနဲ့ ကီးလေး "
                "ပို့ပေးပါ့မယ်ဗျ။"]
            await _send(update, context, variants[(n - 1) % len(variants)])
            state_mod.save(st)
            return
        customer.pop("pending_owner", None)
    # A plan is chosen and a slip is awaited: acks / small talk get a
    # one-line nudge, a paid claim gets asked for the photo, a
    # "how long" gets the instant-issue promise. The full plan prompt
    # is NEVER re-sent here.
    if customer.get("awaiting_slip"):
        if "paid_claim" in intents:
            await _send(update, context,
                        "slip ပုံ မရောက်သေးဘူးဗျ — "
                        "ပုံလေး ထပ်ပို့ပေးပါလား 🙏")
            state_mod.save(st)
            return
        if "how_long" in intents:
            await _send(update, context,
                        "slip လေး ပို့ပေးရင် ချက်ချင်းထုတ်ပေးပါ့မယ်ဗျ 🙏")
            state_mod.save(st)
            return
        # Classify FIRST and answer the customer's actual question
        # (v1.1.1): the old block nudged EVERYTHING with "slip လေး
        # ပို့ပေးနော် 🙏" — even questions and accusations. The nudge
        # is ONLY for acks and plain small talk with no question
        # content. A plan answer ("SG" / "3"), a price / server /
        # greeting / who-are-you / scammer question, or a buy /
        # trial / change intent falls through to decide() — the plan
        # is kept. Gibberish ("Jjg", "korea", "xnxx") ALSO falls
        # through (v1.2, user 2026-12-03 04:36/04:41): decide()'s
        # unknown fallback answers it — the slip nudge must NEVER
        # answer something the bot did not understand.
        if not (text_months or text_server):
            if "ack" in intents:
                await _send(update, context, "slip လေး ပို့ပေးနော် 🙏")
                state_mod.save(st)
                return
    ctx = _decide_ctx(st, user, customer, intents, text, text_months,
                      text_server)
    # Whether the plan was completed by the name answer
    # (buy-for-other) — consumed here, so a later message cannot
    # re-declare the same plan.
    ctx["plan_fresh"] = bool(customer.pop("plan_fresh", None))
    action, replies, plan_hint = decide(
        customer, intents, months, server, None, ctx)
    if action == "ask_slip" and customer.get("wants_credit") \
            and months and server:
        # The plan was completed after a credit ask: issue on credit
        # at once INSTEAD of the slip request — the ask_slip replies
        # must never be sent here, or the customer gets both "send
        # the slip" and a key.
        customer.pop("wants_credit", None)
        await _issue_flow(update, context, st, user, customer,
                          months, server, is_credit=True)
        state_mod.save(st)
        return
    if action == "issue":
        m, s = plan_hint
        await _issue_flow(update, context, st, user, customer, m, s)
    elif action == "issue_credit":
        m, s = plan_hint
        await _issue_flow(update, context, st, user, customer, m, s,
                          is_credit=True)
    elif action in ("swap_ask", "swap_issue"):
        if action == "swap_issue":
            _m, s = plan_hint
            customer["change"] = {}
            # Reuse the change flow with the stated server.
            owned = _owned_keys(st, user.id)
            if owned:
                customer["change"] = {"tag": owned[0]["tag"],
                                      "server": owned[0]["server"]}
                await _do_change(update, context, st, user, customer, s)
            else:
                await _start_change(update, context, st, user, customer)
        else:
            await _start_change(update, context, st, user, customer)
    elif action == "ai_reply":
        # Pure unknown (v1.2.12, Gemini removed): the dictated
        # fallback verbatim — no AI call is made anywhere.
        await _send(update, context, replies[0] if replies else "")
    elif action == "ai_reply_then_ask":
        # Off-topic while a buy choice (server/months) is pending
        # (v1.2.6, live test 2026-12-03 21:54; the ONLY path since
        # v1.2.12, Gemini removed): a brief ack, then the pending
        # question re-asked ONCE. The flow state is kept — expecting
        # is not touched by this action (see the tracking below), so
        # the next valid choice still completes the plan.
        await _send(update, context, MID_FLOW_ACK)
        if len(replies) > 1 and replies[1]:
            await _send(update, context, replies[1])
    elif action == "reply_then_ask":
        # (v1.2.10) Rule-based answer + pending question re-ask — no
        # AI call is ever made for this action. replies[0] is the
        # rule answer (e.g. the payment details), replies[1] the
        # pending question. Flow state is kept — expecting is not
        # touched by this action, so the next valid choice still
        # completes the plan.
        for r in replies:
            await _send(update, context, r)
    elif action == "trial_keys":
        # (v1.2.11) The bot's OWN trial keys, sent as code blocks —
        # never a pointer to another chat's auto-reply.
        await _send_trial_keys(
            update, context,
            replies[0] if replies else "အစမ်းကီးလေးတွေပါဗျ 😊",
            closing="စမ်းပြီးရင် ဘယ်ဆာဗာ လိုင်းကောင်းလဲ ပြောပေးပါဗျ 🙏")
    elif action == "escalate_reply":
        # (v1.2.17) VLESS / refund / admin-handoff: warm reply to
        # the customer + immediate owner alert + escalation log.
        for r in replies:
            await _send(update, context, r)
        kind = ("vless" if "vless_ask" in intents else
                "refund" if "refund" in intents else "admin_handoff")
        log_escalation(kind, "escalated",
                       os.path.dirname(state_mod.STATE_PATH))
        await _alert_owner(context, st, user.id, customer, kind,
                           f"{kind} မေးလာပါတယ်: {text[:80]}",
                           "ဝယ်သူကို ပြန်ဖြေထားပြီး admin ကြည့်ဖို့ "
                           "ပြောထားပါတယ်ဗျ")
    elif action == "resend_key":
        # (v1.2.17) "Key လေး ပို့ပေးပါဗျ" — re-send the latest
        # bought key (link recovered from its panel). No bought
        # key on record: ask for the slip, never invent one.
        owned = _owned_keys(st, user.id)
        link = None
        if owned:
            latest = owned[-1]
            try:
                link = await asyncio.to_thread(
                    panels.recover_link, latest["server"],
                    latest["tag"], PANEL_PASSWORD)
            except Exception as exc:  # noqa: BLE001
                log.warning("resend recover_link failed: %s", exc)
        if link:
            await _send(update, context,
                        "ဟုတ်ကဲ့ဗျ 😊 ကီးလေး ပြန်ပို့ပေးလိုက်ပါပြီနော် 🙏")
            await _send_key(context, update.effective_chat.id, link)
        elif owned:
            await _send(update, context,
                        "ခဏလေးစောင့်ပေးနော် 🙏 ကီးလေး စစ်ပြီး "
                        "ပြန်ပို့ပေးပါ့မယ်ဗျ။")
            await _alert_owner(context, st, user.id, customer,
                               "resend_failed",
                               f"{owned[-1]['tag']} link ပြန်ယူမရဘူး",
                               "ဝယ်သူကို စောင့်ခိုင်းထားပါတယ်ဗျ")
        else:
            await _send(update, context,
                        "ဟုတ်ကဲ့ဗျ 😊 ဝယ်ထားတဲ့ slip လေး "
                        "ပို့ပေးပါဗျ — စစ်ပြီးတာနဲ့ ကီးလေး "
                        "ပို့ပေးပါ့မယ်နော် 🙏")
    else:
        for r in replies:
            await _send(update, context, r)
        if action == "ask_server":
            await _send(update, context,
                        "ဘယ်ဆာဗာလေး ယူမလဲနော် — ရွေးပေးပါဗျ 👇",
                        reply_markup=SERVER_KB)
        elif action == "ask_months":
            await _send(update, context,
                        "ဘယ်နှစ်လယူမလဲနော် — ရွေးပေးပါဗျ 👇",
                        reply_markup=MONTHS_KB)
    # Track what we just asked, so a bare "JP" / "3လ" answer is
    # recognised once — and only once.
    if action == "ask_slip":
        customer["awaiting_slip"] = True
        customer["checking_slip"] = False
        customer.pop("expecting", None)
    elif action == "ask_server":
        customer["expecting"] = "server"
    elif action == "ask_months":
        customer["expecting"] = "months"
    elif action == "ask_key_name":
        customer["expecting"] = "key_name"
    # Track what we just asked, so a bare "JP" / "3လ" answer is
    # recognised once — and only once.
    if action == "ask_slip":
        customer["awaiting_slip"] = True
        customer["checking_slip"] = False
        customer.pop("expecting", None)
    elif action == "ask_server":
        customer["expecting"] = "server"
    elif action == "ask_months":
        customer["expecting"] = "months"
    # Learning log (v1.1): an unhandled message is teaching material
    # for the daily job — anonymized text only, crash-proof. A bare
    # plan answer ("SG" / "3") is not unknown — it advanced the flow.
    if intents == {"unknown"} and action != "ask_slip" \
            and not (text_months or text_server):
        log_unknown_phrase(text, os.path.dirname(state_mod.STATE_PATH))
    state_mod.save(st)


async def _handle_refusal(update, context, st, user, customer):
    """Refusal: delete unpaid credit keys, cancel the debt."""
    q = st.get("credit_queue", [])
    deleted = []
    for e in [x for x in q if x.get("buyer_user_id") == user.id
              and not x.get("paid") and not x.get("deleted")]:
        await asyncio.to_thread(
            panels.delete_on_server, e["server"], e["key_tag"],
            PANEL_PASSWORD)
        e["deleted"] = True
        deleted.append(e["key_tag"])
        log.info("refusal: deleted credit key %s", e["key_tag"])
    state_mod.save(st)
    if deleted:
        await _alert_owner(context, st, user.id, customer,
                           "refusal",
                           f"အကြွေးငြင်း — {', '.join(deleted)} ပိတ်လိုက်ပါပြီ",
                           "အကြွေး ဖျက်လိုက်ပြီး ဝယ်သူကို ပြောထားပါတယ်ဗျ")


async def on_photo(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    message = update.effective_message
    customer = _customer(st, user)
    await _react(message)
    caption = message.caption or ""
    months = detect_months(caption) or customer.get("months")
    server = detect_server(caption) or customer.get("server")
    if months:
        customer["months"] = months
    if detect_months(caption):
        # Fresh months (v1.2.1): stamped so a later server tap can
        # tell THIS flow's months from a leftover value.
        customer["months_ms"] = int(now_mm().timestamp() * 1000)
    if server:
        customer["server"] = server
    # Download the largest photo.
    os.makedirs(os.path.join(os.path.dirname(
        state_mod.STATE_PATH), "slips"), exist_ok=True)
    path = os.path.join(os.path.dirname(state_mod.STATE_PATH), "slips",
                        f"{message.message_id}.jpg")
    try:
        tg_file = await message.photo[-1].get_file()
        await tg_file.download_to_drive(path)
    except Exception as exc:  # noqa: BLE001
        log.warning("photo download failed: %s", exc)
        await _send(update, context,
                    "တောင်းပန်ပါတယ်ဗျ 🙏 ပုံလေး ဒေါင်းလို့ မရဘူးဖြစ်နေပါတယ် — "
                    "ပုံလေး ပြန်ပို့ပေးပါဗျ။")
        return
    ocr = await asyncio.to_thread(ocr_slip, path)
    kind = classify_photo(ocr)
    if kind != "slip" and not ocr.get("qr_text") \
            and customer.get("troubleshooting"):
        # The bot asked for an app screenshot while troubleshooting —
        # this photo IS that screenshot, never a payment slip
        # (v1.1.1). Acknowledge it and keep troubleshooting (or offer
        # the swap) — never ask for a slip here.
        customer["checking_slip"] = False
        await _send(update, context,
                    "screenshot လေး ရပါပြီဗျ 😊 ကျေးဇူးတင်ပါတယ်နော် 🙏\n\n"
                    "app ထဲမှာ ကီးလေး ချိတ်ထားတာ မြင်ရလားဗျ — "
                    "စိမ်းနေလား၊ နီနေလား။ ချိတ်ပြီး သုံးလို့ ရလား၊ "
                    "နှေးနေတာလားဆိုတာလေး ပြောပေးပါနော်။\n\n"
                    "အဆင်မပြေသေးရင် /change လို့ ရိုက်ပြီး ကီးအသစ်နဲ့ "
                    "လဲပေးပါ့မယ်ဗျ 🙏")
        state_mod.save(st)
        return
    if kind == "screenshot":
        # An Outline-app screenshot, not a slip — troubleshoot.
        customer["awaiting_slip"] = bool(months and server)
        await _send(update, context,
                    "ဒါက app ရဲ့ screenshot လေးဖြစ်နေပါတယ်ဗျ 😊\n\n"
                    "slip (ငွေလွှဲပြေစာ) ပုံလေးကို ပို့ပေးပါဗျ 🙏")
        state_mod.save(st)
        return
    # Slip-evidence gate (v1.2, user 2026-12-03 04:41): a Telegram
    # chat screenshot or random photo is NOT a slip — no QR, no
    # amount, no recipient, no KBZPay/Wave markers. One short line,
    # and NO checking state, NO "slip received", NO /pending entry.
    # The "slip received, checking" message only ever fires for a
    # photo that actually looks like a slip.
    if not looks_like_slip(ocr):
        await _send(update, context,
                    "ဒါ slip ပုံမဟုတ်ဘူးဗျ — ငွေလွှဲပြေစာ (slip) ပုံလေး "
                    "ပို့ပေးပါဗျ 🙏")
        state_mod.save(st)
        return
    # A photo arrived: verification is now in progress. Texts that
    # arrive while this is set get the checking reply (varied, never
    # one line forever — see on_text).
    customer["checking_slip"] = True
    customer["checking_since_ms"] = int(now_mm().timestamp() * 1000)
    customer["checking_count"] = 0
    customer["checking_pressure"] = 0
    customer["awaiting_slip"] = False
    customer.pop("verified_slip", None)
    customer.pop("expecting", None)
    # ---- Slip Checker gate (v1.1): ONE decisive pass ----
    # QR decode (tid/ts/exp) -> tid vs printed number -> QR date vs
    # printed date -> QR expiry -> txn reuse -> OCR amount/recipient.
    # Everything passes -> issue at once, same handling. Any check
    # fails -> the customer gets the EXACT reason in one short line
    # plus what to send instead — never the open-ended "စစ်ဆေးနေပါတယ်"
    # stall. Only a genuinely unclear slip is escalated to the owner.
    qr, oc = slip_txns(ocr)
    all_txns = qr | oc
    # v1.2.9: carry the txn on the OCR dict so held slips and
    # escalated pendings keep it — a later /ok then records it when
    # the key is issued (before this, /ok issues never recorded a
    # txn, because _escalate strips raw_text/qr_text).
    if all_txns:
        ocr["txn"] = sorted(all_txns)[0]
    # v1.2.11: carry ALL extracted txns AND the complete one — the
    # pending/held copies strip raw_text/qr_text, so without these
    # the /ok re-check sees only the single stored txn (which may
    # be an OCR fragment) and the reuse check is vacuous.
    complete, _fragments = slip_txn_sets(ocr)
    ocr["txns"] = sorted(all_txns)
    ocr["txn_complete"] = sorted(complete)[0] if complete else None
    # Near-match, computed once for gate (6): a one-digit OCR
    # misread of a known txn (v1.2.11 — see find_near), including
    # a digit dropped/inserted (v1.2.13 — near-length runs).
    near = find_near(all_txns | _txn_numbers_near(ocr.get("raw_text")),
                     used_txns(st))
    # (1) Bare QR: a decodable QR but no printed amount / recipient /
    # date. The QR payload carries NO amount, so it cannot verify a
    # payment on its own — keep the tid for later matching and ask
    # for the full slip photo. v1.2: also a /pending entry + alert,
    # so the owner sees it.
    if ocr.get("qr_text") and not ocr.get("amount_ks") \
            and not ocr.get("recipient") and not ocr.get("date"):
        tid = sorted(qr)[0] if qr else None
        if tid:
            customer["pending_qr_tid"] = tid
        await _fraud_reject(
            update, context, st, user, customer, ocr, path, "fraud_bare_qr",
            "BARE QR — amount/recipient/date missing",
            "QR လေး ရပါပြီဗျ — ဒါပေမယ့် ငွေပမာဏ ပါတဲ့ slip "
            "ပုံလေး လိုအပ်ပါတယ်ဗျ၊ slip ပုံအပြည့်လေး "
            "ပို့ပေးပါဗျ 🙏")
        return
    # (2) Expired QR — a dead receipt. Definitive reject.
    if ocr.get("qr_expired"):
        log.warning("slip rejected: expired QR (exp %s) user %s",
                    ocr.get("qr_exp_date"), user.id)
        await _fraud_reject(
            update, context, st, user, customer, ocr, path,
            "fraud_expired_qr",
            f"EXPIRED QR (exp {ocr.get('qr_exp_date')})",
            "QR သက်တမ်းကုန်နေပါတယ်ဗျ — slip အသစ်လေး "
            "ပို့ပေးပါဗျ 🙏")
        return
    # (3) Reused txn — this slip already paid for a key. Definitive.
    # (v1.2.11: fragment-aware — an OCR fragment of a known txn IS
    # that payment. Live 2026-12-03 23:31: a screenshot re-send
    # read '01004354071028280707' as '0100435407' + '1028280707';
    # the old exact-match missed both and a third key was issued
    # for one payment.)
    reused = find_reused(all_txns, used_txns(st))
    if reused:
        known = best_reused(all_txns, used_txns(st))
        ocr["txn_reused"] = True
        ocr["confident"] = False
        log.warning("slip rejected: reused txn %s (extracted %s) user %s",
                    known, sorted(all_txns), user.id)
        await _fraud_reject(
            update, context, st, user, customer, ocr, path, "fraud_reused",
            f"REUSED TXN {known} (extracted {','.join(sorted(all_txns))})",
            "ဒီ slip နံပါတ်လေးနဲ့ ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ — "
            "slip အသစ်လေး ပို့ပေးပါဗျ 🙏")
        return
    # (4) QR txn mismatch — the QR's number differs from the printed
    # one. Definitive: possible forgery.
    if ocr.get("qr_check") == "mismatch":
        ocr["confident"] = False
        log.warning("slip rejected: QR txn mismatch user %s", user.id)
        await _fraud_reject(
            update, context, st, user, customer, ocr, path,
            "fraud_mismatch", "QR TXN MISMATCH",
            "QR နံပါတ် မကိုက်ဘူးဗျ — slip ပုံအပြည့်လေး "
            "ပြန်ပို့ပေးပါဗျ 🙏")
        return
    # (5) QR date mismatch — the printed date was edited on an old
    # genuine slip. Definitive.
    if ocr.get("qr_date_mismatch"):
        ocr["confident"] = False
        log.warning("slip rejected: QR date mismatch user %s", user.id)
        await _fraud_reject(
            update, context, st, user, customer, ocr, path,
            "fraud_date_mismatch", "QR DATE MISMATCH",
            "QR ရက်စွဲနဲ့ ပုံပေါ်က ရက်စွဲ မကိုက်ဘူးဗျ — "
            "slip အသစ်လေး ပို့ပေးပါဗျ 🙏")
        return
    # (5b) Wrong slip (SBH II: the AYA Topup case) — an amount is
    # printed but it is NOT a plan amount, and there is no recipient
    # and no QR at all. This is not a payment to us, just the wrong
    # photo: tell the customer directly, ask for the right slip,
    # and do NOT block a key they already own. No pending, no alert.
    if ocr.get("amount_ks") and ocr["amount_ks"] not in AMOUNT_TO_MONTHS \
            and not ocr.get("recipient") and not ocr.get("qr_text"):
        customer["checking_slip"] = False
        customer["awaiting_slip"] = True
        extra = ""
        if _has_key(st, user.id):
            extra = " ကီးလေးကတော့ သုံးလို့ရနေပြီဗျ 😊"
        await _send(update, context,
                    "ပို့ပေးတဲ့ slip လေးက ကီးဖိုး လွှဲထားတဲ့ slip မဟုတ်ဘူးဗျ — "
                    "မှားပို့မိတာနေမယ်ဗျ 🙏 ကီးဖိုး လွှဲထားတဲ့ slip အမှန်လေး "
                    f"ပြန်ပို့ပေးပါဗျ။{extra}")
        state_mod.save(st)
        return
    # (5c) Multi-key order (SBH II: two keys, one payment) — the
    # amount equals an earlier order + this plan combined. Never
    # auto-issue a combined payment: escalate for a manual issue.
    if customer.get("orders") and ocr.get("amount_ks") \
            and ocr.get("recipient"):
        parts = list(customer["orders"])
        if months and server:
            parts.append({"months": months, "server": server})
        total = sum(PLANS[o["months"]][1] for o in parts)
        if ocr["amount_ks"] == total and len(parts) >= 2:
            breakdown = " + ".join(
                f"{o.get('name', '')} {o['server']} {o['months']}လ"
                for o in parts)
            pid = await _escalate(
                update, context, st, user, customer,
                f"MULTI-KEY ORDER ({breakdown}) — total {total:,} Ks — "
                f"issue manually",
                slip_ocr=ocr, photo_path=path)
            await _alert_owner(
                context, st, user.id, customer,
                "pending",
                f"slip #{pid} — ကီး {len(parts)} ခုစာ ငွေတစ်ခါတည်း လွှဲထားတယ်",
                f"/pending ထဲ ထည့်ထားတယ် — /ok {pid} SG 3 နဲ့ "
                f"ထုတ်ပေးလို့ရသလို၊ /no {pid} နဲ့ မထုတ်ဘူးလို့လည်း "
                f"ပြောလို့ရပါဗျ")
            customer["checking_slip"] = False
            await _send(update, context,
                        "ကီး ၂ ခုစာ ဖြစ်နေလို့ ပိုင်ရှင်ကို စစ်ခိုင်းထားပါတယ်ဗျ — "
                        "ခဏလေးစောင့်ပေးနော် 🙏")
            state_mod.save(st)
            return
    # (6) Genuinely unclear (blurry / unreadable, no fraud signal) —
    # the ONLY case escalated to the owner, and the customer still
    # gets a clear "checking + what happens next", never silence.
    # v1.2.9: a slip with NO txn number at all is unclear too, even
    # when amount + recipient look right — without a txn there is
    # nothing to check for reuse and nothing to record, so a re-sent
    # slip issues a second key (live 2026-12-03 22:39 + 22:45: one
    # payment, two keys). Never auto-issue it.
    # v1.2.11: the same holds for a slip with NO COMPLETE txn —
    # OCR fragments only (live 2026-12-03 23:31: a screenshot split
    # the 20-digit txn in two and a third key was issued). And a
    # NEAR-match txn (one digit off a known txn) is a possible OCR
    # misread of that payment — escalate for a human look, never
    # auto-issue, never auto-reject.
    if not ocr.get("confident") or not all_txns or not complete or near:
        # A printed amount that matches NO plan (with a recipient) is
        # worth an immediate owner alert of its own — the customer
        # paid *something*, just not a plan price.
        if ocr.get("amount_ks") \
                and ocr["amount_ks"] not in AMOUNT_TO_MONTHS \
                and ocr.get("recipient"):
            await _alert_owner(
                context, st, user.id, customer,
                "bad_amount",
                f"ငွေပမာဏ {ocr['amount_ks']:,} ကျပ် — plan နဲ့ မကိုက်",
                "slip လေး /pending ထဲ ထည့်ထားတယ် — စစ်ပေးပါဗျ")
        # (v1.2.13) The buyer is told plainly the OWNER is
        # verifying the slip — the old line promised a key ("ရတာနဲ့
        # ကီးလေး ပို့ပေးပါ့မယ်") while the slip sat undecided, so
        # from the buyer's side the bot went silent after the ack.
        await _send(update, context,
                    "slip လေး လက်ခံရရှိပါပြီဗျ၊ ကျေးဇူးတင်ပါတယ်ဗျ 🙏\n\n"
                    "ပိုင်ရှင် ကိုယ်တိုင် စစ်ပေးနေပါတယ်ဗျ — အတည်ပြုပြီးတာနဲ့ "
                    "ကီးလေး ချက်ချင်း ပို့ပေးပါ့မယ်၊ ခဏလေးစောင့်ပေးနော်။")
        pid = await _escalate(update, context, st, user, customer,
                              ("NEAR-MATCH TXN "
                               f"{sorted(near)[0]} — possible OCR misread "
                               "of a used txn, verify with vision"
                               if near else
                               ("NO COMPLETE TXN — OCR fragments only "
                                f"({','.join(sorted(_fragments))}) — verify "
                                "with vision"
                                if ocr.get("confident") and all_txns else
                                ("NO TXN EXTRACTED — verify with vision"
                                 if ocr.get("confident") else
                                 "OCR not confident — verify with vision"))),
                              slip_ocr=ocr, photo_path=path)
        await _alert_owner(context, st, user.id,
                           customer, "pending",
                           f"slip #{pid} စစ်မရလို့ /pending ထဲ ထည့်ထားတယ်",
                           # (v1.2.13) Neutral — the old line pushed
                           # /ok on a slip the bot could not verify.
                           # Both commands are named concretely.
                           f"ဝယ်သူ စောင့်နေပါတယ် — /ok {pid} SG 3 နဲ့ "
                           f"ထုတ်ပေးလို့ရသလို၊ /no {pid} နဲ့ မထုတ်ဘူးလို့လည်း "
                           f"ပြောလို့ရပါဗျ")
        state_mod.save(st)
        return
    # (7) Everything passes — issue the key at once, same handling.
    months = months or (AMOUNT_TO_MONTHS.get(ocr.get("amount_ks"))
                        if ocr.get("amount_ks") in AMOUNT_TO_MONTHS
                        else None)
    ctx = {"has_key": _has_key(st, user.id), "trial_key": False,
           # Caption pieces count as fresh (v1.1.1): a slip captioned
           # "JP 3 လ" names its own plan. The slip itself is verified,
           # so a stored plan set FRESH in this flow (months_ms,
           # e.g. the buy:m: -> buy:s: taps minutes before the photo)
           # may complete it — an old leftover may not (v1.2.1).
           "text_months": detect_months(caption),
           "text_server": detect_server(caption),
           "months_ms": customer.get("months_ms"),
           "slip_verified": True}
    action, replies, plan_hint = decide(
        customer, {"slip"}, months, server, ocr, ctx)
    if action == "issue":
        m, s = plan_hint
        # Server-down guard: never issue on a down server.
        down = st.get("server_down", {})
        if s in down:
            up = [x for x in ("SG", "TH", "JP") if x not in down]
            await _send(update, context,
                        server_down_message(customer.get("form"), s, up))
            # (v1.2.11) The down message promises the trial keys in
            # the next message — send the bot's OWN links here, not
            # a pointer to another chat's auto-reply.
            if up:
                await _send_trial_keys(
                    update, context, "ဒီနေ့ရဲ့ အစမ်းကီးလေးတွေပါဗျ 😊",
                    closing=("ဆာဗာ ပြင်ပြီးတာနဲ့ အကြောင်းကြားပေးပါ့မယ် "
                             "ဗျ 🙏"))
            st.setdefault("server_down_notified", []).append({
                "user_id": user.id, "name": customer.get("name", ""),
                "server": s,
                "notified_ms": int(now_mm().timestamp() * 1000)})
            state_mod.save(st)
            return
        await _issue_flow(update, context, st, user, customer, m, s,
                          slip_ocr=ocr)
    else:
        # Server (or months) still missing — hold the VERIFIED slip so
        # a later "JP" / "လွှဲပြီးပြီ" issues it at once, and wait
        # for the missing piece instead of stalling.
        held_txns = sorted(qr | oc)
        held_ocr = {k: v for k, v in ocr.items()
                    if k not in ("raw_text", "qr_text")}
        if held_txns:
            # (v1.2.11) The stored txn must be the COMPLETE one —
            # sorted(all_txns)[0] can be an OCR fragment, and the
            # /ok re-check would then miss the reuse.
            held_ocr["txn"] = (ocr.get("txn_complete")
                               or held_txns[0])
        customer["verified_slip"] = {"ocr": held_ocr, "months": months}
        customer["checking_slip"] = False
        customer["awaiting_slip"] = True
        for r in replies:
            await _send(update, context, r)
        if action == "ask_server":
            customer["expecting"] = "server"
            await _send(update, context,
                        "ဘယ်ဆာဗာလေး ယူမလဲနော် — ရွေးပေးပါဗျ 👇",
                        reply_markup=SERVER_KB)
    state_mod.save(st)


# ---------------------------------------------------------------- jobs
async def credit_job(context):
    """Every 12h: credit reminders (day 1/2), day-3 delete, and the
    50GB-after-24h usage cap."""
    st = context.bot_data["state"]
    now_ms = int(now_mm().timestamp() * 1000)
    changed = False
    for e in st.get("credit_queue", []):
        if e.get("paid") or e.get("deleted"):
            continue
        uid = e["buyer_user_id"]
        # Usage cap: >50GB after 24h -> disable at once.
        try:
            status = await asyncio.to_thread(
                panels.get_key_status, e["server"], e["key_tag"],
                PANEL_PASSWORD)
        except Exception:
            status = None
        if status:
            _exp, _total, used = status
            e.setdefault("usage_log", []).append(
                {"at_ms": now_ms, "used": used})
            if used > 50 * GB and now_ms - e["issued_ms"] > 24 * 3600 * 1000:
                try:
                    p = panels.panel_for(e["server"], PANEL_PASSWORD)
                    p.login()
                    if e["server"] == "JP":
                        p.set_enable(e["key_tag"], False)
                    else:
                        p.set_status(e["key_tag"], "disabled")
                    await context.bot.send_message(
                        chat_id=uid,
                        text="ကီးလေး ခဏပိတ်ထားပါတယ်ဗျ — "
                             "သုံးတာ 50GB ကျော်သွားလို့ပါဗျ 🙏\n\n"
                             "slip လေး ပို့ပေးရင် ပြန်ဖွင့်ပေးပါ့မယ်နော်။")
                    await _alert_owner(
                        context, st, uid,
                        st.get("customers", {}).get(str(uid))
                        or {"name": e.get("buyer_name", "")},
                        "credit_abuse",
                        f"{e['key_tag']} အကြွေးကီး 50GB ကျော်",
                        "ကီးလေး ပိတ်ထားပြီး ဝယ်သူကို slip တောင်းထားပါတယ်ဗျ")
                    log.info("credit cap: disabled %s (used %s)",
                             e["key_tag"], used)
                except Exception as exc:  # noqa: BLE001
                    log.warning("credit cap disable failed: %s", exc)
        # (v1.2.14) Reminders name the deadline — the customer was
        # told the date at issue time, and the reminder repeats it,
        # so "I didn't know when" is never the excuse.
        deadline = ""
        try:
            deadline = fmt_date_mm(datetime.datetime.fromtimestamp(
                e["day3_ms"] / 1000, tz=MM))
        except Exception:
            pass
        if not e.get("reminded1") and now_ms >= e.get("day1_ms", 0):
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"မင်္ဂလာပါဗျ 😊 {e['key_tag']} ကီးလေးအတွက် "
                         f"{e['amount_ks']:,} ကျပ်လေး လွှဲဖို့ "
                         f"သတိပေးပါရစေနော် 🙏"
                         + (f"\n\n{deadline} နောက်ဆုံးထားပြီး "
                            f"လွှဲပေးပါဗျ — ၃ ရက်ပြည့်ရင် ကီးလေး "
                            f"ပိတ်သွားမှာပါဗျ။" if deadline else ""))
                e["reminded1"] = True
                changed = True
            except Exception:
                pass
        if not e.get("reminded2") and now_ms >= e.get("day2_ms", 0):
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"မင်္ဂလာပါဗျ 😊 {e['key_tag']} ကီးလေးအတွက် "
                         f"{e['amount_ks']:,} ကျပ်လေး လွှဲပေးဖို့ "
                         f"သတိပေးပါရစေနော် 🙏"
                         + (f"\n\nမနက်ဖြန် {deadline} နောက်ဆုံးရက်ပါဗျ — "
                            f"မလွှဲသေးရင် ကီးလေး ပိတ်သွားမှာပါ။"
                            if deadline else ""))
                e["reminded2"] = True
                changed = True
            except Exception:
                pass
        if now_ms >= e.get("day3_ms", 0):
            try:
                await asyncio.to_thread(
                    panels.delete_on_server, e["server"], e["key_tag"],
                    PANEL_PASSWORD)
            except Exception:
                pass
            e["deleted"] = True
            changed = True
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text="တောင်းပန်ပါတယ်ဗျ 🙏 ၃ ရက်ပြည့်သွားလို့ "
                         f"{e['key_tag']} ကီးလေးကို ပိတ်လိုက်ပါပြီဗျ — "
                         "ငွေလွှဲပြီးရင် အသစ်ထုတ်ပေးပါ့မယ်နော်။")
            except Exception:
                pass
            log.info("credit day3: deleted %s", e["key_tag"])
    if changed:
        state_mod.save(st)


async def pending_job(context):
    """Every 5 min: a /pending slip unreviewed for 10 minutes gets
    ONE re-notification to the owner (v1.2, user 2026-12-03 04:28 —
    a slip sat with the owner while the customer waited, and nobody
    was told). The flag means exactly one reminder per slip."""
    st = context.bot_data["state"]
    now_ms = int(now_mm().timestamp() * 1000)
    changed = False
    for p in st.get("pending_slips", []):
        if p.get("renotified"):
            continue
        if now_ms - p.get("queued_ms", now_ms) < 10 * 60 * 1000:
            continue
        p["renotified"] = True
        changed = True
        # (v1.2.13) The nag NEVER pushes /ok alone. The old text
        # ("... /ok N SG 3 လို့ အတည်ပြုပေးပါဗျ") steered the owner
        # into approving a slip the bot could not verify (live
        # 2026-12-04 01:21: the nag pushed /ok 19 on a no-txn
        # duplicate). The reminder stays — v1.2 ordered it so an
        # unclear slip never sits unnoticed — but it names /no as
        # well as /ok, and when the slip is unverified (no-txn /
        # near / hard fraud) it says so plainly and /no is the
        # safe answer when unsure.
        verdict, _detail = check_slip_fraud(
            p.get("ocr") or {}, used_txns(st))
        unverified = verdict in ("no_txn", "near", "reused",
                                 "qr_mismatch", "qr_date_mismatch",
                                 "qr_expired")
        nag = (f"⏰ /pending ထဲ slip တစ်ခု ၁၀ မိနစ်ကျော် "
               f"စောင့်နေပါပြီ — {p.get('name', '')} "
               f"(Slip #{p['id']})")
        if unverified:
            nag += (" — ဒီ slip ကို bot က စစ်မရခဲ့ဘူးဗျ (txn မပါတာ / "
                    "နံပါတ် မကိုက်တာဖြစ်နိုင်တယ်)၊ ပုံကို ကြည့်ပြီး "
                    "ဆုံးဖြတ်ပေးပါဗျ")
        nag += (f" — /ok {p['id']} SG 3 နဲ့ ထုတ်ပေးလို့ရသလို၊ "
                f"/no {p['id']} နဲ့ မထုတ်ဘူးလို့လည်း ပြောလို့ရပါဗျ 🙏")
        try:
            await context.bot.send_message(chat_id=OWNER_ID, text=nag)
        except Exception:
            pass
    if changed:
        state_mod.save(st)
    # Checking self-clear (user 2026-12-03 04:38): a slip check that
    # sat 10+ minutes with no owner decision frees the customer —
    # the owner is re-notified by the /pending loop above, and the
    # customer is told plainly. Nobody is trapped forever.
    for uid, rec in list(st.get("customers", {}).items()):
        if not rec.get("checking_slip"):
            continue
        since = rec.get("checking_since_ms") or now_ms
        if now_ms - since < 10 * 60 * 1000:
            continue
        for k in ("checking_slip", "checking_since_ms", "checking_count",
                  "checking_pressure"):
            rec.pop(k, None)
        rec["pending_owner"] = True
        rec["pending_count"] = 0
        state_mod.save(st)
        try:
            await context.bot.send_message(
                chat_id=int(uid), text=HONEST_CHECKING_LINE)
        except Exception:
            pass


async def health_job(context):
    """Every 30 min: panel login health. New DOWN -> alert the owner."""
    st = context.bot_data["state"]
    ups = await asyncio.to_thread(panels.check_servers, PANEL_PASSWORD)
    now_ms = int(now_mm().timestamp() * 1000)
    changed = False
    for server, up in ups.items():
        label = {"SG": "PRE8S (SG)", "TH": "TH-XI (TH)",
                 "JP": "PRE7J (JP)"}[server]
        was = st.get("server_down", {}).get(server)
        if not up:
            if not was:
                st.setdefault("server_down", {})[server] = {
                    "since_ms": now_ms, "last_alert_ms": now_ms}
                changed = True
                try:
                    await context.bot.send_message(
                        chat_id=OWNER_ID,
                        text=f"🔴 {label} ဆာဗာ ကျသွားပါပြီ / "
                             f"ဝင်မရတော့ပါ — အရေးပေါ် စစ်ဆေးပေးပါ။")
                except Exception:
                    pass
                log.warning("health: %s DOWN", label)
            elif now_ms - was.get("last_alert_ms", 0) >= 3600 * 1000:
                was["last_alert_ms"] = now_ms
                changed = True
                try:
                    await context.bot.send_message(
                        chat_id=OWNER_ID,
                        text=f"🔴 {label} ဆာဗာ မကောင်းသေးပါဘူး — "
                             f"ဝင်မရသေးပါ။")
                except Exception:
                    pass
        else:
            if was:
                st.get("server_down", {}).pop(server, None)
                changed = True
                try:
                    await context.bot.send_message(
                        chat_id=OWNER_ID,
                        text=f"✅ {label} ဆာဗာ ပြန်ကောင်းသွားပါပြီ။")
                except Exception:
                    pass
                log.info("health: %s recovered", label)
    if changed:
        state_mod.save(st)


async def expiry_job(context):
    """Daily 09:00: friendly reminder for keys expiring in 3 days
    and in 1 day."""
    st = context.bot_data["state"]
    now = now_mm()
    changed = False
    for k in st.get("issued_keys", []):
        exp = datetime.datetime.fromtimestamp(k["expiry_ms"] / 1000, MM)
        days_left = (exp.date() - now.date()).days
        uid = k.get("buyer_user_id")
        if days_left == 3 and not k.get("reminded_3d"):
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"မင်္ဂလာပါဗျ 😊 {k['tag']} ({k['server']}) "
                         f"ကီးလေး သက်တမ်း ၃ ရက် လိုပါတော့တယ်နော် — "
                         f"သက်တမ်းတိုးချင်ရင် ပြောပေးပါဗျ 🙏")
                k["reminded_3d"] = True
                changed = True
            except Exception:
                pass
        elif days_left == 1 and not k.get("reminded_1d"):
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"မင်္ဂလာပါဗျ 😊 {k['tag']} ({k['server']}) "
                         f"ကီးလေး မနက်ဖြန် သက်တမ်းကုန်ပါတော့မယ်နော် — "
                         f"သက်တမ်းတိုးချင်ရင် ပြောပေးပါဗျ 🙏")
                k["reminded_1d"] = True
                changed = True
            except Exception:
                pass
    if changed:
        state_mod.save(st)


async def digest_job(context):
    """Daily 21:00: owner digest of the bot's OWN misses, so the
    teaching job learns from real bot customers, not just @KHP25
    history. Lists new unknown phrases (anonymized text only, max
    20) plus today's escalation decisions (approved vs rejected).
    Sends NOTHING when there is nothing new."""
    st = context.bot_data["state"]
    data_dir = os.path.dirname(state_mod.STATE_PATH)
    last_ms = st.get("unknown_digest_at_ms", 0)
    new = read_new_unknowns(data_dir, last_ms, limit=20)
    today = now_mm().strftime("%d/%m/%Y")
    approved, rejected = count_escalations_today(data_dir, today)
    decided_today = approved + rejected
    digest_date = st.get("unknown_digest_date", "")
    if not new and not (decided_today and digest_date != today):
        return
    lines = ["📝 ဒီနေ့ bot မသိတဲ့ စကားများ\n"]
    if new:
        for phrase in new:
            lines.append(f"• {phrase}")
    else:
        lines.append("• (အသစ်မရှိပါ)")
    lines.append("")
    lines.append(f"Slip စစ်ချက် — ခွင့်ပြု {approved} ခု၊ "
                 f"မပေး {rejected} ခု")
    try:
        await context.bot.send_message(chat_id=OWNER_ID,
                                       text="\n".join(lines))
    except Exception:
        return
    st["unknown_digest_at_ms"] = int(now_mm().timestamp() * 1000)
    st["unknown_digest_date"] = today
    state_mod.save(st)


# ---------------------------------------------------------------- error handling
async def on_error(update, context):
    log.exception("update failed: %s", context.error)
    if not update or not update.effective_chat:
        return
    # NEVER the fake "စစ်ဆေးပေးနေပါတယ်" stall (user 2026-12-03
    # 04:34 — /ok failed and the owner was told something was being
    # checked when nothing was): the OWNER gets the real reason, and
    # a customer gets an honest apology plus a real owner alert.
    try:
        if _is_owner(update.effective_user.id):
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text=f"❌ Command မအောင်မြင်ဘူးဗျ — {context.error}")
            return
    except Exception:
        pass
    try:
        await context.bot.send_message(
            chat_id=update.effective_chat.id,
            text="တောင်းပန်ပါတယ်ဗျ 🙏 တစ်ခုခု အဆင်မပြေဖြစ်နေပါတယ် — "
                 "ပိုင်ရှင်ကို အကြောင်းကြားထားပါတယ်ဗျ၊ ခဏလေးစောင့်ပေးပါနော်။")
    except Exception:
        pass
    try:
        st = context.bot_data.get("state") or {}
        uid = update.effective_user.id if update.effective_user else 0
        rec = {}
        try:
            rec = _customer(st, update.effective_user)
        except Exception:
            pass
        await _alert_owner(context, st, uid, rec, "bot_error",
                           f"bot error — {str(context.error)[:100]}",
                           "ဝယ်သူကို တောင်းပန်ပြီး ပိုင်ရှင်ကို "
                           "အကြောင်းကြားထားပါတယ်ဗျ")
    except Exception:
        pass


def build_app():
    from telegram.ext import ApplicationBuilder
    from .config import BOT_TOKEN
    app = (ApplicationBuilder().token(BOT_TOKEN)
           .post_init(_boot_check).build())
    app.bot_data["state"] = state_mod.load()
    app.bot_data["started_at"] = time.time()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("version", cmd_version))
    app.add_handler(CommandHandler("mykeys", cmd_mykeys))
    app.add_handler(CommandHandler("change", cmd_change))
    app.add_handler(CommandHandler("sales", cmd_sales))
    app.add_handler(CommandHandler("pending", cmd_pending))
    app.add_handler(CommandHandler("ok", cmd_ok))
    app.add_handler(CommandHandler("no", cmd_no))
    app.add_handler(CommandHandler("credit", cmd_credit))
    app.add_handler(CommandHandler("swaps", cmd_swaps))
    app.add_handler(CommandHandler("serverfixed", cmd_serverfixed))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(
        filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    jq = app.job_queue
    if jq is not None:
        jq.run_repeating(credit_job, interval=12 * 3600, first=60)
        jq.run_repeating(health_job, interval=30 * 60, first=60)
        jq.run_repeating(pending_job, interval=5 * 60, first=300)
        jq.run_daily(expiry_job,
                     time=datetime.time(9, 0, tzinfo=MM))
        jq.run_daily(digest_job,
                     time=datetime.time(21, 0, tzinfo=MM))
    return app
