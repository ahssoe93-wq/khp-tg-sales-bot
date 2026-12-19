#!/usr/bin/env python3
"""Handler-level tests for the KHP sales bot (v1.1).

Replays the exact 2026-12-03 03:26-03:34 live test the user ran
himself on the VPS (@KHP_Sales_Bot) against fake Telegram objects —
no network, no panels (panels.issue_key is mocked).

Run from the repo root with the venv that has python-telegram-bot:
  ~/workspace/tools/telegram/venv/bin/python -m unittest discover -s tests -v
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import handlers, sales_core, state as state_mod  # noqa: E402
from bot.config import OWNER_ID, TRIAL_LINKS  # noqa: E402
from bot.sales_core import now_mm, ocr_slip  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SLIP = os.path.join(HERE, "test_slip_heinh_tet.jpg")
BARE_QR = os.path.join(HERE, "test_bare_qr.png")
FAKE_LINK = ("ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTp0ZXN0cGFzc3dvcmQ"
             "@khp-pre8s.hi-hi.giize.com:1081#SG-Test__3_1_2027")


def _no_gemini():
    """Tripwire (v1.2.12, Gemini removed): fail the test if ANY code
    tries an HTTP call to generativelanguage.googleapis.com. Other
    URLs (e.g. the Marzban panel API in panels.py) pass through to
    the real urlopen untouched. Use as `with _no_gemini():` wherever
    the old tests used `mock.patch("bot.handlers.ai_reply")`."""
    import urllib.request

    real_urlopen = urllib.request.urlopen

    def _guard(url, *args, **kwargs):
        target = getattr(url, "full_url", None) or str(url)
        if "generativelanguage.googleapis.com" in target:
            raise AssertionError(
                "Gemini API called after removal: " + target)
        return real_urlopen(url, *args, **kwargs)

    return mock.patch("urllib.request.urlopen", _guard)


class FakeMessage:
    def __init__(self, text=None, photo=None, message_id=1):
        self.text = text
        self.photo = photo or []
        self.message_id = message_id

    async def set_reaction(self, *args, **kwargs):
        return None


class FakePhoto:
    """A photo whose download copies a fixture file into place."""
    def __init__(self, src):
        self._src = src

    async def get_file(self):
        src = self._src
        return _FakeFile(src)


class _FakeFile:
    def __init__(self, src):
        self._src = src

    async def download_to_drive(self, path):
        shutil.copyfile(self._src, path)


class FakeBot:
    def __init__(self):
        self.sent = []      # (chat_id, text, kwargs)
        self.pinned = []    # (chat_id, message_id)
        self.photos = []    # (chat_id, caption)
        self.edited = []    # (chat_id, message_id, text, kwargs)

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return FakeMessage(text=text, message_id=len(self.sent))

    async def send_photo(self, chat_id, photo, caption=None, **kwargs):
        self.photos.append((chat_id, caption))
        return FakeMessage(message_id=len(self.photos))

    async def edit_message_text(self, chat_id, message_id, text, **kwargs):
        self.edited.append((chat_id, message_id, text, kwargs))
        return FakeMessage(text=text, message_id=message_id)

    async def pin_chat_message(self, chat_id, message_id, **kwargs):
        self.pinned.append((chat_id, message_id))


class FakeUser:
    def __init__(self, uid=999001, first_name="Tester", username=None):
        self.id = uid
        self.first_name = first_name
        self.username = username


class FakeChat:
    def __init__(self, uid):
        self.id = uid


class FakeUpdate:
    def __init__(self, user, message):
        self.effective_user = user
        self.effective_message = message
        self.effective_chat = FakeChat(user.id)


class FakeQuery:
    def __init__(self, user, data):
        self.from_user = user
        self.data = data
        self.edited = []    # (text, kwargs)

    async def answer(self):
        return None

    async def edit_message_text(self, text, **kwargs):
        self.edited.append((text, kwargs))


class FakeContext:
    def __init__(self, bot, state):
        self.bot = bot
        self.bot_data = {"state": state}


class FlowTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_state_path = state_mod.STATE_PATH
        state_mod.STATE_PATH = os.path.join(self.tmp, "state.json")
        # v1.2.9: point the durable used-txn record at a temp COPY
        # of the real file — issuing keys in tests must never write
        # fake txns into the shipped repo file.
        self._old_used_txns_path = sales_core.USED_TXNS_PATH
        self._used_txns_tmp = os.path.join(self.tmp, "used_txns.json")
        shutil.copyfile(sales_core.USED_TXNS_PATH, self._used_txns_tmp)
        sales_core.USED_TXNS_PATH = self._used_txns_tmp
        self.st = state_mod.load()
        self.bot = FakeBot()
        self.user = FakeUser()
        self.ctx = FakeContext(self.bot, self.st)

    def tearDown(self):
        sales_core.USED_TXNS_PATH = self._old_used_txns_path
        state_mod.STATE_PATH = self._old_state_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _update(self, text):
        return FakeUpdate(self.user, FakeMessage(text=text))

    def _text(self, text):
        asyncio.run(handlers.on_text(self._update(text), self.ctx))

    def _callback(self, data):
        q = FakeQuery(self.user, data)
        upd = FakeUpdate(self.user, FakeMessage())
        upd.callback_query = q
        asyncio.run(handlers.on_callback(upd, self.ctx))
        return q

    def _photo(self, src, caption=""):
        msg = FakeMessage(photo=[FakePhoto(src)], message_id=777)
        msg.caption = caption
        asyncio.run(handlers.on_photo(FakeUpdate(self.user, msg),
                                      self.ctx))

    def _all_bot_texts(self):
        return [t for _c, t, _k in self.bot.sent]

    def _customer_texts(self):
        """Texts sent to the customer (not owner alerts)."""
        return [t for c, t, _k in self.bot.sent if c == self.user.id]

    def _edited_texts(self):
        return [t for _c, _m, t, _k in self.bot.edited]

    def _all_customer_texts(self):
        return self._customer_texts() + self._edited_texts()

    def _owner_texts(self):
        """Texts sent to the owner (alerts + escalations)."""
        return [t for c, t, _k in self.bot.sent if c == OWNER_ID]

    def _owner_photo_captions(self):
        return [cap for _c, cap in self.bot.photos]

    def _plan_prompt_count(self):
        n = 0
        for _c, t, _k in self.bot.sent:
            if "ယူမယ်နော်" in t and "slip လေး" in t:
                n += 1
        return n

    def _customer(self):
        return self.st["customers"][str(self.user.id)]


class TestStartTrialCopy(FlowTestCase):
    def test_stale_trial_links_not_shipped(self):
        # Stale trial links on OLD servers must never ship; /trial
        # says temporarily unavailable + menu. (Configured links
        # are rotated daily and sit on current sales servers.)
        stale = {srv: f"ss://x@old-{srv.lower()}.example.com:1081#{srv}"
                 for srv in ("SG", "JP", "TH")}
        with mock.patch.dict(handlers.TRIAL_LINKS, stale):
            self.assertFalse(handlers._trial_links_current())
            asyncio.run(handlers.cmd_trial(self._update("/trial"), self.ctx))
        text = self.bot.sent[-1][1]
        self.assertIn("အစမ်းကီး (၃ ရက်)", text)
        self.assertIn("မရသေးဘူး", text)
        for link in stale.values():
            self.assertNotIn(link, text)

    def test_configured_trial_links_are_current(self):
        self.assertTrue(handlers._trial_links_current())

    def test_current_trial_links_sent_as_code_blocks(self):
        fresh = {}
        for srv in ("SG", "JP", "TH"):
            share = (handlers.PANELS[srv].get("share_host")
                     or handlers.PANELS[srv].get("host"))
            fresh[srv] = f"ss://x@{share}:1081#{srv}"
        with mock.patch.dict(handlers.TRIAL_LINKS, fresh):
            self.assertTrue(handlers._trial_links_current())
            asyncio.run(handlers.cmd_trial(self._update("/trial"),
                                           self.ctx))
        _chat, text, kwargs = self.bot.sent[-1]
        self.assertEqual(kwargs.get("parse_mode"), "HTML")
        # Video link stays tappable, preview card disabled
        # (user 2026-12-19 04:01: no big video preview).
        preview = kwargs.get("link_preview_options")
        self.assertIsNotNone(preview)
        self.assertTrue(preview.is_disabled)
        self.assertIn("(၃ ရက်)", text)
        for link in fresh.values():
            self.assertIn(f"<pre>{link}</pre>", text)
        # Fuller trial closing (user 2026-12-19): copy/add/connect
        # steps, 3 days + 200GB, try another server, buy via Menu.
        self.assertIn(handlers.TRIAL_CLOSING, text)
        self.assertIn("COPY CODE နှိပ်ပြီး ကူးပါ", text)
        self.assertIn("Add Server ကိုနှိပ်ပြီး paste", text)
        self.assertIn(
            '<a href="https://t.me/SSH_and_Injectors/3">'
            "ဒီ Video လေး</a>", text)
        self.assertIn("၃ ရက် စမ်းသုံးနိုင်ပါတယ်", text)
        self.assertIn("SG တစ်ခုတည်းကိုပဲ အစွဲမထားစေချင်ပါဘူးနော်", text)
        self.assertIn("(၃) ခုစလုံးကို စမ်းကြည့်ပါ", text)
        self.assertIn("Key ဝယ်မယ် ခလုတ်ကို", text)
        # v1.4.0 trial head: full price list incl. 4/5/6 months.
        self.assertIn(handlers.TRIAL_HEAD, text)
        self.assertIn("➡️ ၆ လ = ၁၈,၀၀၀ ကျပ်", text)

    def test_trial_custom_closing_keeps_short_paste_line(self):
        # Server-down caller: custom closing must NOT get the
        # fuller trial closing / buy line.
        fresh = {}
        for srv in ("SG", "JP", "TH"):
            share = (handlers.PANELS[srv].get("share_host")
                     or handlers.PANELS[srv].get("host"))
            fresh[srv] = f"ss://x@{share}:1081#{srv}"
        with mock.patch.dict(handlers.TRIAL_LINKS, fresh):
            asyncio.run(handlers._send_trial_keys(
                self._update(""), self.ctx,
                "ဒီနေ့ရဲ့ အစမ်းကီးလေးတွေပါဗျ 😊",
                closing="ဆာဗာ ပြင်ပြီးတာနဲ့ အကြောင်းကြားပေးပါ့မယ် ဗျ 🙏"))
        text = self.bot.sent[-1][1]
        self.assertIn(handlers.PASTE_LINE, text)
        self.assertIn("ဆာဗာ ပြင်ပြီးတာနဲ့", text)
        self.assertNotIn(handlers.TRIAL_CLOSING, text)
        self.assertNotIn("Key ဝယ်မယ် ခလုတ်ကို", text)


class TestIssueOnePass(FlowTestCase):
    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_confident_slip_issues_key_in_one_pass(self, _mock_issue):
        # Fresh confident slip (mocked OCR, fresh txn) + plan preset.
        self._callback("buy:s:SG")
        self._callback("buy:m:3")
        self._callback("name:use")
        fresh_ocr = {"amount_ks": 10000, "date": "03/12/2026",
                     "recipient": "U Aung Hein Soe",
                     "raw_text": "01009998887776665555",
                     "confident": True, "qr_text": None,
                     "qr_check": "none", "qr_date": None,
                     "qr_date_mismatch": False, "qr_expired": False}
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=fresh_ocr):
            self._photo(SLIP)
        # Key sent as a one-tap code block + paste line, then pinned.
        key_entries = [(t, k) for _c, t, k in self.bot.sent
                       if "<pre>" in t and "ss://" in t]
        self.assertEqual(len(key_entries), 1)
        key_text, key_kwargs = key_entries[0]
        self.assertIn(FAKE_LINK, key_text)
        self.assertIn("paste လုပ်ပါဗျ", key_text)
        self.assertEqual(key_kwargs.get("parse_mode"), "HTML")
        self.assertTrue(self.bot.pinned)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertEqual(self.st["issued_keys"][0]["server"], "SG")
        # Flow flags cleared — a later text never re-asks for a slip.
        self.assertNotIn("awaiting_slip", self._customer())
        self._text("ကျေးဇူးပါ")
        self.assertNotIn("slip လေး", self.bot.sent[-1][1])

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_verified_slip_held_then_server_names_it(self, _mock_issue):
        # Slip first (no plan yet): verified slip is HELD, server
        # asked. Naming the server issues at once.
        fresh_ocr = {"amount_ks": 7000, "date": "03/12/2026",
                     "recipient": "U Aung Hein Soe",
                     "raw_text": "01008887776665554444",
                     "confident": True, "qr_text": None,
                     "qr_check": "none", "qr_date": None,
                     "qr_date_mismatch": False, "qr_expired": False}
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=fresh_ocr):
            self._photo(SLIP)
        self.assertIn("verified_slip", self._customer())
        self.assertTrue(any("ဘယ် Server လေး ယူမလဲ" in t
                            for t in self._edited_texts()))
        self._callback("buy:s:JP")
        key_texts = [t for _c, t, _k in self.bot.sent if "<pre>" in t]
        self.assertEqual(len(key_texts), 1)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertEqual(self.st["issued_keys"][0]["server"], "JP")
        self.assertEqual(self.st["issued_keys"][0]["months"], 2)


class TestCheckingFlow(FlowTestCase):
    def test_unclear_slip_pending_and_status_line(self):
        # v1.2 (user 2026-12-03 04:28): the old code answered EVERY
        # message with the same "စစ်နေတုန်းဗျ" line forever. Now the
        # line VARIES, and a second "how long" gets the plain truth.
        # The mocked slip has an amount (slip evidence for the photo
        # gate) but no recipient, so it escalates as unclear.
        unclear = {"amount_ks": 4000, "date": None, "recipient": None,
                   "raw_text": "4,000.00 Ks", "confident": False,
                   "qr_text": None,
                   "qr_check": "none", "qr_date": None,
                   "qr_date_mismatch": False, "qr_expired": False}
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=unclear):
            self._photo(SLIP)
        # Unclear slip -> escalated to owner, customer told clearly,
        # AND the owner alerted at once that a key waits on /ok.
        self.assertTrue(self._customer().get("checking_slip"))
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("Admin ကိုယ်တိုင်" in t
                            and "စစ်ဆေးနေပါတယ်" in t
                            for t in self._edited_texts()))
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            and "/pending ထဲ ထည့်ထားတယ်" in t
                            and "/ok 1 SG 3" in t
                            for t in self._owner_texts()))
        # v1.3.0 bot-style: free text while checking gets ONE
        # short status line + menu, never a conversation.
        self._text("ဘယ်လောက်ကြာမလဲ")
        first = self._customer_texts()[-1]
        self.assertIn("Slip လေး စစ်ဆေးနေတုန်း", first)
        self._text("ကြာလိုက်တာ")
        second = self._customer_texts()[-1]
        self.assertIn("Slip လေး စစ်ဆေးနေတုန်း", second)
        self.assertTrue(self._customer().get("checking_slip"))

    def test_bare_qr_asks_for_full_slip(self):
        # Real bare-QR photo: decodes, no amount/recipient/date.
        self._callback("buy:s:SG")
        self._callback("buy:m:2")
        self._callback("name:use")
        self._photo(BARE_QR)
        self.assertTrue(any("slip ပုံအပြည့်" in t
                            for t in self._customer_texts()))
        self.assertTrue(any("QR လေး ရပါပြီဗျ" in t
                            for t in self._customer_texts()))
        self.assertTrue(self._customer().get("awaiting_slip"))
        self.assertFalse(self._customer().get("checking_slip"))
        self.assertEqual(self._customer().get("pending_qr_tid"),
                         "01009998887776665555")
        # v1.2: a bare QR ALSO gets a /pending entry + owner alert.
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            for t in self._owner_texts()))

    def test_expired_qr_rejected_clearly(self):
        expired = {"amount_ks": 10000, "date": "03/12/2026",
                   "recipient": "U Aung Hein Soe", "raw_text": "",
                   "confident": False, "qr_text": "KPRSC.x",
                   "qr_check": "none", "qr_date": "03/12/2026",
                   "qr_date_mismatch": False, "qr_expired": True,
                   "qr_exp_date": "01/12/2026"}
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=expired):
            self._photo(SLIP)
        self.assertTrue(any("QR သက်တမ်းကုန်နေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        # v1.2: the rejection AND a /pending entry + owner alert.
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            and "EXPIRED QR" in t
                            for t in self._owner_texts()))
        self.assertTrue(self._customer().get("awaiting_slip"))

    def test_reused_txn_told_exact_reason(self):
        reused = {"amount_ks": 10000, "date": "03/12/2026",
                  "recipient": "U Aung Hein Soe",
                  "raw_text": "01004354071013373137",
                  "confident": True, "qr_text": None,
                  "qr_check": "none", "qr_date": None,
                  "qr_date_mismatch": False, "qr_expired": False}
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=reused):
            self._photo(SLIP)
        self.assertTrue(any("ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        # Status message was edited to the ❌ result.
        self.assertTrue(any(t.startswith("❌") for t in
                            self._edited_texts()))
        # v1.2: the rejection AND a /pending entry + owner alert.
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            and "REUSED TXN" in t
                            for t in self._owner_texts()))


class TestDigestJob(FlowTestCase):
    def test_digest_sends_new_phrases_and_counts(self):
        from bot.sales_core import (count_escalations_today,
                                    log_escalation, log_unknown_phrase)
        data_dir = self.tmp
        log_unknown_phrase("စကားအသစ်တစ်ခုခု", data_dir)
        log_escalation("OCR not confident", "approved", data_dir)
        log_escalation("QR နံပါတ် မကိုက်", "rejected", data_dir)
        asyncio.run(handlers.digest_job(self.ctx))
        owner_msgs = [t for c, t, _k in self.bot.sent
                      if c == handlers.OWNER_ID]
        self.assertEqual(len(owner_msgs), 1)
        self.assertIn("စကားအသစ်တစ်ခုခု", owner_msgs[0])
        self.assertIn("ခွင့်ပြု 1 ခု", owner_msgs[0])
        self.assertIn("မပေး 1 ခု", owner_msgs[0])
        # Second run: nothing new -> silence.
        asyncio.run(handlers.digest_job(self.ctx))
        owner_msgs = [t for c, t, _k in self.bot.sent
                      if c == handlers.OWNER_ID]
        self.assertEqual(len(owner_msgs), 1)

    def test_digest_silent_when_nothing_new(self):
        asyncio.run(handlers.digest_job(self.ctx))
        self.assertEqual(self.bot.sent, [])


if __name__ == "__main__":
    unittest.main()


# ================================================================ v1.2 tests
def _ocr(amount=4000, recipient="U Aung Hein Soe", confident=True,
         raw_text="", **kw):
    """Mocked OCR dict (same shape as ocr_slip returns)."""
    d = {"amount_ks": amount, "date": "03/12/2026",
         "recipient": recipient, "raw_text": raw_text,
         "confident": confident, "qr_text": None, "qr_check": "none",
         "qr_date": None, "qr_date_mismatch": False, "qr_expired": False}
    d.update(kw)
    return d


def _now_ms():
    import datetime
    return int(datetime.datetime.now(
        datetime.timezone.utc).timestamp() * 1000)


def _seed_issued_key(st, user_id=999001, tag="Tester__1_12_2026",
                     server="SG", gb=400):
    st["issued_keys"].append({
        "buyer_user_id": user_id, "tag": tag, "server": server,
        "expiry_ms": _now_ms() + 30 * 24 * 3600 * 1000,
        "gb": gb, "months": 1, "txn": None})


def _seed_credit(st, user_id=999001, tag="Tester__1_12_2026",
                 server="SG", amount=4000):
    st["credit_queue"].append({
        "buyer_user_id": user_id, "buyer_name": "Tester",
        "key_tag": tag, "server": server, "months": 1,
        "amount_ks": amount, "issued_ms": _now_ms(),
        "paid": False, "deleted": False})


class TestFraudAlertsV12(FlowTestCase):
    """v1.2: fraud slips get the rejection AND a /pending entry AND
    an immediate owner alert; identical alerts at most once an hour."""

    def _fraud_photo(self, ocr):
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=ocr):
            self._photo(SLIP)

    def test_repeat_fail_alerts_once(self):
        expired = _ocr(10000, confident=False, qr_text="KPRSC.x",
                       qr_expired=True, qr_exp_date="01/12/2026")
        for _ in range(4):
            self._fraud_photo(expired)
        repeat = [t for t in self._owner_texts()
                  if "slip ၃ ခု ဆက်တိုက်" in t]
        self.assertEqual(len(repeat), 1)
        self.assertEqual(len(self.st["pending_slips"]), 4)

    def test_same_fraud_alert_deduped_within_hour(self):
        expired = _ocr(10000, confident=False, qr_text="KPRSC.x",
                       qr_expired=True, qr_exp_date="01/12/2026")
        self._fraud_photo(expired)
        self._fraud_photo(expired)
        alerts = [t for t in self._owner_texts()
                  if "🔴 ထူးခြားချက်" in t and "EXPIRED QR" in t]
        self.assertEqual(len(alerts), 1)


class TestWrongSlipV12(FlowTestCase):
    """v1.2: a real-looking slip for the WRONG thing (SBH II: AYA Pay
    top-up 125,000 Ks) is caught directly — no pending, no alert."""

    def test_wrong_slip_no_pending_no_alert(self):
        wrong = _ocr(125000, recipient=None, confident=False,
                     raw_text="125,000.00 Ks")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=wrong):
            self._photo(SLIP)
        self.assertTrue(any("Slip လေးက Key ဖိုး" in t
                            for t in self._edited_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 0)
        self.assertEqual(self._owner_texts(), [])
        self.assertFalse(self._customer().get("checking_slip"))


class TestFirstTimeHowToV12(FlowTestCase):
    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_first_time_gets_how_to(self, _mock_issue):
        self._callback("buy:s:SG")
        self._callback("buy:m:1")
        self._callback("name:use")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=_ocr(
                                   4000,
                                   raw_text="01006665554443332222")):
            self._photo(SLIP)
        self.assertTrue(any("COPY CODE" in t
                            for t in self._customer_texts()))
        self.assertTrue(any("ကျေးဇူး" in t
                            for t in self._customer_texts()))

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_repeat_buyer_no_how_to(self, _mock_issue):
        _seed_issued_key(self.st)
        self._callback("buy:s:SG")
        self._callback("buy:m:1")
        self._callback("name:use")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=_ocr(
                                   4000,
                                   raw_text="01005554443332221111")):
            self._photo(SLIP)
        self.assertFalse(any("COPY CODE" in t
                             for t in self._customer_texts()))


class TestGoesQuietV12(FlowTestCase):
    """v1.2 (DM sequence: customer goes quiet) — the bot sends
    nothing more on its own after the ask-slip prompt."""

    def test_no_messages_without_input(self):
        self._callback("buy:s:SG")
        self._callback("buy:m:1")
        self._callback("name:use")
        n = len(self.bot.sent)
        self.assertTrue(self._customer().get("awaiting_slip"))
        self.assertEqual(len(self.bot.sent), n)


class TestIssueFailureV12(FlowTestCase):
    """v1.2: a panel failure never promises a key — the customer gets
    an honest delay, the owner gets the real error, and the slip
    waits in /pending."""

    def test_issue_failure_alerts_owner_no_promise(self):
        self._callback("buy:s:SG")
        self._callback("buy:m:1")
        self._callback("name:use")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=_ocr(
                                   4000,
                                   raw_text="01003332221110009999")), \
            mock.patch.object(handlers.panels, "issue_key",
                              return_value=(False, None, "panel down")):
            self._photo(SLIP)
        self.assertTrue(any("အဆင်မပြေဖြစ်နေပါတယ်" in t
                            for t in self._customer_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("panel down" in t
                            for t in self._owner_texts()))
        self.assertTrue(all("ထုတ်ပေးနေပါပြီဗျ" not in t
                            for t in self._customer_texts()))


class TestNonPlanAmountV12(FlowTestCase):
    def test_non_plan_amount_alerts_owner(self):
        self._callback("buy:s:SG")
        self._callback("buy:m:1")
        self._callback("name:use")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=_ocr(4200, confident=False)):
            self._photo(SLIP)
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("plan နဲ့ မကိုက်" in t
                            for t in self._owner_texts()))


class TestCheckingOkV12(FlowTestCase):
    """v1.2 (user 2026-12-03 04:28): slip escalates -> owner alerted
    at once -> 'ကြာလိုက်တာ' gets a varied, honest reply -> /ok
    issues the key."""

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_checking_then_ok_issues(self, _mock_issue):
        with mock.patch.object(handlers, "ocr_slip", return_value=_ocr(
                4000, recipient=None, confident=False,
                raw_text="4,000.00 Ks")):
            self._photo(SLIP)
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            for t in self._owner_texts()))
        self._text("ကြာလိုက်တာ")
        self._text("ကြာလိုက်တာ")
        self.assertIn("Slip လေး စစ်ဆေးနေတုန်း", self._customer_texts()[-1])
        owner = FakeUser(uid=OWNER_ID, first_name="Owner")
        msg = FakeMessage(text="/ok 1 SG 3")
        upd = FakeUpdate(owner, msg)
        upd.message = msg  # cmd_ok reads update.message.text
        asyncio.run(handlers.cmd_ok(upd, self.ctx))
        self.assertEqual(len(self.st["pending_slips"]), 0)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        key_texts = [t for c, t, _k in self.bot.sent
                     if c == 999001 and "<pre>" in t]
        self.assertEqual(len(key_texts), 1)


class TestOkCommandV12(FlowTestCase):
    """v1.2 (user 2026-12-03 04:34/04:44): /ok is the ONLY way to
    resolve an escalated slip — it must work, with sanitized names
    (slip #7 '🎁 K H P - GIFT 🎁', slip #9 'K H P - 25')."""

    def _seed_pending(self, pid, name, user_id):
        self.st["pending_slips"].append({
            "id": pid, "user_id": user_id, "name": name,
            "reason": "OCR not confident",
            "ocr": {"amount_ks": None, "date": None, "recipient": None,
                    "qr_text": None},
            "queued_ms": _now_ms()})

    def _run_ok(self, text):
        owner = FakeUser(uid=OWNER_ID, first_name="Owner")
        msg = FakeMessage(text=text)
        upd = FakeUpdate(owner, msg)
        upd.message = msg  # cmd_ok reads update.message.text
        asyncio.run(handlers.cmd_ok(upd, self.ctx))

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_ok_sanitizes_emoji_name(self, mock_issue):
        self._seed_pending(7, "🎁 K H P - GIFT 🎁", 6281197849)
        self._run_ok("/ok 7 SG 3")
        tag = mock_issue.call_args[0][0]["tag"]
        self.assertTrue(tag.startswith("K_H_P_GIFT__"))
        self.assertNotIn("🎁", tag)
        self.assertNotIn(" ", tag)
        self.assertEqual(self.st["issued_keys"][0]["buyer_user_id"],
                         6281197849)
        self.assertEqual(len(self.st["pending_slips"]), 0)

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_ok_sanitizes_spaced_name(self, mock_issue):
        self._seed_pending(9, "K H P - 25", 6281197849)
        self._run_ok("/ok 9 SG 3")
        tag = mock_issue.call_args[0][0]["tag"]
        self.assertTrue(tag.startswith("K_H_P_25__"))

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_ok_emoji_only_name_falls_back(self, mock_issue):
        self._seed_pending(10, "🎁🎁", 111222333)
        self._run_ok("/ok 10 SG 1")
        tag = mock_issue.call_args[0][0]["tag"]
        self.assertTrue(tag.startswith("Customer_111222333__"))

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_ok_lowercase_server_works(self, mock_issue):
        self._seed_pending(7, "Tester", 6281197849)
        self._run_ok("/ok 7 sg 3")
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertEqual(self.st["issued_keys"][0]["server"], "SG")

    def test_ok_bad_id_gives_clear_error(self):
        self._run_ok("/ok 99 SG 3")
        reply = [t for c, t, _k in self.bot.sent if c == OWNER_ID][-1]
        self.assertIn("မတွေ့ဘူးဗျ", reply)
        self.assertNotIn("စစ်ဆေးပေးနေပါတယ်", reply)

    def test_ok_bad_server_gives_clear_error(self):
        self._seed_pending(7, "Tester", 6281197849)
        self._run_ok("/ok 7 XX 3")
        reply = [t for c, t, _k in self.bot.sent if c == OWNER_ID][-1]
        self.assertIn("SG/JP/TH", reply)
        self.assertNotIn("စစ်ဆေးပေးနေပါတယ်", reply)

    def test_ok_raising_issue_key_never_stalls(self):
        self._seed_pending(7, "Tester", 6281197849)
        with mock.patch.object(handlers.panels, "issue_key",
                               side_effect=RuntimeError("panel boom")):
            self._run_ok("/ok 7 SG 3")
        cust_texts = [t for c, t, _k in self.bot.sent
                      if c == 6281197849]
        self.assertTrue(any("အဆင်မပြေဖြစ်နေပါတယ်" in t
                            for t in cust_texts))
        self.assertTrue(all("ထုတ်ပေးနေပါပြီဗျ" not in t
                            for t in cust_texts))
        self.assertTrue(any("panel boom" in t
                            for t in self._owner_texts()))


class TestCheckingBreakoutV12(FlowTestCase):
    """v1.3.0: checking is escapable via the Menu — tapping Buy
    starts a fresh structured buy flow; the checked slip stays in
    /pending for the owner's /ok."""

    def test_buy_breaks_out_of_checking(self):
        with mock.patch.object(handlers, "ocr_slip", return_value=_ocr(
                4000, recipient=None, confident=False,
                raw_text="4,000.00 Ks")):
            self._photo(SLIP)
        self.assertTrue(self._customer().get("checking_slip"))
        q = self._callback("menu:buy")
        self.assertTrue(any("ဘယ်ဆာဗာလေး ဝယ်ချင်လဲခင်ဗျ" in t for t, _k in q.edited))
        self._callback("buy:s:SG")
        self._callback("buy:m:3")
        q = self._callback("name:use")
        self.assertTrue(any("Slip ပုံလေး ပို့ပေးပါခင်ဗျ" in t for t, _k in q.edited))
        self.assertTrue(self._customer().get("awaiting_slip"))
        self.assertEqual(len(self.st["pending_slips"]), 1)


class TestPhotoGateV12(FlowTestCase):
    """v1.2 (user 2026-12-03 04:41): a chat screenshot is NOT a
    slip — one short line, no checking, no pending, no 'received'."""

    def test_chat_screenshot_not_a_slip(self):
        chat_ocr = _ocr(amount=None, recipient=None, confident=False,
                        raw_text="hello bro how are you see you "
                                 "tomorrow ok bye")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=chat_ocr):
            self._photo(SLIP)
        self.assertTrue(any("Slip ပုံလေး မဟုတ်ဘူး" in t
                            for t in self._edited_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 0)
        self.assertFalse(self._customer().get("checking_slip"))

    def test_random_photo_not_a_slip(self):
        empty = _ocr(amount=None, recipient=None, confident=False,
                     raw_text="")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=empty):
            self._photo(SLIP)
        self.assertTrue(any("Slip ပုံလေး မဟုတ်ဘူး" in t
                            for t in self._edited_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 0)


class TestPendingJobV12(FlowTestCase):
    """v1.2 (user 2026-12-03 04:28): a /pending item unreviewed for
    10 minutes re-notifies the owner ONCE; checking self-clears and
    the customer is told plainly."""

    def test_pending_job_renotifies_and_clears_checking(self):
        old = _now_ms() - 11 * 60 * 1000
        self.st["pending_slips"].append({
            "id": 1, "user_id": 999001, "name": "Tester",
            "reason": "OCR not confident",
            "ocr": {"amount_ks": 4000}, "queued_ms": old})
        self._text("hi")
        c = self._customer()
        c["checking_slip"] = True
        c["checking_since_ms"] = old
        c["checking_count"] = 1
        c["checking_pressure"] = 0
        asyncio.run(handlers.pending_job(self.ctx))
        self.assertFalse(self._customer().get("checking_slip"))
        self.assertTrue(self._customer().get("pending_owner"))
        self.assertTrue(any("Admin ကိုယ်တိုင်" in t
                            for t in self._customer_texts()))
        self.assertTrue(self.st["pending_slips"][0].get("renotified"))
        self.assertTrue(any("၁၀ မိနစ်ကျော်" in t
                            for t in self._owner_texts()))
        asyncio.run(handlers.pending_job(self.ctx))
        self.assertEqual(
            len([t for t in self._owner_texts()
                 if "၁၀ မိနစ်ကျော်" in t]), 1)


class TestUsernameV12(FlowTestCase):
    """v1.2 (user 2026-12-03 04:42): owner messages include the
    customer's @username when available."""

    def _escalate_photo(self):
        with mock.patch.object(handlers, "ocr_slip", return_value=_ocr(
                4000, recipient=None, confident=False,
                raw_text="4,000.00 Ks")):
            self._photo(SLIP)

    def test_escalation_shows_username(self):
        self.user = FakeUser(uid=999001, first_name="Tester",
                             username="khp_gift")
        self._escalate_photo()
        self.assertEqual(self._customer().get("username"), "khp_gift")
        self.assertTrue(any("@khp_gift" in (cap or "")
                            for cap in self._owner_photo_captions()))
        self.assertTrue(any("@khp_gift" in t
                            for t in self._owner_texts()))

    def test_no_username_shows_id_only(self):
        self.user = FakeUser(uid=999001, first_name="Tester",
                             username=None)
        self._escalate_photo()
        self.assertTrue(any("(id 999001)" in (cap or "")
                            for cap in self._owner_photo_captions()))
        self.assertFalse(any("@" in (cap or "")
                            for cap in self._owner_photo_captions()))


# ================================================================ v1.2.9
class TestDuplicateSlipV129(FlowTestCase):
    """v1.2.9 — duplicate-slip fraud hole, live-proven 2026-12-03
    22:39 + 22:45: one KBZPay slip (txn 01004354071028280707,
    already used for Kyaw Myo Lynn's SG 3mo key via the manual loop)
    got TWO keys from the bot. Two causes: (a) the bot's registry
    was a Dec 2 snapshot missing every Dec 3 manual sale; (b) the
    slip's txn was never extracted from the re-sent photo, so every
    reuse check was vacuous and nothing was recorded."""

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_seeded_manual_txn_rejected(self, _mock_issue):
        # (a) A Dec 3 manual txn from the seed file is rejected on
        # first sight — no key, exact reason, /pending + alert.
        self._callback("buy:s:SG")
        self._callback("buy:m:3")
        self._callback("name:use")
        with mock.patch.object(handlers, "ocr_slip", return_value=_ocr(
                10000, raw_text="01004354071028280707")):
            self._photo(SLIP)
        self.assertTrue(any("ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertFalse(any("<pre>" in t
                             for _c, t, _k in self.bot.sent))
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            and "REUSED TXN" in t
                            for t in self._owner_texts()))

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_same_txn_twice_second_rejected(self, _mock_issue):
        # (b) A fresh txn issues once, is recorded, and the SAME slip
        # sent again is rejected — no second key.
        fresh = "01009998887776665555"
        self._callback("buy:s:SG")
        self._callback("buy:m:3")
        self._callback("name:use")
        ocr = _ocr(10000, raw_text=fresh)
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        # The txn is recorded where the reuse check looks.
        from bot.sales_core import used_txns
        self.assertIn(fresh, used_txns(self.st))
        with open(self._used_txns_tmp, encoding="utf-8") as fh:
            self.assertIn(fresh, json.load(fh))
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertTrue(any("ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        self.assertEqual(
            len([t for _c, t, _k in self.bot.sent if "<pre>" in t]), 1)
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            and "REUSED TXN" in t
                            for t in self._owner_texts()))

    def test_no_txn_slip_never_issues(self):
        # (b) A confident slip with NO txn number anywhere is held
        # for owner vision check — never auto-issued, never held as
        # verified.
        ocr = _ocr(10000, raw_text="KBZPay E-Receipt\n-10,000.00 Ks\n"
                                    "U Aung Hein Soe")
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        self.assertFalse(any("<pre>" in t
                             for _c, t, _k in self.bot.sent))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertNotIn("verified_slip", self._customer())
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("Admin ကိုယ်တိုင်" in t
                            and "စစ်ဆေးနေပါတယ်" in t
                            for t in self._edited_texts()))
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            for t in self._owner_texts()))
        self.assertTrue(any("NO TXN" in (cap or "")
                            for cap in self._owner_photo_captions()))

    def test_qr_mismatch_rejected(self):
        # QR txn differs from the printed txn — forgery signal:
        # exact rejection, no key, /pending + owner alert.
        ocr = _ocr(10000, confident=False,
                   qr_text="01001111111111111111",
                   raw_text="01002222222222222222",
                   qr_check="mismatch")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=ocr):
            self._photo(SLIP)
        self.assertTrue(any("QR နံပါတ် မကိုက်ဘူးဗျ" in t
                            for t in self._customer_texts()))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertFalse(any("<pre>" in t
                             for _c, t, _k in self.bot.sent))
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            and "QR TXN MISMATCH" in t
                            for t in self._owner_texts()))


# ================================================================ v1.2.10


FRAGMENT_SLIP = os.path.join(HERE, "test_slip_screenshot_fragment.jpg")


class TestFragmentedTxnV1211(FlowTestCase):
    """v1.2.11 (live 2026-12-03 23:31): the v1.2.9 fraud fix FAILED
    live — the user re-sent the Kyaw Myo Lynn KBZPay slip
    (txn 01004354071028280707) and the bot issued a THIRD key for
    that one payment. The slip was a screenshot: the QR did not
    decode and OCR split the 20-digit txn into '0100435407' +
    '1028280707', which the old exact-match reuse check never
    matched. Fragment-aware matching must reject it, name the txn,
    and alert the owner — never issue a key after the checking
    reply."""

    KNOWN_TXN = "01004354071028280707"

    def test_live_screenshot_replay_rejected(self):
        # (a) The EXACT live case: the degraded copy of the real
        # slip, run through the bot's REAL OCR (no mock) — QR fails,
        # the txn fragments exactly as it did live.
        self._photo(FRAGMENT_SLIP)
        # No key, ever.
        self.assertFalse(any("<pre>" in t and "ss://" in t
                             for _c, t, _k in self.bot.sent))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        # The customer gets the exact rejection.
        self.assertTrue(any("ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        # /pending entry + owner alert naming the txn.
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("REUSED TXN" in t and self.KNOWN_TXN in t
                            for t in self._owner_texts()))
        self.assertTrue(any(self.KNOWN_TXN in (cap or "")
                            for cap in self._owner_photo_captions()))

    def test_one_digit_ocr_error_escalates_never_issues(self):
        # (b) One digit off the known txn: a possible OCR misread —
        # escalate for a human look, never auto-issue, never reject.
        ocr = _ocr(10000, raw_text="01004354071028280708")
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        self.assertFalse(any("<pre>" in t and "ss://" in t
                             for _c, t, _k in self.bot.sent))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("NEAR-MATCH TXN" in (cap or "")
                            and self.KNOWN_TXN in (cap or "")
                            for cap in self._owner_photo_captions()))
        self.assertTrue(any("Admin ကိုယ်တိုင်" in t
                            and "စစ်ဆေးနေပါတယ်" in t
                            for t in self._edited_texts()))

    def test_fragments_only_fresh_txn_escalates_never_issues(self):
        # (c) Fragments only, of a FRESH txn (not in the seed) — on
        # SEPARATE lines (a same-line split is reconstructed into
        # the whole txn by v1.2.13 line-joining): no complete txn
        # to check reuse against or record — escalate, never
        # auto-issue.
        ocr = _ocr(10000, raw_text="0100999888\n7777666555")
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        self.assertFalse(any("<pre>" in t and "ss://" in t
                             for _c, t, _k in self.bot.sent))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("NO COMPLETE TXN" in (cap or "")
                            for cap in self._owner_photo_captions()))

    def test_zero_txn_screenshot_escalates_never_issues(self):
        # (c) Zero txn numbers at all — OCR caught only the phone
        # number (11 digits, not a txn) — escalate, never issue.
        ocr = _ocr(10000, raw_text="09763423467\n10,000.00 Ks\n"
                                    "U Aung Hein Soe\n03/12/2026")
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        self.assertFalse(any("<pre>" in t and "ss://" in t
                             for _c, t, _k in self.bot.sent))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("NO TXN" in (cap or "")
                            for cap in self._owner_photo_captions()))

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_fresh_slip_issues_once_and_records_txn(self, _mock_issue):
        # (d) A fresh valid slip issues once — and the txn recorded
        # on the issued key is the COMPLETE one, never an OCR
        # fragment.
        self._callback("buy:s:SG")
        self._callback("buy:m:3")
        self._callback("name:use")
        fresh_ocr = {"amount_ks": 10000, "date": "03/12/2026",
                     "recipient": "U Aung Hein Soe",
                     "raw_text": "01009998887776665555",
                     "confident": True, "qr_text": None,
                     "qr_check": "none", "qr_date": None,
                     "qr_date_mismatch": False, "qr_expired": False}
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=fresh_ocr):
            self._photo(SLIP)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertEqual(self.st["issued_keys"][0].get("txn"),
                         "01009998887776665555")
        self.assertEqual(len(self.st["pending_slips"]), 0)


class TestVersionCommandV1212(FlowTestCase):
    """v1.2.12 (c) — /version: the live state diagnosable from the
    chat alone, no VPS SSH. Owner-only."""

    def _run_version(self, user):
        upd = FakeUpdate(user, FakeMessage(text="/version"))
        asyncio.run(handlers.cmd_version(upd, self.ctx))

    def test_version_owner_gets_counts(self):
        import time
        self.ctx.bot_data["started_at"] = time.time() - 3661
        self._run_version(FakeUser(uid=OWNER_ID, first_name="Owner"))
        self.assertEqual(len(self.bot.sent), 1)
        reply = self.bot.sent[0][1]
        self.assertIn("v1.5.0", reply)
        self.assertIn("seed txns: 148", reply)
        self.assertIn("runtime txns: 124", reply)
        self.assertIn("state ထဲ ထုတ်ပြီးသား ကီး: 0", reply)
        self.assertIn("1နာရီ 1မိနစ်", reply)

    def test_version_non_owner_refused(self):
        self._run_version(self.user)
        self.assertEqual(len(self.bot.sent), 1)
        self.assertIn("ပိုင်ရှင်အတွက်ပါဗျ", self.bot.sent[0][1])


class TestBootCheckV1212(FlowTestCase):
    """v1.2.12 (b) — the boot self-check: a missing seed is LOUD
    (owner alert at once), not silent. A good seed stays quiet."""

    def _fake_app(self):
        return type("A", (), {"bot_data": {"state": self.st},
                              "bot": self.bot})()

    def test_boot_seed_ok_no_alert(self):
        asyncio.run(handlers._boot_check(self._fake_app()))
        self.assertEqual(len(self.bot.sent), 0)

    def test_boot_seed_missing_alerts_owner(self):
        old = sales_core.USED_TXNS_SEED_PATH
        try:
            sales_core.USED_TXNS_SEED_PATH = "/nonexistent/seed.json"
            asyncio.run(handlers._boot_check(self._fake_app()))
        finally:
            sales_core.USED_TXNS_SEED_PATH = old
        self.assertEqual(len(self.bot.sent), 1)
        chat, text, _k = self.bot.sent[0]
        self.assertEqual(chat, OWNER_ID)
        self.assertIn("seed မပါဘူး", text)


class TestClearSlipReplayV1212(FlowTestCase):
    """v1.2.12 (d) — the EXACT 2026-12-04 00:54 live case: the user
    re-sent the Kyaw Myo Lynn KBZPay slip (txn
    01004354071028280707) as the CLEAR ORIGINAL photo — QR visible,
    full txn printed — and the bot issued a FOURTH key for that one
    payment. Two paths, both must now refuse: the photo path, and
    the /ok approval path (the proven gap — it skipped the fraud
    check entirely in v1.2.10/v1.2.11)."""

    KNOWN_TXN = "01004354071028280707"

    def _clear_ocr(self):
        # What real OCR reads from the clear original: QR decodes,
        # the full 20-digit txn is printed.
        return _ocr(10000, confident=True,
                    qr_text=self.KNOWN_TXN, qr_check="match",
                    raw_text=("KBZPay\n01004354071028280707\n"
                              "10,000.00 Ks\nU Aung Hein Soe\n03/12/2026"))

    @mock.patch.object(handlers.panels, "issue_key",
                       side_effect=AssertionError(
                           "issue_key must never run for a reused slip"))
    def test_clear_original_replay_rejected(self, _mock_issue):
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=self._clear_ocr()):
            self._photo(SLIP)
        self.assertFalse(any("<pre>" in t and "ss://" in t
                             for _c, t, _k in self.bot.sent))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertTrue(any("ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertTrue(any("REUSED TXN" in t and self.KNOWN_TXN in t
                            for t in self._owner_texts()))

    def _seed_reused_pending(self, pid=1):
        # The pending exactly as _escalate stores it: raw_text /
        # qr_text stripped, txns / txn / txn_complete carried.
        self.st["pending_slips"].append({
            "id": pid, "user_id": self.user.id, "name": "Tester",
            "reason": "NO TXN EXTRACTED — verify with vision",
            "ocr": {"amount_ks": 10000, "date": "03/12/2026",
                    "recipient": "U Aung Hein Soe",
                    "confident": False, "qr_text": None,
                    "qr_check": "none", "qr_date": None,
                    "qr_date_mismatch": False, "qr_expired": False,
                    "txns": [self.KNOWN_TXN],
                    "txn": self.KNOWN_TXN,
                    "txn_complete": self.KNOWN_TXN},
            "queued_ms": _now_ms()})

    @mock.patch.object(handlers.panels, "issue_key",
                       side_effect=AssertionError(
                           "issue_key must never run for a reused slip"))
    def test_ok_on_reused_slip_refused(self, _mock_issue):
        self._seed_reused_pending()
        owner = FakeUser(uid=OWNER_ID, first_name="Owner")
        msg = FakeMessage(text="/ok 1 SG 3")
        upd = FakeUpdate(owner, msg)
        upd.message = msg  # cmd_ok reads update.message.text
        asyncio.run(handlers.cmd_ok(upd, self.ctx))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertEqual(len(self.st["pending_slips"]), 0)
        self.assertTrue(any("❌ Slip #1" in t and "လိမ်တဲ့ slip" in t
                            for t in self._owner_texts()))
        self.assertTrue(any("ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))


class TestVerdictAlwaysV1212(FlowTestCase):
    """v1.2.12 (e) — every slip ends with a verdict message (key /
    rejection / escalation). Never a dangling "checking" with no
    follow-up, and no slip is lost untracked — a pending entry
    exists wherever the owner still has to decide."""

    KNOWN_TXN = "01004354071028280707"

    def _photo_with_ocr(self, ocr):
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)

    def test_reused_slip_gets_rejection(self):
        ocr = _ocr(10000, qr_text=self.KNOWN_TXN, qr_check="match",
                   raw_text="KBZPay\n01004354071028280707\n10,000.00 Ks")
        self._photo_with_ocr(ocr)
        self.assertTrue(any("ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        self.assertFalse(self._customer().get("checking_slip"))
        self.assertEqual(len(self.st["pending_slips"]), 1)

    def test_qr_mismatch_gets_rejection(self):
        ocr = _ocr(10000, confident=False,
                   qr_text="01001111111111111111",
                   raw_text="01002222222222222222",
                   qr_check="mismatch")
        self._photo_with_ocr(ocr)
        self.assertTrue(any("QR နံပါတ် မကိုက်ဘူးဗျ" in t
                            for t in self._customer_texts()))
        self.assertFalse(self._customer().get("checking_slip"))
        self.assertEqual(len(self.st["pending_slips"]), 1)

    def test_near_match_gets_checking_then_pending(self):
        ocr = _ocr(10000, raw_text="01004354071028280708")
        self._photo_with_ocr(ocr)
        self.assertTrue(any("Admin ကိုယ်တိုင်" in t
                            and "စစ်ဆေးနေပါတယ်" in t
                            for t in self._edited_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 1)

    def test_no_txn_gets_checking_then_pending(self):
        # Fragments on separate lines (a same-line split is now
        # reconstructed into the whole txn by v1.2.13 line-joining).
        ocr = _ocr(10000, raw_text="0100999888\n7777666555")
        self._photo_with_ocr(ocr)
        self.assertTrue(any("Admin ကိုယ်တိုင်" in t
                            and "စစ်ဆေးနေပါတယ်" in t
                            for t in self._edited_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 1)

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_fresh_slip_gets_key(self, _mock_issue):
        self._callback("buy:s:SG")
        self._callback("buy:m:3")
        self._callback("name:use")
        ocr = _ocr(10000, raw_text="01009998887776665555")
        self._photo_with_ocr(ocr)
        self.assertTrue(any("<pre>" in t and "ss://" in t
                            for _c, t, _k in self.bot.sent))
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertFalse(self._customer().get("checking_slip"))

class TestV1213(FlowTestCase):
    """v1.2.13 — live 2026-12-04 01:18: the clear Kyaw Myo Lynn
    slip escalated on v1.2.12 as 'NO TXN EXTRACTED — qr=none'
    (the bot read amount/date/recipient but no txn), the /pending
    nag pushed /ok on that unverified slip, and the buyer only
    ever saw the 'checking' ack and then silence."""

    def test_fragment_slip_rejected_as_reused_with_full_txn(self):
        # The live slip, re-sent: the bot must now extract the
        # complete txn (all OCR variants) and REJECT it as reused
        # with the txn named — never escalate it as "no txn".
        self._photo(FRAGMENT_SLIP)
        self.assertTrue(any("ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        self.assertTrue(any("REUSED TXN 01004354071028280707" in t
                            for t in self._owner_texts()))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertFalse(any("<pre>" in t and "ss://" in t
                             for t in self._customer_texts()))

    def test_gate6_ack_says_owner_checking_and_diag(self):
        # A slip the bot genuinely cannot read: the buyer is told
        # the OWNER is verifying it (no key promised), and the
        # owner escalation shows the OCR line as the bot read it.
        ocr = _ocr(10000, confident=True,
                   raw_text="KBZPay E-Receipt -10,000.00 Ks",
                   diag_line="sk : 0100435407 1028280707")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=ocr):
            self._photo(SLIP)
        self.assertTrue(any("Admin ကိုယ်တိုင်" in t
                            and "စစ်ဆေးနေပါတယ်" in t
                            for t in self._edited_texts()))
        self.assertFalse(any("ရတာနဲ့ ကီးလေး ပို့ပေးပါ့မယ်" in t
                             for t in self._customer_texts()))
        caps = [c or "" for c in self._owner_photo_captions()]
        self.assertTrue(any("NO TXN EXTRACTED" in c for c in caps))
        self.assertTrue(any("diag: sk : 0100435407 1028280707" in c
                            for c in caps))
        # The escalation caption never pushes /ok alone.
        self.assertFalse(any("— /ok နှိပ်ပေးရင် ကီးလေး ထုတ်ပေးပါ့မယ်" in c
                             for c in caps))

    def _seed_pending(self, pid, ocr):
        self.st["pending_slips"].append({
            "id": pid, "user_id": 999001, "name": "Tester",
            "reason": "NO TXN EXTRACTED — verify with vision",
            "ocr": ocr, "queued_ms": _now_ms() - 11 * 60 * 1000})

    def test_no_txn_nag_is_neutral_with_caution(self):
        # The nag for an unverified slip names /no as well as /ok,
        # says plainly the slip could not be verified, and never
        # says "approve with /ok".
        self._seed_pending(1, {"amount_ks": 10000})
        asyncio.run(handlers.pending_job(self.ctx))
        owner = self._owner_texts()
        nag = [t for t in owner if "၁၀ မိနစ်ကျော်" in t]
        self.assertEqual(len(nag), 1)
        self.assertIn("/ok 1 SG 3", nag[0])
        self.assertIn("/no 1", nag[0])
        self.assertIn("စစ်မရခဲ့ဘူးဗျ", nag[0])
        self.assertNotIn("လို့ အတည်ပြုပေးပါဗျ", nag[0])

    def test_clean_pending_nag_is_neutral(self):
        # A slip the fraud check calls clean still gets its
        # reminder — but neutrally, /ok and /no both named.
        self._seed_pending(1, {
            "amount_ks": 10000, "date": "03/12/2026",
            "recipient": "U Aung Hein Soe", "confident": True,
            "qr_text": None, "qr_check": "none", "qr_date": None,
            "qr_date_mismatch": False, "qr_expired": False,
            "txns": ["01009999999999999999"],
            "txn": "01009999999999999999",
            "txn_complete": "01009999999999999999"})
        asyncio.run(handlers.pending_job(self.ctx))
        nag = [t for t in self._owner_texts() if "၁၀ မိနစ်ကျော်" in t]
        self.assertEqual(len(nag), 1)
        self.assertIn("/ok 1 SG 3", nag[0])
        self.assertIn("/no 1", nag[0])
        self.assertNotIn("လို့ အတည်ပြုပေးပါဗျ", nag[0])

    def test_no_command_tells_buyer(self):
        # /no resolves the pending AND the buyer gets the verdict
        # — never silence after the "checking" ack.
        self._seed_pending(1, {"amount_ks": 10000})
        owner = FakeUser(uid=OWNER_ID, first_name="Owner")
        msg = FakeMessage(text="/no 1")
        upd = FakeUpdate(owner, msg)
        upd.message = msg  # cmd_no reads update.message.text
        asyncio.run(handlers.cmd_no(upd, self.ctx))
        self.assertEqual(len(self.st["pending_slips"]), 0)
        self.assertTrue(any("အဆင်မပြေဖြစ်နေလို့ပါ" in t
                            for t in self._customer_texts()))
        self.assertTrue(any("မထုတ်ဘူးလို့ ပြောလိုက်ပြီဗျ" in t
                            for t in self._owner_texts()))


# ================================================================ v1.3.0
class TestBotStyleV130(FlowTestCase):
    """v1.3.0 (user order 2026-12-19): bot-style Menu + Command
    selling. No human-like free-text conversation."""

    def test_main_menu_labels(self):
        labels = [b.text for row in handlers.MAIN_MENU.inline_keyboard
                  for b in row]
        self.assertEqual(labels, [
            "🛒 Key ဝယ်မယ်", "🔄 သက်တမ်းတိုးမယ်",
            "🔑 ကျွန်တော့်ကီး", "🔀 Server ပြောင်းမယ်",
            "🎁 အစမ်းကီး (Trial)", "💰 ဈေးနှုန်း+ငွေလွှဲနံပါတ်",
            "❓ အကူအညီ (Admin ဆက်သွယ်ရန်)"])

    def test_customer_commands_no_owner_commands(self):
        cmds = [c.command for c in handlers.CUSTOMER_COMMANDS]
        self.assertEqual(cmds, ["start", "menu", "buy", "renew",
                                "mykeys", "change", "trial", "help"])
        owner = [c.command for c in handlers.OWNER_COMMANDS]
        self.assertIn("sales", owner)
        self.assertIn("pending", owner)

    def test_free_text_gets_one_menu_message(self):
        self._text("မင်္ဂလာပါ Key ဝယ်ချင်လို့ပါ")
        self.assertEqual(len(self.bot.sent), 1)
        _chat, text, kwargs = self.bot.sent[0]
        self.assertIn("Menu လေးကနေ", text)
        self.assertIs(kwargs.get("reply_markup"), handlers.MAIN_MENU)

    def test_start_is_menu_only(self):
        asyncio.run(handlers.cmd_start(self._update("/start"), self.ctx))
        self.assertEqual(len(self.bot.sent), 1)
        self.assertIn("Menu လေးကနေ", self.bot.sent[0][1])
        self.assertNotIn("<pre>", self.bot.sent[0][1])

    def test_buy_flow_server_months_name_payment(self):
        q = self._callback("menu:buy")
        self.assertIn("ဘယ်ဆာဗာလေး ဝယ်ချင်လဲခင်ဗျ", q.edited[-1][0])
        q = self._callback("buy:s:JP")
        self.assertIn("သက်တမ်း", q.edited[-1][0])
        q = self._callback("buy:m:2")
        self.assertIn("Key နာမည်", q.edited[-1][0])
        # Typed English name completes the step.
        self._text("AungAung")
        self.assertEqual(self._customer().get("key_name"), "AungAung")
        self.assertTrue(self._customer().get("awaiting_slip"))
        last = self._customer_texts()[-1]
        self.assertIn("JP — 2 လ", last)
        self.assertIn("7,000 ကျပ်", last)
        self.assertIn("KPay", last)
        self.assertIn("Wave", last)
        self.assertIn("Slip ပုံလေး ပို့ပေးပါခင်ဗျ", last)

    def test_buy_back_and_cancel(self):
        self._callback("menu:buy")
        self._callback("buy:s:SG")
        q = self._callback("buy:back:server")
        self.assertIn("ဘယ်ဆာဗာလေး ဝယ်ချင်လဲခင်ဗျ", q.edited[-1][0])
        self._callback("buy:s:TH")
        self._callback("buy:m:1")
        q = self._callback("buy:back:months")
        self.assertIn("သက်တမ်း", q.edited[-1][0])
        q = self._callback("buy:cancel")
        self.assertIn("ပယ်ဖျက်လိုက်ပါပြီ", q.edited[-1][0])
        self.assertNotIn("awaiting_slip", self._customer())
        self.assertNotIn("months", self._customer())

    def test_name_step_rejects_non_english(self):
        self._callback("menu:buy")
        self._callback("buy:s:SG")
        self._callback("buy:m:1")
        self._text("အောင်အောင်")
        self.assertIn("English", self._customer_texts()[-1])
        self.assertEqual(self._customer().get("expecting"), "key_name")

    def test_renew_flow_existing_key(self):
        _seed_issued_key(self.st)
        q = self._callback("menu:renew")
        self.assertIn("သက်တမ်းတိုးပေးရမလဲ", q.edited[-1][0])
        q = self._callback("renew:key:Tester__1_12_2026")
        self.assertIn("သက်တမ်းတိုးမယ်", q.edited[-1][0])
        q = self._callback("buy:m:3")
        # Renew skips the name step, straight to payment.
        self.assertIn("သက်တမ်းတိုး", q.edited[-1][0])
        self.assertIn("Slip ပုံလေး ပို့ပေးပါခင်ဗျ", q.edited[-1][0])
        self.assertTrue(self._customer().get("awaiting_slip"))
        self.assertEqual(self._customer().get("server"), "SG")

    def test_renew_no_key(self):
        q = self._callback("menu:renew")
        self.assertIn("ကီးလေး မတွေ့ဘူး", q.edited[-1][0])

    def test_prices_and_help_and_support(self):
        q = self._callback("menu:prices")
        self.assertIn("၄,၀၀၀ ကျပ်", q.edited[-1][0])
        self.assertIn("KPay", q.edited[-1][0])
        q = self._callback("menu:help")
        self.assertIn("/buy", q.edited[-1][0])
        self.assertIn("@KHP25", q.edited[-1][0])
        q = self._callback("menu:support")
        self.assertIn("စာလေး ရိုက်ပို့ပေးပါ", q.edited[-1][0])
        self._text("Key မချိတ်ဘူး ကူညီပေးပါ")
        self.assertTrue(any("Support" in t and "Key မချိတ်ဘူး" in t
                            for t in self._owner_texts()))
        self.assertIn("Admin ထံ စာလေး ပို့ပေးလိုက်ပါပြီ",
                      self._customer_texts()[-1])

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_slip_status_checking_then_verified(self, _mock_issue):
        self._callback("menu:buy")
        self._callback("buy:s:SG")
        self._callback("buy:m:1")
        self._callback("name:use")
        ocr = _ocr(4000, raw_text="01007776665554443333",
                   qr_text="KPRSC.x", qr_check="match")
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        # Status message sent first, then edited to ✅.
        self.assertTrue(any("Slip လေး လက်ခံရရှိပါပြီ" in t
                            and "စစ်ဆေးနေပါတယ်" in t
                            for t in self._customer_texts()))
        self.assertTrue(any(t.startswith("✅ Slip လေး အတည်ပြုပြီးပါပြီ")
                            for t in self._edited_texts()))
        self.assertEqual(len(self.st["issued_keys"]), 1)

    def test_slip_status_rejected_reused(self):
        ocr = _ocr(10000, raw_text="01004354071028280707")
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        self.assertTrue(any("စစ်ဆေးနေပါတယ်" in t
                            for t in self._customer_texts()))
        self.assertTrue(any(t.startswith("❌ Slip လေး အတည်မပြုနိုင်သေးဘူး")
                            for t in self._edited_texts()))
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertEqual(len(self.st["pending_slips"]), 1)

    def test_slip_status_unclear_goes_pending(self):
        ocr = _ocr(4000, recipient=None, confident=False,
                   raw_text="4,000.00 Ks")
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        self.assertTrue(any(t.startswith("⏳ Slip လေး လက်ခံရရှိပါပြီ")
                            and "Admin ကိုယ်တိုင်" in t
                            for t in self._edited_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertEqual(len(self.st["issued_keys"]), 0)

    def test_non_slip_photo_no_pending(self):
        ocr = _ocr(amount=None, recipient=None, confident=False,
                   raw_text="")
        with mock.patch.object(handlers, "ocr_slip", return_value=ocr):
            self._photo(SLIP)
        self.assertTrue(any("Slip ပုံလေး မဟုတ်ဘူး" in t
                            for t in self._edited_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 0)
        self.assertFalse(self._customer().get("checking_slip"))

    def test_question_gets_commands_menu_only(self):
        # 2026-12-19 02:50: bot answers NO questions — any other
        # message just gets the Commands/Menu back, no forwarding.
        self._text("Outline ကို Smart TV မှာ သုံးလို့ရလား")
        self.assertEqual(len(self.bot.sent), 1)
        _chat, text, kwargs = self.bot.sent[0]
        self.assertIn("Menu လေးကနေ", text)
        self.assertIs(kwargs.get("reply_markup"), handlers.MAIN_MENU)
        self.assertEqual(self._owner_texts(), [])

    def test_plain_free_text_not_forwarded(self):
        self._text("မင်္ဂလာပါ")
        self.assertEqual(self._owner_texts(), [])
        self.assertIn("Menu လေးကနေ", self._customer_texts()[-1])


class TestV140Batch(FlowTestCase):
    """v1.4.0 collecting batch 1-10 (user 2026-12-19)."""

    def test_buy_prompt_and_months_step(self):
        q = self._callback("menu:buy")
        text = q.edited[-1][0]
        self.assertIn("🛒 ဟုတ်ကဲ့ _ SG JP TH ဆာဗာ ၃ ခုထဲက", text)
        self.assertIn("ဘယ်ဆာဗာလေး ဝယ်ချင်လဲခင်ဗျ။", text)
        self.assertIn("ခလုတ်လေးကိုနှိပ်ပြီး ရွေးပေးနော်။", text)
        q = self._callback("buy:s:TH")
        text, kwargs = q.edited[-1]
        self.assertIn("Server: TH 🇹🇭", text)
        self.assertIn("ဘယ်နှစ်လယူမလဲဗျ\nသက်တမ်းလေးရွေးပေးပါနော် 👇",
                      text)
        self.assertNotIn("💰 ဈေးနှုန်း", text)
        labels = [b.text for row in
                  kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn("၄ လ 2000GB — ၁၃,၀၀၀ ကျပ်", labels)
        self.assertIn("၅ လ 2500GB — ၁၆,၀၀၀ ကျပ်", labels)
        self.assertIn("၆ လ 3000GB — ၁၈,၀၀၀ ကျပ်", labels)
        self.assertFalse(any("🇹🇭" in lb for lb in labels))

    def test_payment_text_and_back_button(self):
        self._callback("menu:buy")
        self._callback("buy:s:TH")
        self._callback("buy:m:3")
        q = self._callback("name:use")
        text, kwargs = q.edited[-1]
        self.assertIn("🧾 TH — 3 လ — 10,000 ကျပ်", text)
        self.assertIn("💳 KPay — 09763423467 \n     (U Aung Hein Soe)",
                      text)
        self.assertIn("💳 Wave — 09668560403", text)
        self.assertIn("(Than Zaw Oo)", text)
        self.assertIn('Note မှာ "Payment" လို့ပဲ', text)
        self.assertIn("မိတ်ဆွေနာမည် နဲ့ အဝယ်ကီးလေး", text)
        self.assertIn("ချက်ချင်းထုတ်ပေးပါမယ်နော်။", text)
        datas = [b.callback_data for row in
                 kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertIn("buy:back:months", datas)
        # Back returns to the months step.
        q = self._callback("buy:back:months")
        self.assertIn("ဘယ်နှစ်လယူမလဲဗျ", q.edited[-1][0])

    def test_prices_menu_lists_all_plans(self):
        q = self._callback("menu:prices")
        text = q.edited[-1][0]
        for line in ("၄ လ 2000GB — ၁၃,၀၀၀ ကျပ်",
                     "၅ လ 2500GB — ၁၆,၀၀၀ ကျပ်",
                     "၆ လ 3000GB — ၁၈,၀၀၀ ကျပ်"):
            self.assertIn(line, text)

    def test_change_list_dedupes_and_hides_expired(self):
        now_ms = int(now_mm().timestamp() * 1000)
        future = now_ms + 30 * 86400 * 1000
        self.st["issued_keys"] = [
            {"tag": "A__1_1_2027", "server": "SG",
             "buyer_user_id": self.user.id, "expiry_ms": future,
             "issued_ms": now_ms - 3000, "gb": 400},
            {"tag": "A__1_1_2027", "server": "SG",
             "buyer_user_id": self.user.id, "expiry_ms": future,
             "issued_ms": now_ms - 2000, "gb": 400},
            {"tag": "A__1_1_2027", "server": "SG",
             "buyer_user_id": self.user.id, "expiry_ms": future,
             "issued_ms": now_ms - 1000, "gb": 400},
            {"tag": "B__1_1_2027", "server": "TH",
             "buyer_user_id": self.user.id, "expiry_ms": future,
             "issued_ms": now_ms - 500, "gb": 400},
            {"tag": "Old__1_1_2026", "server": "JP",
             "buyer_user_id": self.user.id,
             "expiry_ms": now_ms - 1000,
             "issued_ms": now_ms - 9000, "gb": 400},
        ]
        asyncio.run(handlers.cmd_change(self._update("/change"),
                                        self.ctx))
        _chat, text, kwargs = self.bot.sent[-1]
        self.assertIn("ပြောင်းပေးရမလဲ", text)
        labels = [b.text for row in
                  kwargs["reply_markup"].inline_keyboard for b in row]
        self.assertEqual(labels.count("A__1_1_2027 (SG)"), 1)
        self.assertIn("B__1_1_2027 (TH)", labels)
        self.assertFalse(any("Old__" in lb for lb in labels))
        self.assertIn("❌ မပြောင်းတော့ဘူး", labels)

    def test_mykeys_dedupes_and_hides_expired(self):
        # User 2026-12-19 05:18: mykeys still showed duplicate old
        # test records; same dedupe+active filter as change/renew,
        # display-only (state records untouched), usage line kept.
        now_ms = int(now_mm().timestamp() * 1000)
        future = now_ms + 30 * 86400 * 1000
        self.st["issued_keys"] = [
            {"tag": "A__1_1_2027", "server": "SG",
             "buyer_user_id": self.user.id, "expiry_ms": future,
             "issued_ms": now_ms - 3000, "gb": 400},
            {"tag": "A__1_1_2027", "server": "SG",
             "buyer_user_id": self.user.id, "expiry_ms": future,
             "issued_ms": now_ms - 2000, "gb": 400},
            {"tag": "A__1_1_2027", "server": "SG",
             "buyer_user_id": self.user.id, "expiry_ms": future,
             "issued_ms": now_ms - 1000, "gb": 400},
            {"tag": "B__1_1_2027", "server": "TH",
             "buyer_user_id": self.user.id, "expiry_ms": future,
             "issued_ms": now_ms - 500, "gb": 400},
            {"tag": "Old__1_1_2026", "server": "JP",
             "buyer_user_id": self.user.id,
             "expiry_ms": now_ms - 1000,
             "issued_ms": now_ms - 9000, "gb": 400},
        ]
        status = (future, 400 * handlers.GB, 0)
        with mock.patch.object(handlers.panels, "get_key_status",
                               return_value=status):
            asyncio.run(handlers.cmd_mykeys(
                self._update("/mykeys"), self.ctx))
        _chat, text, _kwargs = self.bot.sent[-1]
        self.assertEqual(text.count("A__1_1_2027 (SG)"), 1)
        self.assertIn("B__1_1_2027 (TH)", text)
        self.assertNotIn("Old__", text)
        self.assertIn("သုံးပြီး — 0.0GB / 400GB", text)
        self.assertEqual(len(self.st["issued_keys"]), 5)
