#!/usr/bin/env python3
"""v1.5.0 WWW reseller instance tests.

Instance config is chosen at import time from INSTANCE env, so
each scenario runs in a subprocess with its own env (the same way
the www systemd unit will run) and asserts inside that process.
No network, no live keys, no customer messages: handlers run
against fakes, panels.issue_key is mocked.
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DRIVER = r'''
import asyncio, os, sys
sys.path.insert(0, os.getcwd())
scenario = sys.argv[1]
from bot import config, handlers, panels, sales_core as core
from bot import state as state_mod

def check(name, cond):
    if not cond:
        raise AssertionError("CHECK FAILED: " + name)
    print("ok -", name)

class FakeMessage:
    def __init__(self, text=None, photo=None, message_id=1):
        self.text, self.photo, self.message_id = text, photo or [], message_id
        self.caption = ""
    async def set_reaction(self, *a, **k):
        return None

class FakePhoto:
    async def get_file(self):
        class F:
            async def download_to_drive(self, path):
                with open(path, "wb") as fh:
                    fh.write(b"fake-jpeg")
        return F()

class FakeBot:
    def __init__(self):
        self.sent, self.photos, self.edited, self.pinned = [], [], [], []
    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return FakeMessage(text=text, message_id=len(self.sent))
    async def send_photo(self, chat_id, photo, caption=None, **kw):
        self.photos.append((chat_id, caption))
        return FakeMessage(message_id=len(self.photos))
    async def edit_message_text(self, chat_id, message_id, text, **kw):
        self.edited.append((chat_id, text))
        return FakeMessage(text=text, message_id=message_id)
    async def pin_chat_message(self, chat_id, message_id, **kw):
        self.pinned.append((chat_id, message_id))

class FakeUser:
    def __init__(self, uid=999001, first_name="Tester", username=None):
        self.id, self.first_name, self.username = uid, first_name, username

class FakeUpdate:
    def __init__(self, user, message):
        self.effective_user = user
        self.effective_message = message
        self.effective_chat = type("C", (), {"id": user.id})()

class FakeContext:
    def __init__(self, bot, st):
        self.bot, self.bot_data = bot, {"state": st}

def fresh_ctx():
    st = state_mod.load()
    bot = FakeBot()
    return st, bot, FakeContext(bot, st), FakeUser()

if scenario == "www":
    check("instance www", config.INSTANCE == "www" and config.IS_WWW)
    check("version", config.VERSION == "1.5.0")
    check("plans", config.PLANS == {
        1: (250 * config.GB, 5000), 2: (500 * config.GB, 9500),
        3: (750 * config.GB, 13500), 6: (1500 * config.GB, 25000)})
    check("amounts", config.AMOUNT_TO_MONTHS == {
        5000: 1, 9500: 2, 13500: 3, 25000: 6})
    check("servers", config.PANEL_SERVER_IDS == {
        "SG": 85, "TH": 68, "JP": 87})
    check("server kinds marzban", all(
        config.PANELS[s]["kind"] == "marzban" for s in config.PANELS))
    check("admin/owner ids", config.ADMIN_ID == 8666315741
          and config.OWNER_ID == 5405888258)
    check("owner username", config.OWNER_USERNAME == "www461")
    check("is_owner both", handlers._is_owner(8666315741)
          and handlers._is_owner(5405888258)
          and not handlers._is_owner(999001))
    pay = handlers._payment_text()
    check("payment text", pay == (
        "💳 KPay — 09696448339 (U Chan Hlaing Soe)\n"
        "💳 Wave — 09696448339 (Chan Hlaing Soe)\n"
        "💳 AYApay — 09458065036 (Su Sandi Aung)"))
    check("payment details note", '"Payment"' in core.PAYMENT_DETAILS
          and "09458065036" in core.PAYMENT_DETAILS)
    # Branding: no KHP in customer-facing texts.
    st, bot, ctx, user = fresh_ctx()
    cust = handlers._customer(st, user)
    cust.update({"months": 1, "server": "SG"})
    asyncio.run(handlers._begin_payment(
        FakeUpdate(user, FakeMessage()), ctx, st, user, cust))
    asyncio.run(handlers._show_help(
        FakeUpdate(user, FakeMessage()), ctx))
    texts = [handlers.MENU_TEXT, handlers._price_text(), pay,
             handlers.TRIAL_HEAD, handlers.TRIAL_CLOSING,
             core.PAYMENT_DETAILS, core.GREETING_INTRO,
             core.price_short(), core.payment_methods_reply("x"),
             core.trial_returner_message("x")]
    texts += [t for _c, t in bot.sent]
    for intent in ("whoami", "ai_question", "what_is_vpn",
                   "scammer_ask", "mytel_ask", "how_to_buy",
                   "gb_question", "key_longevity", "unlimited"):
        _a, replies, _p = core.decide({}, {intent}, None, None,
                                      None, {})
        texts += replies
    for t in texts:
        check("no KHP in %r" % t[:40], "KHP" not in t
              and "khp" not in t.lower().replace(
                  "ssh_and_injectors", ""))
    check("menu branding", "WWW Outline VPN BOT" in handlers.MENU_TEXT)
    check("brand", config.BRAND == "WWW - Outline VPN")
    check("help admin", any("Admin: @www461" in t
                            for _c, t in bot.sent))
    check("begin payment aya+note", any(
        "AYApay — 09458065036" in t and '"Payment"' in t
        for _c, t in bot.sent))
    check("price text tiers", "250GB" in handlers._price_text()
          and "1500GB" in handlers._price_text()
          and "400GB" not in handlers._price_text())
    kb = handlers.MONTHS_KB.inline_keyboard
    datas = [b.callback_data for row in kb for b in row]
    check("months kb", datas[:4] == ["buy:m:1", "buy:m:2",
                                     "buy:m:3", "buy:m:6"])
    # Trial gate closed without env links — never KHP links.
    check("trial links empty", config.TRIAL_LINKS == {
        "SG": "", "JP": "", "TH": ""})
    check("trial gate closed", not handlers._trial_links_current())
    # Recipient parsing per method.
    r = core._parse_ocr_text("5,000.00 Ks U Chan Hlaing Soe")
    check("kpay recipient", r["recipient"] == "U Chan Hlaing Soe"
          and not r["aya"] and r["amount_ks"] == 5000)
    r = core._parse_ocr_text("9,500 Ks Chan Hlaing Soe")
    check("wave recipient", r["recipient"] == "Chan Hlaing Soe"
          and not r["aya"])
    r = core._parse_ocr_text("AYApay 13,500 Ks Su Sandi Aung")
    check("aya recipient", r["recipient"] == "Su Sandi Aung"
          and r["aya"])
    r = core._parse_ocr_text("AYApay successful 5,000 Ks")
    check("aya brand only", r["aya"] and r["recipient"] is None)
    r = core._parse_ocr_text("10,000 Ks U Aung Hein Soe")
    check("khp payee not www recipient", r["recipient"] is None)
    check("wave txn complete", core.slip_txn_sets(
        {"recipient": "Chan Hlaing Soe", "raw_text": "9876543210",
         "qr_text": None})[0] == {"9876543210"})
    check("aya looks like slip", core.looks_like_slip(
        {"raw_text": "AYApay receipt", "amount_ks": None,
         "recipient": None, "qr_text": None}))

elif scenario == "www_trial":
    check("trial links from env", config.TRIAL_LINKS["SG"].startswith(
        "ss://") and "www-trial" in config.TRIAL_LINKS["SG"])
    check("trial gate open", handlers._trial_links_current())
    check("no khp trial host", all(
        "khp" not in v for v in config.TRIAL_LINKS.values()))

elif scenario == "www_aya_photo":
    core.USED_TXNS_PATH = os.path.join(
        os.path.dirname(state_mod.STATE_PATH), "used_txns.json")
    st, bot, ctx, user = fresh_ctx()
    handlers.ocr_slip = lambda path: {
        "amount_ks": 5000, "date": "19/12/2026",
        "recipient": "Su Sandi Aung", "aya": True,
        "confident": True, "qr_text": None, "qr_check": "none",
        "qr_expired": False, "qr_date_mismatch": False,
        "raw_text": "AYApay 5,000 Ks Su Sandi Aung 9876543210",
        "txns": ["9876543210"], "txn_complete": "9876543210",
        "diag_line": ""}
    msg = FakeMessage(photo=[FakePhoto()], message_id=42)
    msg.caption = "SG"
    asyncio.run(handlers.on_photo(FakeUpdate(user, msg), ctx))
    check("aya pending, not issued",
          len(st["pending_slips"]) == 1 and not st["issued_keys"])
    check("aya pending reason",
          "AYAPAY" in st["pending_slips"][0]["reason"])
    check("aya alert to admin", bot.photos
          and bot.photos[0][0] == 8666315741
          and any(c == 8666315741 for c, _t in bot.sent))
    check("aya nothing to super-owner",
          all(c != 5405888258 for c, _t in bot.sent)
          and all(c != 5405888258 for c, _t in bot.photos))
    check("aya customer told admin checking", any(
        "AYApay" in t for _c, t in bot.edited))

elif scenario == "www_kpay_photo":
    core.USED_TXNS_PATH = os.path.join(
        os.path.dirname(state_mod.STATE_PATH), "used_txns.json")
    st, bot, ctx, user = fresh_ctx()
    def fake_issue(plan, pw=None, dry_run=False):
        plan["named"] = "18_1_2027"
        plan["xui_expiry_ms"] = 1893456000000
        return True, "ss://fake@www.example:1081#x", None
    handlers.panels.issue_key = fake_issue
    handlers.ocr_slip = lambda path: {
        "amount_ks": 5000, "date": "19/12/2026",
        "recipient": "U Chan Hlaing Soe", "aya": False,
        "confident": True, "qr_text": None, "qr_check": "none",
        "qr_expired": False, "qr_date_mismatch": False,
        "raw_text": "KBZPay 5,000 Ks U Chan Hlaing Soe "
                    "01009998887776665554",
        "txns": ["01009998887776665554"],
        "txn_complete": "01009998887776665554", "diag_line": ""}
    msg = FakeMessage(photo=[FakePhoto()], message_id=43)
    msg.caption = "SG"
    asyncio.run(handlers.on_photo(FakeUpdate(user, msg), ctx))
    check("kpay auto-issued", len(st["issued_keys"]) == 1
          and not st["pending_slips"])
    k = st["issued_keys"][0]
    check("kpay record", k["pay"] == "KPay" and k["amount_ks"] == 5000
          and k["months"] == 1 and k["gb"] == 250
          and k["server"] == "SG")
    check("kpay daily bucket",
          list(st["daily"].values())[0]["kpay"] == 5000)

elif scenario == "khp":
    check("instance khp", config.INSTANCE == "khp"
          and not config.IS_WWW)
    check("plans khp", sorted(config.PLANS) == [1, 2, 3, 4, 5, 6]
          and config.PLANS[1] == (400 * config.GB, 4000)
          and config.PLANS[6] == (3000 * config.GB, 18000))
    check("servers khp", config.PANEL_SERVER_IDS == {
        "SG": 3, "TH": 70, "JP": 9})
    check("admin is owner", config.ADMIN_ID == config.OWNER_ID
          == 5405888258 and config.OWNER_USERNAME == "KHP25")
    check("payment khp", handlers._payment_text() == (
        "💳 KPay — 09763423467 (U Aung Hein Soe)\n"
        "💳 Wave — 09668560403 (Than Zaw Oo)"))
    check("menu khp", handlers.MENU_TEXT.startswith("🤖 KHP - 25 BOT"))
    check("trial khp links", all(
        v.startswith("ss://") for v in config.TRIAL_LINKS.values()))
    r = core._parse_ocr_text("AYApay 5,000 Ks Su Sandi Aung")
    check("aya not a khp recipient", r["recipient"] is None
          and not r["aya"])
    r = core._parse_ocr_text("10,000 Ks U Aung Hein Soe")
    check("khp recipient", r["recipient"] == "U Aung Hein Soe")

elif scenario == "token_file":
    check("bot token from file", config.BOT_TOKEN == "file-token-123")

elif scenario == "token_env_wins":
    check("bot token env wins", config.BOT_TOKEN == "env-token-456")

elif scenario == "token_file_missing":
    check("bot token empty", config.BOT_TOKEN == "")

elif scenario == "panel_token_scoped":
    check("scoped token", panels._token() == "www-scoped-secret")

elif scenario == "panel_token_admin":
    check("admin token", panels._token() == "admin-secret")

elif scenario == "panel_token_no_fallback":
    try:
        panels._token()
    except panels.PanelApiError as exc:
        check("no admin fallback", "api_token:www93" in str(exc))
    else:
        raise AssertionError("scoped token missing but no error")

elif scenario == "panel_token_env_wins":
    check("panel env token wins", panels._token() == "env-panel-token")

else:
    raise SystemExit("unknown scenario " + scenario)
print("SCENARIO OK", scenario)
'''


class WwwInstanceTest(unittest.TestCase):
    def run_scenario(self, scenario, env_extra=None):
        tmp = tempfile.mkdtemp()
        env = dict(os.environ)
        # Neutralise anything the outer shell / .env might carry.
        for k in ("INSTANCE", "BOT_TOKEN", "BOT_TOKEN_FILE",
                  "ADMIN_ID", "OWNER_ID", "OWNER_USERNAME",
                  "PANEL_TOKEN_USERNAME", "PANEL_API_TOKEN",
                  "PANEL_DB_PATH", "TRIAL_LINK_SG", "TRIAL_LINK_TH",
                  "TRIAL_LINK_JP"):
            env[k] = ""
        env["STATE_PATH"] = os.path.join(tmp, "state.json")
        env["DATA_DIR"] = tmp
        env["LOG_PATH"] = os.path.join(tmp, "bot.log")
        env.update(env_extra or {})
        r = subprocess.run(
            [sys.executable, "-c", DRIVER, scenario],
            cwd=REPO, env=env, capture_output=True, text=True,
            timeout=120)
        self.assertEqual(
            r.returncode, 0,
            f"scenario {scenario} failed:\n{r.stdout}\n{r.stderr}")
        self.assertIn("SCENARIO OK", r.stdout)
        return r.stdout

    def www_env(self, **kw):
        env = {"INSTANCE": "www", "ADMIN_ID": "8666315741",
               "OWNER_ID": "5405888258", "OWNER_USERNAME": "www461",
               "PANEL_TOKEN_USERNAME": "www93"}
        env.update(kw)
        return env

    def test_www_config_texts_recipients(self):
        self.run_scenario("www", self.www_env())

    def test_www_trial_links_env(self):
        self.run_scenario("www_trial", self.www_env(
            TRIAL_LINK_SG="ss://x@www-trial-sg.example:1081#t",
            TRIAL_LINK_TH="ss://x@www-trial-th.example:1081#t",
            TRIAL_LINK_JP="ss://x@www-trial-jp.example:1081#t"))

    def test_www_aya_slip_goes_pending(self):
        self.run_scenario("www_aya_photo", self.www_env())

    def test_www_kpay_slip_auto_issues(self):
        self.run_scenario("www_kpay_photo", self.www_env())

    def test_khp_default_unchanged(self):
        self.run_scenario("khp")

    def test_bot_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "bot-token")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("file-token-123\n")
            self.run_scenario("token_file", self.www_env(
                BOT_TOKEN_FILE=path))
            self.run_scenario("token_env_wins", self.www_env(
                BOT_TOKEN_FILE=path, BOT_TOKEN="env-token-456"))
            self.run_scenario("token_file_missing", self.www_env(
                BOT_TOKEN_FILE=os.path.join(tmp, "nope")))

    def _panel_db(self, tmp, rows):
        path = os.path.join(tmp, "khp_panel.db")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.executemany("INSERT INTO meta VALUES (?, ?)", rows)
        db.commit()
        db.close()
        return path

    def test_panel_scoped_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._panel_db(tmp, [
                ("api_token", "admin-secret"),
                ("api_token:www93", "www-scoped-secret")])
            self.run_scenario("panel_token_scoped", self.www_env(
                PANEL_DB_PATH=db))
            self.run_scenario("panel_token_env_wins", self.www_env(
                PANEL_DB_PATH=db, PANEL_API_TOKEN="env-panel-token"))
            # KHP default: admin token, as before.
            self.run_scenario("panel_token_admin",
                              {"PANEL_DB_PATH": db})
            # Scoped user set but row missing: hard error, NEVER
            # the admin token.
            os.makedirs(tmp + "2", exist_ok=True)
            db2 = self._panel_db(tmp + "2", [
                ("api_token", "admin-secret")])
            self.run_scenario("panel_token_no_fallback",
                              self.www_env(PANEL_DB_PATH=db2))


if __name__ == "__main__":
    unittest.main()
