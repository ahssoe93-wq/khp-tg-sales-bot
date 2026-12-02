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

from bot import handlers, state as state_mod  # noqa: E402
from bot.config import TRIAL_LINKS  # noqa: E402
from bot.sales_core import ocr_slip  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SLIP = os.path.join(HERE, "test_slip_heinh_tet.jpg")
BARE_QR = os.path.join(HERE, "test_bare_qr.png")
FAKE_LINK = ("ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTp0ZXN0cGFzc3dvcmQ"
             "@khp-pre8s.hi-hi.giize.com:1081#SG-Test__3_1_2027")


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
        self.st = state_mod.load()
        self.bot = FakeBot()
        self.user = FakeUser()
        self.ctx = FakeContext(self.bot, self.st)

    def tearDown(self):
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
                     "recipient": "U Aung Hein Soe", "raw_text": "",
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
                     "recipient": "U Aung Hein Soe", "raw_text": "",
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
    def test_how_long_while_checking_gets_checking_line(self):
        unclear = {"amount_ks": None, "date": None, "recipient": None,
                   "raw_text": "", "confident": False, "qr_text": None,
                   "qr_check": "none", "qr_date": None,
                   "qr_date_mismatch": False, "qr_expired": False}
        with mock.patch.object(handlers, "ocr_slip",
                               return_value=unclear):
            self._photo(SLIP)
        # Unclear slip -> escalated to owner, customer told clearly.
        self.assertTrue(self._customer().get("checking_slip"))
        self.assertEqual(len(self.st["pending_slips"]), 1)
        self.assertIn("စစ်ပေးနေပါတယ်ဗျ", self.bot.sent[-1][1])
        self._text("ဘယ်လောက်ကြာမလဲ")
        self.assertEqual(self.bot.sent[-1][1], "စစ်နေတုန်းဗျ၊ ခနလေးဗျ 🙏")
        self.assertNotIn("၄,၀၀၀", self.bot.sent[-1][1])
        self._text("ကြာလိုက်တာ")
        self.assertEqual(self.bot.sent[-1][1], "စစ်နေတုန်းဗျ၊ ခနလေးဗျ 🙏")

    def test_bare_qr_asks_for_full_slip(self):
        # Real bare-QR photo: decodes, no amount/recipient/date.
        self._callback("buy:m:2")
        self._callback("buy:s:SG")
        self._photo(BARE_QR)
        self.assertIn("slip ပုံအပြည့်", self.bot.sent[-1][1])
        self.assertIn("QR လေး ရပါပြီဗျ", self.bot.sent[-1][1])
        self.assertTrue(self._customer().get("awaiting_slip"))
        self.assertFalse(self._customer().get("checking_slip"))
        self.assertEqual(self._customer().get("pending_qr_tid"),
                         "01009998887776665555")
        # No silent escalation for a bare QR.
        self.assertEqual(len(self.st["pending_slips"]), 0)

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
        self.assertIn("QR သက်တမ်းကုန်နေပါတယ်ဗျ", self.bot.sent[-1][1])
        self.assertEqual(len(self.st["pending_slips"]), 0)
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
        self.assertIn("ကီးထုတ်ပြီးသားဖြစ်နေပါတယ်ဗျ",
                      self.bot.sent[-1][1])
        self.assertNotIn("စစ်ဆေးနေပါတယ်", self.bot.sent[-1][1])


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
        return {"amount_ks": amount, "date": "03/12/2026",
                "recipient": "U Aung Hein Soe", "raw_text": "",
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
