#!/usr/bin/env python3
"""AI talk layer tests (v1.2.10) — free Gemini, talk only.

Unit tests use a mocked Gemini transport: no key, no network, no
real credential anywhere. The live call was verified from this VM
with the connector helper (2026-12-03): gemini-flash-lite-latest
returns natural Burmese for a free-form message in ~1.5s (the
helper's own generate call; the raw check also showed the model can
split one reply across several response parts, which _extract_text
joins). v1.2.6 switched the default from gemini-3.5-flash-lite,
which stopped answering (no reply within 30s, live fallback on
"အေးပါ" 2026-12-03 21:50). v1.2.7 (SPEED): the system prompt is
cut 769 -> 686 chars and history 6 -> 3 turns — the bot's real
call with the old prompt took 9.1s live (2026-12-03); the 10s
timeout stays, and AI failures now log one line (reason + ms).

Handler tests drive handlers.on_text with fake Telegram objects
(same harness shape as tests/test_flow.py) and mock handlers.ai_reply.
"""
import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import ai_talk, handlers, state as state_mod  # noqa: E402
from bot import sales_core as core  # noqa: E402

FAKE_KEY = "test-key-not-real"


def _resp(text=None, parts=None):
    if parts is None:
        parts = [{"text": text}] if text is not None else []
    return {"candidates": [{"content": {"parts": parts}}]}


def _fake_post(response=None, exc=None):
    calls = []

    def post(url, payload, timeout):
        calls.append((url, payload, timeout))
        if exc is not None:
            raise exc
        return response

    post.calls = calls
    return post


def _fake_post_seq(steps):
    """A fake transport that runs one step per call: each step is
    either a response dict or an exception to raise. Steps past
    the last repeat the last one."""
    calls = []

    def post(url, payload, timeout):
        calls.append((url, payload, timeout))
        step = steps[min(len(calls) - 1, len(steps) - 1)]
        if isinstance(step, Exception):
            raise step
        return step

    post.calls = calls
    return post


def _http_error(code):
    import io
    import urllib.error
    return urllib.error.HTTPError("https://example.invalid/", code,
                                  "error", {}, io.BytesIO(b""))


class TestAiReply(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(
            os.environ, {"GEMINI_API_KEY": FAKE_KEY})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_success_returns_text_and_posts_to_gemini(self):
        post = _fake_post(_resp("ဟုတ်ကဲ့ဗျ 😊 ကူညီပေးပါ့မယ်နော်။"))
        out = ai_talk.ai_reply("ဖုန်းအသစ်လဲလိုက်လို့ ကီးလေး ပြန်ထည့်ရမလား",
                               _post=post)
        self.assertEqual(out, "ဟုတ်ကဲ့ဗျ 😊 ကူညီပေးပါ့မယ်နော်။")
        self.assertEqual(len(post.calls), 1)
        url, payload, timeout = post.calls[0]
        self.assertEqual(url, ai_talk.gemini_url() + "?key=" + FAKE_KEY)
        self.assertEqual(timeout, ai_talk.AI_TIMEOUT_S)
        self.assertEqual(
            payload["systemInstruction"]["parts"][0]["text"],
            ai_talk.AI_SYSTEM)
        self.assertIn("ဖုန်းအသစ်လဲလိုက်လို့",
                      payload["contents"][0]["parts"][0]["text"])

    def test_history_is_trimmed_to_three_turns(self):
        # v1.2.7: the prompt carries the last 3 turns only — the
        # prompt is the speed cost.
        post = _fake_post(_resp("ရပါတယ်ဗျ 😊"))
        history = [{"role": "user", "text": "မေးခွန်း တစ်ခု"},
                   {"role": "bot", "text": "အဖြေ တစ်ခု"},
                   {"role": "user", "text": "မေးခွန်း နှစ်ခု"},
                   {"role": "bot", "text": "အဖြေ နှစ်ခု"},
                   {"role": "user", "text": "မေးခွန်း သုံးခု"}]
        ai_talk.ai_reply("မေးခွန်း လေးခု", history, _post=post)
        prompt = post.calls[0][1]["contents"][0]["parts"][0]["text"]
        self.assertNotIn("မေးခွန်း တစ်ခု", prompt)
        self.assertNotIn("အဖြေ တစ်ခု", prompt)
        self.assertIn("မေးခွန်း နှစ်ခု", prompt)
        self.assertIn("အဖြေ နှစ်ခု", prompt)
        self.assertIn("မေးခွန်း သုံးခု", prompt)
        self.assertIn("Customer: မေးခွန်း လေးခု", prompt)

    def test_aye_step_by_step_context_survives_three_turns(self):
        # Live case (2026-12-03 22:09-22:13): the user asked
        # "ပြောပြပါ တစ်ဆင့်စီ" then "အေး" — and the AI gave the
        # steps. With 3 turns the step-by-step request must still
        # be in the prompt, or "အေး" loses its context.
        post = _fake_post(_resp("Outline App လေးကို ဦးဆုံး ဖွင့်လိုက်ပါဗျ။"))
        history = [
            {"role": "user", "text": "ကီးထည့်မတတ်ဘူး"},
            {"role": "bot", "text": "Outline App ထဲက '+' ခလုတ်ကို "
                                    "နှိပ်ပြီး ကီးကို ကူးထည့်လိုက်ရုံပါပဲဗျ။"},
            {"role": "user", "text": "ပြောပြပါ တစ်ဆင့်စီ"},
        ]
        out = ai_talk.ai_reply("အေး", history, _post=post)
        prompt = post.calls[0][1]["contents"][0]["parts"][0]["text"]
        self.assertIn("ကီးထည့်မတတ်ဘူး", prompt)
        self.assertIn("ပြောပြပါ တစ်ဆင့်စီ", prompt)
        self.assertIn("Customer: အေး", prompt)
        self.assertEqual(out, "Outline App လေးကို ဦးဆုံး ဖွင့်လိုက်ပါဗျ။")

    def test_system_prompt_covers_what_gb_means(self):
        # v1.2.7, live test 2026-12-03 22:16: "400GB က ဘာလဲ
        # အင်တာနက် Free သုံးရတာလား" got a trial-keys answer
        # instead of an answer. The AI rules must say plainly:
        # GB is the key's usage limit, NOT free internet, and
        # the phone still needs its own internet — and must not
        # deflect a GB question to trial keys.
        # v1.2.8 (user correction 2026-12-03 22:28): NEVER call
        # the GB "data" and NEVER say GB can be bought
        # separately — that made buyers think the 400GB IS
        # mobile data.
        self.assertIn("not free internet", ai_talk.AI_SYSTEM)
        self.assertIn("don't offer trial keys", ai_talk.AI_SYSTEM)
        self.assertIn("usage limit", ai_talk.AI_SYSTEM)
        self.assertIn("never call it 'data'", ai_talk.AI_SYSTEM)
        self.assertIn("never say GB can be bought separately",
                      ai_talk.AI_SYSTEM)
        self.assertNotIn("data ပမာဏ", ai_talk.AI_SYSTEM)

    def test_gb_question_reaches_ai_with_gb_rule(self):
        # The exact live question, via the AI path (a phrasing
        # that misses the rule keywords still reaches Gemini):
        # the prompt carries the question and the system prompt
        # carries the GB rule. v1.2.8: the fake reply uses the
        # corrected wording — usage limit, never "data".
        post = _fake_post(_resp(
            "400GB ဆိုတာ ဒီကီးနဲ့ တစ်လအတွင်း သုံးလို့ရတဲ့ ပမာဏပါဗျ 😊"))
        out = ai_talk.ai_reply(
            "400GB က ဘာလဲ အင်တာနက် Free သုံးရတာလား", _post=post)
        payload = post.calls[0][1]
        self.assertIn("400GB က ဘာလဲ အင်တာနက် Free သုံးရတာလား",
                      payload["contents"][0]["parts"][0]["text"])
        self.assertIn(
            "not free internet",
            payload["systemInstruction"]["parts"][0]["text"])
        self.assertEqual(
            out, "400GB ဆိုတာ ဒီကီးနဲ့ တစ်လအတွင်း သုံးလို့ရတဲ့ ပမာဏပါဗျ 😊")

    def test_api_error_logs_reason_and_elapsed(self):
        # v1.2.7: one log line per failed call — reason + ms — so
        # journalctl shows why a fallback happened. No key or
        # reply text in the line.
        post = _fake_post(exc=Exception("503 Service Unavailable"))
        with self.assertLogs("khp_bot", level="WARNING") as logs:
            self.assertIsNone(ai_talk.ai_reply("hi", _post=post))
        self.assertEqual(len(logs.records), 1)
        msg = logs.records[0].getMessage()
        self.assertIn("failed: Exception", msg)
        self.assertIn("ms", msg)

    def test_dropped_reply_logs_reason(self):
        post = _fake_post(_resp("ကြည့်ပါ https://example.com/page"))
        with self.assertLogs("khp_bot", level="WARNING") as logs:
            self.assertIsNone(ai_talk.ai_reply("hi", _post=post))
        self.assertIn("dropped: link",
                      logs.records[0].getMessage())

    def test_no_key_returns_none_without_calling(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            post = _fake_post(_resp("hi"))
            self.assertIsNone(ai_talk.ai_reply("hi", _post=post))
            self.assertEqual(post.calls, [])

    def test_empty_reply_returns_none(self):
        self.assertIsNone(ai_talk.ai_reply("hi", _post=_fake_post(_resp(""))))
        self.assertIsNone(ai_talk.ai_reply("hi", _post=_fake_post({})))

    def test_multi_part_reply_is_joined(self):
        # Live check 2026-12-03: the model can split one reply
        # across parts — parts[0] alone ends mid-word.
        post = _fake_post(_resp(parts=[{"text": "ဟုတ်ကဲ့ဗျ၊ "},
                                       {"text": "ရပါတယ်နော် 😊"}]))
        self.assertEqual(ai_talk.ai_reply("hi", _post=post),
                         "ဟုတ်ကဲ့ဗျ၊ ရပါတယ်နော် 😊")

    def test_link_or_key_in_reply_is_dropped(self):
        for bad in ("ကီးလေးက ဒီမှာ ss://abc123 ပါ",
                    "ကြည့်ပါ https://example.com/page",
                    "group ကို t.me/khpgcpgroup မှာ ဝင်ပါ",
                    "www.example.com မှာ ကြည့်ပါ"):
            self.assertIsNone(ai_talk.ai_reply("hi", _post=_fake_post(
                _resp(bad))), bad)

    def test_overlong_reply_is_dropped(self):
        self.assertIsNone(ai_talk.ai_reply(
            "hi", _post=_fake_post(_resp("က" * 801))))

    def test_api_error_returns_none(self):
        post = _fake_post(exc=Exception("503 Service Unavailable"))
        self.assertIsNone(ai_talk.ai_reply("hi", _post=post))

    def test_default_model_is_flash_lite_latest(self):
        # v1.2.6: gemini-3.5-flash-lite hangs (verified 2026-12-03);
        # the default is now gemini-flash-lite-latest.
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_MODEL", None)
            self.assertEqual(ai_talk.gemini_model(),
                             "gemini-flash-lite-latest")
            self.assertIn("gemini-flash-lite-latest",
                          ai_talk.gemini_url())
            post = _fake_post(_resp("ရပါတယ်ဗျ 😊"))
            self.assertEqual(ai_talk.ai_reply("hi", _post=post),
                             "ရပါတယ်ဗျ 😊")
            self.assertIn("models/gemini-flash-lite-latest:generateContent",
                          post.calls[0][0])

    def test_gemini_model_env_override(self):
        # A future model switch is a VPS .env edit, not a rebuild.
        with mock.patch.dict(os.environ,
                             {"GEMINI_MODEL": "gemini-flash-latest"}):
            self.assertEqual(ai_talk.gemini_model(), "gemini-flash-latest")
            post = _fake_post(_resp("ရပါတယ်ဗျ 😊"))
            self.assertEqual(ai_talk.ai_reply("hi", _post=post),
                             "ရပါတယ်ဗျ 😊")
            self.assertIn("models/gemini-flash-latest:generateContent",
                          post.calls[0][0])

    def test_empty_env_model_falls_back_to_default(self):
        with mock.patch.dict(os.environ, {"GEMINI_MODEL": ""}):
            self.assertEqual(ai_talk.gemini_model(),
                             "gemini-flash-lite-latest")

    def test_ai_enabled(self):
        self.assertTrue(ai_talk.ai_enabled())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GEMINI_API_KEY", None)
            self.assertFalse(ai_talk.ai_enabled())


class TestAiRetryV1210(unittest.TestCase):
    """v1.2.10 (user 2026-12-03 23:19: "Gemini is useless too, the
    bot is just templates" — when the Gemini call failed, the bot
    fell back to canned template lines): the AI call RETRIES ONCE
    on timeout or server error (5xx) before giving up — one retry
    only, same 10s timeout per attempt, never on a bad/empty reply
    or a 4xx."""

    def setUp(self):
        self._env = mock.patch.dict(
            os.environ, {"GEMINI_API_KEY": FAKE_KEY})
        self._env.start()

    def tearDown(self):
        self._env.stop()

    def test_timeout_then_success_returns_natural_reply(self):
        # Stubbed first call times out, second succeeds: the
        # natural AI reply is returned and the fallback is never
        # used — exactly two calls, both with the 10s timeout.
        natural = "ဟုတ်ကဲ့ဗျ 😊 ဖုန်းအသစ်မှာ ကီးအဟောင်းလေး ပြန်ထည့်ရင် ရပါတယ်ဗျ။"
        post = _fake_post_seq([TimeoutError("timed out"),
                               _resp(natural)])
        out = ai_talk.ai_reply("ဖုန်းအသစ်လဲလိုက်လို့ ကီးလေး ပြန်ထည့်ရမလား",
                               _post=post)
        self.assertEqual(out, natural)
        self.assertEqual(len(post.calls), 2)
        self.assertTrue(all(t == ai_talk.AI_TIMEOUT_S
                            for _u, _p, t in post.calls))

    def test_server_error_503_then_success_retries(self):
        natural = "ရပါတယ်ဗျ 😊"
        post = _fake_post_seq([_http_error(503), _resp(natural)])
        out = ai_talk.ai_reply("hi", _post=post)
        self.assertEqual(out, natural)
        self.assertEqual(len(post.calls), 2)

    def test_both_calls_fail_returns_none_after_one_retry(self):
        # Both attempts time out: None (the caller falls back
        # gracefully) — and exactly TWO calls, never more.
        post = _fake_post_seq([TimeoutError("timed out"),
                               TimeoutError("timed out")])
        self.assertIsNone(ai_talk.ai_reply("hi", _post=post))
        self.assertEqual(len(post.calls), 2)

    def test_bad_reply_never_retried(self):
        # A bad/empty reply is not a transport failure: the call
        # succeeded, the reply was unusable — no second call.
        post = _fake_post_seq([_resp(""), _resp("ရပါတယ်ဗျ 😊")])
        self.assertIsNone(ai_talk.ai_reply("hi", _post=post))
        self.assertEqual(len(post.calls), 1)
        post = _fake_post_seq([_resp("ကြည့်ပါ https://example.com/x"),
                               _resp("ရပါတယ်ဗျ 😊")])
        self.assertIsNone(ai_talk.ai_reply("hi", _post=post))
        self.assertEqual(len(post.calls), 1)

    def test_client_error_400_never_retried(self):
        # A 4xx means the request itself is wrong — retrying it
        # changes nothing.
        post = _fake_post_seq([_http_error(400), _resp("ရပါတယ်ဗျ 😊")])
        self.assertIsNone(ai_talk.ai_reply("hi", _post=post))
        self.assertEqual(len(post.calls), 1)


class TestDecideAiPlugIn(unittest.TestCase):
    """v1.2.5: the pure-unknown fallback is the ai_reply action —
    handlers try Gemini first, then send the same dictated text."""

    def test_pure_unknown_is_ai_reply(self):
        cust = {"name": "Test", "form": None}
        action, replies, _p = core.decide(cust, {"unknown"}, None, None,
                                          None, {})
        self.assertEqual(action, "ai_reply")
        self.assertEqual(
            replies[0],
            "ဟုတ် အစ်ကို/အစ်မ ပြောတာကို နားမလည်လို့ပါခင်ဗျာ။ "
            "ကီးလေး ဝယ်မလား၊ စမ်းသုံးကြည့်မလား၊ ဒါမှမဟုတ် "
            "တစ်ခုခုသိချင်တာရှိရင်လည်း အားမနာတမ်း "
            "မေးလို့ရပါတယ်ခင်ဗျ။")

    def test_greeting_still_gets_intro_not_ai(self):
        cust = {"name": "Test", "form": None}
        action, replies, _p = core.decide(cust, {"greeting"}, None, None,
                                          None, {})
        self.assertNotEqual(action, "ai_reply")
        self.assertIn("KHP - 25 BOT", replies[0])

    def test_buy_never_goes_to_ai(self):
        cust = {"name": "Test", "form": None}
        action, _r, _p = core.decide(cust, {"buy"}, None, None, None, {})
        self.assertNotEqual(action, "ai_reply")


def _decide_ctx(expecting=None, text_months=None, text_server=None):
    return {"has_key": False, "trial_key": False, "awaiting_slip": False,
            "checking_slip": False, "slip_verified": False,
            "expecting": expecting, "text_months": text_months,
            "text_server": text_server, "months_ms": None,
            "server_asked": None, "unpaid_credit": [],
            "plan_fresh": False}


class TestAiReplyThenAsk(unittest.TestCase):
    """v1.2.6: off-topic while a buy choice is pending — the AI
    answers first, then the pending question is re-asked once."""

    def test_off_topic_months_pending(self):
        cust = {"name": "Test", "form": None}
        ctx = _decide_ctx(expecting="months")
        action, replies, _p = core.decide(
            cust, {"unknown"}, None, None, None, ctx)
        self.assertEqual(action, "ai_reply_then_ask")
        self.assertIn("နားမလည်လို့ပါခင်ဗျာ", replies[0])
        self.assertIn("ဘယ်နှစ်လယူမလဲနော်", replies[1])

    def test_off_topic_server_pending(self):
        cust = {"name": "Test", "form": None}
        ctx = _decide_ctx(expecting="server")
        action, replies, _p = core.decide(
            cust, {"unknown"}, None, None, None, ctx)
        self.assertEqual(action, "ai_reply_then_ask")
        self.assertIn("နားမလည်လို့ပါခင်ဗျာ", replies[0])
        self.assertIn("ဆာဗာလေး ရွေးပေးပါဗျ", replies[1])

    def test_live_messages(self):
        # The exact live-test messages (2026-12-03 21:54) that got
        # the bare re-prompt on v1.2.5.
        cust = {"name": "Test", "form": None}
        for msg in ("ဗိုလ်ချုပ်အောင်ဆန်းကိုသိလား", "ပါးရိုက်မယ်"):
            self.assertEqual(core.classify(msg), {"unknown"})
            ctx = _decide_ctx(expecting="months")
            action, _r, _p = core.decide(
                cust, {"unknown"}, None, None, None, ctx)
            self.assertEqual(action, "ai_reply_then_ask")

    def test_swearing_still_rule_apology_not_ai(self):
        # "လီးပါ" classifies as complaint — the RULE apology, never
        # the AI layer. (Determined from the code 2026-12-03.)
        self.assertEqual(core.classify("လီးပါ"), {"complaint"})
        cust = {"name": "Test", "form": None}
        ctx = _decide_ctx(expecting="months")
        action, replies, _p = core.decide(
            cust, {"complaint"}, None, None, None, ctx)
        self.assertEqual(action, "reply_only")
        self.assertIn("စိတ်ဆိုးနေတာ နားလည်ပါတယ်နော်", replies[0])

    def test_valid_months_choice_proceeds_without_ai(self):
        cust = {"name": "Test", "form": None}
        ctx = _decide_ctx(expecting="months", text_months=2)
        action, _r, _p = core.decide(
            cust, core.classify("၂ လ"), 2, None, None, ctx)
        self.assertEqual(action, "ask_server")

    def test_valid_server_choice_proceeds_without_ai(self):
        cust = {"name": "Test", "form": None, "months": 2}
        ctx = _decide_ctx(expecting="server", text_server="SG")
        action, _r, _p = core.decide(
            cust, core.classify("SG"), 2, "SG", None, ctx)
        self.assertEqual(action, "ask_slip")


# ---- handler-level tests (fake Telegram objects) ------------------

class _FakeMessage:
    def __init__(self, text=None, message_id=1):
        self.text = text
        self.photo = []
        self.message_id = message_id

    async def set_reaction(self, *args, **kwargs):
        return None


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append((chat_id, text, kwargs))
        return _FakeMessage(text=text, message_id=len(self.sent))


class _FakeUser:
    def __init__(self, uid=999001, first_name="Tester"):
        self.id = uid
        self.first_name = first_name
        self.username = None


class _FakeChat:
    def __init__(self, uid):
        self.id = uid


class _FakeUpdate:
    def __init__(self, user, message):
        self.effective_user = user
        self.effective_message = message
        self.effective_chat = _FakeChat(user.id)


class _FakeContext:
    def __init__(self, bot, state):
        self.bot = bot
        self.bot_data = {"state": state}


class TestAiHandler(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = state_mod.STATE_PATH
        state_mod.STATE_PATH = os.path.join(self.tmp, "state.json")
        self.st = state_mod.load()
        self.bot = _FakeBot()
        self.user = _FakeUser()
        self.ctx = _FakeContext(self.bot, self.st)

    def tearDown(self):
        state_mod.STATE_PATH = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _text(self, text):
        asyncio.run(handlers.on_text(
            _FakeUpdate(self.user, _FakeMessage(text=text)), self.ctx))

    def _customer(self):
        return self.st["customers"][str(self.user.id)]

    def test_unknown_uses_ai_reply(self):
        msg = "ဖုန်းအသစ်လဲလိုက်လို့ ကီးလေး ပြန်ထည့်ရမလား"
        self.assertEqual(core.classify(msg), {"unknown"})
        ai_text = ("ဟုတ်ကဲ့ဗျ 😊 ဖုန်းအသစ်မှာ Outline app ထဲ "
                   "ကီးအဟောင်းလေး ပြန်ထည့်ရင် ရပါတယ်ဗျ။")
        with mock.patch("bot.handlers.ai_reply", return_value=ai_text):
            self._text(msg)
        self.assertEqual(self.bot.sent[-1][1], ai_text)
        hist = self._customer().get("talk_history", [])
        self.assertEqual(len(hist), 2)
        self.assertEqual(hist[0], {"role": "user", "text": msg})
        self.assertEqual(hist[1], {"role": "bot", "text": ai_text})

    def test_unknown_falls_back_when_ai_unavailable(self):
        with mock.patch("bot.handlers.ai_reply", return_value=None):
            self._text("ထမ")
        sent = self.bot.sent[-1][1]
        self.assertIn("နားမလည်လို့ပါခင်ဗျာ", sent)
        self.assertIn("ကီးလေး ဝယ်မလား", sent)

    def test_rule_intent_never_calls_ai(self):
        with mock.patch("bot.handlers.ai_reply") as m:
            self._text("ဝယ်မယ်")
            self._text("hi")
        m.assert_not_called()
        joined = " ".join(t for _c, t, _k in self.bot.sent)
        self.assertIn("KHP - 25 BOT", joined)

    def test_history_is_capped_at_three_turns(self):
        # v1.2.7: talk_history is capped at 3 turns — the prompt
        # is the speed cost.
        with mock.patch("bot.handlers.ai_reply", return_value="ရပါတယ်ဗျ 😊"):
            for i in range(5):
                self._text(f"စကားအသစ် {i} ပြောချင်တယ်")
        hist = self._customer().get("talk_history", [])
        self.assertEqual(len(hist), 3)

    def test_off_topic_mid_flow_ai_answer_then_reprompt(self):
        # v1.2.6 live case (2026-12-03 21:54): off-topic while the
        # bot waits for months — AI answers, then the months
        # question is re-asked ONCE, and the flow state is kept.
        handlers._customer(self.st, self.user)["expecting"] = "months"
        ai_text = "ဗိုလ်ချုပ်အောင်ဆန်းဆိုတာ မြန်မာ့လွတ်လပ်ရေးဖခင်ကြီးပါဗျ 😊"
        with mock.patch("bot.handlers.ai_reply", return_value=ai_text):
            self._text("ဗိုလ်ချုပ်အောင်ဆန်းကိုသိလား")
        self.assertEqual(self.bot.sent[-2][1], ai_text)
        self.assertIn("ဘယ်နှစ်လယူမလဲနော်", self.bot.sent[-1][1])
        self.assertEqual(self._customer().get("expecting"), "months")

    def test_off_topic_mid_flow_ai_failure_never_uses_generic_fallback(self):
        # (d) v1.2.10: when the AI call fails mid-flow (both
        # attempts — the mocked ai_reply returning None IS the
        # both-failed outcome), the generic "don't understand"
        # fallback must NEVER be sent — a brief ack + the pending
        # question re-asked once, state kept.
        handlers._customer(self.st, self.user)["expecting"] = "months"
        with mock.patch("bot.handlers.ai_reply", return_value=None):
            self._text("ပါးရိုက်မယ်")
        self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ", self.bot.sent[-2][1])
        self.assertEqual(self.bot.sent[-2][1],
                         handlers.MID_FLOW_AI_FAIL_ACK)
        self.assertIn("ဘယ်နှစ်လယူမလဲနော်", self.bot.sent[-1][1])
        self.assertEqual(self._customer().get("expecting"), "months")

    def test_off_topic_mid_flow_ai_failure_server_pending(self):
        # Same, with the server question pending.
        handlers._customer(self.st, self.user)["expecting"] = "server"
        with mock.patch("bot.handlers.ai_reply", return_value=None):
            self._text("ပါးရိုက်မယ်")
        self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ", self.bot.sent[-2][1])
        self.assertEqual(self.bot.sent[-2][1],
                         handlers.MID_FLOW_AI_FAIL_ACK)
        self.assertIn("ဆာဗာလေး ရွေးပေးပါဗျ", self.bot.sent[-1][1])
        self.assertEqual(self._customer().get("expecting"), "server")

    def test_valid_months_choice_mid_flow_no_ai_call(self):
        handlers._customer(self.st, self.user)["expecting"] = "months"
        with mock.patch("bot.handlers.ai_reply") as m:
            self._text("၂ လ")
        m.assert_not_called()
        joined = " ".join(t for _c, t, _k in self.bot.sent)
        self.assertIn("SG", joined)
        self.assertEqual(self._customer().get("expecting"), "server")

    def test_waiting_slip_keeps_bare_reprompt(self):
        # v1.2.6: while a slip is being checked, the pending buy
        # question keeps its OLD bare re-prompt — no AI call, no
        # extra text. The waiting path is untouched.
        cust = handlers._customer(self.st, self.user)
        cust["expecting"] = "months"
        cust["checking_slip"] = True
        update = _FakeUpdate(self.user, _FakeMessage(
            text="ဗိုလ်ချုပ်အောင်ဆန်းကိုသိလား"))
        with mock.patch("bot.handlers.ai_reply") as m:
            answered = asyncio.run(handlers._answer_while_waiting(
                update, self.ctx, self.st, self.user, cust,
                {"unknown"}, "ဗိုလ်ချုပ်အောင်ဆန်းကိုသိလား",
                None, None, None, None))
        m.assert_not_called()
        self.assertTrue(answered)
        self.assertEqual(len(self.bot.sent), 1)
        self.assertIn("ဘယ်နှစ်လယူမလဲနော်", self.bot.sent[0][1])


if __name__ == "__main__":
    unittest.main()
