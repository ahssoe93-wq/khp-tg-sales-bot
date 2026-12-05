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

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return FakeMessage(text=text, message_id=len(self.sent))

    async def send_photo(self, chat_id, photo, caption=None, **kwargs):
        self.photos.append((chat_id, caption))
        return FakeMessage(message_id=len(self.photos))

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


class TestScreenshotReplay(FlowTestCase):
    """The exact 03:26-03:34 live test: /start -> 2 months -> SG ->
    'ကြာလိုက်တာ' -> 'ပို့ထားပြီးပြီလေ' -> 'ပို့ထားပြီးပြီလို့' ->
    'လီးပဲ'. The plan prompt must be sent EXACTLY ONCE."""

    def test_plan_prompt_sent_exactly_once(self):
        asyncio.run(handlers.cmd_start(self._update("/start"), self.ctx))
        self._callback("buy:m:2")
        q = self._callback("buy:s:SG")
        # The ask_slip prompt goes out once, on the server choice.
        self.assertEqual(len(q.edited), 1)
        self.assertIn("2 လ (SG) ယူမယ်နော်", q.edited[0][0])
        self.assertTrue(self._customer().get("awaiting_slip"))
        self._text("ကြာလိုက်တာ")
        self.assertEqual(self.bot.sent[-1][1],
                         "slip လေး ပို့ပေးရင် ချက်ချင်းထုတ်ပေးပါ့မယ်ဗျ 🙏")
        self._text("ပို့ထားပြီးပြီလေ")
        self.assertIn("slip ပုံ မရောက်သေးဘူးဗျ", self.bot.sent[-1][1])
        self._text("ပို့ထားပြီးပြီလို့")
        self.assertIn("slip ပုံ မရောက်သေးဘူး", self.bot.sent[-1][1])
        self._text("လီးပဲ")
        self.assertIn("တောင်းပန်ပါတယ်", self.bot.sent[-1][1])
        # The full plan prompt appears exactly once in the whole
        # conversation (the server-choice edit, not in bot.sent).
        self.assertEqual(self._plan_prompt_count(), 0)
        full = " ".join(t for _c, t, _k in self.bot.sent)
        self.assertNotIn("2 လ (SG) ယူမယ်နော်", full)

    def test_bare_server_answer_asks_slip_once_then_stops(self):
        # Text-only path: "ဝယ်မယ်" -> ask months, "3လ" -> ask
        # server, "JP" -> ask_slip once. Later texts never re-ask.
        self._text("ဝယ်မယ်")
        self.assertTrue(any("ဘယ်နှစ်လယူမလဲ" in t
                            for _c, t, _k in self.bot.sent))
        self._text("3လ")
        self.assertTrue(any("ဘယ်ဆာဗာလေး" in t
                            for _c, t, _k in self.bot.sent))
        self._text("JP")
        self.assertIn("3 လ (JP) ယူမယ်နော်", self.bot.sent[-1][1])
        self.assertTrue(self._customer().get("awaiting_slip"))
        self._text("ဟုတ်ကဲ့")
        self.assertEqual(self.bot.sent[-1][1], "slip လေး ပို့ပေးနော် 🙏")
        self._text("ပို့ထားပြီးပြီ")
        self.assertIn("slip ပုံ မရောက်သေးဘူးဗျ", self.bot.sent[-1][1])


class TestStartTrialCopy(FlowTestCase):
    def test_trial_links_are_one_tap_code_blocks(self):
        asyncio.run(handlers.cmd_start(self._update("/start"), self.ctx))
        chat_id, text, kwargs = self.bot.sent[-1]
        self.assertEqual(kwargs.get("parse_mode"), "HTML")
        for link in TRIAL_LINKS.values():
            self.assertIn(f"<pre>{link}</pre>", text)


class TestIssueOnePass(FlowTestCase):
    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_confident_slip_issues_key_in_one_pass(self, _mock_issue):
        # Fresh confident slip (mocked OCR, fresh txn) + plan preset.
        self._callback("buy:m:3")
        self._callback("buy:s:SG")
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
        self.assertTrue(any("ဘယ်ဆာဗာလေး" in t
                            for _c, t, _k in self.bot.sent))
        self._text("JP")
        key_texts = [t for _c, t, _k in self.bot.sent if "<pre>" in t]
        self.assertEqual(len(key_texts), 1)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertEqual(self.st["issued_keys"][0]["server"], "JP")
        self.assertEqual(self.st["issued_keys"][0]["months"], 2)


class TestCheckingFlow(FlowTestCase):
    def test_how_long_while_checking_gets_varied_then_honest_line(self):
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
        self.assertTrue(any("စစ်ပေးနေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        self.assertTrue(any("🔴 ထူးခြားချက်" in t
                            and "/pending ထဲ ထည့်ထားတယ်" in t
                            and "/ok 1 SG 3" in t
                            for t in self._owner_texts()))
        self._text("ဘယ်လောက်ကြာမလဲ")
        first = self._customer_texts()[-1]
        self.assertNotEqual(first, "စစ်နေတုန်းဗျ၊ ခနလေးဗျ 🙏")
        self.assertNotIn("၄,၀၀၀", first)
        self._text("ကြာလိုက်တာ")
        second = self._customer_texts()[-1]
        self.assertNotEqual(second, first)
        self.assertIn("ပိုင်ရှင် ကိုယ်တိုင်", second)
        # After the honest reply the customer is no longer in the
        # checking loop.
        self.assertFalse(self._customer().get("checking_slip"))
        self.assertTrue(self._customer().get("pending_owner"))

    def test_bare_qr_asks_for_full_slip(self):
        # Real bare-QR photo: decodes, no amount/recipient/date.
        self._callback("buy:m:2")
        self._callback("buy:s:SG")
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
        self.assertTrue(all("စစ်ဆေးနေပါတယ်" not in t
                            for t in self._customer_texts()))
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


class TestLoopFix111(FlowTestCase):
    """v1.1.1 — the user's 03:59 screenshot: after the v1.1 update the
    bot still looped, asking "ဘယ်ဆာဗာလေး ယူမလဲ၊ ဘယ်နှစ်လယူမလဲနော်"
    on "SG", then again on "3", then again on "SG". Root causes: a
    bare "3" was not detected as months, and the final fallback
    re-asked BOTH questions without ever setting expecting. Second
    part: months=2 was STALE from an earlier test session, so the bot
    declared "2 လ (SG) ယူမယ်နော်" when he had only sent "SG"."""

    def _fresh_ocr(self, amount=10000):
        # v1.2.9: a real slip always carries a txn number — a
        # confident slip with no txn is now held for owner review,
        # never auto-issued, so the mock needs one.
        return {"amount_ks": amount, "date": "03/12/2026",
                "recipient": "U Aung Hein Soe",
                "raw_text": "01007776665554443333",
                "confident": True, "qr_text": None,
                "qr_check": "none", "qr_date": None,
                "qr_date_mismatch": False, "qr_expired": False}

    def _no_both_question(self):
        full = " ".join(t for _c, t, _k in self.bot.sent)
        self.assertNotIn("ဘယ်ဆာဗာလေး ယူမလဲ၊ ဘယ်နှစ်လယူမလဲနော်",
                         full)

    def test_user_screenshot_replay(self):
        # /start -> "SG" -> months ONLY -> "3" -> slip prompt ONCE
        # -> slip photo -> key issued. The loop never re-appears.
        asyncio.run(handlers.cmd_start(self._update("/start"), self.ctx))
        self._text("SG")
        self.assertNotIn("ဘယ်ဆာဗာလေး",
                         " ".join(t for _c, t, _k in self.bot.sent))
        self.assertIn("ဘယ်နှစ်လယူမလဲ", self.bot.sent[-1][1])
        self.assertIs(self.bot.sent[-1][2].get("reply_markup"),
                      handlers.MONTHS_KB)
        self.assertEqual(self._customer().get("expecting"), "months")
        self.assertNotIn("2 လ (SG)",
                         " ".join(t for _c, t, _k in self.bot.sent))
        self._text("3")
        self.assertIn("3 လ (SG) ယူမယ်နော်", self.bot.sent[-1][1])
        self.assertEqual(self._plan_prompt_count(), 1)
        self.assertTrue(self._customer().get("awaiting_slip"))
        with mock.patch.object(handlers.panels, "issue_key",
                               return_value=(True, FAKE_LINK, None)):
            with mock.patch.object(handlers, "ocr_slip",
                                   return_value=self._fresh_ocr()):
                self._photo(SLIP)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertEqual(self.st["issued_keys"][0]["server"], "SG")
        self.assertEqual(self.st["issued_keys"][0]["months"], 3)
        self.assertTrue(self.bot.pinned)
        self._no_both_question()
        # Flow flags AND the stored plan are cleared after the issue.
        self.assertNotIn("months", self._customer())
        self.assertNotIn("server", self._customer())
        self._text("ကျေးဇူးပါ")
        self.assertNotIn("slip လေး", self.bot.sent[-1][1])

    def test_start_clears_stale_plan(self):
        # A plan left over from an earlier flow is gone after /start:
        # "JP" must ask months, never declare the old "2 လ (JP)".
        cust = handlers._customer(self.st, self.user)
        cust["months"] = 2
        cust["server"] = "SG"
        asyncio.run(handlers.cmd_start(self._update("/start"), self.ctx))
        self.assertNotIn("months", self._customer())
        self.assertNotIn("server", self._customer())
        self._text("JP")
        self.assertIn("ဘယ်နှစ်လယူမလဲ", self.bot.sent[-1][1])
        self.assertNotIn("2 လ (JP)",
                         " ".join(t for _c, t, _k in self.bot.sent))
        self._no_both_question()

    def test_bare_myanmar_digit_months(self):
        asyncio.run(handlers.cmd_start(self._update("/start"), self.ctx))
        self._text("JP")
        self._text("၃")
        self.assertIn("3 လ (JP) ယူမယ်နော်", self.bot.sent[-1][1])
        self.assertEqual(self._plan_prompt_count(), 1)

    def test_server_then_months_text(self):
        asyncio.run(handlers.cmd_start(self._update("/start"), self.ctx))
        self._text("TH")
        self.assertIn("ဘယ်နှစ်လယူမလဲ", self.bot.sent[-1][1])
        self._text("2 လ")
        self.assertIn("2 လ (TH) ယူမယ်နော်", self.bot.sent[-1][1])
        self.assertEqual(self._plan_prompt_count(), 1)

    def test_server_button_without_months_asks_months(self):
        # Tapping a server button with no months chosen in this flow
        # must ask months — never silently default to 1 month.
        asyncio.run(handlers.cmd_start(self._update("/start"), self.ctx))
        q = self._callback("buy:s:SG")
        self.assertEqual(len(q.edited), 1)
        self.assertIn("ဘယ်နှစ်လယူမလဲ", q.edited[0][0])
        self.assertNotIn("ယူမယ်နော်", q.edited[0][0])
        self.assertIs(q.edited[0][1].get("reply_markup"),
                      handlers.MONTHS_KB)
        self.assertEqual(self._customer().get("expecting"), "months")

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_held_slip_server_button_issues(self, _mock_issue):
        # Slip first (2 months, 7,000 Ks) -> held, server asked ->
        # tapping JP issues at once, no second slip request.
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=self._fresh_ocr(7000)):
            self._photo(SLIP)
        self.assertIn("verified_slip", self._customer())
        self._callback("buy:s:JP")
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertEqual(self.st["issued_keys"][0]["server"], "JP")
        self.assertEqual(self.st["issued_keys"][0]["months"], 2)
        self.assertNotIn("2 လ (JP) ယူမယ်နော်",
                         " ".join(t for _c, t, _k in self.bot.sent))

    def test_small_talk_with_held_slip_never_issues(self):
        # Slip held + a STALE server in state + small talk must NOT
        # issue a key on the stale server.
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=self._fresh_ocr(7000)):
            self._photo(SLIP)
        self.assertIn("verified_slip", self._customer())
        self._customer()["server"] = "SG"  # stale, from an old flow
        self._text("ကြာလိုက်တာ")
        self.assertEqual(len(self.st["issued_keys"]), 0)
        self.assertFalse(any("<pre>" in t
                             for _c, t, _k in self.bot.sent))
        self.assertIn("ချက်ချင်း", self.bot.sent[-1][1])


class TestAwaitingSlipAnswersFlow111(FlowTestCase):
    """v1.1.1 — the user's 04:07-04:08 + 04:13 screenshots: the bot
    was stuck in awaiting_slip (stale, from the earlier test
    session) and answered EVERYTHING with "slip လေး ပို့ပေးနော် 🙏"
    — even questions and accusations — and claimed a slip was being
    checked when nothing was in flight."""

    def _stale_awaiting(self):
        cust = handlers._customer(self.st, self.user)
        cust["months"] = 2
        cust["server"] = "SG"
        cust["awaiting_slip"] = True

    def test_stale_awaiting_slip_conversation(self):
        self._stale_awaiting()
        self._text("ကီးဝယ်ချင်လို့")
        self.assertIn("ဘယ်နှစ်လယူမလဲ", self.bot.sent[-1][1])
        self.assertNotIn("slip လေး ပို့ပေးနော်", self.bot.sent[-1][1])
        self._text("ဘယ်လောက်လဲ")
        self.assertIn("၄,၀၀၀", self.bot.sent[-1][1])
        self.assertNotIn("slip", self.bot.sent[-1][1])
        self._text("ဘာဆာဗာတွေရလဲ")
        last = self.bot.sent[-1][1]
        for srv in ("SG", "JP", "TH"):
            self.assertIn(srv, last)
        self.assertNotIn("slip", last)
        self._text("SG လား")
        recent = " ".join(t for _c, t, _k in self.bot.sent[-2:])
        self.assertIn("SG ယူမယ်နော်", recent)
        self.assertIn("ဘယ်နှစ်လယူမလဲ", recent)
        self._text("နေကောင်းလား")
        self.assertIn("နေကောင်း", self.bot.sent[-1][1])
        self.assertNotIn("slip", self.bot.sent[-1][1])
        self._text("ဘာတွေလဲကွာ")
        self.assertIn("တောင်းပန်ပါတယ်", self.bot.sent[-1][1])
        self.assertNotIn("slip", self.bot.sent[-1][1])
        self._text("ဟုတ်ကဲ့")
        self.assertEqual(self.bot.sent[-1][1], "slip လေး ပို့ပေးနော် 🙏")

    def test_scammer_and_swearing_replies(self):
        self._stale_awaiting()
        self._text("မင်းက လူလိမ်လား")
        self.assertIn("မဟုတ်ပါဘူး", self.bot.sent[-1][1])
        self.assertNotIn("slip လေး ပို့ပေးနော်", self.bot.sent[-1][1])
        self._text("လီး slip လား")
        self.assertIn("တောင်းပန်ပါတယ်", self.bot.sent[-1][1])
        self.assertNotIn("စစ်ပေး", self.bot.sent[-1][1])
        self.assertNotIn("slip လေး ပို့ပေးနော်", self.bot.sent[-1][1])

    def test_troubleshooting_photo_is_not_a_slip(self):
        # Bot asks for an app screenshot -> the photo IS that
        # screenshot: acknowledge + keep troubleshooting (offer the
        # swap), never ask for a payment slip.
        self._text("ချိတ်မရဘူး")
        self.assertIn("screenshot", self.bot.sent[-1][1])
        self.assertTrue(self._customer().get("troubleshooting"))
        app_shot = {"amount_ks": None, "date": None, "recipient": None,
                    "raw_text": "Outline VPN Connected 452 MB",
                    "confident": False, "qr_text": None,
                    "qr_check": "none", "qr_date": None,
                    "qr_date_mismatch": False, "qr_expired": False}
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=app_shot):
            self._photo(SLIP)
        last = self.bot.sent[-1][1]
        self.assertIn("screenshot လေး ရပါပြီဗျ", last)
        self.assertIn("/change", last)
        self.assertNotIn("slip", last)
        self.assertEqual(len(self.st["pending_slips"]), 0)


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


class TestSBHReplayV12(FlowTestCase):
    """v1.2: Soe Tint's first purchase (SBH II, 2026-11-22),
    anonymized — the full back-and-forth, not isolated phrases."""

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_soe_tint_first_purchase(self, _mock_issue):
        self._text("outline key ဝယ်ချင်လို့ပါ ရလားဗျ")
        self.assertTrue(any("ဘယ်နှစ်လယူမလဲ" in t
                            for t in self._customer_texts()))
        # "ဘာ VPN" asks what it IS — explanation first, never
        # straight to the price list.
        self._text("အေး ဘာ VPN နဲ့သုံးရတာလဲ")
        reply = self._customer_texts()[-1]
        self.assertIn("Outline", reply)
        self.assertLess(reply.index("Outline"), reply.index("၄,၀၀၀"))
        # Replacement policy: the Page takes responsibility.
        self._text("ကီးသုံးမရတာ ဘာတာရှိရင် အသစ်လဲပေးလား တာဝန်ယူလား")
        self.assertIn("လဲပေးပါ့မယ်", self._customer_texts()[-1])
        # SG vs JP: recommend SG, offer a free swap if it does not suit.
        self._text("SGနဲ့JPဘယ်ဒါပိုကောင်းလဲ")
        reply = self._customer_texts()[-1]
        self.assertIn("SG", reply)
        self.assertIn("လဲပေး", reply)
        # Name + server + months in one message -> key under that name.
        self._text("KyawZaw SG 2 လစာ")
        self.assertEqual(self._customer().get("key_name"), "KyawZaw")
        self.assertTrue(any("2 လ (SG)" in t
                            for t in self._customer_texts()))
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=_ocr(
                                   7000,
                                   raw_text="01002221110009998888")):
            self._photo(SLIP)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertTrue(
            self.st["issued_keys"][0]["tag"].startswith("KyawZaw__"))
        # First-time buyer gets the how-to (one message, steps in
        # order) after the key, before the thank-you.
        texts = self._customer_texts()
        self.assertTrue(any("COPY CODE" in t for t in texts))
        self.assertTrue(any("ကျေးဇူး" in t for t in texts))


class TestTrialFirstSwapV12(FlowTestCase):
    """v1.2: bought-customer swap — trial keys FIRST, ask which
    server works, THEN swap (delete old first, same name/expiry,
    GB = old - used, apologize)."""

    def test_trial_first_then_swap_to_working_server(self):
        _seed_issued_key(self.st)
        self._text("ချိတ်မရဘူး")
        self.assertIn("Disconnect", self._customer_texts()[-1])
        # Second failure -> trial keys offered, not a straight swap.
        self._text("ချိတ်မရဘူး")
        self.assertTrue(any("<pre>" in t for _c, t, _k in self.bot.sent))
        self.assertTrue(any("ဘယ်ဆာဗာ လိုင်းကောင်းလဲ" in t
                            for t in self._customer_texts()))
        self.assertTrue(self._customer().get("swap_trial"))
        with mock.patch.object(handlers.panels, "find_customer_key",
                               return_value=None), \
            mock.patch.object(
                handlers.panels, "swap_key",
                return_value=(True, FAKE_LINK, "25_12_2026", None)):
            self._text("JP ကောင်းတယ်")
        self.assertTrue(any("အဆင်မပြေခဲ့တာ တောင်းပန်ပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        self.assertEqual(len(self.st["swaps"]), 1)
        self.assertEqual(self.st["swaps"][0]["server_new"], "JP")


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
        self.assertTrue(any("slip မဟုတ်ဘူးဗျ" in t
                            for t in self._customer_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 0)
        self.assertEqual(self._owner_texts(), [])
        self.assertFalse(self._customer().get("checking_slip"))


class TestMultiKeyV12(FlowTestCase):
    """v1.2: two keys in separate messages (SBH II, Khin Hnin Phyu)
    are confirmed together; one combined payment goes MANUAL."""

    def test_two_keys_one_payment_goes_manual(self):
        self._text("AungKaw SG 3လစာ")
        self.assertTrue(any("3 လ (SG)" in t
                            for t in self._customer_texts()))
        self._text("NayWin JP 1လစာ")
        reply = self._customer_texts()[-1]
        self.assertIn("AungKaw", reply)
        self.assertIn("NayWin", reply)
        self.assertIn("14,000", reply)
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=_ocr(14000, confident=False)):
            self._photo(SLIP)
        self.assertTrue(any("MULTI-KEY" in p.get("reason", "")
                            for p in self.st["pending_slips"]))
        self.assertTrue(any("ပိုင်ရှင်ကို စစ်ခိုင်းထားပါတယ်ဗျ" in t
                            for t in self._customer_texts()))


class TestJokeRefusalV12(FlowTestCase):
    """v1.2 (SBH II): a refusal said with a laugh is a joke — light
    reply, key kept. A real refusal deletes the key."""

    def test_joke_keeps_key(self):
        _seed_credit(self.st)
        self._text("မပေးတော့ဘူးကြာ 😄")
        self.assertTrue(any("စတာမှန်းသိပါတယ်နော်" in t
                            for t in self._customer_texts()))
        self.assertFalse(self.st["credit_queue"][0].get("deleted"))

    def test_real_refusal_deletes_key(self):
        _seed_credit(self.st)
        with mock.patch.object(handlers.panels, "delete_on_server",
                               return_value=True):
            self._text("မယူတော့ဘူး")
        self.assertTrue(self.st["credit_queue"][0].get("deleted"))
        self.assertTrue(any("ပိတ်ပေးလိုက်ပါပြီဗျ" in t
                            for t in self._customer_texts()))


class TestDebtAskV12(FlowTestCase):
    def test_debt_ask_itemized(self):
        _seed_credit(self.st, tag="AungKaw__1_12_2026",
                     server="SG", amount=10000)
        _seed_credit(self.st, tag="NayWin__2_12_2026",
                     server="JP", amount=4000)
        self._text("အကြွေးဘယ်လောက်ပေးရမလဲ")
        reply = self._customer_texts()[-1]
        self.assertIn("14,000", reply)
        self.assertIn("AungKaw__1_12_2026", reply)


class TestFirstTimeHowToV12(FlowTestCase):
    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_first_time_gets_how_to(self, _mock_issue):
        self._callback("buy:m:1")
        self._callback("buy:s:SG")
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
        self._callback("buy:m:1")
        self._callback("buy:s:SG")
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
        self._callback("buy:m:1")
        self._callback("buy:s:SG")
        n = len(self.bot.sent)
        self.assertTrue(self._customer().get("awaiting_slip"))
        self.assertEqual(len(self.bot.sent), n)


class TestCreditTomorrowV12(FlowTestCase):
    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_credit_tomorrow_issues_at_once(self, _mock_issue):
        self._text("နောက်နေ့ ငွေလွှဲမယ် ခု ကီးထုတ်ပေးပါ 1 လစာ")
        self.assertTrue(any("ဘယ်ဆာဗာလေး" in t
                            for t in self._customer_texts()))
        self._text("SG")
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertEqual(len(self.st["credit_queue"]), 1)
        self.assertEqual(self.st["credit_queue"][0]["amount_ks"], 4000)


class TestKeyNameV12(FlowTestCase):
    """v1.2 (SBH II): buying for someone else — the bot asks the
    name, then issues the key under it."""

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_name_question_then_issue_under_that_name(self, _mock_issue):
        self._text("မိန်းမအတွက် SG 1လ")
        self.assertTrue(any("နာမည်" in t
                            for t in self._customer_texts()))
        self._text("NawWai")
        self.assertTrue(any("1 လ (SG)" in t
                            for t in self._customer_texts()))
        self.assertEqual(self._customer().get("key_name"), "NawWai")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=_ocr(
                                   4000,
                                   raw_text="01004443332221110000")):
            self._photo(SLIP)
        self.assertTrue(
            self.st["issued_keys"][0]["tag"].startswith("NawWai__"))


class TestIssueFailureV12(FlowTestCase):
    """v1.2: a panel failure never promises a key — the customer gets
    an honest delay, the owner gets the real error, and the slip
    waits in /pending."""

    def test_issue_failure_alerts_owner_no_promise(self):
        self._callback("buy:m:1")
        self._callback("buy:s:SG")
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
        self._callback("buy:m:1")
        self._callback("buy:s:SG")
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
        self.assertIn("ပိုင်ရှင် ကိုယ်တိုင်", self._customer_texts()[-1])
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
    """v1.2 (user 2026-12-03 04:38): checking must be escapable —
    a fresh 'ဝယ်မယ်' starts a fresh buy flow."""

    def test_buy_breaks_out_of_checking(self):
        with mock.patch.object(handlers, "ocr_slip", return_value=_ocr(
                4000, recipient=None, confident=False,
                raw_text="4,000.00 Ks")):
            self._photo(SLIP)
        self.assertTrue(self._customer().get("checking_slip"))
        self._text("ဝယ်မယ်")
        self.assertFalse(self._customer().get("checking_slip"))
        self.assertTrue(any("ဘယ်နှစ်လယူမလဲ" in t
                            for t in self._customer_texts()))
        self._text("SG")
        self.assertTrue(any("ဘယ်နှစ်လယူမလဲ" in t
                            for t in self._customer_texts()))
        self._text("3")
        self.assertTrue(any("3 လ (SG)" in t
                            for t in self._customer_texts()))
        # The checked slip still waits in /pending for the owner's /ok.
        self.assertEqual(len(self.st["pending_slips"]), 1)


class TestCheckingQuestionsV12(FlowTestCase):
    """v1.2 (user 2026-12-03 04:36): the checking gate must not
    swallow real questions — how-to, GB and free-trial answers."""

    def _enter_checking(self):
        with mock.patch.object(handlers, "ocr_slip", return_value=_ocr(
                4000, recipient=None, confident=False,
                raw_text="4,000.00 Ks")):
            self._photo(SLIP)
        self.assertTrue(self._customer().get("checking_slip"))

    def test_how_to_use_answered_while_checking(self):
        self._enter_checking()
        self._text("ဘယ်လိုသုံးရတာလဲ")
        self.assertIn("CONNECT", self._customer_texts()[-1])
        self.assertTrue(self._customer().get("checking_slip"))

    def test_gb_question_answered_while_checking(self):
        self._enter_checking()
        self._text("GB လိုလား")
        self.assertIn("400GB", self._customer_texts()[-1])
        self.assertTrue(self._customer().get("checking_slip"))

    def test_free_question_answered_while_checking(self):
        self._enter_checking()
        self._text("Free လား")
        self.assertIn("အစမ်း", self._customer_texts()[-1])
        self.assertTrue(self._customer().get("checking_slip"))


class TestGibberishV12(FlowTestCase):
    """v1.2 (user 2026-12-03 04:36): gibberish gets a short, varied
    fallback — never the slip nudge, never the checking line, never
    the months/server interrogation."""

    def test_gibberish_fresh_gets_varied_fallback(self):
        # v1.2.4 (user 2026-12-03 18:30, live test "ထမ"): the
        # rotating fallback is replaced by the user's exact wording
        # — gibberish gets the SAME reply every time.
        self._text("Jjg")
        first = self._customer_texts()[-1]
        self.assertIn("ဝယ်မလား", first)
        self._text("okhff")
        second = self._customer_texts()[-1]
        self.assertEqual(second, first)
        for t in (first, second):
            self.assertNotIn("slip လေး ပို့ပေးနော်", t)
            self.assertNotIn("စစ်နေတုန်း", t)
            self.assertNotIn("ဘယ်နှစ်လယူမလဲ", t)

    def test_gibberish_while_awaiting_steers_to_plan(self):
        # v1.2.1: gibberish while a slip is awaited must NOT declare
        # the stored plan (the old test asserted "1 လ (SG)" here —
        # that is the stale-plan bug from the 05:16 live test, where
        # a plain "တာတာပါ" got "3 လ (SG) ယူမယ်နော်"). The rotating
        # fallback answers instead; the plan is never declared.
        self._callback("buy:m:1")
        self._callback("buy:s:SG")
        self._text("ငါမျိုး")
        reply = self._customer_texts()[-1]
        self.assertNotIn("1 လ (SG)", reply)
        self.assertNotIn("slip လေး ပို့ပေးပါဗျ", reply)
        self._text("တတပြီ")
        reply = self._customer_texts()[-1]
        self.assertNotIn("1 လ (SG)", reply)
        self.assertNotIn("slip လေး ပို့ပေးပါဗျ", reply)

    def test_korea_gets_server_only_answer(self):
        self._callback("buy:m:1")
        self._callback("buy:s:SG")
        self._text("korea")
        reply = self._customer_texts()[-1]
        self.assertIn("SG / JP / TH", reply)
        self.assertIn("မရှိပါဘူးဗျ", reply)
        self.assertNotIn("slip လေး ပို့ပေးနော်", reply)

    def test_us_gets_server_only_answer(self):
        # v1.2.3 (live test 2026-12-03 05:57): a bare "US" got the
        # generic fallback; user 2026-12-03 05:59 — SG/JP/TH ပဲရတယ်.
        self._text("US")
        reply = self._customer_texts()[-1]
        self.assertIn("SG / JP / TH", reply)
        self.assertIn("မရှိပါဘူးဗျ", reply)
        self.assertIn("အမေရိက", reply)

    def test_referral_gets_thank_you(self):
        # v1.2.3 (live test 2026-12-03 05:56).
        self._text("သူငယ်ချင်းတွေကို လမ်းညွှန်ပေးလိုက်ပါမယ်")
        reply = self._customer_texts()[-1]
        self.assertIn("ကျေးဇူးတင်ပါတယ်", reply)
        self.assertNotIn("ဝယ်ချင်တာလား", reply)

    def test_already_told_gets_repeat_ask(self):
        # v1.2.3 (Koko Aung 2026-12-01 23:08).
        self._text("ပြောထားတယ်လေ")
        reply = self._customer_texts()[-1]
        self.assertIn("ပြန်ပြောပေး", reply)
        self.assertNotIn("slip လေး", reply)

    def test_renew_flow_asks_months_server_slip(self):
        # v1.2.3 (Gloria 2026-12-02): renewal mirrors the buy flow.
        # (ask_months / ask_server also send a keyboard prompt after
        # the reply, so check across all sent texts, not just last.)
        self._text("သက်တမ်းထပ်တိုးချင်လို့ပါ")
        self.assertTrue(any("တိုးမလဲ" in t
                            for t in self._customer_texts()))
        self._text("3")
        self.assertTrue(any("SG" in t for t in self._customer_texts()))
        self._text("SG")
        reply = self._customer_texts()[-1]
        self.assertIn("slip လေး", reply)

    def test_app_ask_flow(self):
        # v1.2.3 (Kk Kk 2026-12-02).
        self._text("ဘယ် app နဲ့ သုံးရမလဲ")
        reply = self._customer_texts()[-1]
        self.assertIn("Outline VPN", reply)

    def test_same_code_ask_flow(self):
        # v1.2.3 (H Mk 2026-12-03 05:00).
        self._text("Code က အဲ့ code ပဲဆက်သုံးရမှာလား")
        reply = self._customer_texts()[-1]
        self.assertIn("code အသစ်", reply)

    def test_xnxx_fresh_gets_fallback(self):
        self._text("xnxx")
        reply = self._customer_texts()[-1]
        self.assertIn("ဝယ်မလား", reply)
        self.assertNotIn("slip လေး ပို့ပေးနော်", reply)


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
        self.assertTrue(any("slip ပုံမဟုတ်ဘူးဗျ" in t
                            for t in self._customer_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 0)
        self.assertFalse(self._customer().get("checking_slip"))

    def test_random_photo_not_a_slip(self):
        empty = _ocr(amount=None, recipient=None, confident=False,
                     raw_text="")
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=empty):
            self._photo(SLIP)
        self.assertTrue(any("slip ပုံမဟုတ်ဘူးဗျ" in t
                            for t in self._customer_texts()))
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
        self.assertTrue(any("ပိုင်ရှင် ကိုယ်တိုင်" in t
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


class TestStalePlanV121(FlowTestCase):
    """v1.2.1: months/server the customer did not state in THIS
    conversation are never declared — not from a farewell, not
    from a credit question, not from a stale server tap."""

    def _stale_plan(self, months, server):
        cust = handlers._customer(self.st, self.user)
        cust["months"] = months
        cust["server"] = server
        return cust

    def test_farewell_with_stored_plan_never_declares(self):
        # Live bug (a): "တာတာပါ" after failed /ok attempts declared
        # "3 လ (SG) ယူမယ်နော်" from the owner's /ok args.
        cust = self._stale_plan(3, "SG")
        cust["awaiting_slip"] = True
        cust["verified_slip"] = {
            "ocr": {"amount_ks": 10000, "date": "02/12/2026",
                    "recipient": "U Aung Hein Soe"},
            "months": 3}
        self._text("တာတာပါ")
        full = " ".join(self._customer_texts())
        self.assertNotIn("3 လ (SG) ယူမယ်နော်", full)
        self.assertNotIn("slip လေး ပို့ပေးပါဗျ", full)

    def test_credit_question_with_stale_plan_asks_months_only(self):
        # Live bug (b): "အကြွေးရလား" must ask months/server — never
        # declare the stale "2 လ (SG)" or payment details.
        self._stale_plan(2, "SG")
        self._text("အကြွေးရလား")
        full = " ".join(self._customer_texts())
        self.assertIn("ဘယ်ဆာဗာလေး ယူမလဲ", full)
        self.assertNotIn("2 လ (SG) ယူမယ်နော်", full)
        self.assertNotIn("ငွေလွှဲရန်", full)

    def test_fresh_taps_still_declare_plan(self):
        # Positive control: buy:m:2 -> buy:s:SG still declares
        # "2 လ (SG)" + payment details.
        self._callback("buy:m:2")
        q = self._callback("buy:s:SG")
        self.assertEqual(len(q.edited), 1)
        self.assertIn("2 လ (SG) ယူမယ်နော်", q.edited[0][0])
        self.assertIn("ငွေလွှဲရန်", q.edited[0][0])

    def test_stale_months_tap_asks_months_only(self):
        # months=2 stamped 31 minutes ago (stale) + SG tap: ask
        # months, never declare the plan.
        cust = self._stale_plan(2, "SG")
        cust["months_ms"] = (int(now_mm().timestamp() * 1000)
                             - 31 * 60 * 1000)
        cust["expecting"] = "server"
        q = self._callback("buy:s:SG")
        self.assertIn("ဘယ်နှစ်လယူမလဲ", q.edited[0][0])
        self.assertNotIn("2 လ (SG) ယူမယ်နော်", q.edited[0][0])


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
        self._callback("buy:m:3")
        self._callback("buy:s:SG")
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
        self._callback("buy:m:3")
        self._callback("buy:s:SG")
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
        self.assertTrue(any("စစ်ပေးနေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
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
class TestPaymentAckV1210(FlowTestCase):
    """v1.2.10 — payment questions + bare acks + mid-flow AI
    failure, live 2026-12-03 23:16-23:17. All rule-based: no AI
    call is made for a payment question or a bare ack, and a
    mid-flow AI failure never yields the generic fallback."""

    def test_payment_question_mid_flow_no_ai_call(self):
        # (b) The exact live case: "ကီးဝယ်မယ်" then
        # "ဘာနဲ့ငွေပို့ရမလဲ" — payment details first, pending
        # months question re-asked once, state kept, no AI call.
        handlers._customer(self.st, self.user)["expecting"] = "months"
        with _no_gemini():
            self._text("ဘာနဲ့ငွေပို့ရမလဲ")
        self.assertIn("09763423467", self.bot.sent[-2][1])
        self.assertIn("09668560403", self.bot.sent[-2][1])
        self.assertIn("ဘယ်နှစ်လယူမလဲနော်", self.bot.sent[-1][1])
        self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ",
                         " ".join(t for _c, t, _k in self.bot.sent))
        self.assertEqual(self._customer().get("expecting"), "months")

    def test_payment_question_standalone_no_ai_call(self):
        # (a) Standalone payment question: payment details, no AI.
        with _no_gemini():
            self._text("ဘာနဲ့ငွေပို့ရမလဲ")
        self.assertIn("09763423467", self.bot.sent[-1][1])
        self.assertIn("09668560403", self.bot.sent[-1][1])
        self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ", self.bot.sent[-1][1])

    def test_bare_ae_gets_ack_no_ai_call(self):
        # (c) A bare "အေး": short ack, no AI call, no fallback,
        # no buy-flow trigger.
        with _no_gemini():
            self._text("အေး")
        self.assertEqual(len(self.bot.sent), 1)
        reply = self.bot.sent[0][1]
        self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ", reply)
        self.assertNotIn("ဘယ်နှစ်လယူမလဲနော်", reply)
        self.assertNotIn("ဆာဗာလေး", reply)
        self.assertLess(len(reply), 30)

    def test_payment_while_waiting_answered_no_reask(self):
        # A payment question while a slip is being checked: the
        # payment details are answered, the pending buy question
        # is NOT re-asked, the waiting state is untouched.
        cust = handlers._customer(self.st, self.user)
        cust["checking_slip"] = True
        update = self._update("ဘာနဲ့ငွေပို့ရမလဲ")
        with _no_gemini():
            answered = asyncio.run(handlers._answer_while_waiting(
                update, self.ctx, self.st, self.user, cust,
                {"payment_methods"}, "ဘာနဲ့ငွေပို့ရမလဲ",
                None, None, None, None))
        self.assertTrue(answered)
        self.assertEqual(len(self.bot.sent), 1)
        self.assertIn("09763423467", self.bot.sent[0][1])
        self.assertIn("09668560403", self.bot.sent[0][1])
        self.assertTrue(cust.get("checking_slip"))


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
        self.assertTrue(any("စစ်ပေးနေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))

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
        self._callback("buy:m:3")
        self._callback("buy:s:SG")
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


class TestPayShorthandV1211(FlowTestCase):
    """v1.2.11 (live 2026-12-03 23:31): "ဖေး" (pay shorthand) and a
    bare "နံပါတ်" bypassed the payment rule and got a vague AI
    deflection / the fallback instead of the numbers. A payment
    question is a rule — it must NEVER fall to AI."""

    def test_fay_and_pay_get_numbers_no_ai(self):
        for text in ("ဖေး", "pay", "နံပါတ်ပေးပါ"):
            with self.subTest(text=text):
                self.bot.sent.clear()
                with _no_gemini():
                    self._text(text)
                self.assertTrue(any("09763423467" in t
                                    and "09668560403" in t
                                    for t in self._customer_texts()))
                self.assertFalse(any("နားမလည်လို့ပါခင်ဗျာ" in t
                                     for t in self._customer_texts()))


class TestTrialBotChatV1211(FlowTestCase):
    """v1.2.11 (live 2026-12-03 23:32): "အစမ်းကီးပေးပါ" got
    "အပေါ်က auto-reply စာထဲမှာ ပါပါတယ်" — WRONG, this chat
    (@KHP_Sales_Bot) has NO auto-reply. The bot serves its OWN
    trial keys directly. And "auto reply စာမတွေ့ဘူး" got the generic
    fallback — a "can't find X" is a request for X itself."""

    def test_trial_ask_serves_own_trial_keys(self):
        with _no_gemini():
            self._text("အစမ်းကီးပေးပါ")
        # An actual trial key/link is served (one-tap code blocks).
        self.assertTrue(any("ss://" in t
                            for t in self._customer_texts()))
        # Never a pointer to an auto-reply that does not exist here.
        self.assertFalse(any("auto-reply" in t or "auto reply" in t
                             for t in self._customer_texts()))

    def test_cant_find_auto_reply_serves_trial_keys(self):
        with _no_gemini():
            self._text("auto reply စာမတွေ့ဘူး")
        self.assertTrue(any("ss://" in t
                            for t in self._customer_texts()))
        self.assertFalse(any("နားမလည်လို့ပါခင်ဗျာ" in t
                             for t in self._customer_texts()))
        self.assertFalse(any("auto-reply" in t or "auto reply" in t
                             for t in self._customer_texts()))


class TestGeminiRemovedV1212(FlowTestCase):
    """v1.2.12 (user order 2026-12-04 ~01:05: "Gemini ဖြုတ်ပေးတော့"):
    the AI talk layer is GONE. No code path may call Gemini — the
    _no_gemini() tripwire fails the test if any HTTP call to
    generativelanguage.googleapis.com is attempted. Pure rules only:
    an unknown message gets the dictated fallback verbatim, and an
    off-topic message mid-buy gets a brief ack + the pending
    question re-asked once, state kept."""

    DICTATED = ("ဟုတ် အစ်ကို/အစ်မ ပြောတာကို နားမလည်လို့ပါခင်ဗျာ။ "
                "ကီးလေး ဝယ်မလား၊ စမ်းသုံးကြည့်မလား၊ ဒါမှမဟုတ် "
                "တစ်ခုခုသိချင်တာရှိရင်လည်း အားမနာတမ်း "
                "မေးလို့ရပါတယ်ခင်ဗျ။")

    def test_unknown_gets_dictated_fallback_no_gemini(self):
        # (a) Pure unknown, no pending question: the dictated
        # wording EXACTLY — no Gemini call, no other text.
        with _no_gemini():
            self._text("မိုးရွာနေလား")
        self.assertEqual(len(self.bot.sent), 1)
        self.assertEqual(self.bot.sent[0][1], self.DICTATED)

    def test_mid_flow_off_topic_ack_and_reask_no_gemini(self):
        # (b) Off-topic while months is pending: brief ack, then
        # the pending question ONCE — never the fallback, state
        # kept, no Gemini call.
        handlers._customer(self.st, self.user)["expecting"] = "months"
        with _no_gemini():
            self._text("မိုးရွာနေလား")
        self.assertEqual(len(self.bot.sent), 2)
        self.assertEqual(self.bot.sent[0][1], "ဟုတ်ကဲ့ဗျ 😊")
        self.assertIn("ဘယ်နှစ်လယူမလဲနော်", self.bot.sent[1][1])
        self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ",
                         " ".join(t for _c, t, _k in self.bot.sent))
        self.assertEqual(self._customer().get("expecting"), "months")

    def test_unknown_while_waiting_gets_fallback_no_gemini(self):
        # (c) Pure unknown while a slip is being checked: the
        # dictated fallback, waiting state untouched, no Gemini.
        cust = handlers._customer(self.st, self.user)
        cust["checking_slip"] = True
        update = self._update("မိုးရွာနေလား")
        with _no_gemini():
            answered = asyncio.run(handlers._answer_while_waiting(
                update, self.ctx, self.st, self.user, cust,
                {"unknown"}, "မိုးရွာနေလား",
                None, None, None, None))
        self.assertTrue(answered)
        self.assertEqual(len(self.bot.sent), 1)
        self.assertEqual(self.bot.sent[0][1], self.DICTATED)
        self.assertTrue(cust.get("checking_slip"))

    def test_ai_talk_module_gone(self):
        # (d) The module itself is deleted — no code path can call
        # it, and handlers no longer expose the AI helpers.
        with self.assertRaises(ImportError):
            import bot.ai_talk  # noqa: F401
        self.assertFalse(hasattr(handlers, "ai_reply"))
        self.assertFalse(hasattr(handlers, "_ai_answer"))
        self.assertFalse(hasattr(handlers, "_ai_answer_or_none"))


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
        self.assertIn("v1.2.16", reply)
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
        self.assertTrue(any("စစ်ပေးနေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 1)

    def test_no_txn_gets_checking_then_pending(self):
        # Fragments on separate lines (a same-line split is now
        # reconstructed into the whole txn by v1.2.13 line-joining).
        ocr = _ocr(10000, raw_text="0100999888\n7777666555")
        self._photo_with_ocr(ocr)
        self.assertTrue(any("စစ်ပေးနေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
        self.assertEqual(len(self.st["pending_slips"]), 1)

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_fresh_slip_gets_key(self, _mock_issue):
        self._callback("buy:m:3")
        self._callback("buy:s:SG")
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
        self.assertTrue(any("ပိုင်ရှင် ကိုယ်တိုင် စစ်ပေးနေပါတယ်ဗျ" in t
                            for t in self._customer_texts()))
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

class TestCreditDurationLatePayV1214(FlowTestCase):
    """v1.2.14, live 2026-12-04 01:42: a credit buyer asked
    "အကြွေးတလအထိရတာလား" and the bot started a sale; then
    "လကုန်မှပေးမယ်" and the bot accepted month-end. Credit is
    3 days max — the question gets the policy, a late date is
    declined, and the credit thank-you names the deadline."""

    def test_duration_question_answers_policy_not_sale(self):
        self._text("အကြွေးတလအထိရတာလား")
        reply = self._customer_texts()[-1]
        self.assertIn("၃ ရက်", reply)
        self.assertNotIn("ယူမယ်နော်", reply)
        self.assertNotIn("SG လား", reply)
        # No server buttons: reply_only sends no keyboard.
        self.assertTrue(all(k.get("reply_markup") is None
                            for _c, _t, k in self.bot.sent))
        # A question must never arm a later credit issue.
        self.assertFalse(self._customer().get("wants_credit"))

    def test_duration_question_digit_form(self):
        self._text("အကြွေး ၁ လအထိရတာလား")
        reply = self._customer_texts()[-1]
        self.assertIn("၃ ရက်", reply)
        self.assertNotIn("ယူမယ်နော်", reply)
        self.assertFalse(self._customer().get("wants_credit"))

    def test_late_pay_declined_with_deadline(self):
        _seed_credit(self.st)
        e = self.st["credit_queue"][0]
        # Fixed deadline so the reply's date is exact.
        import datetime as _dt
        day3 = _dt.datetime(2026, 12, 7, 10, 0, tzinfo=sales_core.MM)
        e["day3_ms"] = int(day3.timestamp() * 1000)
        self._text("လကုန်မှပေးမယ်")
        reply = self._customer_texts()[-1]
        self.assertIn("၃ ရက်", reply)
        self.assertIn("07/12/2026", reply)
        self.assertIn("မရဘူးနော်", reply)
        self.assertNotIn("ရပါတယ်နော်", reply)
        self.assertNotIn("လွှဲပေးလိုက်ပါနော်", reply)
        self.assertFalse(self._customer().get("wants_credit"))

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_credit_issue_records_deadline(self, _mock_issue):
        self._text("နောက်နေ့ ငွေလွှဲမယ် ခု ကီးထုတ်ပေးပါ SG 1 လစာ")
        self.assertEqual(len(self.st["credit_queue"]), 1)
        e = self.st["credit_queue"][0]
        self.assertEqual(e["buyer_user_id"], self.user.id)
        self.assertEqual(e["server"], "SG")
        self.assertEqual(e["amount_ks"], 4000)
        # Deadline is exactly issue + 3 days — one instant for the
        # message and the tracker, never two now_mm() calls.
        self.assertEqual(e["day3_ms"] - e["issued_ms"],
                         3 * 24 * 3600 * 1000)
        self.assertEqual(e["day2_ms"] - e["issued_ms"],
                         2 * 24 * 3600 * 1000)
        self.assertEqual(e["day1_ms"] - e["issued_ms"],
                         1 * 24 * 3600 * 1000)
        self.assertFalse(e.get("paid"))
        self.assertFalse(e.get("deleted"))
        texts = self._customer_texts()
        self.assertTrue(any("၃ ရက်အတွင်း" in t for t in texts))
        self.assertTrue(any("နောက်ဆုံးထား" in t for t in texts))
        self.assertFalse(any("အဆင်ပြေတဲ့အချိန်မှ" in t for t in texts))

    @mock.patch.object(handlers.panels, "issue_key",
                       return_value=(True, FAKE_LINK, None))
    def test_paid_slip_marks_credit_paid(self, _mock_issue):
        # A credit customer who pays must never be day-3 deleted:
        # the paid slip settles the matching credit entry.
        _seed_credit(self.st)  # amount 4000
        self._callback("buy:m:1")
        self._callback("buy:s:SG")
        with mock.patch.object(
                handlers, "ocr_slip",
                return_value=_ocr(4000,
                                  raw_text="01006665554443332222")):
            self._photo(SLIP)
        self.assertEqual(len(self.st["issued_keys"]), 1)
        self.assertTrue(self.st["credit_queue"][0].get("paid"))

    def test_credit_job_day1_reminder_names_deadline(self):
        _seed_credit(self.st)
        e = self.st["credit_queue"][0]
        e["day1_ms"] = _now_ms() - 1000
        e["day2_ms"] = _now_ms() + 24 * 3600 * 1000
        e["day3_ms"] = _now_ms() + 3 * 24 * 3600 * 1000
        with mock.patch.object(handlers.panels, "get_key_status",
                               return_value=None):
            asyncio.run(handlers.credit_job(self.ctx))
        self.assertTrue(e.get("reminded1"))
        texts = [t for c, t, _k in self.bot.sent if c == self.user.id]
        self.assertTrue(any("သတိပေး" in t for t in texts))
        self.assertTrue(any("နောက်ဆုံးထား" in t for t in texts))
        self.assertFalse(e.get("deleted"))


class TestTeachingV1215(FlowTestCase):
    """v1.2.15 — daily teaching 2026-12-04: Dec 3-4 @KHP25 phrases
    replayed end to end through on_text."""

    def test_polite_buy_form_starts_buy_flow(self):
        # Thar Latt 2026-12-03 20:18: "Key အသစ်ဝယ်ပါမယ်".
        self._text("Key အသစ်ဝယ်ပါမယ်")
        self.assertIn("ဘယ်နှစ်လယူမလဲ", self.bot.sent[-1][1])
        self.assertNotIn("နားမလည်လို့", self.bot.sent[-1][1])

    def test_trial_take_starts_buy_flow(self):
        # H Mk 2026-12-03 17:00: "အဲ့တာယူ" after trialing.
        self._text("အဲ့တာယူ")
        self.assertIn("ဘယ်နှစ်လယူမလဲ", self.bot.sent[-1][1])
        self.assertNotIn("နားမလည်လို့", self.bot.sent[-1][1])

    def test_goodbye_while_awaiting_slip(self):
        # "တာတာပါ" mid-buy: farewell, never the slip nudge, never
        # a plan declaration; the waited-for slip stays waited for.
        self._text("ဝယ်မယ်")
        self._text("3လ")
        self._text("SG")
        self.assertTrue(self._customer().get("awaiting_slip"))
        self._text("တာတာပါ")
        self.assertIn("တာတာ", self.bot.sent[-1][1])
        self.assertNotIn("slip လေး ပို့ပေးနော်", self.bot.sent[-1][1])
        self.assertNotIn("ယူမယ်နော်", self.bot.sent[-1][1])
        # The plan prompt appears exactly once in the whole
        # conversation — the legitimate ask_slip prompt, never
        # re-declared by the farewell.
        self.assertEqual(self._plan_prompt_count(), 1)
        self.assertTrue(self._customer().get("awaiting_slip"))

    def test_mytel_question_answers_directly(self):
        # Live 2026-12-03 05:49: "mytel ရလား".
        self._text("mytel ရလား")
        self.assertIn("Mytel Pay မရပါဘူး", self.bot.sent[-1][1])
        self.assertIn("09763423467", self.bot.sent[-1][1])
        self.assertNotIn("နားမလည်လို့", self.bot.sent[-1][1])

    def test_repeat_frustration_asks_to_repeat(self):
        # Nway Oo Aung 2026-12-03 15:00.
        self._text("ခဏခဏ ပြန်ဖြေနေရတယ်")
        self.assertIn("ပြန်ပြောပေးပါလား", self.bot.sent[-1][1])
        self.assertNotIn("နားမလည်လို့", self.bot.sent[-1][1])

    def test_what_are_you_saying_gets_confused_reply(self):
        # H Mk 2026-12-03 17:00: "ဘာတွေပြောနေတာလဲ".
        self._text("ဘာတွေပြောနေတာလဲ")
        self.assertIn("ရှင်းပြတာ မရှင်းဘူး", self.bot.sent[-1][1])
        self.assertNotIn("နားမလည်လို့", self.bot.sent[-1][1])

    def test_which_server_lists_servers(self):
        self._text("ဘယ်ဆာဗာ")
        self.assertIn("ဆာဗာ ၃ ခု", self.bot.sent[-1][1])
        self.assertNotIn("နားမလည်လို့", self.bot.sent[-1][1])
