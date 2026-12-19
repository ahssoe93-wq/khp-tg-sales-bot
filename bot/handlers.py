"""Telegram handlers for the KHP sales bot (python-telegram-bot v21).

v1.3.0 (user order 2026-12-19 02:43): BOT-STYLE selling only.
The human-like free-text sales conversation is REMOVED — customers
use the inline Menu / commands (buy / renew / my keys / change /
trial / prices / help), step by step with buttons. The bot answers NO free-text
questions (user order 2026-12-19 02:50): it replies only to a
Command, a Menu button, a slip photo, or a necessary in-flow
input (key name, support message). Anything else just gets the
Commands/Menu sent back. No sales-staff persona.

Slip flow unchanged in strength: a slip photo immediately gets a
"checking" status message, then the result (verified -> key sent
alone + pinned; rejected -> short reason; unclear -> owner
pending). OCR + KBZPay QR cross-checks + txn-reuse + the issue
fraud choke point are exactly as before (sales_core.decide is now
used ONLY for the verified-slip issue decision).

- Send ONLY the key link, then a thank-you. Pin the key message.
- React ❤️ to customer messages. Never use 👍.
- Short, clear steps, but replies warm and natural in
  Burmese (user clarification 2026-12-19 02:47) — like a
  helpful person guiding through the menu, never stiff.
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

from telegram import (BotCommand, BotCommandScopeChat,
                      InlineKeyboardButton, InlineKeyboardMarkup,
                      LinkPreviewOptions, Update)
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from . import panels, state as state_mod
from .config import (ADMIN_ID, AMOUNT_TO_MONTHS, BOT_DISPLAY, GB,
                     IS_WWW, OWNER_ID, OWNER_USERNAME, PANELS,
                     PAY_KPAY, PAY_WAVE, PAYMENT_METHODS, PLANS,
                     RECIPIENT_TO_PAY, SERVER_FLAGS, TRIAL_LINKS,
                     VERSION, VERSION_LABEL)
from .sales_core import (MM, CREDIT_DAYS, HOW_TO_TG, MONTHS_FRESH_MS, check_slip_fraud,
                         classify_photo,
                         clean_tag_name, count_escalations_today, decide,
                         detect_months, detect_server,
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
    [InlineKeyboardButton("🛒 Key ဝယ်မယ်", callback_data="menu:buy"),
     InlineKeyboardButton("🔄 သက်တမ်းတိုးမယ်", callback_data="menu:renew")],
    [InlineKeyboardButton("🔑 ကျွန်တော့်ကီး", callback_data="menu:mykeys"),
     InlineKeyboardButton("🔀 Server ပြောင်းမယ်", callback_data="menu:change")],
    [InlineKeyboardButton("🎁 အစမ်းကီး (Trial)", callback_data="menu:trial"),
     InlineKeyboardButton("💰 ဈေးနှုန်း+ငွေလွှဲနံပါတ်",
                          callback_data="menu:prices")],
    [InlineKeyboardButton("❓ အကူအညီ (Admin ဆက်သွယ်ရန်)",
                          callback_data="menu:help")],
])

_CANCEL_ROW = [InlineKeyboardButton("❌ ပယ်ဖျက်မယ်",
                                    callback_data="buy:cancel")]
_HOME_ROW = [InlineKeyboardButton("🏠 Menu", callback_data="menu:home")]

SERVER_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("🇸🇬 SG", callback_data="buy:s:SG"),
     InlineKeyboardButton("🇯🇵 JP", callback_data="buy:s:JP"),
     InlineKeyboardButton("🇹🇭 TH", callback_data="buy:s:TH")],
    _CANCEL_ROW,
])


def _months_kb():
    rows = [[InlineKeyboardButton(
        f"{myanmar_digits(m)} လ {PLANS[m][0] // GB}GB — "
        f"{myanmar_digits(f'{PLANS[m][1]:,}')} ကျပ်",
        callback_data=f"buy:m:{m}")] for m in sorted(PLANS)]
    rows.append(
        [InlineKeyboardButton("⬅️ နောက်သို့",
                              callback_data="buy:back:server"),
         InlineKeyboardButton("❌ ပယ်ဖျက်မယ်",
                              callback_data="buy:cancel")])
    return InlineKeyboardMarkup(rows)


MONTHS_KB = _months_kb()

NAME_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("✅ ဒီနာမည်ပဲ သုံးမယ်", callback_data="name:use")],
    [InlineKeyboardButton("⬅️ နောက်သို့", callback_data="buy:back:months"),
     InlineKeyboardButton("❌ ပယ်ဖျက်မယ်", callback_data="buy:cancel")],
])

PAYMENT_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("⬅️ နောက်သို့", callback_data="buy:back:months")],
    _CANCEL_ROW, _HOME_ROW])

HELP_KB = InlineKeyboardMarkup([
    [InlineKeyboardButton("📩 Admin ထံ စာပို့မယ်",
                          callback_data="menu:support")],
    _HOME_ROW,
])

# Unknown question: main menu + a direct Admin contact button.
UNKNOWN_KB = InlineKeyboardMarkup(
    [list(row) for row in MAIN_MENU.inline_keyboard] + [[
        InlineKeyboardButton("📩 Admin နဲ့ တိုက်ရိုက်ပြောမယ်",
                             callback_data="menu:support")]])

MENU_TEXT = (f"🤖 {BOT_DISPLAY}\n\nမင်္ဂလာပါဗျ 😊 "
             "အောက်က Menu လေးကနေ လိုချင်တာလေး ရွေးပေးပါနော်။")
FREE_TEXT_LINE = ("ဟုတ်ကဲ့ဗျ 😊 အောက်က Menu လေးကနေ "
                  "လိုချင်တာလေး ရွေးပေးပါနော်။")
SLIP_CHECKING_LINE = ("⏳ Slip လေး လက်ခံရရှိပါပြီဗျ။ "
                      "QR နဲ့ ငွေလွှဲအချက်အလက်လေးတွေ "
                      "စစ်ဆေးနေပါတယ်နော်၊ ခဏလေးစောင့်ပေးပါဗျ...")

CUSTOMER_COMMANDS = [
    BotCommand("start", "Bot စတင်ရန် / Menu"),
    BotCommand("menu", "Menu ဖွင့်ရန်"),
    BotCommand("buy", "Key ဝယ်ရန်"),
    BotCommand("renew", "သက်တမ်းတိုးရန်"),
    BotCommand("mykeys", "ကျွန်တော့်ကီး ကြည့်ရန်"),
    BotCommand("change", "Server ပြောင်းရန်"),
    BotCommand("trial", "အစမ်းကီး (Trial)"),
    BotCommand("help", "အကူအညီ / Admin ဆက်သွယ်ရန်"),
]
OWNER_COMMANDS = CUSTOMER_COMMANDS + [
    BotCommand("version", "Bot version စစ်ရန်"),
    BotCommand("sales", "ဒီနေ့ အရောင်း"),
    BotCommand("pending", "စစ်ဖို့ကျန် slip များ"),
    BotCommand("ok", "Slip အတည်ပြုရန်"),
    BotCommand("no", "Slip ပယ်ရန်"),
    BotCommand("credit", "အကြွေးစာရင်း"),
    BotCommand("swaps", "ကီးပြောင်းစာရင်း"),
    BotCommand("serverfixed", "Server ပြန်ကောင်းကြောင်း အကြောင်းကြားရန်"),
    BotCommand("broadcast", "ဝယ်သူအားလုံးထံ စာပို့ရန်"),
]


def _price_text():
    return "💰 ဈေးနှုန်း\n\n" + "\n".join(
        f"{myanmar_digits(m)} လ {PLANS[m][0] // GB}GB — "
        f"{myanmar_digits(f'{PLANS[m][1]:,}')} ကျပ်"
        for m in sorted(PLANS))


def _payment_text():
    return "\n".join(f"💳 {label} — {num} ({payee})"
                      for label, num, payee, _a in PAYMENT_METHODS)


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


def _owned_keys(st, user_id, active_only=False):
    keys = [k for k in st.get("issued_keys", [])
            if k.get("buyer_user_id") == user_id]
    if not active_only:
        return keys
    # v1.4.0: change/renew/mykeys lists — one row per name+server
    # (latest record wins), expired keys hidden. Repeated test
    # issues had shown the same name 3x (user 2026-12-19).
    # Display-only: state records are never deleted here.
    now_ms = int(now_mm().timestamp() * 1000)
    best = {}
    for k in keys:
        if (k.get("expiry_ms") or 0) <= now_ms:
            continue
        key = (k.get("tag"), k.get("server"))
        if key not in best or (k.get("issued_ms") or 0) >= \
                (best[key].get("issued_ms") or 0):
            best[key] = k
    return sorted(best.values(),
                  key=lambda k: k.get("issued_ms") or 0, reverse=True)


def _has_key(st, user_id):
    return bool(_owned_keys(st, user_id))


def _is_owner(user_id):
    # Instance admin (WWW: @www461) and super-owner both run owner
    # commands; on KHP ADMIN_ID == OWNER_ID, unchanged.
    return user_id in (OWNER_ID, ADMIN_ID)


async def _react(message):
    try:
        await message.set_reaction("❤️")
    except Exception:
        pass


def _strip_head(text):
    # decide() builds replies as f"{head}၊ ..." — head is "" when the
    # form is unknown, leaving a stray Myanmar comma at the start.
    return text[2:] if text.startswith("၊ ") else text


async def _send(update, context, text, reply_markup=None, parse_mode=None,
                link_preview_options=None):
    text = _strip_head(text)
    kwargs = {}
    if link_preview_options is not None:
        kwargs["link_preview_options"] = link_preview_options
    await context.bot.send_message(chat_id=update.effective_chat.id,
                                   text=text, reply_markup=reply_markup,
                                   parse_mode=parse_mode, **kwargs)


PASTE_LINE = "ကူးပြီး Outline app ထဲ paste လုပ်ပါဗျ 🙏"

# /trial message (user draft 2026-12-19 မနက် ၃:၅၉, batch v1.4.0):
# prices first, then the 3 TEST servers, try-all-3 guidance, then
# copy/connect + how-to video. Bought keys keep short PASTE_LINE.
TRIAL_HEAD = (
    "\n".join(f"➡️ {myanmar_digits(m)} လ = "
              f"{myanmar_digits(f'{PLANS[m][1]:,}')} ကျပ်"
              for m in sorted(PLANS))
    + "\n\n➡️➡️➡️ အောက်မှာ\n"
    "SG 🇸🇬 / JP 🇯🇵 / TH 🇹🇭\n"
    "မတူတဲ့ အစမ်းကီး TEST ဆာဗာ (၃) ခု ပေးထားပါတယ်။\n"
    "၃ ရက် စမ်းသုံးနိုင်ပါတယ်။")
TRIAL_CLOSING = (
    "SG တစ်ခုတည်းကိုပဲ အစွဲမထားစေချင်ပါဘူးနော်။\n"
    "နောက်ပိုင်း JP လည်း SIM / WIFI တော်တော်များများနဲ့ "
    "ပိုအဆင်ပြေလာပါတယ်။\n\n"
    "မိမိ SIM ကတ် / မိမိ WIFI နဲ့ အကိုက်ညီဆုံးသော "
    "ဆာဗာကီးကို သိနိုင်ရန် (၃) ခုစလုံးကို စမ်းကြည့်ပါ။\n\n"
    "အပေါ်က ကီးတစ်ခုကို COPY CODE နှိပ်ပြီး ကူးပါ။\n"
    "ပြီးရင် Outline app ထဲမှာ Add Server ကိုနှိပ်ပြီး paste "
    "လုပ်ကာ Connect နှိပ်ပေးပါနော် 🙏\n\n"
    "အသုံးပြုနည်းကို <a href=\"https://t.me/SSH_and_Injectors/3\">"
    "ဒီ Video လေး</a> မှာ ကြည့်လို့ရပါတယ်ဗျ 👇\n\n"
    "အစမ်းသုံးပြီး ဝယ်ယူလိုပါက Key ဝယ်မယ် ခလုတ်ကို "
    "နှိပ်ပြီး ဝယ်ယူနိုင်ပါတယ်ဗျ 😊")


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



# ---------------------------------------------------------------- menu flows
async def _show(update, context, text, reply_markup=None, query=None,
                parse_mode=None):
    """Edit the menu message in place when coming from a button,
    else send a new message (command / text entry)."""
    if query is not None:
        await query.edit_message_text(text, reply_markup=reply_markup,
                                      parse_mode=parse_mode)
    else:
        await _send(update, context, text, reply_markup=reply_markup,
                    parse_mode=parse_mode)


async def _show_menu(update, context, query=None, text=None):
    await _show(update, context, text or MENU_TEXT, MAIN_MENU, query)


async def _start_buy(update, context, st, user, customer, query=None):
    """Buy step 1: server. Fresh plan — leftovers never declare."""
    for k in ("months", "server", "months_ms", "key_name", "renew_tag",
              "awaiting_slip", "expecting"):
        customer.pop(k, None)
    customer["expecting"] = "server"
    state_mod.save(st)
    await _show(update, context,
                "🛒 ဟုတ်ကဲ့ _ SG JP TH ဆာဗာ ၃ ခုထဲက\n"
                "ဘယ်ဆာဗာလေး ဝယ်ချင်လဲခင်ဗျ။\n"
                "ခလုတ်လေးကိုနှိပ်ပြီး ရွေးပေးနော်။", SERVER_KB, query)


async def _start_renew(update, context, st, user, customer, query=None):
    """Renew: pick an existing key, then months -> payment -> slip.
    A fresh key is issued for the new term (same server/name)."""
    owned = _owned_keys(st, user.id, active_only=True)
    if not owned:
        await _show(update, context,
                    "သက်တမ်းတိုးဖို့ ကီးလေး မတွေ့ဘူးဗျ 😊\n\n"
                    "Key အသစ် ဝယ်ချင်ရင် Menu ကနေ ရွေးပေးပါနော်။",
                    MAIN_MENU, query)
        return
    kb = [[InlineKeyboardButton(f"🔑 {k['tag']} ({k['server']})",
                                callback_data=f"renew:key:{k['tag']}")]
          for k in owned]
    kb.append(_CANCEL_ROW)
    await _show(update, context,
                "🔄 သက်တမ်းတိုးမယ်နော်\n\nဘယ်ကီးလေးကို သက်တမ်းတိုးပေးရမလဲဗျ — ရွေးပေးပါနော် 👇",
                InlineKeyboardMarkup(kb), query)


async def _ask_months(update, context, st, customer, query=None,
                      head=None):
    customer["expecting"] = "months"
    state_mod.save(st)
    await _show(update, context,
                ((head + "\n\n") if head else "")
                + "ဘယ်နှစ်လယူမလဲဗျ\n"
                + "သက်တမ်းလေးရွေးပေးပါနော် 👇",
                MONTHS_KB, query)


async def _ask_name(update, context, st, user, customer, query=None):
    customer["expecting"] = "key_name"
    state_mod.save(st)
    current = clean_tag_name(customer.get("name") or "Customer", user.id)
    await _show(update, context,
                f"Key နာမည်လေးက {current} ဖြစ်ပါမယ်ဗျ။\n\n"
                "ဒီနာမည်လေးပဲ သုံးမယ်ဆိုရင် ခလုတ်လေး နှိပ်ပေးပါနော်။\n"
                "အခြားနာမည်နဲ့ ထုတ်ချင်ရင် English လို ရိုက်ပို့ပေးပါဗျ။",
                NAME_KB, query)


async def _begin_payment(update, context, st, user, customer, query=None):
    """Final buy step: payment numbers + slip photo request."""
    months, server = customer.get("months"), customer.get("server")
    customer["awaiting_slip"] = True
    customer["checking_slip"] = False
    customer.pop("expecting", None)
    state_mod.save(st)
    price = PLANS[months][1]
    renew = " (သက်တမ်းတိုး)" if customer.get("renew_tag") else ""
    await _show(update, context,
                f"🧾 {server} — {months} လ{renew} — {price:,} ကျပ်\n\n"
                "ငွေလွှဲရန် —\n\n"
                + "".join(
                    f"💳 {label} — {num}"
                    f"{'       ' if label == 'Wave' else ' '}\n"
                    f"     ({payee})\n\n"
                    for label, num, payee, _a in PAYMENT_METHODS)
                + "Note မှာ \"Payment\" လို့ပဲ \n"
                "ရေးပြီး လွှဲပေးပါနော်။\n"
                "လွှဲပြီးရင် Slip ပုံလေး ပို့ပေးပါခင်ဗျ ။ \n"
                "မိတ်ဆွေနာမည် နဲ့ အဝယ်ကီးလေး \n"
                "ချက်ချင်းထုတ်ပေးပါမယ်နော်။",
                PAYMENT_KB, query)


async def _show_prices(update, context, query=None):
    await _show(update, context,
                _price_text() + "\n\n💳 ငွေလွှဲရန် —\n" + _payment_text(),
                MAIN_MENU, query)


async def _show_help(update, context, query=None):
    await _show(update, context,
                "❓ အကူအညီ\n\n"
                "/buy — Key ဝယ်ရန်\n"
                "/renew — သက်တမ်းတိုးရန်\n"
                "/mykeys — ကျွန်တော့်ကီး\n"
                "/change — Server ပြောင်းရန်\n"
                "/trial — အစမ်းကီး\n"
                "/menu — Menu\n\n"
                f"Admin: @{OWNER_USERNAME}\n"
                "မေးစရာရှိရင် အောက်က ခလုတ်ကနေ စာပို့နိုင်ပါတယ်။",
                HELP_KB, query)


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
    plan = plan_key(customer, months, server, user.id)
    # v1.4.0 Panel API: credit/renew context for Panel recording.
    plan["credit"] = bool(is_credit)
    plan["renew_tag"] = customer.get("renew_tag")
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
            panels.issue_key, plan, None, False)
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
              "key_name", "renew_tag", "wants_credit", "pending_owner",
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
    pay = RECIPIENT_TO_PAY.get((slip_ocr or {}).get("recipient"))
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
        settled = _mark_credit_paid(st, user.id, plan["price"])
        if settled:
            # Panel credit debt must not linger: the fresh paid
            # key above is the counted sale.
            try:
                await asyncio.to_thread(
                    panels.credit_dismiss, settled["server"],
                    settled["key_tag"])
            except Exception as exc:  # noqa: BLE001
                log.warning("credit dismiss failed: %s", exc)
    if txn:
        record_used_txn(txn, {"source": "issued",
                              "buyer": plan["tag"], "server": server})
    d = state_mod.daily(st)
    _bucket = {"KPay": "kpay", "Wave": "wave",
               "AYApay": "aya"}.get(pay, "wave")
    d[_bucket] = d.get(_bucket, 0) + (plan["price"]
                                      if not is_credit else 0)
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
            await context.bot.send_photo(chat_id=ADMIN_ID, photo=open(
                photo_path, "rb"), caption=caption)
        else:
            await context.bot.send_message(chat_id=ADMIN_ID, text=caption)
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
            chat_id=ADMIN_ID,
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


def _trial_links_current():
    """Trial links are rotated daily at midnight by Muse
    (Panel-issued SaleBotTrial keys, see TRIAL-ROTATION.md). Only ship
    them when they sit on the CURRENT sales servers (share host
    matches PANELS) — stale links on old servers must never go
    to customers (2026-12-19 02:50: 3-day trial command)."""
    if IS_WWW:
        return all((TRIAL_LINKS.get(server) or "").startswith("ss://")
                   for server in ("SG", "JP", "TH"))
    from urllib.parse import urlparse
    for server in ("SG", "JP", "TH"):
        link = TRIAL_LINKS.get(server) or ""
        share = (PANELS[server].get("share_host")
                 or PANELS[server].get("host"))
        if urlparse(link).hostname != share:
            return False
    return True


async def _send_trial_keys(update, context, intro, closing=None,
                           reply_markup=None):
    """Today's trial keys as one-tap-copy code blocks (the same
    <pre> format as /start) — used when a paying customer is asked
    to try the servers before a swap. Default closing is the
    fuller TRIAL_CLOSING; `closing` overrides it with the short
    paste line + that note (server-down caller)."""
    if not _trial_links_current():
        await _send(update, context,
                    "🎁 အစမ်းကီး (၃ ရက်) လေးတွေက အခု ခဏ "
                    "မရသေးဘူးဗျ 🙏\n\n"
                    "အောက်က Menu လေးကနေ လိုချင်တာလေး "
                    "ရွေးပေးပါနော် 😊",
                    reply_markup=MAIN_MENU)
        return
    # Default (/trial + menu) gets the fuller TRIAL_CLOSING; a
    # custom closing (server-down note) keeps the short paste
    # line + that note, never the buy line.
    if closing is None:
        head = f"{intro} (၃ ရက်)\n\n{TRIAL_HEAD}"
        tail = TRIAL_CLOSING
    else:
        head = f"{intro} (၃ ရက်)"
        tail = f"{PASTE_LINE}\n\n{closing}"
    await _send(update, context,
                f"{head}\n\n"
                f"SG 🇸🇬\n<pre>{TRIAL_LINKS['SG']}</pre>\n\n"
                f"JP 🇯🇵\n<pre>{TRIAL_LINKS['JP']}</pre>\n\n"
                f"TH 🇹🇭\n<pre>{TRIAL_LINKS['TH']}</pre>\n\n"
                f"{tail}",
                reply_markup=reply_markup, parse_mode="HTML",
                # The embedded how-to video link stays tappable, but
                # Telegram must not expand it into a big preview card
                # under the trial keys (user 2026-12-19 04:01).
                link_preview_options=LinkPreviewOptions(
                    is_disabled=True))


# ---------------------------------------------------------------- change / swap
async def _start_change(update, context, st, user, customer):
    """Customer-initiated key change. Ownership is checked against
    buyer_user_id in state — nobody can change someone else's key."""
    owned = _owned_keys(st, user.id, active_only=True)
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
    kb.append([InlineKeyboardButton("❌ မပြောင်းတော့ဘူး",
                                    callback_data="chg:cancel")])
    await _send(update, context,
                "ဘယ်ကီးလေးကို ပြောင်းပေးရမလဲဗျ — ရွေးပေးပါနော် 👇",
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
        [InlineKeyboardButton("❌ မပြောင်းတော့ဘူး", callback_data="chg:cancel")],
    ])
    await _send(update, context,
                f"{key['tag']} ({key['server']}) ကီးလေးကို ပြောင်းပေးမယ်ဗျ။\n\n"
                "ဘယ်ဆာဗာလေးနဲ့ ပြောင်းပေးရမလဲနော် — "
                "အခု ဆာဗာအတိုင်းပဲ ထားချင်ရင် အခု ဆာဗာကို နှိပ်ပါဗျ 👇",
                reply_markup=kb)


async def _do_change(update, context, st, user, customer, target_server):
    """Panel move-key: same expiry, remaining GB, never a sale.
    Test-connect (Panel diagnose probe) before sending."""
    change = customer.get("change") or {}
    tag = change.get("tag")
    if not tag:
        await _send(update, context, "ပြောင်းမယ့် ကီးလေး မတွေ့ဘူးဗျ — "
                                     "/change ကနေ ပြန်စပေးပါဗျ။")
        return
    owned = [k for k in _owned_keys(st, user.id) if k["tag"] == tag]
    if not owned:
        await _send(update, context,
                    "ဒီကီးလေးက သူဌေးရဲ့ ကီးမဟုတ်ဘူးဗျ 😊\n\n"
                    "ကိုယ်ဝယ်ထားတဲ့ ကီးလေးပဲ ပြောင်းလို့ရပါတယ်နော်။")
        return
    key = owned[0]
    # v1.4.0: Panel move-key (same expiry, remaining GB, never a
    # sale) — exact old server+tag from the bot record.
    old = (key["server"], key["tag"], key.get("expiry_ms") or 0,
           (key.get("gb") or 0) * GB, 0)
    ok, link, new_name, err = await asyncio.to_thread(
        panels.swap_key, customer, target_server, None, False, old)
    if not ok:
        log.warning("swap failed for %s: %s", tag, err)
        await _send(update, context,
                    "တောင်းပန်ပါတယ်ဗျ 🙏 ကီးလေး ပြောင်းပေးလို့ အဆင်မပြေဖြစ်နေပါတယ် — "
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
    named = (new_name or tag).rsplit("__", 1)[-1]
    thank = swap_thank_you(customer.get("form"), target_server, named)
    if apologize:
        thank = ("အဆင်မပြေခဲ့တာ တောင်းပန်ပါတယ်ဗျ 🙏\n\n" + thank)
    await _send(update, context, thank)
    now_ms = int(now_mm().timestamp() * 1000)
    st["swaps"].append({
        "old_tag": tag, "new_tag": new_name or tag, "server_old": key["server"],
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
            k["tag"] = new_name or tag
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
    owned = _owned_keys(st, user.id, active_only=True)
    if not owned:
        await _send(update, context,
                    "ဝယ်ထားတဲ့ ကီးလေး မရှိသေးဘူးဗျ 😊\n\n"
                    "ကီးဝယ်ချင်ရင် /start ကနေ စလို့ရပါတယ်ဗျ။",
                    reply_markup=MAIN_MENU)
        return
    lines = ["🔑 ကျွန်တော့်ကီးများ\n"]
    for k in owned:
        status = await asyncio.to_thread(
            panels.get_key_status, k["server"], k["tag"], None)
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
    lines.append("\nကီးပြောင်းချင်ရင် /change လို့ ရိုက်ပေးပါဗျ 😊")
    await _send(update, context, "\n".join(lines), reply_markup=MAIN_MENU)


# ---------------------------------------------------------------- commands
async def cmd_start(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    _customer(st, user)
    # A fresh /start means a fresh plan: clear any leftover flow.
    _clear_flow(st, user.id)
    state_mod.save(st)
    await _show_menu(update, context)


async def cmd_menu(update, context):
    st = context.bot_data["state"]
    _customer(st, update.effective_user)
    state_mod.save(st)
    await _show_menu(update, context)


async def cmd_buy(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    customer = _customer(st, user)
    await _start_buy(update, context, st, user, customer)


async def cmd_renew(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    customer = _customer(st, user)
    await _start_renew(update, context, st, user, customer)


async def cmd_trial(update, context):
    st = context.bot_data["state"]
    _customer(st, update.effective_user)
    state_mod.save(st)
    await _send_trial_keys(update, context, "🎁 အစမ်းကီး (Trial)",
                           reply_markup=MAIN_MENU)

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
                  "swap_apologize", "key_name", "renew_tag",
                  "wants_credit",
                  "pending_owner", "pending_count", "checking_since_ms",
                  "checking_count", "checking_pressure"):
            rec.pop(k, None)


async def cmd_help(update, context):
    await _show_help(update, context)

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
                f"🤖 {VERSION_LABEL} v{VERSION}\n"
                + ("• instance: www\n" if IS_WWW else "")
                + f"• seed txns: {seed_line}\n"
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
    # v1.3.0: customer command list for everyone; owner commands
    # only in the owner's chat scope (hidden from customers).
    try:
        await app.bot.set_my_commands(CUSTOMER_COMMANDS)
        for _uid in {ADMIN_ID, OWNER_ID}:
            await app.bot.set_my_commands(
                OWNER_COMMANDS,
                scope=BotCommandScopeChat(chat_id=_uid))
    except Exception as exc:  # noqa: BLE001
        log.warning("set_my_commands failed: %s", exc)
    counts = txn_counts(st)
    log.info("boot: bot v%s seed=%s runtime=%s state_keys=%s qr=%s",
             VERSION, counts["seed"], counts["runtime"], counts["state"],
             "on" if qr_available() else "MISSING(cv2)")
    if not counts["seed_ok"]:
        log.error("boot: used-txn seed MISSING/EMPTY (%s) — duplicate "
                  "slips will NOT be caught", counts["seed_error"])
        try:
            await app.bot.send_message(
                chat_id=ADMIN_ID,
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
    lines.append(f"• Total Kpay = {d.get('kpay', 0):,} ကျပ်")
    lines.append(f"• Total wave = {d.get('wave', 0):,} ကျပ်")
    if IS_WWW:
        lines.append(f"• Total AYApay = {d.get('aya', 0):,} ကျပ်")
    lines.append("")
    notes = []
    for s in d["swaps"]:
        notes.append(f"ကီးပြောင်း — {s['name']} {s['tag']} "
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
    if server not in ("SG", "JP", "TH") or months not in PLANS:
        _hint = ("၁-၆" if sorted(PLANS) == [1, 2, 3, 4, 5, 6] else
                 "/".join(myanmar_digits(m) for m in sorted(PLANS)))
        await _send(update, context,
                    f"ဆာဗာ SG/JP/TH၊ လ {_hint} ပဲ ရပါတယ်ဗျ။")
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
        await _send(update, context, "ကီးပြောင်းထားတာ မရှိသေးပါဘူးဗျ။")
        return
    lines = ["🔄 ကီးပြောင်းထားတာများ (နောက်ဆုံး ၁၀ ခု)\n"]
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
    st["broadcast_pending"][str(update.effective_user.id)] = {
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
    if data == "menu:home":
        await _show_menu(update, context, query=query)
    elif data == "menu:buy":
        await _start_buy(update, context, st, user, customer, query=query)
    elif data == "menu:renew":
        await _start_renew(update, context, st, user, customer,
                           query=query)
    elif data == "menu:mykeys":
        await _my_keys(update, context, st, user)
    elif data == "menu:change":
        await _start_change(update, context, st, user, customer)
    elif data == "menu:trial":
        await _send_trial_keys(update, context, "🎁 အစမ်းကီး (Trial)",
                               reply_markup=MAIN_MENU)
    elif data == "menu:prices":
        await _show_prices(update, context, query=query)
    elif data == "menu:help":
        await _show_help(update, context, query=query)
    elif data == "menu:support":
        customer["expecting"] = "support"
        state_mod.save(st)
        await _show(update, context,
                    "📩 Admin ထံ ပို့ချင်တဲ့ စာလေး ရိုက်ပို့ပေးပါနော်။",
                    InlineKeyboardMarkup([_CANCEL_ROW]), query)
    elif data == "buy:cancel":
        _clear_flow(st, user.id)
        customer.pop("change", None)
        state_mod.save(st)
        await _show_menu(update, context, query=query,
                         text="ဟုတ်ကဲ့ဗျ၊ ပယ်ဖျက်လိုက်ပါပြီနော် 😊\n\n" + MENU_TEXT)
    elif data == "buy:back:server":
        if customer.get("renew_tag"):
            await _start_renew(update, context, st, user, customer,
                               query=query)
        else:
            customer["expecting"] = "server"
            state_mod.save(st)
            await _show(update, context,
                        "🛒 ဟုတ်ကဲ့ _ SG JP TH ဆာဗာ ၃ ခုထဲက\n"
                "ဘယ်ဆာဗာလေး ဝယ်ချင်လဲခင်ဗျ။\n"
                "ခလုတ်လေးကိုနှိပ်ပြီး ရွေးပေးနော်။",
                        SERVER_KB, query)
    elif data == "buy:back:months":
        await _ask_months(update, context, st, customer, query=query)
    elif data.startswith("renew:key:"):
        tag = data.split(":", 2)[2]
        key = next((k for k in _owned_keys(st, user.id)
                    if k["tag"] == tag), None)
        if not key:
            await _show_menu(update, context, query=query,
                             text="အဲ့ကီးလေး မတွေ့ဘူးဗျ 😊\n\n" + MENU_TEXT)
            return
        customer["renew_tag"] = tag
        customer["server"] = key["server"]
        customer["key_name"] = clean_tag_name(tag.split("__")[0], user.id)
        customer.pop("months", None)
        state_mod.save(st)
        await _ask_months(
            update, context, st, customer, query=query,
            head=f"🔄 {tag} ({key['server']}) သက်တမ်းတိုးမယ်")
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
        state_mod.save(st)
        await _ask_months(update, context, st, customer, query=query,
                          head=f"Server: {server} {SERVER_FLAGS[server]}")
    elif data.startswith("buy:m:"):
        months = int(data.split(":")[2])
        customer["months"] = months
        # Fresh months: stamped so a later slip can tell THIS flow's
        # months from a leftover value.
        customer["months_ms"] = int(now_mm().timestamp() * 1000)
        if not customer.get("server"):
            customer["expecting"] = "server"
            state_mod.save(st)
            await _show(update, context,
                        "🛒 ဟုတ်ကဲ့ _ SG JP TH ဆာဗာ ၃ ခုထဲက\n"
                "ဘယ်ဆာဗာလေး ဝယ်ချင်လဲခင်ဗျ။\n"
                "ခလုတ်လေးကိုနှိပ်ပြီး ရွေးပေးနော်။",
                        SERVER_KB, query)
            return
        state_mod.save(st)
        if customer.get("renew_tag"):
            await _begin_payment(update, context, st, user, customer,
                                 query=query)
        else:
            await _ask_name(update, context, st, user, customer,
                            query=query)
    elif data == "name:use":
        customer["key_name"] = clean_tag_name(
            customer.get("name") or "Customer", user.id)
        customer.pop("expecting", None)
        state_mod.save(st)
        await _begin_payment(update, context, st, user, customer,
                             query=query)
    elif data.startswith("chg:key:"):
        tag = data.split(":", 2)[2]
        key = next((k for k in _owned_keys(st, user.id)
                    if k["tag"] == tag), None)
        if not key:
            await query.edit_message_text(
                "အဲ့ကီးလေး မတွေ့ဘူးဗျ — /change ကနေ ပြန်စပေးပါနော်။",
                reply_markup=MAIN_MENU)
            return
        await _ask_change_server(update, context, st, user, key)
    elif data.startswith("chg:srv:"):
        server = data.split(":")[2]
        await _do_change(update, context, st, user, customer, server)
    elif data == "chg:cancel":
        customer.pop("change", None)
        state_mod.save(st)
        await query.edit_message_text("ဟုတ်ကဲ့ဗျ၊ ပယ်ဖျက်လိုက်ပါပြီနော် 😊",
                                      reply_markup=MAIN_MENU)
    elif data == "bc:yes":
        if not _is_owner(user.id):
            return
        pending = st.get("broadcast_pending", {}).pop(str(user.id), None)
        state_mod.save(st)
        if not pending:
            await query.edit_message_text("ပို့စရာ စာ မရှိတော့ပါ။")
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
            f"✅ ပို့ပြီးပါပြီ — {sent} ယောက် ပို့ရပြီး၊ "
            f"{failed} ယောက် ပို့မရပါ။")
    elif data == "bc:no":
        if not _is_owner(user.id):
            return
        st.get("broadcast_pending", {}).pop(str(user.id), None)
        state_mod.save(st)
        await query.edit_message_text("ဟုတ်ကဲ့ဗျ၊ ပယ်ဖျက်လိုက်ပါပြီနော် 😊")

# ---------------------------------------------------------------- text / photo
# Plain-truth line for a slip that has waited too long (pending_job
# self-clear): the owner is checking it personally.
HONEST_CHECKING_LINE = (
    "⏳ Slip လေးကို Admin ကိုယ်တိုင် စစ်ဆေးနေပါတယ်ဗျ။ "
    "အတည်ပြုပြီးတာနဲ့ Key လေး ချက်ချင်း ပို့ပေးပါ့မယ်နော် — ခဏလေး စောင့်ပေးပါဗျ 🙏")


async def on_text(update, context):
    """Bot-style text handling (v1.3.0): NO free-text conversation.
    Text is only accepted inside a structured step — the key-name
    step and the support-message step. Anything else gets ONE
    short bot message + the menu (or the current step's prompt)."""
    st = context.bot_data["state"]
    user = update.effective_user
    message = update.effective_message
    text = (message.text or "").strip()
    customer = _customer(st, user)
    await _react(message)
    expecting = customer.get("expecting")
    if expecting == "key_name":
        bare = norm(text).strip()
        if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{1,14}", bare):
            customer["key_name"] = clean_tag_name(bare)
            customer.pop("expecting", None)
            state_mod.save(st)
            await _begin_payment(update, context, st, user, customer)
        else:
            await _send(update, context,
                        "Key နာမည်လေးကို English လို ရိုက်ပို့ပေးပါဗျ 🙏 "
                        "(ဥပမာ — AungAung)",
                        reply_markup=NAME_KB)
            state_mod.save(st)
        return
    if expecting == "support":
        customer.pop("expecting", None)
        state_mod.save(st)
        try:
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=f"📩 Support — {_owner_who(customer, user.id)}\n"
                     f"{text[:1000]}")
        except Exception as exc:  # noqa: BLE001
            log.warning("support forward failed: %s", exc)
        await _send(update, context,
                    "✅ Admin ထံ စာလေး ပို့ပေးလိုက်ပါပြီဗျ။ ပြန်ဆက်သွယ်ပေးပါ့မယ်နော် 🙏",
                    reply_markup=MAIN_MENU)
        return
    # A verified slip is held, waiting only for the server choice:
    # show the server buttons again (never chat about it).
    if customer.get("verified_slip"):
        await _send(update, context,
                    "✅ Slip လေး အတည်ပြုပြီးပါပြီဗျ။ ဘယ် Server လေး ယူမလဲ ရွေးပေးပါနော် 👇",
                    reply_markup=SERVER_KB)
        state_mod.save(st)
        return
    if customer.get("checking_slip") or customer.get("pending_owner"):
        await _send(update, context,
                    "⏳ Slip လေး စစ်ဆေးနေတုန်းပါဗျ — ခဏလေး စောင့်ပေးပါနော် 🙏",
                    reply_markup=MAIN_MENU)
        state_mod.save(st)
        return
    if customer.get("awaiting_slip"):
        await _send(update, context,
                    "ငွေလွှဲပြီးရင် Slip ပုံလေး ပို့ပေးပါနော် 🙏",
                    reply_markup=PAYMENT_KB)
        state_mod.save(st)
        return
    if expecting == "server":
        await _send(update, context, "ဘယ် Server လေး ယူမလဲဗျ — ရွေးပေးပါနော် 👇",
                    reply_markup=SERVER_KB)
        state_mod.save(st)
        return
    if expecting == "months":
        await _send(update, context, "ဘယ်နှစ်လ ယူမလဲဗျ — သက်တမ်းလေး ရွေးပေးပါနော် 👇",
                    reply_markup=MONTHS_KB)
        state_mod.save(st)
        return
    # Commands-only (2026-12-19 02:50): any other message — a
    # question, chat, anything — just gets the Commands/Menu
    # back. Silent phrase log only; no Q&A, no forwarding.
    log_unknown_phrase(text, os.path.dirname(state_mod.STATE_PATH))
    await _send(update, context, FREE_TEXT_LINE, reply_markup=MAIN_MENU)
    state_mod.save(st)


async def _status_edit(context, chat_id, status_msg, text,
                       reply_markup=None):
    """Edit the slip status message to its result; fall back to a
    fresh message if the edit fails (deleted / too old)."""
    if status_msg is not None:
        try:
            await context.bot.edit_message_text(
                chat_id=chat_id, message_id=status_msg.message_id,
                text=text, reply_markup=reply_markup)
            return
        except Exception:
            pass
    await context.bot.send_message(chat_id=chat_id, text=text,
                                   reply_markup=reply_markup)


async def on_photo(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    message = update.effective_message
    customer = _customer(st, user)
    await _react(message)
    # v1.3.0: status message the moment a photo arrives; it is
    # edited to the result (✅ / ❌ / ⏳) when checking finishes.
    # A non-slip photo edits it to "send a slip photo" — no
    # pending entry is created for those (gate below unchanged).
    try:
        status_msg = await context.bot.send_message(
            chat_id=update.effective_chat.id, text=SLIP_CHECKING_LINE)
    except Exception:
        status_msg = None

    async def _reject(*args, **kwargs):
        result = await _fraud_reject(*args, **kwargs)
        await _status_edit(
            context, update.effective_chat.id, status_msg,
            "❌ Slip လေး အတည်မပြုနိုင်သေးဘူးဗျ။ အကြောင်းရင်းလေးကို အောက်မှာ "
            "ကြည့်ပေးပါနော် — Slip အသစ်လေး ပို့ပေးပါဗျ 🙏",
            reply_markup=PAYMENT_KB)
        return result

    caption = message.caption or ""
    months = detect_months(caption) or customer.get("months")
    if months not in PLANS:
        # e.g. "4 လ" captioned on WWW (no 4-month tier) — the
        # slip amount decides, never a plan that does not exist.
        months = None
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
        await _status_edit(context, update.effective_chat.id,
                           status_msg,
                           "❌ ပုံလေး ဖတ်မရဘူးဖြစ်နေပါတယ်ဗျ 🙏 Slip ပုံလေး ပြန်ပို့ပေးပါနော်။",
                           reply_markup=PAYMENT_KB)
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
        await _status_edit(context, update.effective_chat.id,
                           status_msg,
                           "Screenshot လေး လက်ခံရရှိပါပြီဗျ 😊\n\n"
                           "Server ပြောင်းချင်ရင် /change လေး သုံးပေးပါနော်။ "
                           "Admin နဲ့ ပြောချင်ရင် /help ကနေ ဆက်သွယ်နိုင်ပါတယ်ဗျ။",
                           reply_markup=MAIN_MENU)
        state_mod.save(st)
        return
    if kind == "screenshot":
        # An Outline-app screenshot, not a slip — troubleshoot.
        customer["awaiting_slip"] = bool(months and server)
        await _status_edit(context, update.effective_chat.id,
                           status_msg,
                           "❌ ဒါက Slip ပုံလေး မဟုတ်ဘူးဗျ 😊 "
                           "ငွေလွှဲပြေစာ (Slip) ပုံလေး ပို့ပေးပါနော် 🙏",
                           reply_markup=PAYMENT_KB)
        state_mod.save(st)
        return
    # Slip-evidence gate (v1.2, user 2026-12-03 04:41): a Telegram
    # chat screenshot or random photo is NOT a slip — no QR, no
    # amount, no recipient, no KBZPay/Wave markers. One short line,
    # and NO checking state, NO "slip received", NO /pending entry.
    # The "slip received, checking" message only ever fires for a
    # photo that actually looks like a slip.
    if not looks_like_slip(ocr):
        await _status_edit(context, update.effective_chat.id,
                           status_msg,
                           "❌ ဒါက Slip ပုံလေး မဟုတ်ဘူးဗျ 😊 "
                           "ငွေလွှဲပြေစာ (Slip) ပုံလေး ပို့ပေးပါနော် 🙏",
                           reply_markup=PAYMENT_KB)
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
        await _reject(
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
        await _reject(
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
        await _reject(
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
        await _reject(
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
        await _reject(
            update, context, st, user, customer, ocr, path,
            "fraud_date_mismatch", "QR DATE MISMATCH",
            "QR ရက်စွဲနဲ့ ပုံပေါ်က ရက်စွဲ မကိုက်ဘူးဗျ — "
            "slip အသစ်လေး ပို့ပေးပါဗျ 🙏")
        return
    # (5a) AYApay slip (WWW only, v1.5.0): no QR cross-check
    # exists for AYApay, so it is NEVER auto-issued — however
    # clean amount/recipient/txn read. It goes to /pending with
    # the reason stated; the admin's vision + /ok decides (the
    # fraud choke point still runs on that /ok). Fraud gates
    # (1)-(5) above already rejected reused/expired/mismatched
    # slips definitively.
    if ocr.get("aya"):
        await _status_edit(context, update.effective_chat.id,
                           status_msg,
                           "⏳ Slip လေး လက်ခံရရှိပါပြီဗျ။ AYApay slip "
                           "လေးမို့ Admin ကိုယ်တိုင် စစ်ဆေးနေပါတယ်နော် — "
                           "အတည်ပြုပြီးတာနဲ့ Key လေး ချက်ချင်း "
                           "ပို့ပေးပါ့မယ်ဗျ၊ ခဏလေး စောင့်ပေးပါနော် 🙏",
                           reply_markup=MAIN_MENU)
        pid = await _escalate(
            update, context, st, user, customer,
            "AYAPAY SLIP — manual verify only (no QR cross-check; "
            "amount/recipient/txn as read in caption) — /ok after "
            "vision check, /no if unsure",
            slip_ocr=ocr, photo_path=path)
        await _alert_owner(context, st, user.id, customer, "pending",
                           f"slip #{pid} AYApay — Admin ကိုယ်တိုင် "
                           f"စစ်ပေးပါဗျ",
                           f"ဝယ်သူ စောင့်နေပါတယ် — /ok {pid} SG 3 နဲ့ "
                           f"ထုတ်ပေးလို့ရသလို၊ /no {pid} နဲ့ "
                           f"မထုတ်ဘူးလို့လည်း ပြောလို့ရပါဗျ")
        state_mod.save(st)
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
            extra = " လက်ရှိ Key ကို ဆက်သုံးနိုင်ပါတယ်။"
        await _status_edit(context, update.effective_chat.id,
                           status_msg,
                           "❌ ဒီ Slip လေးက Key ဖိုး လွှဲထားတဲ့ Slip "
                           f"မဟုတ်ဘူးဗျ — မှားပို့မိတာနေမယ်နော် 🙏 "
                           f"Slip အမှန်လေး ပြန်ပို့ပေးပါဗျ။{extra}",
                           reply_markup=PAYMENT_KB)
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
            await _status_edit(context, update.effective_chat.id,
                               status_msg,
                               "⏳ Slip လေး လက်ခံရရှိပါပြီဗျ။ Key ၂ ခုစာ "
                               "ဖြစ်နေလို့ Admin ကိုယ်တိုင် "
                               "စစ်ဆေးနေပါတယ်နော် — ခဏလေး စောင့်ပေးပါဗျ 🙏",
                               reply_markup=MAIN_MENU)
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
        await _status_edit(context, update.effective_chat.id,
                           status_msg,
                           "⏳ Slip လေး လက်ခံရရှိပါပြီဗျ။ Admin ကိုယ်တိုင် "
                           "စစ်ဆေးနေပါတယ်နော် — အတည်ပြုပြီးတာနဲ့ Key လေး "
                           "ချက်ချင်း ပို့ပေးပါ့မယ်ဗျ၊ ခဏလေး စောင့်ပေးပါနော် 🙏",
                           reply_markup=MAIN_MENU)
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
            await _status_edit(context, update.effective_chat.id,
                               status_msg,
                               "✅ Slip လေး အတည်ပြုပြီးပါပြီဗျ။ Server လေး "
                               "update လုပ်နေတုန်းမို့ ခဏလေး စောင့်ပေးပါနော် 🙏",
                               reply_markup=MAIN_MENU)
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
        ok, note = await _issue_flow(update, context, st, user,
                                     customer, m, s, slip_ocr=ocr)
        if ok:
            await _status_edit(context, update.effective_chat.id,
                               status_msg,
                               "✅ Slip လေး အတည်ပြုပြီးပါပြီဗျ။ "
                               "Key လေး ပို့ပေးလိုက်ပါပြီနော် 🙏",
                               reply_markup=MAIN_MENU)
        elif note == "issue_failed":
            await _status_edit(context, update.effective_chat.id,
                               status_msg,
                               "⏳ Slip လေး အတည်ပြုပြီးပါပြီဗျ။ Key ထုတ်တဲ့နေရာမှာ "
                               "အဆင်မပြေဖြစ်နေလို့ Admin ကို "
                               "အကြောင်းကြားထားပါတယ်နော် — ခဏလေး စောင့်ပေးပါဗျ 🙏",
                               reply_markup=MAIN_MENU)
        else:
            await _status_edit(context, update.effective_chat.id,
                               status_msg,
                               "❌ Slip လေး အတည်မပြုနိုင်သေးဘူးဗျ။ အကြောင်းရင်းလေးကို "
                               "အောက်မှာ ကြည့်ပေးပါနော် — Slip အသစ်လေး ပို့ပေးပါဗျ 🙏",
                               reply_markup=PAYMENT_KB)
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
        if action == "ask_months":
            customer["expecting"] = "months"
            await _status_edit(context, update.effective_chat.id,
                               status_msg,
                               "✅ Slip လေး အတည်ပြုပြီးပါပြီဗျ။ "
                               "ဘယ်နှစ်လ ယူမလဲ ရွေးပေးပါနော် 👇",
                               reply_markup=MONTHS_KB)
        else:
            customer["expecting"] = "server"
            await _status_edit(context, update.effective_chat.id,
                               status_msg,
                               "✅ Slip လေး အတည်ပြုပြီးပါပြီဗျ။ "
                               "ဘယ် Server လေး ယူမလဲ ရွေးပေးပါနော် 👇",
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
                None)
        except Exception:
            status = None
        if status:
            _exp, _total, used = status
            e.setdefault("usage_log", []).append(
                {"at_ms": now_ms, "used": used})
            if used > 50 * GB and now_ms - e["issued_ms"] > 24 * 3600 * 1000:
                try:
                    await asyncio.to_thread(
                        panels.set_enabled, e["server"], e["key_tag"],
                        False)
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
                    None)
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
            await context.bot.send_message(chat_id=ADMIN_ID, text=nag)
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
    ups = await asyncio.to_thread(panels.check_servers, None)
    now_ms = int(now_mm().timestamp() * 1000)
    changed = False
    for server, up in ups.items():
        label = PANELS[server]["label"]
        was = st.get("server_down", {}).get(server)
        if not up:
            if not was:
                st.setdefault("server_down", {})[server] = {
                    "since_ms": now_ms, "last_alert_ms": now_ms}
                changed = True
                try:
                    await context.bot.send_message(
                        chat_id=ADMIN_ID,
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
                        chat_id=ADMIN_ID,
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
                        chat_id=ADMIN_ID,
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
                         f"သက်တမ်းတိုးချင်ရင် /renew လေး နှိပ်ပေးပါနော် 🙏")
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
                         f"သက်တမ်းတိုးချင်ရင် /renew လေး နှိပ်ပေးပါနော် 🙏")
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
        await context.bot.send_message(chat_id=ADMIN_ID,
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
    app.add_handler(CommandHandler("menu", cmd_menu))
    app.add_handler(CommandHandler("buy", cmd_buy))
    app.add_handler(CommandHandler("renew", cmd_renew))
    app.add_handler(CommandHandler("trial", cmd_trial))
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
