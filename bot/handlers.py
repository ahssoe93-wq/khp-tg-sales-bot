"""Telegram handlers for the KHP sales bot (python-telegram-bot v21).

Flows: buy (slip -> verify -> issue), key change / swap (ownership
checked), credit (reminders + day-3 delete), troubleshooting,
trial keys, "My keys", expiry reminders, owner tools
(/sales /pending /ok /no /credit /swaps /serverfixed /broadcast).

Rules mirrored from the sales loop:
- Send ONLY the key link, then a thank-you. Pin the key message.
- React ❤️ to customer messages. Never use 👍.
- Burmese, warm and polite, "ကျွန်တော်" never "ငါ".
- Times in Myanmar 12-hour (မနက်/နေ့လယ်/ညနေ/ည), never 24-hour.
- A down server is "being UPDATED" — never "down/broken" to customers.
- Never log full key links or passwords (tags only).
"""
import asyncio
import datetime
import logging
import os

from telegram import (InlineKeyboardButton, InlineKeyboardMarkup, Update)
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from . import panels, state as state_mod
from .config import (AMOUNT_TO_MONTHS, GB, OWNER_ID, PANEL_PASSWORD,
                     TRIAL_LINKS)
from .sales_core import (MM, classify, classify_photo, clean_tag_name,
                         decide, detect_months, detect_server, fmt_date_mm,
                         fmt_time_mm, myanmar_digits, now_mm, ocr_slip,
                         plan_key, record_used_txn, slip_txns, swap_thank_you,
                         thank_you, credit_thank_you, server_down_message,
                         server_fixed_message, used_txns)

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
           "SG 🇸🇬\n{sg}\n\n"
           "JP 🇯🇵\n{jp}\n\n"
           "TH 🇹🇭\n{th}\n\n"
           "စမ်းပြီးရင် ဘယ်ဆာဗာ ကောင်းလဲ ပြောပေးပါဗျ — "
           "ဝယ်ယူလိုရင် အောက်က ခလုတ်လေးတွေ နှိပ်လို့ရပါတယ်ဗျ 😊")


def _customer(st, user):
    rec = st["customers"].setdefault(str(user.id), {})
    rec.setdefault("name", user.first_name or "Customer")
    rec.setdefault("username", user.username)
    if not rec.get("form"):
        rec["form"] = KNOWN_FORMS.get(rec["name"])
    return rec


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


async def _send(update, context, text, reply_markup=None):
    text = _strip_head(text)
    await context.bot.send_message(chat_id=update.effective_chat.id,
                                   text=text, reply_markup=reply_markup)


# ---------------------------------------------------------------- buy flow
async def _issue_flow(update, context, st, user, customer, months, server,
                      slip_ocr=None, is_credit=False):
    """Create + test-connect + send a key. Returns True on success."""
    pw = PANEL_PASSWORD
    plan = plan_key(customer, months, server)
    if slip_ocr:
        if slip_ocr.get("date"):
            plan["slip_date"] = slip_ocr["date"]
        qr, oc = slip_txns(slip_ocr)
        if qr:
            plan["slip_txn"] = sorted(qr)[0]
        elif oc:
            plan["slip_txn"] = sorted(oc)[0]
    # One payment = one key: re-check the txn right before issuing.
    txn = plan.get("slip_txn")
    if txn and txn in used_txns(st):
        await _send(update, context,
                    "ဒီ slip လေးနဲ့ ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ — "
                    "စစ်ဆေးနေပါတယ်နော်၊ ခဏလေးစောင့်ပေးပါဗျ 🙏")
        await _escalate(update, context, st, user, customer,
                        f"DUPLICATE TXN at issue time: {txn}",
                        slip_ocr=slip_ocr)
        return False
    await _send(update, context,
                "ခဏလေးစောင့်ပေးနော်၊ ကီးလေးထုတ်ပေးနေပါပြီဗျ။")
    ok, link, err = await asyncio.to_thread(
        panels.issue_key, plan, pw, False)
    if not ok:
        log.warning("issue failed for %s: %s", plan["tag"], err)
        await _send(update, context,
                    "တောင်းပန်ပါတယ်ဗျ 🙏 ကီးလေး ထုတ်ပေးလို့ အဆင်မပြေဖြစ်နေပါတယ် — "
                    "စစ်ဆေးပြီး ပြန်ပို့ပေးပါ့မယ်နော်၊ ခဏလေးစောင့်ပေးပါဗျ။")
        await _escalate(update, context, st, user, customer,
                        f"ISSUE FAILED {plan['tag']}: {err}",
                        slip_ocr=slip_ocr)
        return False
    key_msg = await context.bot.send_message(
        chat_id=update.effective_chat.id, text=link)
    try:
        await context.bot.pin_chat_message(
            chat_id=update.effective_chat.id, message_id=key_msg.message_id,
            disable_notification=True)
    except Exception:
        pass
    if is_credit:
        await _send(update, context, credit_thank_you(
            customer.get("form"), server, months, plan["named"],
            plan["price"]))
        _record_credit(st, user, customer, plan)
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
    return True


def _record_credit(st, user, customer, plan):
    q = st.setdefault("credit_queue", [])
    if any(e.get("key_tag") == plan["tag"] for e in q):
        return
    issued_ms = int(now_mm().timestamp() * 1000)
    issued_dt = now_mm()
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
        "msg_id": update.effective_message.message_id
        if update.effective_message else None,
        "photo_path": photo_path,
        "ocr": {k: v for k, v in (slip_ocr or {}).items()
                if k not in ("raw_text", "qr_text")},
        "queued_ms": int(now_mm().timestamp() * 1000),
        "reason": reason})
    state_mod.save(st)
    caption = (f"⚠️ Slip #{pid} — {customer.get('name', '')} "
               f"(id {user.id})\n{reason}")
    if slip_ocr:
        caption += (f"\namount={slip_ocr.get('amount_ks')} "
                    f"date={slip_ocr.get('date')} "
                    f"recipient={slip_ocr.get('recipient')} "
                    f"qr={slip_ocr.get('qr_check')}")
    caption += f"\n\n/ok {pid} SG 3 — ကီးထုတ်ပေးရန်\n/no {pid} — မထုတ်ပါ"
    try:
        if photo_path and os.path.exists(photo_path):
            await context.bot.send_photo(chat_id=OWNER_ID, photo=open(
                photo_path, "rb"), caption=caption)
        else:
            await context.bot.send_message(chat_id=OWNER_ID, text=caption)
    except Exception as exc:  # noqa: BLE001
        log.warning("escalate to owner failed: %s", exc)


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
    await _send(update, context,
                "ခဏလေးစောင့်ပေးနော်၊ ကီးလေး ချိန်းပေးနေပါပြီဗျ။")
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
    key_msg = await context.bot.send_message(
        chat_id=update.effective_chat.id, text=link)
    try:
        await context.bot.pin_chat_message(
            chat_id=update.effective_chat.id, message_id=key_msg.message_id,
            disable_notification=True)
    except Exception:
        pass
    await _send(update, context, swap_thank_you(
        customer.get("form"), target_server, named))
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
    state_mod.save(st)
    await _send(update, context, WELCOME.format(
        sg=TRIAL_LINKS["SG"], jp=TRIAL_LINKS["JP"], th=TRIAL_LINKS["TH"]),
        reply_markup=MAIN_MENU)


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


async def cmd_change(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    customer = _customer(st, user)
    await _start_change(update, context, st, user, customer)


def _owner_only(func):
    async def wrapper(update, context):
        if not _is_owner(update.effective_user.id):
            await _send(update, context, "ဒီ command က ပိုင်ရှင်အတွက်ပါဗျ 😊")
            return
        return await func(update, context)
    return wrapper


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
        lines.append(f"#{p['id']} — {p.get('name', '')} "
                     f"(id {p.get('user_id')})\n"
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
    customer = {"name": p.get("name", "Customer"),
                "form": _customer(st, type("U", (), {
                    "id": p["user_id"], "first_name": p.get("name", ""),
                    "username": None})).get("form")}
    fake_update = type("U", (), {
        "effective_chat": type("C", (), {"id": p["user_id"]})(),
        "effective_message": None})()
    ok = await _issue_flow(fake_update, context, st,
                           type("U", (), {"id": p["user_id"]})(),
                           customer, months, server,
                           slip_ocr=p.get("ocr"))
    if ok:
        st["pending_slips"] = [x for x in st["pending_slips"]
                               if x["id"] != pid]
        state_mod.save(st)
        await _send(update, context, f"✅ Slip #{pid} — ကီးထုတ်ပေးလိုက်ပြီဗျ။")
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
    st["pending_slips"] = [x for x in st["pending_slips"]
                           if x["id"] != pid]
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
async def on_callback(update, context):
    st = context.bot_data["state"]
    query = update.callback_query
    await query.answer()
    user = query.from_user
    customer = _customer(st, user)
    data = query.data or ""
    if data == "menu:buy":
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
        state_mod.save(st)
        await query.edit_message_text(
            f"{months} လ ယူမယ်နော် 😊\n\nဘယ်ဆာဗာလေး ယူမလဲနော် — "
            f"ရွေးပေးပါဗျ 👇", reply_markup=SERVER_KB)
    elif data.startswith("buy:s:"):
        server = data.split(":")[2]
        customer["server"] = server
        months = customer.get("months") or 1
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
        await query.edit_message_text(
            "ခဏလေးစောင့်ပေးနော်၊ ကီးလေး ချိန်းပေးနေပါပြီဗျ။")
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
async def on_text(update, context):
    st = context.bot_data["state"]
    user = update.effective_user
    message = update.effective_message
    text = message.text or ""
    customer = _customer(st, user)
    await _react(message)
    # Refusal: cancel unpaid credit keys (delete + no reminders).
    intents = classify(text)
    if "refusal" in intents:
        await _handle_refusal(update, context, st, user, customer)
        await _send(update, context,
                    "ဟုတ်ကဲ့ဗျ၊ ရပါတယ်နော်။\n\n"
                    "ကီးလေးတွေ ပိတ်ပေးလိုက်ပါပြီဗျ၊ "
                    "ငွေပေးစရာ မလိုတော့ပါဘူးနော်။\n\n"
                    "ကျေးဇူးတင်ပါတယ်ဗျ 🙏")
        return
    # Plain key-change request -> straight to the swap flow after the
    # ownership check (no troubleshooting first).
    if "change_key" in intents:
        await _start_change(update, context, st, user, customer)
        return
    months = detect_months(text) or customer.get("months")
    server = detect_server(text) or customer.get("server")
    if months:
        customer["months"] = months
    if server:
        customer["server"] = server
    ctx = {"has_key": _has_key(st, user.id),
           "trial_key": "trial" in intents or "TEST" in text.upper()}
    action, replies, plan_hint = decide(
        customer, intents, months, server, None, ctx)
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
    state_mod.save(st)


async def _handle_refusal(update, context, st, user, customer):
    """Refusal: delete unpaid credit keys, cancel the debt."""
    q = st.get("credit_queue", [])
    for e in [x for x in q if x.get("buyer_user_id") == user.id
              and not x.get("paid") and not x.get("deleted")]:
        await asyncio.to_thread(
            panels.delete_on_server, e["server"], e["key_tag"],
            PANEL_PASSWORD)
        e["deleted"] = True
        log.info("refusal: deleted credit key %s", e["key_tag"])
    state_mod.save(st)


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
    if kind == "screenshot":
        # An Outline-app screenshot, not a slip — troubleshoot.
        await _send(update, context,
                    "ဒါက app ရဲ့ screenshot လေးဖြစ်နေပါတယ်ဗျ 😊\n\n"
                    "slip (ငွေလွှဲပြေစာ) ပုံလေးကို ပို့ပေးပါဗျ 🙏")
        return
    # ---- Fraud checks (all four) ----
    qr, oc = slip_txns(ocr)
    all_txns = qr | oc
    reused = all_txns & used_txns(st)
    if reused:
        ocr["txn_reused"] = True
        ocr["confident"] = False
        await _send(update, context,
                    "slip လေး လက်ခံရရှိပါပြီဗျ၊ ကျေးဇူးတင်ပါတယ်ဗျ 🙏\n\n"
                    "စစ်ဆေးနေပါတယ်နော်၊ ခဏလေးစောင့်ပေးပါဗျ။")
        await _escalate(update, context, st, user, customer,
                        f"txn သုံးပြီးသား (အဟောင်း ပြန်ပို့?): "
                        f"{sorted(reused)}", slip_ocr=ocr, photo_path=path)
        return
    if ocr.get("qr_check") == "mismatch":
        ocr["confident"] = False
        await _send(update, context,
                    "slip လေး လက်ခံရရှိပါပြီ၊ ကျေးဇူးတင်ပါတယ်ဗျ 🙏\n\n"
                    "စစ်ဆေးနေပါတယ်နော်၊ ခဏလေးစောင့်ပေးပါဗျ။")
        await _escalate(update, context, st, user, customer,
                        "QR နံပါတ် မကိုက် — verify with vision",
                        slip_ocr=ocr, photo_path=path)
        return
    if ocr.get("qr_date_mismatch"):
        ocr["confident"] = False
        await _send(update, context,
                    "slip လေး လက်ခံရရှိပါပြီ၊ ကျေးဇူးတင်ပါတယ်ဗျ 🙏\n\n"
                    "စစ်ဆေးနေပါတယ်နော်၊ ခဏလေးစောင့်ပေးပါဗျ။")
        await _escalate(update, context, st, user, customer,
                        "QR ရက်စွဲ မကိုက် (ရက်စွဲ ပြောင်းထားတာ?) — "
                        "verify with vision",
                        slip_ocr=ocr, photo_path=path)
        return
    if not ocr.get("confident"):
        await _send(update, context,
                    "slip လေး လက်ခံရရှိပါပြီ၊ ကျေးဇူးတင်ပါတယ်ဗျ 🙏\n\n"
                    "စစ်ဆေးနေပါတယ်နော်၊ ခဏလေးစောင့်ပေးပါဗျ။")
        await _escalate(update, context, st, user, customer,
                        "OCR not confident — verify with vision",
                        slip_ocr=ocr, photo_path=path)
        return
    # Confident slip — decide (issue / ask server / ask months).
    months = months or (AMOUNT_TO_MONTHS.get(ocr.get("amount_ks"))
                        if ocr.get("amount_ks") in AMOUNT_TO_MONTHS
                        else None)
    ctx = {"has_key": _has_key(st, user.id), "trial_key": False}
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
            st.setdefault("server_down_notified", []).append({
                "user_id": user.id, "name": customer.get("name", ""),
                "server": s,
                "notified_ms": int(now_mm().timestamp() * 1000)})
            state_mod.save(st)
            return
        await _issue_flow(update, context, st, user, customer, m, s,
                          slip_ocr=ocr)
    else:
        for r in replies:
            await _send(update, context, r)
        if action == "ask_server":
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
                    log.info("credit cap: disabled %s (used %s)",
                             e["key_tag"], used)
                except Exception as exc:  # noqa: BLE001
                    log.warning("credit cap disable failed: %s", exc)
        if not e.get("reminded1") and now_ms >= e.get("day1_ms", 0):
            try:
                await context.bot.send_message(
                    chat_id=uid,
                    text=f"မင်္ဂလာပါဗျ 😊 {e['key_tag']} ကီးလေးအတွက် "
                         f"{e['amount_ks']:,} ကျပ်လေး လွှဲဖို့ "
                         f"သတိပေးပါရစေနော် 🙏")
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
                         f"သတိပေးပါရစေနော် 🙏")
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


# ---------------------------------------------------------------- error handling
async def on_error(update, context):
    log.exception("update failed: %s", context.error)
    if update and update.effective_chat:
        try:
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="တောင်းပန်ပါတယ်ဗျ 🙏 တစ်ခုခု အဆင်မပြေဖြစ်နေပါတယ် — "
                     "ခဏလေးစောင့်ပေးပါဗျ၊ စစ်ဆေးပေးနေပါတယ်နော်။")
        except Exception:
            pass


def build_app():
    from telegram.ext import ApplicationBuilder
    from .config import BOT_TOKEN
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.bot_data["state"] = state_mod.load()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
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
        jq.run_daily(expiry_job,
                     time=datetime.time(9, 0, tzinfo=MM))
    return app
