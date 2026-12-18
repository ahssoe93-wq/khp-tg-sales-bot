#!/usr/bin/env python3
"""Unit tests for the bot's pure sales logic (no Telegram, no panels).

Run from the repo root:
  python3 -m unittest discover -s tests -v
The Hein Htet slip (tests/test_slip_heinh_tet.jpg) is a REAL KBZPay
receipt — tid 01004354071013373137, 03/12/2026 00:06:46 MM, 10,000 Ks.
"""
import base64
import datetime
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import panels, sales_core as core, testkey  # noqa: E402

SLIP = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    "test_slip_heinh_tet.jpg")


class TestQrPayload(unittest.TestCase):
    def test_kprsc_parse(self):
        r = core.ocr_slip(SLIP)
        payload = core._qr_payload(r.get("qr_text"))
        self.assertIsNotNone(payload)
        self.assertEqual(payload.get("tid"), "01004354071013373137")
        self.assertEqual(payload.get("v"), "1.0")
        # ts = 03/12/2026 00:06:46 Myanmar time
        ts = datetime.datetime.fromtimestamp(
            int(payload["ts"]) / 1000, tz=core.MM)
        self.assertEqual((ts.day, ts.month, ts.year), (3, 12, 2026))

    def test_qr_txn_numbers(self):
        r = core.ocr_slip(SLIP)
        txns = core._qr_txn_numbers(r.get("qr_text"))
        self.assertIn("01004354071013373137", txns)


class TestOcrSlip(unittest.TestCase):
    def test_real_slip(self):
        r = core.ocr_slip(SLIP)
        self.assertEqual(r.get("amount_ks"), 10000)
        self.assertEqual(r.get("recipient"), "U Aung Hein Soe")
        self.assertEqual(r.get("date"), "03/12/2026")
        self.assertTrue(r.get("confident"))
        self.assertEqual(r.get("qr_check"), "match")
        self.assertEqual(r.get("qr_date"), "03/12/2026")
        self.assertFalse(r.get("qr_date_mismatch"))

    def test_doctored_date_would_mismatch(self):
        """Same QR (03/12/2026) with a printed date of 04/12/2026 —
        the comparison ocr_slip uses must flag it."""
        r = core.ocr_slip(SLIP)
        qd = datetime.datetime.strptime(r["qr_date"], "%d/%m/%Y").date()
        pd = datetime.datetime.strptime("04/12/2026", "%d/%m/%Y").date()
        self.assertNotEqual(qd, pd)

    def test_zero_pad_trap(self):
        """'3/12/2026' vs '03/12/2026' is the SAME day — must not flag."""
        qd = datetime.datetime.strptime("03/12/2026", "%d/%m/%Y").date()
        pd = datetime.datetime.strptime("3/12/2026", "%d/%m/%Y").date()
        self.assertEqual(qd, pd)


class TestReuse(unittest.TestCase):
    def test_used_txn_hits(self):
        st = {"issued_keys": []}
        used = core.used_txns(st)
        self.assertIn("01004354071013373137", used)  # Hein Htet
        self.assertIn("01004354041013955344", used)  # Chrissy
        self.assertIn("01004354011014276661", used)  # Ranger

    def test_fresh_txn_misses(self):
        st = {"issued_keys": []}
        self.assertNotIn("01009999999999999999", core.used_txns(st))

    def test_issued_keys_counted(self):
        st = {"issued_keys": [{"txn": "01001111111111111111"}]}
        self.assertIn("01001111111111111111", core.used_txns(st))

    def test_seed_file_counts(self):
        # v1.2.9: the seeded manual-sales record catches a Dec 3
        # manual txn (Kyaw Myo Lynn) with no issued_keys at all.
        st = {"issued_keys": []}
        self.assertIn("01004354071028280707", core.used_txns(st))


class TestClassifyDecide(unittest.TestCase):
    def test_buy_flow(self):
        cust = {"name": "Test", "form": None}
        action, _r, _p = core.decide(cust, {"buy"}, None, None, None, {})
        self.assertEqual(action, "ask_months")
        action, _r, _p = core.decide(cust, {"buy"}, 3, None, None,
                                     {"text_months": 3})
        self.assertEqual(action, "ask_server")

    def test_change_key_intent(self):
        intents = core.classify("ကီးချိန်းချင်တယ်")
        self.assertIn("change_key", intents)
        intents = core.classify("ကီးလဲပေး")
        self.assertIn("change_key", intents)

    def test_slip_confident_with_server_issues(self):
        cust = {"name": "Test", "form": None}
        ocr = {"amount_ks": 10000, "confident": True}
        action, _r, hint = core.decide(cust, {"slip"}, None, "JP", ocr,
                                       {"text_server": "JP"})
        self.assertEqual(action, "issue")
        self.assertEqual(hint, (3, "JP"))

    def test_slip_unconfident_queues(self):
        cust = {"name": "Test", "form": None}
        ocr = {"amount_ks": None, "confident": False}
        action, replies, _p = core.decide(cust, {"slip"}, None, None,
                                          ocr, {})
        self.assertEqual(action, "reply_only")
        self.assertIn("လက်ခံရရှိပါပြီ", replies[0])

    def test_credit_flow(self):
        cust = {"name": "Test", "form": None}
        action, _r, hint = core.decide(cust, {"credit"}, 1, "SG", None,
                                       {"text_months": 1,
                                        "text_server": "SG"})
        self.assertEqual(action, "issue_credit")
        self.assertEqual(hint, (1, "SG"))

    def test_not_working_troubleshoots(self):
        cust = {"name": "Test", "form": None}
        action, replies, _p = core.decide(cust, {"not_working"}, None,
                                          None, None, {"has_key": True})
        self.assertEqual(action, "reply_only")
        self.assertIn("Disconnect", replies[0])


class TestPlanKey(unittest.TestCase):
    def test_tag_format_and_bytes(self):
        cust = {"name": "HeinHtet", "form": None}
        plan = core.plan_key(cust, 3, "JP")
        self.assertTrue(plan["tag"].startswith("HeinHtet__"))
        self.assertEqual(plan["total_gb"], 1500 * core.GB
                         if hasattr(core, "GB") else 1500 * 1073741824)
        self.assertEqual(plan["price"], 10000)

    def test_burmese_name_falls_back_to_ascii(self):
        self.assertEqual(core.clean_tag_name("ခငန"), "Customer")
        self.assertEqual(core.clean_tag_name("KhaNgaNa"), "KhaNgaNa")

    def test_myanmar_time_format(self):
        dt = datetime.datetime(2026, 12, 3, 10, 0, tzinfo=core.MM)
        self.assertEqual(core.fmt_time_mm(dt), "မနက် 10:00")
        dt = datetime.datetime(2026, 12, 3, 15, 30, tzinfo=core.MM)
        self.assertEqual(core.fmt_time_mm(dt), "နေ့လယ် 3:30")
        dt = datetime.datetime(2026, 12, 3, 21, 5, tzinfo=core.MM)
        self.assertEqual(core.fmt_time_mm(dt), "ည 9:05")


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------- v1.1
# Real phrases mined from the daily @KHP25 selling (Dec 1-2 dialogs +
# daily logs). Anonymized: phrases only, no names / phones / txns.
# A phrase that regresses here once broke a real customer conversation.


def _kprsc_text(exp_ms, ts_ms=1796243206000,
                tid="01009998887776665555"):
    """Build a KPRSC QR text with a chosen expiry (epoch ms)."""
    import base64
    import json as _json
    payload = {"v": "1.0", "exp": exp_ms, "tid": tid, "ts": ts_ms,
               "typ": "D"}
    b64 = base64.urlsafe_b64encode(
        _json.dumps(payload).encode()).decode().rstrip("=")
    return "KPRSC." + b64 + ".sig"


class TestRealPhrases(unittest.TestCase):
    """classify() must catch how real customers actually talk."""

    def test_paid_claim_variants(self):
        for t in ("ပို့ထားပြီးပြီလေ", "ပို့ထားပြီးပြီလို့",
                  "ပို့ထားပြီ", "လွှဲထားပြီ", "လွှဲထားတယ်",
                  "ငွေလွှဲပြီးပါပြီနော်", "ပို့ပြီးပါပြီ"):
            self.assertIn("paid_claim", core.classify(t), t)

    def test_how_long_phrases(self):
        for t in ("ဘယ်လောက်ကြာမလဲ", "ကြာလိုက်တာ", "ကြာတယ်",
                  "ဘယ်တော့ရမလဲ", "ကြာနေပြီ"):
            self.assertIn("how_long", core.classify(t), t)

    def test_buy_phrases(self):
        for t in ("ထပ်ဝယ်ချင်လို့ပါရှင်", "Key ဝယ်ချင်လို့ပ့ါ",
                  "Key က ဒီနေ့ကုန်တာဆိုတော့ ထပ်ဝယ်ချင်လို့ပါရှင်",
                  "hi keyဝယ်ချင်လို့ပါ"):
            self.assertIn("buy", core.classify(t), t)

    def test_not_received_phrases(self):
        for t in ("မရသေးဘူးလားနော် 😅", "ကီးမရသေးဘူးနော်",
                  "Key လဲလေးမရသေးလို့ပါဗျ", "Key မရသေးဘူးလား"):
            self.assertIn("key_not_received", core.classify(t), t)

    def test_not_working_phrases(self):
        for t in ("ချိတ်မရဘူး", "ချိတ်မရဘူးဗျ",
                  "ချိတ်မရတော့လို့", "ကိနော်ဝယ်ထားတဲ့ကီကမရတာ"):
            self.assertIn("not_working", core.classify(t), t)

    def test_complaint_phrases(self):
        for t in ("မင်းဟာက အဆင်မပြေပါဘူးကွာ", "လီးပဲ", "ငါလိုးမ"):
            self.assertIn("complaint", core.classify(t), t)
        # A slow-reply complaint is a "how long" question first —
        # decide() answers it with an apology, not the price list.
        self.assertIn("how_long",
                      core.classify("ကြာလိုက်တာ စာပြန်တာကလည်း"))

    def test_works_ok_phrases(self):
        for t in ("အဆင်ပြေသွားပြီ", "အိုခေ သုံးလို့ရတယ်",
                  "သုံးလို့ရတယ်"):
            self.assertIn("works_ok", core.classify(t), t)
        # ... but NOT the negative form.
        self.assertNotIn("works_ok", core.classify("အဆင်မပြေဘူး"))

    def test_multi_device_question(self):
        self.assertIn("multi_device",
                      core.classify("ဖုန်း ၂ လုံးမှာသုံးလို့ရလား"))

    def test_months_from_lasa(self):
        self.assertEqual(core.detect_months("၁လစာပါ"), 1)
        self.assertEqual(core.detect_months("3 လစာ"), 3)

    def test_bare_server_word_is_unknown(self):
        # A bare "JP" carries no intent of its own — the flow state
        # (expecting) decides what it means.
        self.assertEqual(core.classify("JP"), {"unknown"})
        self.assertEqual(core.classify("TH"), {"unknown"})


class TestHowLongDecide(unittest.TestCase):
    def test_checking_slip_gets_checking_line_not_prices(self):
        # v1.2: the checking line VARIES (never the single fixed
        # "စစ်နေတုန်းဗျ" line) and is never the price list.
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"how_long", "price"}, None, None, None,
            {"checking_slip": True})
        self.assertEqual(action, "reply_only")
        self.assertIn(replies[0], [
            "စစ်ကြည့်နေတုန်းပါဗျ — ခဏလေးစောင့်ပေးနော် 🙏",
            "ရတာနဲ့ ချက်ချင်း ကီးလေး ပို့ပေးပါ့မယ်ဗျ — ခနလေးနော် 😊",
            "စစ်နေပါပြီဗျ၊ ပြီးတာနဲ့ ပြောပေးပါ့မယ်နော် 🙏"])
        self.assertNotIn("၄,၀၀၀", replies[0])

    def test_awaiting_slip_gets_instant_issue_promise(self):
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"how_long"}, None, None, None,
            {"awaiting_slip": True})
        self.assertEqual(action, "reply_only")
        self.assertIn("ချက်ချင်း", replies[0])

    def test_no_flow_gets_apology_not_prices(self):
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"how_long", "price"}, None, None, None, {})
        self.assertEqual(action, "reply_only")
        self.assertIn("တောင်းပန်ပါတယ်", replies[0])
        self.assertNotIn("၄,၀၀၀", replies[0])

    def test_price_while_plan_active_keeps_plan(self):
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"price"}, 2, "SG", None, {"awaiting_slip": True})
        self.assertEqual(action, "reply_only")
        self.assertIn("၄,၀၀၀", replies[0])
        # v1.1.1: the price answer must NOT append a slip push.
        self.assertNotIn("slip", replies[0])
        self.assertNotIn("ချက်ချင်း", replies[0])


class TestFlowDecide(unittest.TestCase):
    def test_unknown_with_stored_plan_never_reasks_slip(self):
        cust = {"name": "Test", "form": None}
        action, _r, _p = core.decide(cust, {"unknown"}, 2, "SG",
                                     None, {})
        self.assertNotEqual(action, "ask_slip")

    def test_bare_server_answer_to_expecting_asks_slip_once(self):
        cust = {"name": "Test", "form": None}
        action, replies, _p = core.decide(
            cust, {"unknown"}, 2, "SG", None,
            {"expecting": "server", "text_server": "SG"})
        self.assertEqual(action, "ask_slip")
        self.assertIn("2 လ (SG)", replies[0])

    def test_paid_claim_without_slip_never_issues(self):
        cust = {"name": "Test", "form": None}
        action, replies, _p = core.decide(
            cust, {"paid_claim"}, 2, "SG", None,
            {"text_server": "SG"})
        self.assertNotEqual(action, "issue")
        self.assertIn("slip ပုံ", replies[0])

    def test_paid_claim_with_verified_slip_but_stale_plan_asks_server(self):
        # v1.2.1: a verified slip held + a STORED plan (no fresh
        # piece) must never issue — the stored months/server may be
        # a leftover from an earlier flow (the old test issued from
        # them; that is exactly the stale-plan bug).
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"paid_claim"}, 2, "SG", None,
            {"slip_verified": True})
        self.assertEqual(action, "ask_server")
        self.assertIn("ဘယ်ဆာဗာ", replies[0])

    def test_buy_same_plan_while_awaiting_reconfirms(self):
        # v1.1.1: a buy intent while a slip is awaited must re-check
        # the plan — a stored plan alone is never enough to demand a
        # slip. No fresh piece -> ask months (re-confirm from scratch).
        cust = {"name": "Test", "form": None, "months": 2,
                "server": "SG"}
        action, replies, _p = core.decide(
            cust, {"buy"}, 2, "SG", None, {"awaiting_slip": True})
        self.assertEqual(action, "ask_months")
        self.assertIn("ဘယ်နှစ်လယူမလဲ", replies[0])
        # The same plan restated fresh in this message -> nudge only.
        action, replies, _p = core.decide(
            cust, {"buy"}, 2, "SG", None,
            {"awaiting_slip": True, "text_months": 2,
             "text_server": "SG"})
        self.assertEqual(action, "reply_only")
        self.assertEqual(replies, ["slip လေး ပို့ပေးနော် 🙏"])

    def test_works_ok_reply(self):
        cust = {"name": "Test", "form": None}
        action, replies, _p = core.decide(
            cust, {"works_ok"}, None, None, None, {})
        self.assertEqual(action, "reply_only")
        self.assertIn("ဝမ်းသာ", replies[0])

    def test_multi_device_reply(self):
        cust = {"name": "Test", "form": None}
        action, replies, _p = core.decide(
            cust, {"multi_device"}, None, None, None, {})
        self.assertEqual(action, "reply_only")
        self.assertIn("ဖုန်း ၃ လုံး", replies[0])  # v1.2.17: 3-phone rule


class TestBareDigits111(unittest.TestCase):
    """v1.1.1: a bare digit IS the plan choice."""

    def test_bare_latin_digits(self):
        self.assertEqual(core.detect_months("3"), 3)
        self.assertEqual(core.detect_months(" 2 "), 2)
        self.assertEqual(core.detect_months("1"), 1)

    def test_bare_myanmar_digits(self):
        self.assertEqual(core.detect_months("၃"), 3)
        self.assertEqual(core.detect_months("၂"), 2)
        self.assertEqual(core.detect_months("၁"), 1)

    def test_digit_with_other_words_is_not_months(self):
        self.assertIsNone(core.detect_months("3 ယောက်"))
        self.assertIsNone(core.detect_months("SG 3 ယောက်"))


class TestFreshPlan111(unittest.TestCase):
    """v1.1.1: a stored plan from an earlier flow is STALE — the bot
    must never declare "N လ (SG) ယူမယ်နော်" from it. Only fresh
    pieces (this message, expecting match, or a verified slip held)
    count."""

    def test_bare_server_with_stale_months_asks_months_only(self):
        # The user's 03:59 case: months=2 left over from an earlier
        # test session, customer only typed "SG".
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"unknown"}, 2, "SG", None,
            {"text_server": "SG"})
        self.assertEqual(action, "ask_months")
        self.assertIn("ဘယ်နှစ်လယူမလဲ", replies[0])
        self.assertNotIn("ဘယ်ဆာဗာလေး", replies[0])
        self.assertNotIn("2 လ (SG)", replies[0])

    def test_bare_months_with_stale_server_asks_server_only(self):
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"unknown"}, 3, "JP", None,
            {"text_months": 3})
        self.assertEqual(action, "ask_server")
        self.assertIn("SG", replies[0])
        self.assertIn("ယူမလဲ", replies[0])
        self.assertNotIn("ဘယ်နှစ်လယူမလဲ", replies[0])
        self.assertNotIn("3 လ (JP)", replies[0])

    def test_both_fresh_pieces_ask_slip_once(self):
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"unknown"}, 3, "SG", None,
            {"text_months": 3, "text_server": "SG"})
        self.assertEqual(action, "ask_slip")
        self.assertIn("3 လ (SG)", replies[0])

    def test_both_stored_no_fresh_piece_never_declares_plan(self):
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"unknown"}, 2, "SG", None, {})
        self.assertNotEqual(action, "ask_slip")
        self.assertNotIn("2 လ (SG)", " ".join(replies))

    def test_nothing_known_gets_fallback_not_months_interrogation(self):
        # v1.2 (user 2026-12-03 04:36): gibberish with nothing known
        # gets the short fallback — NEVER the months/server
        # interrogation. (v1.1.1 asked months here; that behaviour
        # is reversed for unparseable messages.)
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"unknown"}, None, None, None, {})
        # v1.2.5: the fallback is the "ai_reply" action (v1.2.12:
        # handlers send this same dictated text verbatim — Gemini
        # removed, no AI call).
        self.assertEqual(action, "ai_reply")
        self.assertIn("ဝယ်မလား", replies[0])
        self.assertNotIn("ဘယ်နှစ်လယူမလဲ", replies[0])
        self.assertNotIn("slip လေး ပို့ပေးနော်", replies[0])

    def test_buy_with_stale_months_asks_months(self):
        # "ဝယ်မယ်" with months=2 left over must not declare "2 လ".
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"buy"}, 2, None, None, {})
        self.assertEqual(action, "ask_months")
        self.assertNotIn("2 လ ယူမယ်နော်", replies[0])

    def test_expecting_match_still_completes_the_plan(self):
        # Bot asked for the server, customer answered "SG" — the
        # months stored from the just-asked question count.
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"unknown"}, 2, "SG", None,
            {"expecting": "server", "text_server": "SG"})
        self.assertEqual(action, "ask_slip")
        self.assertIn("2 လ (SG)", replies[0])


class TestAwaitingSlipAnswers111(unittest.TestCase):
    """v1.1.1: while a slip is awaited the bot answers the actual
    question — never the slip nudge, never a false checking claim."""

    def test_servers_ask_lists_servers(self):
        self.assertIn("servers_ask",
                      core.classify("ဘာဆာဗာတွေရလဲ"))
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"servers_ask"}, None, None, None, {})
        self.assertEqual(action, "reply_only")
        for srv in ("SG", "JP", "TH"):
            self.assertIn(srv, replies[0])
        self.assertNotIn("slip", replies[0])

    def test_how_are_you_gets_warm_reply(self):
        self.assertIn("how_are_you", core.classify("နေကောင်းလား"))
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"how_are_you"}, None, None, None, {})
        self.assertEqual(action, "reply_only")
        self.assertIn("နေကောင်း", replies[0])

    def test_confused_gets_apology_not_plan(self):
        self.assertIn("confused", core.classify("ဘာတွေလဲကွာ"))
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"confused"}, None, None, None, {})
        self.assertEqual(action, "reply_only")
        self.assertIn("တောင်းပန်ပါတယ်", replies[0])
        self.assertNotIn("ဘယ်နှစ်လယူမလဲ", replies[0])

    def test_scammer_accusation_gets_human_answer(self):
        self.assertIn("scammer_ask",
                      core.classify("မင်းက လူလိမ်လား"))
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"scammer_ask"}, None, None, None,
            {"awaiting_slip": True})
        self.assertEqual(action, "reply_only")
        self.assertIn("မဟုတ်ပါဘူး", replies[0])
        self.assertNotIn("slip လေး ပို့ပေးနော်", replies[0])

    def test_complaint_without_checking_never_claims_checking(self):
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"complaint"}, None, None, None, {})
        self.assertEqual(action, "reply_only")
        self.assertIn("တောင်းပန်ပါတယ်", replies[0])
        self.assertNotIn("စစ်ပေး", replies[0])

    def test_complaint_while_checking_keeps_checking_line(self):
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"complaint"}, None, None, None,
            {"checking_slip": True})
        self.assertEqual(action, "reply_only")
        self.assertIn("စစ်ပေးနေပါပြီဗျ", replies[0])

    def test_how_long_without_state_never_claims_checking(self):
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"how_long"}, None, None, None, {})
        self.assertEqual(action, "reply_only")
        self.assertNotIn("စစ်ပေး", replies[0])

    def test_looks_like_question(self):
        self.assertTrue(core.looks_like_question("ဘာတွေလဲကွာ"))
        self.assertTrue(core.looks_like_question("SG လား"))
        self.assertFalse(core.looks_like_question("ဟိုဟာ"))
        self.assertFalse(core.looks_like_question("ဟုတ်ကဲ့"))


class TestQrExpiry(unittest.TestCase):
    def test_valid_qr_not_expired(self):
        # Real Hein Htet payload: exp 02/01/2027.
        r = core.ocr_slip(SLIP)
        self.assertFalse(r.get("qr_expired"))
        self.assertEqual(r.get("qr_exp_date"), "02/01/2027")

    def test_expired_qr_rejected(self):
        past = _kprsc_text(1762000000000)  # 01/11/2025
        expired, date = core.qr_expired(past)
        self.assertTrue(expired)
        self.assertEqual(date, "01/11/2025")

    def test_future_qr_passes(self):
        future = _kprsc_text(1798825006948)  # 02/01/2027
        expired, date = core.qr_expired(future)
        self.assertFalse(expired)
        self.assertEqual(date, "02/01/2027")

    def test_non_kprsc_has_no_expiry(self):
        expired, date = core.qr_expired("https://example.com/x")
        self.assertFalse(expired)
        self.assertIsNone(date)


class TestLearningLogs(unittest.TestCase):
    def test_scrub_removes_phones_txns_links(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            core.log_unknown_phrase(
                "ဟလို 09763423467 နဲ့ 01004354071013373137 "
                "ss://abc@host:1080#x", d)
            lines = open(os.path.join(
                d, "unknown_phrases.jsonl"), encoding="utf-8").read()
        self.assertNotIn("09763423467", lines)
        self.assertNotIn("01004354071013373137", lines)
        self.assertNotIn("ss://", lines)
        self.assertIn("[number]", lines)
        self.assertIn("[link]", lines)

    def test_unknown_log_caps_at_500(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            for i in range(505):
                core.log_unknown_phrase(f"phrase {i}", d)
            lines = open(os.path.join(
                d, "unknown_phrases.jsonl"), encoding="utf-8").readlines()
        self.assertEqual(len(lines), 500)
        self.assertIn("phrase 504", lines[-1])
        self.assertNotIn("phrase 0\n", "".join(lines))

    def test_escalation_log_and_counts(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            core.log_escalation("QR နံပါတ် မကိုက်", "approved", d)
            core.log_escalation("OCR not confident", "rejected", d)
            core.log_escalation("OCR not confident", "approved", d)
            today = datetime.datetime.now(
                core.MM).strftime("%d/%m/%Y")
            self.assertEqual(
                core.count_escalations_today(d, today), (2, 1))
            self.assertEqual(
                core.count_escalations_today(d, "01/01/2000"), (0, 0))

    def test_read_new_unknowns_since(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            t0 = datetime.datetime(2026, 12, 3, 10, 0, tzinfo=core.MM)
            t1 = datetime.datetime(2026, 12, 3, 22, 0, tzinfo=core.MM)
            core.log_unknown_phrase("old one", d, now_dt=t0)
            core.log_unknown_phrase("new one", d, now_dt=t1)
            since = int(t0.timestamp() * 1000)
            self.assertEqual(core.read_new_unknowns(d, since),
                             ["new one"])


class TestSBHIntentsV12(unittest.TestCase):
    """v1.2: SBH II teaching — new intents mined from the SBH II
    inbox (Soe Tint, Khin Hnin Phyu, Tin Myo Naing, Nov 22-23)."""

    def test_line_quality(self):
        self.assertIn("line_quality", core.classify("လိုင်းကောင်းလာ"))
        self.assertIn("line_quality",
                      core.classify("လိုင်းကောင်းလား လိုင်းကောင်းတယ်နော်"))

    def test_which_better(self):
        self.assertIn("which_better",
                      core.classify("SGနဲ့JPဘယ်ဒါပိုကောင်းလဲ"))
        self.assertIn("which_better",
                      core.classify("ဘယ်ဟာ ပိုကောင်းလဲ"))

    def test_key_longevity(self):
        self.assertIn("key_longevity",
                      core.classify("ကီးခဏခဏလဲထိလာ"))
        self.assertIn("key_longevity",
                      core.classify("ခဏခဏလဲရတာလား"))

    def test_trial_wording(self):
        self.assertIn("trial", core.classify("အစမ်းကီးရမလား"))
        self.assertIn("trial", core.classify("အစမ်း ကီးလေး ပေးလား"))

    def test_buy_for_other(self):
        self.assertIn("buy_for_other",
                      core.classify("မိန်းမအတွက် SG 1လ"))
        self.assertIn("buy_for_other",
                      core.classify("သူငယ်ချင်းအတွက် ကီးဝယ်ချင်လို့"))
        self.assertNotIn("buy_for_other", core.classify("SG 1လ"))

    def test_purpose_jp(self):
        self.assertIn("purpose_jp",
                      core.classify("Japan Tiktok အတြက္ ကီးဝယ္လို့ရလား"))
        self.assertNotIn("purpose_jp",
                         core.classify("ဂျပန်သီချင်း နားထောင်ချင်လို့"))

    def test_purpose_th(self):
        self.assertIn("purpose_th",
                      core.classify("Mobile Legend ထိုင်းမှာ ကစားဖို့ ဝယ်လို့ရလား"))
        self.assertNotIn("purpose_th", core.classify("ထိုင်းစာ သင်ချင်လို့"))

    def test_debt_ask(self):
        self.assertIn("debt_ask",
                      core.classify("အကြွေးဘယ်လောက်ပေးရမလဲ"))
        self.assertIn("debt_ask",
                      core.classify("ဟုတ် အကြွေးဘယ်နှစ်ကီးပေးရမလဲ"))

    def test_joke_refusal(self):
        # "မပေးတော့ဘူးကြာ 😄" is a JOKE, not a refusal (SBH II).
        intents = core.classify("မပေးတော့ဘူးကြာ 😄")
        self.assertIn("joke", intents)
        self.assertNotIn("refusal", intents)
        intents = core.classify("မယူတော့ဘူး")
        self.assertIn("refusal", intents)
        self.assertNotIn("joke", intents)

    def test_credit_from_tomorrow(self):
        self.assertIn("credit", core.classify(
            "နောက်နေ့ ငွေလွှဲမယ် ခု ကီးထုတ်ပေးပါ 1 လစာ"))
        self.assertIn("credit", core.classify(
            "မနက်ဖြန် ငွေလွှဲမယ် ခု ကီးထုတ်ပေးပါ တစ်လစာပ့"))

    def test_what_is_vpn(self):
        for text in ("ဘာ VPN", "VPN ဆိုတာဘာလဲ", "ဒါ ဘာလဲ",
                     "ဘယ်လို VPN လဲ", "VPN က ဘာလုပ်ပေးလဲ"):
            self.assertIn("what_is_vpn", core.classify(text), text)

    def test_how_to_use(self):
        self.assertIn("how_to_use", core.classify("ဘယ်လိုသုံးရတာလဲ"))
        self.assertIn("how_to_use", core.classify("သုံးနည်းလေး ပြောပြပါ"))

    def test_gb_question(self):
        self.assertIn("gb_question", core.classify("GB လိုလား"))
        self.assertIn("gb_question", core.classify("GB က ဘာလဲ"))
        # Live case (v1.2.7, 2026-12-03 22:16): "400GB က ဘာလဲ
        # အင်တာနက် Free သုံးရတာလား" — "Free" also fires trial,
        # but the question is what GB means.
        self.assertIn(
            "gb_question",
            core.classify("400GB က ဘာလဲ အင်တာနက် Free သုံးရတာလား"))

    def test_server_unavailable(self):
        self.assertEqual(core.detect_unavailable_server("korea"),
                         "ကိုရီးယား")
        self.assertEqual(core.detect_unavailable_server("USA VPN ရလား"),
                         "အမေရိက")
        self.assertIsNone(core.detect_unavailable_server("SG ရလား"))
        self.assertIsNone(core.detect_unavailable_server("JP ဝယ်မယ်"))
        self.assertIn("server_unavailable", core.classify("korea"))

    def test_us_is_server_unavailable(self):
        # v1.2.3 (live test 2026-12-03 05:57): a bare "US" got the
        # generic fallback — "usa" was mapped but the "us" token
        # was not, so the user had to be told SG/JP/TH only by hand.
        self.assertEqual(core.detect_unavailable_server("US"),
                         "အမေရိက")
        self.assertEqual(core.detect_unavailable_server("us နဲ့လဲပေး"),
                         "အမေရိက")
        self.assertIn("server_unavailable", core.classify("US"))
        self.assertIn("server_unavailable",
                      core.classify("us နဲ့လဲပေး"))

    def test_referral(self):
        # v1.2.3 (live test 2026-12-03 05:56): "သူငယ်ချင်းတွေကို
        # လမ်းညွှန်ပေးလိုက်ပါမယ်" got the buy/trial menu.
        self.assertIn("referral", core.classify(
            "သူငယ်ချင်းတွေကို လမ်းညွှန်ပေးလိုက်ပါမယ်"))

    def test_already_told(self):
        # v1.2.3 (Koko Aung 2026-12-01 23:08): "ပြောထားတယ်လေ".
        self.assertIn("already_told", core.classify("ပြောထားတယ်လေ"))
        self.assertIn("already_told", core.classify("ပြောပြီးသားပါ"))

    def test_renew(self):
        # v1.2.3 (Gloria 2026-12-02): "သက်တမ်းထပ်တိုးချင်လို့ပါ".
        self.assertIn("renew", core.classify("သက်တမ်းထပ်တိုးချင်လို့ပါ"))
        self.assertIn("renew", core.classify("သက်တမ်းတိုးချင်တယ်"))

    def test_same_code_ask(self):
        # v1.2.3 (H Mk 2026-12-03 05:00).
        self.assertIn("same_code_ask", core.classify(
            "Code က အဲ့ code ပဲဆက်သုံးရမှာလား"))

    def test_app_ask(self):
        # v1.2.3 (Kk Kk 2026-12-02): "ဘယ် app နဲ့ သုံးရမလဲ".
        self.assertIn("app_ask", core.classify("ဘယ် app နဲ့ သုံးရမလဲ"))


class TestExtractKeyNameV12(unittest.TestCase):
    def test_latin_token_with_plan(self):
        self.assertEqual(core.extract_key_name("KyawZaw SG 2 လစာ"),
                         "KyawZaw")

    def test_name_after_word(self):
        self.assertEqual(core.extract_key_name("JP နာမည် NayLinZaw"),
                         "NayLinZaw")

    def test_no_name_without_token(self):
        self.assertIsNone(core.extract_key_name("SG 1လ"))
        self.assertIsNone(core.extract_key_name("ဝယ်မယ်"))


class TestDecideV12(unittest.TestCase):
    def _decide(self, intents, ctx=None, cust=None):
        cust = cust or {"name": "Test", "form": None}
        return core.decide(cust, intents, None, None, None, ctx or {})

    def test_line_quality_reply(self):
        _a, replies, _p = self._decide({"line_quality"})
        self.assertIn("လိုင်းကောင်းပါတယ်", replies[0])

    def test_which_better_recommends_sg(self):
        _a, replies, _p = self._decide({"which_better"})
        self.assertIn("SG", replies[0])
        self.assertIn("လဲပေး", replies[0])

    def test_key_longevity_reply(self):
        _a, replies, _p = self._decide({"key_longevity"})
        self.assertIn("တစ်လလုံး", replies[0])

    def test_joke_reply_keeps_key(self):
        _a, replies, _p = self._decide({"joke"})
        self.assertIn("စတာမှန်းသိပါတယ်နော်", replies[0])

    def test_debt_ask_with_unpaid(self):
        _a, replies, _p = self._decide(
            {"debt_ask"}, {"unpaid_credit": [
                {"key_tag": "AungKaw__1_12_2026", "server": "SG",
                 "amount_ks": 10000},
                {"key_tag": "NayWin__2_12_2026", "server": "JP",
                 "amount_ks": 4000}]})
        self.assertIn("14,000", replies[0])
        self.assertIn("AungKaw__1_12_2026", replies[0])

    def test_debt_ask_none(self):
        _a, replies, _p = self._decide({"debt_ask"},
                                        {"unpaid_credit": []})
        self.assertIn("အကြွေး ကျန်တာ မရှိပါဘူးဗျ", replies[0])

    def test_buy_for_other_asks_key_name(self):
        action, replies, _p = self._decide({"buy_for_other"})
        self.assertEqual(action, "ask_key_name")
        self.assertIn("နာမည်", replies[0])

    def test_purpose_jp_reply(self):
        _a, replies, _p = self._decide({"purpose_jp"})
        self.assertIn("JP", replies[0])
        self.assertIn("TikTok", replies[0])

    def test_purpose_th_reply(self):
        _a, replies, _p = self._decide({"purpose_th"})
        self.assertIn("TH", replies[0])

    def test_whoami_honest_deflect(self):
        _a, replies, _p = self._decide({"whoami"})
        self.assertIn("အကူလေး", replies[0])
        self.assertNotIn("လူပါဗျ", replies[0])

    def test_ai_question_honest_deflect(self):
        _a, replies, _p = self._decide({"ai_question"})
        self.assertIn("အကူလေး", replies[0])

    def test_not_working_diagnostic_first(self):
        _a, replies, _p = self._decide({"not_working"})
        self.assertIn("ချိတ်လို့ကိုမရတာလား", replies[0])
        self.assertIn("Disconnect", replies[0])
        self.assertIn("screenshot", replies[0])

    def test_what_is_vpn_explanation_before_prices(self):
        _a, replies, _p = self._decide({"what_is_vpn"})
        self.assertIn("Outline", replies[0])
        self.assertIn("၄,၀၀၀", replies[0])
        self.assertLess(replies[0].index("Outline"),
                        replies[0].index("၄,၀၀၀"))
        self.assertIn("ဝယ်ချင်ရင်", replies[0])

    def test_how_to_use_reply(self):
        _a, replies, _p = self._decide({"how_to_use"})
        self.assertIn("CONNECT", replies[0])

    def test_gb_question_reply(self):
        _a, replies, _p = self._decide({"gb_question"})
        self.assertIn("400GB", replies[0])
        # v1.2.7: say plainly it is NOT free internet — the phone
        # still needs its own data/wifi.
        self.assertIn("မဟုတ်ပါဘူး", replies[0])
        self.assertIn("data/wifi", replies[0])
        # v1.2.8 (user correction 2026-12-03 22:28): the GB is
        # the key's monthly usage allowance — NEVER call it
        # "data" and NEVER say GB can be bought separately, or
        # buyers think the 400GB IS mobile data.
        self.assertNotIn("data ပမာဏ", replies[0])
        self.assertNotIn("သပ်သပ် GB ဝယ်စရာ", replies[0])
        self.assertNotIn("ကီးဖိုးထဲမှာ ပါပြီးသား", replies[0])
        self.assertIn("တစ်လအတွင်း သုံးလို့ရတဲ့ ပမာဏ", replies[0])
        self.assertIn("SG / JP / TH", replies[0])

    def test_gb_question_beats_trial(self):
        # v1.2.7, live test 2026-12-03 22:16: "400GB က ဘာလဲ
        # အင်တာနက် Free သုံးရတာလား" got the trial-keys reply
        # instead of an answer — "Free" fires trial, but the GB
        # question must win, and the reply must answer it.
        intents = core.classify(
            "400GB က ဘာလဲ အင်တာနက် Free သုံးရတာလား")
        self.assertIn("gb_question", intents)
        self.assertIn("trial", intents)
        _a, replies, _p = self._decide(intents)
        self.assertIn("400GB", replies[0])
        self.assertIn("မဟုတ်ပါဘူး", replies[0])
        self.assertNotIn("အစမ်းကီး", replies[0])
        # v1.2.8: same GB wording rule as test_gb_question_reply.
        self.assertNotIn("data ပမာဏ", replies[0])
        self.assertNotIn("သပ်သပ် GB ဝယ်စရာ", replies[0])
        self.assertIn("တစ်လအတွင်း သုံးလို့ရတဲ့ ပမာဏ", replies[0])
        self.assertIn("data/wifi", replies[0])

    def test_server_unavailable_reply(self):
        _a, replies, _p = self._decide(
            {"server_unavailable"}, {"server_asked": "ကိုရီးယား"})
        self.assertIn("ကိုရီးယား", replies[0])
        self.assertIn("SG / JP / TH", replies[0])

    def test_server_unavailable_beats_swap_ask(self):
        # v1.2.3: "us နဲ့လဲပေး" must answer "US ဆာဗာ မရှိဘူး",
        # not start a swap — even for a customer who owns a key
        # (user 2026-12-03 05:59: SG/JP/TH ပဲရတယ်).
        action, replies, _p = self._decide(
            {"swap_ask", "server_unavailable"},
            {"server_asked": "အမေရိက", "has_key": True})
        self.assertEqual(action, "reply_only")
        self.assertIn("အမေရိက", replies[0])
        self.assertIn("မရှိပါဘူးဗျ", replies[0])
        self.assertNotIn("လဲပေးရမလဲ", replies[0])

    def test_referral_thanks_not_menu(self):
        _a, replies, _p = self._decide({"referral"})
        self.assertIn("ကျေးဇူးတင်ပါတယ်", replies[0])
        self.assertNotIn("ဝယ်ချင်တာလား", replies[0])
        self.assertNotIn("အစမ်းကီး", replies[0])

    def test_already_told_asks_repeat(self):
        _a, replies, _p = self._decide({"already_told"})
        self.assertIn("ပြန်ပြောပေး", replies[0])
        self.assertNotIn("slip လေး", replies[0])

    def test_renew_asks_months_then_server_then_slip(self):
        action, replies, _p = self._decide({"renew"})
        self.assertEqual(action, "ask_months")
        self.assertIn("တိုးမလဲ", replies[0])
        action, replies, _p = core.decide(
            {"name": "Test", "form": None}, {"renew"}, None, None, None,
            {"text_months": 3})
        self.assertEqual(action, "ask_server")
        self.assertIn("တိုးပေးပါ့မယ်ဗျ", replies[0])
        action, replies, _p = core.decide(
            {"name": "Test", "form": None}, {"renew"}, None, None, None,
            {"text_months": 3, "text_server": "JP"})
        self.assertEqual(action, "ask_slip")
        self.assertIn("တိုးပေးပါ့မယ်ဗျ", replies[0])

    def test_app_ask_names_outline(self):
        _a, replies, _p = self._decide({"app_ask"})
        self.assertIn("Outline VPN", replies[0])
        self.assertIn("Play Store", replies[0])

    def test_same_code_ask_new_code(self):
        _a, replies, _p = self._decide({"same_code_ask"})
        self.assertIn("code အသစ်", replies[0])

    def test_scammer_denial_has_official_channels(self):
        _a, replies, _p = self._decide({"scammer_ask"})
        text = replies[0]
        self.assertIn("Official Channel", text)
        self.assertIn("https://t.me/khpgcpgroup", text)
        self.assertIn("https://t.me/KHP25", text)
        self.assertIn("https://www.facebook.com/114908534546345", text)
        self.assertIn("https://www.facebook.com/1219321591257081", text)
        self.assertIn("KHP CUS GROUP", text)

    def test_unknown_fallback_exact_wording(self):
        # v1.2.4 (user 2026-12-03 18:30, live test "ထမ"): the
        # rotating fallback is replaced by the user's exact wording.
        # No form -> dictated "အစ်ကို/အစ်မ" verbatim; repeated
        # gibberish gets the SAME reply (no rotation). Never the
        # slip nudge, never the checking line, never the
        # months/server interrogation.
        exact = ("ဟုတ် အစ်ကို/အစ်မ ပြောတာကို နားမလည်လို့ပါခင်ဗျာ။ "
                 "ကီးလေး ဝယ်မလား၊ စမ်းသုံးကြည့်မလား၊ ဒါမှမဟုတ် "
                 "တစ်ခုခုသိချင်တာရှိရင်လည်း အားမနာတမ်း "
                 "မေးလို့ရပါတယ်ခင်ဗျ။")
        cust = {"name": "Test", "form": None}
        self.assertEqual(core.classify("ထမ"), {"unknown"})
        _a, r1, _p = core.decide(cust, {"unknown"}, None, None, None,
                                 {})
        _a, r2, _p = core.decide(cust, {"unknown"}, None, None, None,
                                 {})
        self.assertEqual(r1[0], exact)
        self.assertEqual(r2[0], exact)
        self.assertNotIn("slip လေး ပို့ပေးနော်", r1[0])
        self.assertNotIn("စစ်နေတုန်း", r1[0])
        self.assertNotIn("ဘယ်နှစ်လယူမလဲ", r1[0])

    def test_unknown_fallback_uses_known_form(self):
        # form ko/ma -> that address instead of "အစ်ကို/အစ်မ".
        exact_ko = ("ဟုတ် အစ်ကို ပြောတာကို နားမလည်လို့ပါခင်ဗျာ။ "
                    "ကီးလေး ဝယ်မလား၊ စမ်းသုံးကြည့်မလား၊ ဒါမှမဟုတ် "
                    "တစ်ခုခုသိချင်တာရှိရင်လည်း အားမနာတမ်း "
                    "မေးလို့ရပါတယ်ခင်ဗျ။")
        exact_ma = exact_ko.replace("အစ်ကို", "အစ်မ")
        _a, r, _p = core.decide({"name": "T", "form": "ko"},
                                {"unknown"}, None, None, None, {})
        self.assertEqual(r[0], exact_ko)
        _a, r, _p = core.decide({"name": "T", "form": "ma"},
                                {"unknown"}, None, None, None, {})
        self.assertEqual(r[0], exact_ma)

    def test_unknown_with_stored_plan_never_declares(self):
        # v1.2.1: the old behaviour declared the stored plan here
        # ("1 လ (SG) ယူမယ်နော် — slip လေး ပို့ပေးပါဗျ") on ANY
        # unknown message while a slip was awaited — including a
        # plain "တာတာပါ" (bye) after failed /ok attempts. A stored
        # plan is never declared: the fixed fallback answers.
        cust = {"name": "Test", "form": None}
        action, replies, _p = core.decide(
            cust, {"unknown"}, 1, "SG", None, {"awaiting_slip": True})
        # v1.2.5: the fallback is the "ai_reply" action (v1.2.12:
        # handlers send this same dictated text verbatim — Gemini
        # removed, no AI call).
        self.assertEqual(action, "ai_reply")
        self.assertNotIn("1 လ (SG)", replies[0])
        self.assertNotIn("slip လေး ပို့ပေးပါဗျ", replies[0])


class TestV124(unittest.TestCase):
    """v1.2.4 (user 2026-12-03 18:28–18:35, live tests): greeting
    introduction, exact unknown wording, "ဝယ်မယ်" buy intent
    (incl. virama typing), Tazaungdaing removal, "thank you" ack."""

    def _decide(self, intents, ctx=None, cust=None):
        cust = cust or {"name": "Test", "form": None}
        return core.decide(cust, intents, None, None, None, ctx or {})

    # ---- 1. greeting introduction -------------------------------
    def test_greeting_variants_get_intro(self):
        for t in ("hi", "hello", "မင်္ဂလာပါ", "ဟိုင်း"):
            self.assertEqual(core.classify(t), {"greeting"}, t)
            _a, replies, _p = self._decide({"greeting"})
            self.assertEqual(len(replies), 1, t)
            r = replies[0]
            self.assertIn("KHP - 25 BOT", r, t)
            self.assertIn("SG", r, t)
            self.assertIn("JP", r, t)
            self.assertIn("TH", r, t)
            self.assertIn("၄,၀၀၀", r, t)
            self.assertIn("၇,၀၀၀", r, t)
            self.assertIn("၁၀,၀၀၀", r, t)
            self.assertIn("အစမ်းကီး", r, t)
            self.assertNotIn("ss://", r, t)
            self.assertNotIn("တစ်ခုခု လိုရင် ပြောပေးပါနော်", r, t)

    def test_greeting_intro_for_key_holder_too(self):
        # The live test came from a key-holder (owner) — the intro
        # replaces the old generic line there as well.
        action, replies, _p = self._decide(
            {"greeting"}, {"has_key": True})
        self.assertEqual(action, "reply_only")
        self.assertIn("KHP - 25 BOT", replies[0])
        for srv in ("SG", "JP", "TH"):
            self.assertIn(srv, replies[0])

    # ---- 3. "ဝယ်မယ်" buy intent --------------------------------
    def test_buy_words_start_buy_flow(self):
        # Mirror of the manual loop's buy list (tg_sales.py).
        words = ("ဝယ်မယ်", "ဝယ်ချင်တယ်", "ယူမယ်", "ယူပါမယ်",
                 "ယူပါ", "လိုချင်တယ်", "buy", "ဝယ်လို့ရ", "ဝယ်မို့",
                 "ဝယ်ချင်လို့", "ထပ်ဝယ်")
        for w in words:
            self.assertIn("buy", core.classify(w), w)
            action, replies, _p = self._decide({"buy"})
            self.assertEqual(action, "ask_months", w)
            self.assertIn("၄,၀၀၀", replies[0], w)

    def test_buy_word_virama_typing(self):
        # Live bug 2026-12-03 18:30: "ဝယ်မယ်" typed with U+1039
        # VIRAMA (keyboards produce it for final killers) got the
        # unknown fallback. It must start the buy flow.
        virama = ("ဝယ်".replace("\u103a", "\u1039")
                  + "မယ်".replace("\u103a", "\u1039"))
        self.assertIn("buy", core.classify(virama))
        action, _r, _p = self._decide({"buy"})
        self.assertEqual(action, "ask_months")

    def test_virama_stack_still_matches(self):
        # Canonicalization must not break real stacks: "မင်္ဂလာ"
        # (virama stack) still greets, however it was typed.
        virama = "မင်္ဂလာပါ".replace("\u103a", "\u1039")
        self.assertEqual(core.classify("မင်္ဂလာပါ"), {"greeting"})
        self.assertEqual(core.classify(virama), {"greeting"})

    def test_server_unavailable_still_works(self):
        # Canonicalization must not break the v1.2.3 US/Korea answer.
        self.assertIn("server_unavailable", core.classify("korea"))
        self.assertIn("server_unavailable", core.classify("US"))

    def test_latin_name_not_ai_question(self):
        # v1.2.4 regression: the " ai" keyword (leading space is
        # meaningful) must not match inside a Latin name like
        # "NawWai" — that broke the key-name flow in test_flow.
        self.assertEqual(core.classify("NawWai"), {"unknown"})
        self.assertIn("ai_question", core.classify("ai လား"))

    # ---- 4. Tazaungdaing removal --------------------------------
    def test_thank_you_has_no_tazaungdaing(self):
        old = core.thank_you(None, "SG", 3, "3_3_2027",
                             old_slip=True)
        fresh = core.thank_you(None, "SG", 3, "3_3_2027")
        self.assertNotIn("တန်ဆောင်တိုင်", old)
        self.assertNotIn("တန်ဆောင်တိုင်", fresh)
        self.assertIn("စောင့်နေရတာ တောင်းပန်ပါတယ်နော်", old)
        self.assertNotIn("စောင့်နေရတာ", fresh)

    # ---- 5. "thank you" ack --------------------------------------
    def test_ack_words_get_warm_reply(self):
        for t in ("thank you.", "thank you", "thank you!", "thanks",
                  "ကျေးဇူးပါ", "thanks!", "ok."):
            self.assertIn("ack", core.classify(t), t)
            action, replies, _p = self._decide({"ack"})
            self.assertEqual(action, "reply_only", t)
            self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ", replies[0], t)


class TestSanitizeV12(unittest.TestCase):
    """v1.2 (user 2026-12-03 04:45): slip #7 '🎁 K H P - GIFT 🎁'
    and slip #9 'K H P - 25' — spaces/emoji in a display name must
    never reach a panel (Marzban 422). Spaces -> underscore."""

    def test_spaces_become_underscores(self):
        self.assertEqual(core.clean_tag_name("K H P - 25"), "K_H_P_25")

    def test_emoji_stripped(self):
        self.assertEqual(core.clean_tag_name("🎁 K H P - GIFT 🎁"),
                         "K_H_P_GIFT")

    def test_plain_name_unchanged(self):
        self.assertEqual(core.clean_tag_name("KyawZaw"), "KyawZaw")

    def test_empty_falls_back_to_customer_id(self):
        self.assertEqual(core.clean_tag_name("🎁🎁", 6281197849),
                         "Customer_6281197849")
        self.assertEqual(core.clean_tag_name("", None), "Customer")

    def test_plan_key_sanitizes_with_user_id(self):
        plan = core.plan_key({"name": "🎁 K H P - GIFT 🎁", "form": None},
                             3, "SG", 6281197849)
        self.assertTrue(plan["tag"].startswith("K_H_P_GIFT__"))
        self.assertNotIn("🎁", plan["tag"])
        self.assertNotIn(" ", plan["tag"])

    def test_plan_key_fallback_name(self):
        plan = core.plan_key({"name": "🎁🎁", "form": None}, 1, "SG", 111)
        self.assertTrue(plan["tag"].startswith("Customer_111__"))


class TestLooksLikeSlipV12(unittest.TestCase):
    def test_chat_screenshot_is_not_a_slip(self):
        self.assertFalse(core.looks_like_slip({
            "amount_ks": None, "recipient": None, "qr_text": None,
            "raw_text": "hello bro how are you see you tomorrow"}))

    def test_qr_only_is_a_slip(self):
        self.assertTrue(core.looks_like_slip({
            "amount_ks": None, "recipient": None,
            "qr_text": "KPRSC.abc", "raw_text": ""}))

    def test_amount_only_is_a_slip(self):
        self.assertTrue(core.looks_like_slip({
            "amount_ks": 4000, "recipient": None, "qr_text": None,
            "raw_text": "4,000.00 Ks"}))

    def test_brand_marker_is_a_slip(self):
        self.assertTrue(core.looks_like_slip({
            "amount_ks": None, "recipient": None, "qr_text": None,
            "raw_text": "KBZPay Payment Successful"}))


class TestBlueBgOcrV12(unittest.TestCase):
    """v1.2 (user 2026-12-03 04:27): the old single-threshold-160
    OCR returned EMPTY text on a light-blue KBZPay phone
    screenshot. The multi-variant OCR must read it."""

    def test_blue_bg_kbzpay_slip_reads(self):
        path = os.path.join(os.path.dirname(__file__),
                            "test_slip_blue_bg.png")
        out = core.ocr_slip(path)
        self.assertTrue(out.get("confident"), out)
        self.assertEqual(out.get("amount_ks"), 4000)
        self.assertEqual(out.get("recipient"), "U Aung Hein Soe")
        self.assertEqual(out.get("date"), "03/12/2026")


class TestTestkeyV121(unittest.TestCase):
    """v1.2.1: sslocal must resolve from the venv bin (the VPS
    install puts it there, NOT on the systemd service PATH) — and
    a test that cannot run must NAME the cause."""

    _LINK = ("ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTp0ZXN0cGFzc3dvcmQ"
             "@khp-pre8s.hi-hi.giize.com:1081#SG-Test")

    def test_resolve_finds_venv_sslocal_when_not_on_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            fake = os.path.join(bindir, "sslocal")
            with open(fake, "w") as fh:
                # v1.2.2: the resolver checks the version — the fake
                # must report a rust-style (1.x) version to be used.
                fh.write("#!/bin/sh\necho 'shadowsocks 1.21.2'\n")
            os.chmod(fake, 0o755)
            fake_python = os.path.join(bindir, "python")
            real_isfile = os.path.isfile

            def _isfile(p):
                if p == "/usr/local/bin/sslocal":
                    return False
                return real_isfile(p)

            with mock.patch.object(testkey.sys, "executable",
                                   fake_python), \
                 mock.patch.object(testkey.shutil, "which",
                                   return_value=None), \
                 mock.patch.object(testkey.os.path, "isfile",
                                   side_effect=_isfile):
                self.assertEqual(testkey.resolve_sslocal(), fake)

    def test_resolve_returns_none_when_nowhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            fake_python = os.path.join(bindir, "python")
            real_isfile = os.path.isfile

            def _isfile(p):
                if p == "/usr/local/bin/sslocal":
                    return False
                return real_isfile(p)

            with mock.patch.object(testkey.sys, "executable",
                                   fake_python), \
                 mock.patch.object(testkey.shutil, "which",
                                   return_value=None), \
                 mock.patch.object(testkey.os.path, "isfile",
                                   side_effect=_isfile):
                self.assertIsNone(testkey.resolve_sslocal())

    def test_test_key_fails_cleanly_without_sslocal(self):
        with mock.patch.object(testkey, "resolve_sslocal",
                               return_value=None):
            ok, ip = testkey.test_key(self._LINK, "172.236.141.190")
        self.assertFalse(ok)
        self.assertEqual(ip, "")
        self.assertIn("sslocal not found", testkey.LAST_ERROR)

    def test_test_key_success_when_sslocal_resolves(self):
        proc = mock.Mock()
        proc.wait.return_value = 0
        curl_result = mock.Mock()
        curl_result.stdout = "172.236.141.190\n"
        env = {k: v for k, v in os.environ.items()
               if k not in ("https_proxy", "HTTPS_PROXY")}
        with mock.patch.object(testkey, "resolve_sslocal",
                               return_value="/usr/bin/sslocal"), \
             mock.patch.object(testkey.subprocess, "Popen",
                               return_value=proc), \
             mock.patch.object(testkey.subprocess, "run",
                               return_value=curl_result), \
             mock.patch.object(testkey, "_port_open",
                               return_value=True), \
             mock.patch.dict(os.environ, env, clear=True):
            ok, ip = testkey.test_key(self._LINK, "172.236.141.190")
        self.assertTrue(ok)
        self.assertEqual(ip, "172.236.141.190")
        self.assertIsNone(testkey.LAST_ERROR)

    def test_issue_key_error_names_missing_sslocal(self):
        plan = {"tag": "Test__3_3_2027", "server": "SG",
                "total_gb": 400 * 1073741824, "marzban_expire": 0,
                "xui_expiry_ms": 0}
        with mock.patch.object(panels, "unique_tag",
                               return_value="Test__3_3_2027"), \
             mock.patch.object(panels, "create_on_server",
                               return_value=(True, self._LINK, None)), \
             mock.patch.object(panels, "delete_on_server",
                               return_value=True), \
             mock.patch.object(testkey, "resolve_sslocal",
                               return_value=None):
            ok, out_link, err = panels.issue_key(plan, "pw")
        self.assertFalse(ok)
        self.assertIsNone(out_link)
        self.assertIn("sslocal not found", err)

    def test_issue_key_succeeds_when_test_connect_passes(self):
        plan = {"tag": "Test__3_3_2027", "server": "SG",
                "total_gb": 400 * 1073741824, "marzban_expire": 0,
                "xui_expiry_ms": 0}
        with mock.patch.object(panels, "unique_tag",
                               return_value="Test__3_3_2027"), \
             mock.patch.object(panels, "create_on_server",
                               return_value=(True, self._LINK, None)), \
             mock.patch.object(panels, "test_key",
                               return_value=(True, "172.236.141.190")):
            ok, out_link, err = panels.issue_key(plan, "pw")
        self.assertTrue(ok)
        self.assertEqual(out_link, self._LINK)
        self.assertIsNone(err)


class TestTestkeyV122(unittest.TestCase):
    """v1.2.2: the classic Python shadowsocks 2.8.2 does NOT support
    AEAD ciphers (chacha20-ietf-poly1305) — live /ok failure
    2026-12-03 05:42: "method chacha20-ietf-poly1305 not supported".
    Only the shadowsocks-rust binary (1.x version) may run a
    test-connect; a classic-only server must fail with the cipher
    named, never the generic "test-connect failed" line."""

    _LINK = ("ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTp0ZXN0cGFzc3dvcmQ"
             "@khp-pre8s.hi-hi.giize.com:1081#SG-Test")

    def _make_fake(self, bindir, version):
        fake = os.path.join(bindir, "sslocal")
        with open(fake, "w") as fh:
            fh.write("#!/bin/sh\necho '%s'\n" % version)
        os.chmod(fake, 0o755)
        return fake

    def test_resolve_prefers_rust_bin_over_venv_sslocal(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            self._make_fake(bindir, "shadowsocks 1.21.2")
            fake_python = os.path.join(bindir, "python")
            real_isfile = os.path.isfile
            real_access = os.access

            def _isfile(p):
                if p == "/usr/local/bin/sslocal":
                    return True
                return real_isfile(p)

            def _access(p, mode):
                if p == "/usr/local/bin/sslocal":
                    return True
                return real_access(p, mode)

            version = mock.Mock()
            version.stdout = "shadowsocks 1.21.2\n"
            version.stderr = ""
            with mock.patch.object(testkey.sys, "executable",
                                   fake_python), \
                 mock.patch.object(testkey.shutil, "which",
                                   return_value=None), \
                 mock.patch.object(testkey.os.path, "isfile",
                                   side_effect=_isfile), \
                 mock.patch.object(testkey.os, "access",
                                   side_effect=_access), \
                 mock.patch.object(testkey.subprocess, "run",
                                   return_value=version):
                self.assertEqual(testkey.resolve_sslocal(),
                                 "/usr/local/bin/sslocal")

    def test_resolve_skips_python_sslocal_for_rust(self):
        with tempfile.TemporaryDirectory() as tmp:
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            self._make_fake(bindir, "shadowsocks 2.8.2")
            fake_python = os.path.join(bindir, "python")
            real_isfile = os.path.isfile
            real_access = os.access

            def _isfile(p):
                if p == "/usr/local/bin/sslocal":
                    return True
                return real_isfile(p)

            def _access(p, mode):
                if p == "/usr/local/bin/sslocal":
                    return True
                return real_access(p, mode)

            def _version(cmd, **kw):
                out = mock.Mock()
                if cmd[0] == "/usr/local/bin/sslocal":
                    out.stdout = "shadowsocks 1.21.2\n"
                else:
                    out.stdout = "shadowsocks 2.8.2\n"
                out.stderr = ""
                return out

            with mock.patch.object(testkey.sys, "executable",
                                   fake_python), \
                 mock.patch.object(testkey.shutil, "which",
                                   return_value=None), \
                 mock.patch.object(testkey.os.path, "isfile",
                                   side_effect=_isfile), \
                 mock.patch.object(testkey.os, "access",
                                   side_effect=_access), \
                 mock.patch.object(testkey.subprocess, "run",
                                   side_effect=_version):
                self.assertEqual(testkey.resolve_sslocal(),
                                 "/usr/local/bin/sslocal")

    def test_test_key_names_cipher_problem_with_only_python_sslocal(self):
        # The real version check runs against the fake script —
        # no mocking of the version call here.
        with tempfile.TemporaryDirectory() as tmp:
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            self._make_fake(bindir, "shadowsocks 2.8.2")
            fake_python = os.path.join(bindir, "python")
            real_isfile = os.path.isfile

            def _isfile(p):
                if p == "/usr/local/bin/sslocal":
                    return False
                return real_isfile(p)

            with mock.patch.object(testkey.sys, "executable",
                                   fake_python), \
                 mock.patch.object(testkey.shutil, "which",
                                   return_value=None), \
                 mock.patch.object(testkey.os.path, "isfile",
                                   side_effect=_isfile):
                ok, ip = testkey.test_key(self._LINK, "172.236.141.190")
        self.assertFalse(ok)
        self.assertEqual(ip, "")
        self.assertIn("chacha20-ietf-poly1305", testkey.LAST_ERROR)

    def test_issue_key_error_names_cipher_problem(self):
        # Owner-facing: /ok on a classic-only server must surface
        # the cipher problem, not the generic failure line.
        plan = {"tag": "Test__3_3_2027", "server": "SG",
                "total_gb": 400 * 1073741824, "marzban_expire": 0,
                "xui_expiry_ms": 0}
        with tempfile.TemporaryDirectory() as tmp:
            bindir = os.path.join(tmp, "bin")
            os.makedirs(bindir)
            self._make_fake(bindir, "shadowsocks 2.8.2")
            fake_python = os.path.join(bindir, "python")
            real_isfile = os.path.isfile

            def _isfile(p):
                if p == "/usr/local/bin/sslocal":
                    return False
                return real_isfile(p)

            with mock.patch.object(panels, "unique_tag",
                                   return_value="Test__3_3_2027"), \
                 mock.patch.object(panels, "create_on_server",
                                   return_value=(True, self._LINK, None)), \
                 mock.patch.object(panels, "delete_on_server",
                                   return_value=True), \
                 mock.patch.object(testkey.sys, "executable",
                                   fake_python), \
                 mock.patch.object(testkey.shutil, "which",
                                   return_value=None), \
                 mock.patch.object(testkey.os.path, "isfile",
                                   side_effect=_isfile):
                ok, out_link, err = panels.issue_key(plan, "pw")
        self.assertFalse(ok)
        self.assertIsNone(out_link)
        self.assertIn("chacha20-ietf-poly1305", err)


class TestStalePlanV121(unittest.TestCase):
    """v1.2.1: the bot must NEVER declare months/server the customer
    did not state in THIS conversation — no stored-plan declaration
    from a farewell, a credit question, or a stale tap."""

    def test_farewell_with_stored_plan_never_declares(self):
        # Live bug (a): "တာတာပါ" after failed /ok attempts declared
        # "3 လ (SG) ယူမယ်နော်" from the owner's /ok args.
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"unknown"}, 3, "SG", None,
            {"awaiting_slip": True, "slip_verified": True})
        # v1.2.5: the fallback is the "ai_reply" action (v1.2.12:
        # handlers send this same dictated text verbatim — Gemini
        # removed, no AI call).
        self.assertEqual(action, "ai_reply")
        self.assertNotIn("3 လ (SG)", replies[0])
        self.assertNotIn("slip လေး ပို့ပေးပါဗျ", replies[0])

    def test_credit_question_with_stale_plan_asks_months_only(self):
        # Live bug (b): "အကြွေးရလား" must ask months/server — never
        # declare the stale "2 လ (SG)" or payment details.
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"credit"}, 2, "SG", None, {})
        self.assertEqual(action, "ask_months")
        self.assertIn("ဘယ်ဆာဗာလေး ယူမလဲ", replies[0])
        self.assertNotIn("2 လ (SG)", replies[0])
        self.assertNotIn("ငွေလွှဲ", replies[0])

    def test_fresh_plan_still_asks_slip(self):
        # Positive control: a plan stated fresh in THIS message
        # still declares and asks for the slip.
        cust = {"name": "Test", "form": None}
        action, replies, _ = core.decide(
            cust, {"unknown"}, 3, "SG", None,
            {"text_months": 3, "text_server": "SG"})
        self.assertEqual(action, "ask_slip")
        self.assertIn("3 လ (SG)", replies[0])

    def test_paid_claim_with_fresh_server_and_slip_issues(self):
        # Positive control: verified 10,000 Ks slip + fresh "SG"
        # still issues (3 months from the slip amount).
        cust = {"name": "Test", "form": None}
        action, _r, hint = core.decide(
            cust, {"paid_claim"}, 2, "SG", {"amount_ks": 10000},
            {"slip_verified": True, "text_server": "SG"})
        self.assertEqual(action, "issue")
        self.assertEqual(hint, (3, "SG"))


# ---------------------------------------------------------------- v1.2.10
class TestV1210(unittest.TestCase):
    """v1.2.10 (live 2026-12-03 23:16-23:17): "ဘာနဲ့ငွေပို့ရမလဲ"
    mid-buy-flow and a bare "အေး" both got the generic fallback —
    no rule matched and the AI call failed. Payment questions and
    bare acknowledgments are rules now, never AI; a mid-flow AI
    failure never yields the generic fallback (handlers, not here)."""

    def _decide(self, intents, ctx=None, cust=None):
        cust = cust or {"name": "Test", "form": None}
        return core.decide(cust, intents, None, None, None, ctx or {})

    # ---- (a) payment question standalone -------------------------
    def test_payment_question_standalone(self):
        # The exact live message: payment reply with BOTH numbers,
        # never the fallback, never AI.
        self.assertIn("payment_methods",
                      core.classify("ဘာနဲ့ငွေပို့ရမလဲ"))
        action, replies, _p = self._decide({"payment_methods"})
        self.assertEqual(action, "reply_only")
        self.assertIn("09763423467", replies[0])
        self.assertIn("09668560403", replies[0])
        self.assertIn("Payment", replies[0])
        self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ", replies[0])

    def test_payment_variants(self):
        for t in ("ငွေဘယ်လိုလွှဲရမလဲ", "KPay နံပါတ်လေး",
                  "ပိုက်ဆံဘယ်လိုပေးရမလဲ", "ဘာနဲ့ပေးရမလဲ",
                  "Wave နံပါတ်လေး ပေးပါ", "ငွေလွှဲနည်းလေး",
                  "ဘယ်အကောင့်ကို လွှဲရမလဲ"):
            self.assertIn("payment_methods", core.classify(t), t)

    # ---- (b) payment question mid-buy-flow -----------------------
    def test_payment_mid_flow_server_pending(self):
        # Payment reply first, then the pending server question
        # re-asked once; state kept (the handler leaves expecting
        # untouched for reply_then_ask).
        ctx = {"expecting": "server"}
        action, replies, _p = self._decide({"payment_methods"}, ctx)
        self.assertEqual(action, "reply_then_ask")
        self.assertIn("09763423467", replies[0])
        self.assertIn("09668560403", replies[0])
        self.assertIn("ဆာဗာလေး ရွေးပေးပါဗျ", replies[1])

    def test_payment_mid_flow_months_pending(self):
        ctx = {"expecting": "months"}
        action, replies, _p = self._decide({"payment_methods"}, ctx)
        self.assertEqual(action, "reply_then_ask")
        self.assertIn("09763423467", replies[0])
        self.assertIn("ဘယ်နှစ်လယူမလဲနော်", replies[1])

    def test_paid_claim_still_wins_over_payment_methods(self):
        # "ငွေလွှဲပြီးပါပြီနော်" carries both intents — the money
        # was ALREADY sent, so the paid-claim answer wins, never
        # the payment details.
        intents = core.classify("ငွေလွှဲပြီးပါပြီနော်")
        self.assertIn("paid_claim", intents)
        action, replies, _p = self._decide(intents)
        self.assertNotIn("09763423467", replies[0])
        self.assertIn("ငွေလွှဲပြီးပြီဆိုတာ သိပါပြီဗျ", replies[0])

    # ---- (c) bare acknowledgments --------------------------------
    def test_bare_ae_gets_ack(self):
        # A bare "အေး" is an acknowledgment — short natural reply,
        # no AI call, no fallback.
        for t in ("အေး", "အေးပါ"):
            self.assertEqual(core.classify(t), {"ack"}, t)
            action, replies, _p = self._decide({"ack"})
            self.assertEqual(action, "reply_only", t)
            self.assertEqual(len(replies), 1, t)
            self.assertLess(len(replies[0]), 30, t)
            self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ", replies[0], t)

    def test_ack_virama_variants_match(self):
        # (e) Virama-typed ack words match: "ဟုတ္ကဲ့" (U+1039)
        # was a dead literal before — the input is canonicalized
        # but the list was compared raw.
        self.assertEqual(core.classify("ဟုတ္ကဲ့"), {"ack"})
        # "ဝယ်မယ်" typed with virama still buys (regression guard).
        self.assertIn("buy", core.classify("ဝယ်မယ်"))

    def test_ack_mid_flow_does_not_start_buy_flow(self):
        # An ack while months are pending is just an ack — it must
        # not advance the flow and must not fall back.
        ctx = {"expecting": "months"}
        action, replies, _p = self._decide({"ack"}, ctx)
        self.assertEqual(action, "reply_only")
        self.assertEqual(len(replies), 1)
        self.assertLess(len(replies[0]), 30)
        self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ", replies[0])
        self.assertNotIn("ဘယ်နှစ်လယူမလဲနော်", replies[0])


class TestV1211(unittest.TestCase):
    """v1.2.11 (live 2026-12-03 23:30-23:32): the v1.2.9 fraud fix
    FAILED live — a screenshot re-send of the Kyaw Myo Lynn KBZPay
    slip (txn 01004354071028280707) issued a THIRD key for one
    payment. Root cause, proven by replaying the bot's own OCR on a
    degraded copy of that slip: the QR fails to decode and OCR splits
    the 20-digit txn into two 10-digit runs ('0100435407' +
    '1028280707'), which the old exact-match reuse check never
    matched. Also: trial asks got a dead "auto-reply" pointer (this
    chat has no auto-reply), "auto reply စာမတွေ့ဘူး" got the generic
    fallback, and "ဖေး" / "pay" / bare "နံပါတ်" bypassed the payment
    rule and got a vague AI deflection."""

    KNOWN = "01004354071028280707"  # Kyaw Myo Lynn, SG 3mo, in the seed

    def _decide(self, intents, ctx=None, cust=None):
        cust = cust or {"name": "Test", "form": None}
        return core.decide(cust, intents, None, None, None, ctx or {})

    def _used(self):
        return core.used_txns({"issued_keys": []})

    # ---- (a) fragmented txn --------------------------------------
    def test_fragmented_txn_matches_seed(self):
        # The exact live fragments: OCR split the 20-digit txn in
        # two. The reuse check must catch them.
        frags = {"0100435407", "1028280707"}
        self.assertIn(self.KNOWN, core.find_reused(frags, self._used()))

    def test_best_reused_names_the_right_txn(self):
        # The shared KBZPay prefix '0100435407' matches two known
        # txns (Kyaw Myo Lynn's and Hein Htet's) — the suffix
        # fragment is what identifies the payment, so the txn
        # matching the MOST candidates wins.
        frags = {"0100435407", "1028280707"}
        self.assertEqual(core.best_reused(frags, self._used()),
                         self.KNOWN)

    def test_exact_txn_still_matches(self):
        self.assertIn(self.KNOWN,
                      core.find_reused({self.KNOWN}, self._used()))

    def test_fresh_txn_misses(self):
        fresh = {"01009998887776665555"}
        self.assertEqual(core.find_reused(fresh, self._used()), set())
        self.assertIsNone(core.best_reused(fresh, self._used()))

    # ---- (b) one-digit OCR error ---------------------------------
    def test_one_digit_error_is_near_not_reuse(self):
        # One digit off: a possible misread of the known txn — NOT
        # an exact reuse, but close enough to escalate, never issue.
        err = "01004354071028280708"
        self.assertNotIn(self.KNOWN,
                         core.find_reused({err}, self._used()))
        self.assertIn(self.KNOWN, core.find_near({err}, self._used()))
        # Three digits off: a different payment, no escalation.
        self.assertEqual(
            core.find_near({"01004354071028280999"}, self._used()),
            set())
        self.assertEqual(
            core.find_near({"01009998887776665555"}, self._used()),
            set())

    # ---- slip_txn_sets -------------------------------------------
    def test_slip_txn_sets_fragments_vs_complete(self):
        # A KBZPay slip whose OCR split the txn across LINES:
        # fragments only (line-joining in v1.2.13 is per-line).
        ocr = {"raw_text": "KBZPay 0100435407\n1028280707",
               "qr_text": None, "recipient": "U Aung Hein Soe"}
        complete, frags = core.slip_txn_sets(ocr)
        self.assertEqual(complete, set())
        self.assertEqual(frags, {"0100435407", "1028280707"})
        # The SAME split on ONE line is reconstructed into the
        # whole txn (v1.2.13: live 2026-12-04 01:18 — the clear
        # slip's txn line had no 10-digit run at all).
        ocr = {"raw_text": "KBZPay 0100435407 1028280707",
               "qr_text": None, "recipient": "U Aung Hein Soe"}
        complete, frags = core.slip_txn_sets(ocr)
        self.assertEqual(complete, {"01004354071028280707"})
        # A Wave slip's 10-digit txn IS complete.
        wave = {"raw_text": "Wave 3521904479", "qr_text": None,
                "recipient": "Than Zaw Oo"}
        complete, frags = core.slip_txn_sets(wave)
        self.assertEqual(complete, {"3521904479"})
        self.assertEqual(frags, set())
        # A clean KBZPay slip's 20-digit txn is complete.
        kbz = {"raw_text": "01004354071028280707", "qr_text": None,
               "recipient": "U Aung Hein Soe"}
        complete, frags = core.slip_txn_sets(kbz)
        self.assertEqual(complete, {"01004354071028280707"})
        self.assertEqual(frags, set())

    # ---- (e) payment phrasings -----------------------------------
    def test_pay_shorthand_phrasings(self):
        for t in ("ဖေး", "pay", "နံပါတ်ပေးပါ", "လွှဲရမယ့် နံပါတ်",
                  "နံပါတ်လေး", "လွှဲ"):
            self.assertIn("payment_methods", core.classify(t), t)
        action, replies, _p = self._decide({"payment_methods"})
        self.assertEqual(action, "reply_only")
        self.assertIn("09763423467", replies[0])
        self.assertIn("09668560403", replies[0])

    def test_credit_message_still_asks_server_not_payment(self):
        # "လွှဲ" is a payment keyword now, but a credit message
        # (months named, no server) still asks the server first —
        # the payment details must not hijack the credit flow.
        intents = core.classify(
            "နောက်နေ့ ငွေလွှဲမယ် ခု ကီးထုတ်ပေးပါ 1 လစာ")
        self.assertIn("credit", intents)
        action, _r, _p = self._decide(intents, {"text_months": 1})
        self.assertEqual(action, "ask_server")

    # ---- trial + can't find --------------------------------------
    def test_trial_ask_serves_trial_keys_action(self):
        self.assertIn("trial", core.classify("အစမ်းကီးပေးပါ"))
        action, replies, _p = self._decide({"trial"})
        self.assertEqual(action, "trial_keys")
        self.assertNotIn("auto-reply", replies[0])
        self.assertNotIn("auto reply", replies[0])

    def test_cant_find_trial_serves_trial_keys(self):
        intents = core.classify("auto reply စာမတွေ့ဘူး")
        self.assertIn("cant_find", intents)
        self.assertIn("trial", intents)
        action, replies, _p = self._decide(intents)
        self.assertEqual(action, "trial_keys")
        self.assertNotIn("auto-reply", replies[0])

    def test_cant_find_alone_never_falls_back(self):
        for t in ("မတွေ့ပါ", "ကီးမတွေ့ဘူး", "ရှာမတွေ့ဘူး"):
            self.assertIn("cant_find", core.classify(t), t)
        action, replies, _p = self._decide({"cant_find"})
        self.assertEqual(action, "reply_only")
        self.assertNotIn("နားမလည်လို့ပါခင်ဗျာ", replies[0])


class TestTxnCountsV1212(unittest.TestCase):
    """v1.2.12 — the fraud registry must LOAD, loudly. Live
    2026-12-04 00:54: a fourth key for one payment, and the seed
    path was never proven wrong — it was the /ok approval path
    that skipped the check. The boot check makes a missing seed
    LOUD instead of silent."""

    def test_seed_loads_from_other_cwd(self):
        # The seed path is resolved from the repo file, not the
        # working directory — the VPS runs from /opt/khp-sales-bot
        # and the tests from the repo root; both must find it.
        import tempfile
        tmp = tempfile.mkdtemp()
        old = os.getcwd()
        try:
            os.chdir(tmp)
            counts = core.txn_counts({"issued_keys": []})
        finally:
            os.chdir(old)
        self.assertTrue(counts["seed_ok"])
        self.assertEqual(counts["seed"], 148)
        self.assertIn("01004354071028280707",
                      core.used_txns({"issued_keys": []}))

    def test_missing_seed_reports_error(self):
        old = core.USED_TXNS_SEED_PATH
        try:
            core.USED_TXNS_SEED_PATH = "/nonexistent/seed.json"
            txns, err = core.load_txn_file(core.USED_TXNS_SEED_PATH)
            self.assertEqual(txns, set())
            self.assertEqual(err, "missing")
            counts = core.txn_counts({"issued_keys": []})
            self.assertFalse(counts["seed_ok"])
            self.assertIsNone(counts["seed"])
            self.assertEqual(counts["seed_error"], "missing")
        finally:
            core.USED_TXNS_SEED_PATH = old

    def test_corrupt_seed_reports_error(self):
        import tempfile
        with tempfile.NamedTemporaryFile(
                "w", suffix=".json", delete=False) as fh:
            fh.write("{not json")
            path = fh.name
        old = core.USED_TXNS_SEED_PATH
        try:
            core.USED_TXNS_SEED_PATH = path
            txns, err = core.load_txn_file(path)
            self.assertEqual(txns, set())
            self.assertTrue(err.startswith("unreadable"))
            self.assertFalse(
                core.txn_counts({"issued_keys": []})["seed_ok"])
        finally:
            core.USED_TXNS_SEED_PATH = old
            os.unlink(path)

    def test_missing_runtime_is_not_seed_error(self):
        old = core.USED_TXNS_PATH
        try:
            core.USED_TXNS_PATH = "/nonexistent/used.json"
            counts = core.txn_counts({"issued_keys": []})
            self.assertTrue(counts["seed_ok"])
            self.assertIsNone(counts["runtime"])
        finally:
            core.USED_TXNS_PATH = old

    def test_used_txns_never_raises_on_bad_seed(self):
        old = core.USED_TXNS_SEED_PATH
        try:
            core.USED_TXNS_SEED_PATH = "/nonexistent/seed.json"
            # Still returns the runtime txns — the bot must not
            # crash on a bad file (the boot check reports it).
            self.assertIn("01004354071013373137",
                          core.used_txns({"issued_keys": []}))
        finally:
            core.USED_TXNS_SEED_PATH = old


class TestCheckSlipFraudV1212(unittest.TestCase):
    """v1.2.12 — the ONE fraud verdict every issue path must pass
    through, including /ok."""

    KNOWN = "01004354071028280707"  # Kyaw Myo Lynn, in the seed

    def _used(self):
        return core.used_txns({"issued_keys": []})

    def _ocr(self, raw_text, recipient="U Aung Hein Soe", **kw):
        d = {"amount_ks": 10000, "date": "03/12/2026",
             "recipient": recipient, "raw_text": raw_text,
             "confident": True, "qr_text": None, "qr_check": "none",
             "qr_date": None, "qr_date_mismatch": False,
             "qr_expired": False}
        d.update(kw)
        return d

    def test_reused_exact(self):
        verdict, detail = core.check_slip_fraud(
            self._ocr(self.KNOWN), self._used())
        self.assertEqual(verdict, "reused")
        self.assertEqual(detail, self.KNOWN)

    def test_reused_fragment(self):
        # The 23:31 live fragments — a fragment IS the payment.
        verdict, detail = core.check_slip_fraud(
            self._ocr("0100435407 1028280707"), self._used())
        self.assertEqual(verdict, "reused")
        self.assertEqual(detail, self.KNOWN)

    def test_reused_from_stored_txns_only(self):
        # The /ok path only ever sees the stripped ocr (no
        # raw_text/qr_text) — the stored txns must still catch it.
        ocr = {"amount_ks": 10000, "date": "03/12/2026",
               "recipient": "U Aung Hein Soe", "confident": True,
               "qr_text": None, "qr_check": "none",
               "qr_date": None, "qr_date_mismatch": False,
               "qr_expired": False,
               "txns": ["0100435407", "1028280707"],
               "txn": "0100435407", "txn_complete": None}
        verdict, detail = core.check_slip_fraud(ocr, self._used())
        self.assertEqual(verdict, "reused")
        self.assertEqual(detail, self.KNOWN)

    def test_near_match_is_suspicion_not_reuse(self):
        verdict, detail = core.check_slip_fraud(
            self._ocr("01004354071028280708"), self._used())
        self.assertEqual(verdict, "near")
        self.assertEqual(detail, self.KNOWN)

    def test_no_txn_fragments_only_fresh(self):
        # Fragments of a FRESH txn on SEPARATE lines (line-joining
        # in v1.2.13 reconstructs a same-line split into the whole
        # txn, so fragments-only now means split across lines):
        # no complete txn, no reuse — suspicion, never auto-issue.
        verdict, detail = core.check_slip_fraud(
            self._ocr("0100999888\n7777666555"), self._used())
        self.assertEqual(verdict, "no_txn")
        self.assertIn("0100999888", detail)

    def test_no_txn_nothing_extracted(self):
        verdict, detail = core.check_slip_fraud(
            self._ocr("KBZPay E-Receipt -10,000.00 Ks"), self._used())
        self.assertEqual(verdict, "no_txn")

    def test_qr_mismatch(self):
        verdict, _d = core.check_slip_fraud(
            self._ocr("01009998887776665555", qr_check="mismatch"),
            self._used())
        self.assertEqual(verdict, "qr_mismatch")

    def test_qr_expired(self):
        verdict, detail = core.check_slip_fraud(
            self._ocr("01009998887776665555", qr_expired=True,
                      qr_exp_date="02/01/2027"),
            self._used())
        self.assertEqual(verdict, "qr_expired")
        self.assertEqual(detail, "02/01/2027")

    def test_fresh_slip_is_ok(self):
        verdict, detail = core.check_slip_fraud(
            self._ocr("01009998887776665555"), self._used())
        self.assertEqual(verdict, "ok")
        self.assertEqual(detail, "")

class TestExtractionV1213(unittest.TestCase):
    """v1.2.13 — live 2026-12-04 01:18: the clear KBZPay slip
    (Kyaw Myo Lynn, txn 01004354071028280707) escalated on v1.2.12
    as 'NO TXN EXTRACTED — qr=none' even though OCR read
    amount/date/recipient fine. Root causes, both proven on the
    fragment fixture: (1) ocr_slip stopped after the FIRST
    confident variant, which had split the txn, never trying the
    variants that read it whole; (2) _txn_numbers only accepted
    exactly-10/20 digit runs, so any other split lost the txn."""

    FRAGMENT = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "test_slip_screenshot_fragment.jpg")
    TELEGRAM = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "test_slip_telegram.jpg")
    KNOWN = "01004354071028280707"  # Kyaw Myo Lynn, in the seed

    def _used(self):
        return core.used_txns({"issued_keys": []})

    def test_fragment_fixture_yields_complete_txn(self):
        # The live slip: thresh160 splits the txn, but gray /
        # adaptive / psm11 read it whole — the union must carry
        # the complete txn, and the fraud verdict must be REUSED
        # (not an escalation for "no txn").
        r = core.ocr_slip(self.FRAGMENT)
        self.assertEqual(r.get("txn_complete"), self.KNOWN)
        self.assertIn(self.KNOWN, r.get("txns", []))
        complete, _frags = core.slip_txn_sets(r)
        self.assertIn(self.KNOWN, complete)
        verdict, detail = core.check_slip_fraud(r, self._used())
        self.assertEqual(verdict, "reused")
        self.assertEqual(detail, self.KNOWN)

    def test_telegram_compressed_slip(self):
        # The Hein Htet slip as Telegram delivers it (longest side
        # 1280, JPEG q80): the txn AND the QR must both survive.
        r = core.ocr_slip(self.TELEGRAM)
        self.assertEqual(r.get("amount_ks"), 10000)
        self.assertEqual(r.get("recipient"), "U Aung Hein Soe")
        self.assertTrue(r.get("confident"))
        self.assertEqual(r.get("txn_complete"),
                         "01004354071013373137")
        self.assertEqual(r.get("qr_check"), "match")
        payload = core._qr_payload(r.get("qr_text"))
        self.assertEqual(payload.get("tid"), "01004354071013373137")

    def test_line_join_split_txn(self):
        # A 20-digit txn split into lengths other than 10+10 is
        # reconstructed from the line's digit groups.
        self.assertIn(
            self.KNOWN,
            core._txn_numbers_ocr(
                "လုပ်ဆောင်မှုအမှတ် 0100435407102 8280707"))
        self.assertIn(
            self.KNOWN,
            core._txn_numbers_ocr("sk : 0100435407 1028280707"))
        # The date line (14 digits) and amount line (7) can never
        # join into a txn candidate.
        self.assertEqual(
            core._txn_numbers_ocr("03/12/2026 10:59:44"), set())
        self.assertEqual(
            core._txn_numbers_ocr("-10,000.00 Ks"), set())

    def test_near_one_digit_dropped(self):
        # A 19-digit read of a known 20-digit txn (one digit
        # dropped by OCR) is a NEAR match — escalate, never issue.
        err = "0100435407102828070"  # KNOWN minus the final 7
        self.assertIn(self.KNOWN, core.find_near({err}, self._used()))
        verdict, detail = core.check_slip_fraud(
            {"amount_ks": 10000, "date": "03/12/2026",
             "recipient": "U Aung Hein Soe", "raw_text": err,
             "confident": True, "qr_text": None, "qr_check": "none",
             "qr_date": None, "qr_date_mismatch": False,
             "qr_expired": False}, self._used())
        self.assertEqual(verdict, "near")
        self.assertEqual(detail, self.KNOWN)

    def test_qr_available(self):
        # QR decoding must be possible in the bot environment —
        # False on the VPS would mean qr=none for every slip.
        self.assertTrue(core.qr_available())

    def test_decode_qr_telegram_compressed(self):
        self.assertIsNotNone(core.decode_qr(self.TELEGRAM))
        payload = core._qr_payload(core.decode_qr(self.TELEGRAM))
        self.assertEqual(payload.get("tid"), "01004354071013373137")

    def test_diag_line_shows_txn_line_as_read(self):
        r = core.ocr_slip(self.FRAGMENT)
        # The diagnostic line is the txn line as thresh160 read it
        # (fragments) — the owner sees what the bot actually read.
        self.assertIn("0100435407", r.get("diag_line", ""))

class TestCreditDurationLatePayV1214(unittest.TestCase):
    """v1.2.14, live 2026-12-04 01:42: a credit buyer asked
    "အကြွေးတလအထိရတာလား" (can credit last up to one month?) and
    the bot misread "1 လ" as a 1-month PLAN and started a sale;
    the same buyer then said "လကုန်မှပေးမယ်" (I'll pay at
    month-end) and the bot accepted it with "ရပါတယ်နော်".
    Credit is 3 days max — the duration question gets the policy
    answer, a late date is always declined."""

    def _decide(self, intents, ctx=None, months=None, server=None):
        return core.decide({"name": "Test", "form": None}, intents,
                           months, server, None, ctx or {})

    # ---- credit_duration intent ---------------------------------
    def test_duration_question_classifies(self):
        for t in ("အကြွေးတလအထိရတာလား", "အကြွေး ၁ လအထိရတာလား",
                  "အကြွေးတလရလား", "အကြွေး ဘယ်လောက်ကြာရမလဲ",
                  "အကြွေးဘယ်နှရက်ရလဲ", "အကြွေးတလ"):
            self.assertIn("credit_duration", core.classify(t), t)

    def test_duration_question_does_not_classify(self):
        # A credit REQUEST, a buy on credit, and the debt list are
        # not duration questions — they keep their own flows.
        self.assertNotIn("credit_duration",
                         core.classify("အကြွေးရလား"))
        self.assertNotIn("credit_duration",
                         core.classify("အကြွေးနဲ့ ၁ လယူမယ်"))
        self.assertNotIn("credit_duration",
                         core.classify("အကြွေးဘယ်လောက်ပေးရမလဲ"))
        self.assertNotIn("credit_duration",
                         core.classify("အကြွေး ၃ လရလား"))

    def test_duration_question_answers_policy_not_sale(self):
        # The live bug: with months=1 in the message the bot said
        # "1 လ ယူမယ်နော်" and asked the server. Now it answers
        # the policy — reply_only, no plan, no server question.
        action, replies, hint = self._decide(
            {"credit", "credit_duration"},
            {"text_months": 1, "text_server": None}, months=1)
        self.assertEqual(action, "reply_only")
        self.assertIsNone(hint)
        self.assertIn("၃ ရက်", replies[0])
        self.assertIn("တစ်လအထိ", replies[0])
        self.assertNotIn("ယူမယ်နော်", replies[0])
        self.assertNotIn("SG လား", replies[0])

    def test_duration_question_beats_stale_plan(self):
        # Even with a stored plan (months/server left over from an
        # earlier flow) the question wins — never a sale.
        action, replies, _p = self._decide(
            {"credit", "credit_duration"},
            {"text_months": 1}, months=1, server="SG")
        self.assertEqual(action, "reply_only")
        self.assertIn("၃ ရက်", replies[0])

    # ---- late_pay intent -----------------------------------------
    def test_late_pay_classifies(self):
        for t in ("လကုန်မှပေးမယ်", "လကုန်မှ လွှဲမယ်",
                  "နောက်လ ပေးမယ်", "နောက်တစ်လ လွှဲပါ့မယ်",
                  "next month I'll pay", "I'll pay later",
                  "လကုန်မှ ပေးပါ"):
            self.assertIn("late_pay", core.classify(t), t)

    def test_late_pay_does_not_classify(self):
        # Tomorrow / the day after are INSIDE the 3-day window —
        # they stay ordinary pay promises, never a decline.
        self.assertNotIn("late_pay", core.classify("မနက်ဖြန် ပေးမယ်"))
        self.assertNotIn("late_pay",
                         core.classify("နောက်နေ့ ငွေလွှဲမယ်"))
        self.assertNotIn("late_pay", core.classify("လကုန်"))
        self.assertNotIn("late_pay", core.classify("ပေးမယ်"))

    def test_late_pay_declines_and_restates_deadline(self):
        action, replies, _p = self._decide({"late_pay", "pay_promise"})
        self.assertEqual(action, "reply_only")
        self.assertIn("၃ ရက်", replies[0])
        self.assertIn("မရဘူးနော်", replies[0])
        self.assertNotIn("ရပါတယ်နော်", replies[0])
        self.assertNotIn("လွှဲပေးလိုက်ပါနော်", replies[0])

    def test_late_pay_names_known_deadline(self):
        day3 = datetime.datetime(2026, 12, 7, 10, 0, tzinfo=core.MM)
        day3_ms = int(day3.timestamp() * 1000)
        _a, replies, _p = self._decide(
            {"late_pay", "pay_promise"},
            {"unpaid_credit": [{"key_tag": "T__4_3_2027",
                                "day3_ms": day3_ms}]})
        self.assertIn("07/12/2026", replies[0])

    # ---- regressions: the 1-month plan still works ---------------
    def test_one_month_buy_intent_still_works(self):
        intents = core.classify("၁ လယူမယ်")
        self.assertIn("buy", intents)
        self.assertNotIn("credit_duration", intents)
        action, replies, _p = self._decide(
            intents, {"text_months": 1, "text_server": "SG"})
        self.assertEqual(action, "ask_slip")
        self.assertIn("1 လ (SG)", replies[0])

    def test_buy_on_credit_still_uses_plan(self):
        # "အကြွေးနဲ့ ၁ လယူမယ်" IS a plan choice — it issues on
        # credit for 1 month, it does not get the policy answer.
        intents = core.classify("အကြွေးနဲ့ ၁ လယူမယ်")
        self.assertIn("credit", intents)
        self.assertNotIn("credit_duration", intents)
        action, _r, hint = self._decide(
            intents, {"text_months": 1, "text_server": "SG"})
        self.assertEqual(action, "issue_credit")
        self.assertEqual(hint, (1, "SG"))

    def test_credit_request_still_asks_months(self):
        action, replies, _p = self._decide({"credit"})
        self.assertEqual(action, "ask_months")
        self.assertIn("ဘယ်ဆာဗာလေး", replies[0])

    # ---- credit thank-you carries the deadline -------------------
    def test_credit_thank_you_states_deadline(self):
        day3 = datetime.datetime(2026, 12, 7, 10, 0, tzinfo=core.MM)
        text = core.credit_thank_you(None, "TH", 3, "4_3_2027",
                                     10000, day3)
        self.assertIn("၃ ရက်အတွင်း", text)
        self.assertIn("07/12/2026", text)
        self.assertNotIn("အဆင်ပြေတဲ့အချိန်မှ", text)

    def test_credit_thank_you_default_deadline(self):
        # No deadline passed in: still a 3-day deadline, never the
        # old "when convenient" wording.
        text = core.credit_thank_you(None, "SG", 1, "4_1_2027", 4000)
        self.assertIn("၃ ရက်အတွင်း", text)
        self.assertNotIn("အဆင်ပြေတဲ့အချိန်မှ", text)

    def test_credit_deadline_str(self):
        day3 = datetime.datetime(2026, 12, 7, 10, 0, tzinfo=core.MM)
        day3_ms = int(day3.timestamp() * 1000)
        self.assertEqual(
            core.credit_deadline_str(
                {"unpaid_credit": [{"day3_ms": day3_ms}]}),
            "07/12/2026")
        self.assertIsNone(core.credit_deadline_str({}))
        self.assertIsNone(core.credit_deadline_str(
            {"unpaid_credit": []}))


class TestTeachingV1215(unittest.TestCase):
    """v1.2.15 — daily teaching 2026-12-04 (watermark 2026-12-02):
    Dec 3-4 @KHP25 phrases that still hit the unknown fallback,
    plus the Khwar Gyi create-timeout lesson (Dec 4 01:00)."""

    def _decide(self, intents, ctx=None, months=None, server=None):
        return core.decide({"name": "Test", "form": None}, intents,
                           months, server, None, ctx or {})

    # ---- polite buy forms + trial take --------------------------
    def test_polite_buy_forms_classify(self):
        # Thar Latt 2026-12-03 20:18: "Key အသစ်ဝယ်ပါမယ်" got the
        # unknown fallback; Oct 16: "Key အသစ်ဝယ်ချင်ပါတယ်" same —
        # neither contains "ဝယ်မယ်" / "ဝယ်ချင်တယ်" as a substring.
        for t in ("Key အသစ်ဝယ်ပါမယ်", "Key အသစ် ဝယ်ချင်ပါတယ်",
                  "ဝယ်ပါမယ်", "ကီး ဝယ်ချင်ပါတယ်"):
            self.assertIn("buy", core.classify(t), t)

    def test_trial_take_classifies_buy(self):
        # H Mk 2026-12-03 17:00: after trialing SG, "အဲ့တာယူ"
        # (take that one) got the fallback while the loop kept
        # re-asking the server. The buy flow then asks
        # server/months — the bot serves all three trial keys, so
        # it cannot know which one was tried.
        for t in ("အဲ့တာယူ", "အဲ့ဒါယူ", "အဲ့တာပဲယူ", "အဲ့ဒါပဲယူ"):
            self.assertIn("buy", core.classify(t), t)

    def test_trial_take_starts_buy_flow(self):
        action, replies, _p = self._decide(core.classify("အဲ့တာယူ"))
        self.assertEqual(action, "ask_months")
        self.assertIn("ဘယ်နှစ်လ", replies[0])
        self.assertNotIn("နားမလည်လို့", replies[0])

    # ---- goodbye --------------------------------------------------
    def test_goodbye_classifies(self):
        # Live 2026-12-03 05:16: "တာတာပါ" got the unknown fallback.
        for t in ("တာတာပါ", "တာတာ", "တာ့တာ", "ဘိုင်", "bye",
                  "သွားတော့မယ်"):
            self.assertIn("goodbye", core.classify(t), t)

    def test_goodbye_does_not_classify(self):
        # "slip ပို့သွားပြီ" (sent the slip) and bare "သွားပြီ" must
        # NOT be farewells — "သွားပြီ" hides inside "ပို့သွားပြီ".
        self.assertNotIn("goodbye", core.classify("slip ပို့သွားပြီ"))
        self.assertNotIn("goodbye", core.classify("သွားပြီ"))

    def test_goodbye_replies_farewell_not_fallback(self):
        action, replies, _p = self._decide({"goodbye"})
        self.assertEqual(action, "reply_only")
        self.assertIn("တာတာ", replies[0])
        self.assertNotIn("နားမလည်လို့", replies[0])

    # ---- already_told: repeat frustration ------------------------
    def test_repeat_frustration_classifies(self):
        # Nway Oo Aung 2026-12-03 15:00: "ခဏခဏ ပြန်ဖြေနေရတယ်"
        # (having to answer again and again) got the fallback.
        for t in ("ခဏခဏ ပြန်ဖြေနေရတယ်", "ပြန်ဖြေနေရတယ်",
                  "ထပ်ဖြေပေးပါ"):
            self.assertIn("already_told", core.classify(t), t)

    # ---- confused: "what are you saying" ------------------------
    def test_what_are_you_saying_classifies(self):
        # H Mk 2026-12-03 17:00: "ဘာတွေပြောနေတာလဲ" got the fallback.
        for t in ("ဘာတွေပြောနေတာလဲ", "ဘာပြောနေတာလဲ"):
            self.assertIn("confused", core.classify(t), t)

    # ---- servers_ask: "which server" ----------------------------
    def test_which_server_classifies(self):
        self.assertIn("servers_ask", core.classify("ဘယ်ဆာဗာ"))
        self.assertIn("servers_ask", core.classify("ဘယ်ဆာဗာလဲ"))

    # ---- mytel ----------------------------------------------------
    def test_mytel_classifies(self):
        # Live 2026-12-03 05:49: "mytel ရလား" got the unknown
        # fallback once Gemini was removed.
        for t in ("mytel ရလား", "mytelpay ရလား",
                  "Mytel Pay နဲ့ ပေးလို့ရလား"):
            self.assertIn("mytel_ask", core.classify(t), t)

    def test_mytel_answer_says_not_accepted(self):
        action, replies, _p = self._decide({"mytel_ask"})
        self.assertEqual(action, "reply_only")
        self.assertIn("Mytel Pay မရပါဘူး", replies[0])
        self.assertIn("09763423467", replies[0])
        self.assertIn("09668560403", replies[0])

    def test_mytel_beats_payment_methods(self):
        # "mytelpay ရလား" fires both intents — the explicit Mytel
        # answer wins, not the bare numbers reply.
        intents = core.classify("mytelpay ရလား")
        self.assertIn("mytel_ask", intents)
        self.assertIn("payment_methods", intents)
        _a, replies, _p = self._decide(intents)
        self.assertIn("Mytel Pay မရပါဘူး", replies[0])

    def test_payment_methods_reply_unchanged(self):
        # The shared-numbers refactor must not change the reply.
        _a, replies, _p = self._decide({"payment_methods"})
        self.assertIn("09763423467", replies[0])
        self.assertIn("09668560403", replies[0])
        self.assertIn("Payment", replies[0])
        self.assertNotIn("Mytel", replies[0])

    # ---- server_unavailable fallback has no doubled word --------
    def test_server_unavailable_no_server_asked(self):
        # decide() without ctx["server_asked"] must still read
        # cleanly — never "အဲ့ ဆာဗာ ဆာဗာ".
        _a, replies, _p = self._decide({"server_unavailable"})
        self.assertIn("ဆာဗာ မရှိပါဘူးဗျ", replies[0])
        self.assertNotIn("ဆာဗာ ဆာဗာ", replies[0])


class _FakeMarzbanPanel:
    """Minimal Marzban client stub: get_user only."""
    def __init__(self, user=None):
        self._user = user

    def login(self):
        return True

    def get_user(self, tag):
        return self._user


class _FakeXuiPanel:
    """Minimal 3X-UI client stub: find_in_inbound only."""
    def __init__(self, found=None):
        self._found = found

    def login(self):
        return True

    def find_in_inbound(self, tag):
        return self._found, "Outline"


class TestCreateTimeoutRecoveryV1215(unittest.TestCase):
    """v1.2.15 — Dec 4 01:00 Khwar Gyi: the Marzban create POST
    timed out but the user had landed on TH-XI. The bot must check
    the panel before failing, or a retry creates a duplicate key
    (unique_tag appends 2)."""

    def _plan(self, server="TH"):
        return {"server": server, "tag": "KhwarGyi__4_3_2027",
                "total_gb": 1500 * core.GB,
                "marzban_expire": 1804095000,
                "xui_expiry_ms": 1804095000000}

    def _patches(self, panel):
        return (mock.patch.object(
                    panels, "unique_tag",
                    return_value="KhwarGyi__4_3_2027"),
                mock.patch.object(
                    panels, "create_on_server",
                    return_value=(False, None,
                                  "TH create error: timed out")),
                mock.patch.object(
                    panels, "panel_for", return_value=panel))

    def test_marzban_timeout_recovers_landed_key(self):
        user = {"username": "KhwarGyi__4_3_2027",
                "proxies": {"shadowsocks": {
                    "password": "rec0veredpw",
                    "method": "chacha20-ietf-poly1305"}}}
        p1, p2, p3 = self._patches(_FakeMarzbanPanel(user))
        with p1, p2, p3, mock.patch.object(
                panels, "test_key",
                return_value=(True, "157.85.98.70")):
            ok, link, err = panels.issue_key(self._plan(), "pw")
        self.assertTrue(ok, err)
        self.assertIsNone(err)
        self.assertTrue(link.startswith("ss://"))
        self.assertIn("th157.premiumx.giize.com:1081", link)
        userinfo = link[5:].split("@")[0]
        decoded = base64.b64decode(
            userinfo + "=" * (-len(userinfo) % 4)).decode()
        self.assertEqual(decoded, "chacha20-ietf-poly1305:rec0veredpw")

    def test_xui_timeout_recovers_landed_key(self):
        found = {"password": "xuipw",
                 "method": "chacha20-ietf-poly1305",
                 "totalGB": 1610612736000,
                 "expiryTime": 1804095000000}
        p1, p2, p3 = self._patches(_FakeXuiPanel(found))
        with p1, p2, p3, mock.patch.object(
                panels, "test_key",
                return_value=(True, "38.143.181.71")):
            ok, link, err = panels.issue_key(
                self._plan(server="JP"), "pw")
        self.assertTrue(ok, err)
        self.assertIsNone(err)
        self.assertTrue(link.startswith("ss://"))
        self.assertIn("khp-pre2j-telegram-khp25-viber-09773510813"
                          ".thankyouall.giize.com:1080", link)

    def test_timeout_without_landed_key_still_fails(self):
        p1, p2, p3 = self._patches(_FakeMarzbanPanel(None))
        with p1, p2, p3:
            ok, link, err = panels.issue_key(self._plan(), "pw")
        self.assertFalse(ok)
        self.assertIsNone(link)
        self.assertIn("timed out", err)

    def test_recovery_lookup_error_is_not_landed(self):
        p1, p2 = self._patches(_FakeMarzbanPanel(None))[:2]
        with p1, p2, mock.patch.object(
                panels, "panel_for",
                side_effect=RuntimeError("panel down")):
            ok, link, err = panels.issue_key(self._plan(), "pw")
        self.assertFalse(ok)
        self.assertIsNone(link)
        self.assertIn("timed out", err)


class TestTeachingV1216(unittest.TestCase):
    """v1.2.16 — daily teaching 2026-12-05 (watermark 2026-12-03):
    Dec 4 @KHP25 phrases that still hit the unknown fallback."""

    def _decide(self, intents, ctx=None, months=None, server=None):
        return core.decide({"name": "Test", "form": None}, intents,
                           months, server, None, ctx or {})

    # ---- buy: "make the key" / "can I take it now" ---------------
    def test_issue_key_forms_classify_buy(self):
        # Naing Htay Lin 2026-12-04 13:00: "Key. လုပ်ပေးပါဦး"
        # (please make the key) got the unknown fallback.
        for t in ("Key. လုပ်ပေးပါဦး", "ကီး ထုတ်ပေးပါ",
                  "ကီး လုပ်ပေးပါ", "ကီးထုတ်ပေးပါ"):
            self.assertIn("buy", core.classify(t), t)

    def test_take_now_forms_classify_buy(self):
        # Htet Lin Aung 2026-12-04: "အခု ယူလို့ရလား" (can I take
        # it now) got the unknown fallback.
        for t in ("အခု ယူလို့ရလား", "ယူလို့ရလား", "ယူချင်တယ်"):
            self.assertIn("buy", core.classify(t), t)

    def test_take_now_starts_buy_flow(self):
        action, replies, _p = self._decide(
            core.classify("အခု ယူလို့ရလား"))
        self.assertEqual(action, "ask_months")
        self.assertIn("ဘယ်နှစ်လ", replies[0])
        self.assertNotIn("နားမလည်လို့", replies[0])

    def test_trial_issue_form_stays_trial(self):
        # Bare "ထုတ်ပေးပါဦး" is deliberately NOT a buy keyword:
        # "အစမ်းကီး ထုတ်ပေးပါဦး" is a trial ask, not a purchase.
        self.assertIn("trial", core.classify("အစမ်းကီး ထုတ်ပေးပါဦး"))
        self.assertNotIn("buy", core.classify("အစမ်းကီး ထုတ်ပေးပါဦး"))

    # ---- multi_device: 2 devices / 2 people ----------------------
    def test_two_device_classifies(self):
        # Naing Htay Lin 2026-12-04: "2Device" got the fallback.
        for t in ("2 device ရလား", "2Device", "device 2 လုံး",
                  "၂ device ရ"):
            self.assertIn("multi_device", core.classify(t), t)

    def test_two_people_classifies_multi_device(self):
        # Su Sandar Tun 2026-12-04: "၂ ယောက် သုံးလို့ရလား" (can
        # two people use it) got the unknown fallback.
        for t in ("၂ ယောက် သုံးလို့ရလား", "2 ယောက် သုံးလို့ရလား",
                  "နှစ်ယောက် သုံးလို့ရလား"):
            self.assertIn("multi_device", core.classify(t), t)

    def test_multi_device_reply_covers_sharing(self):
        action, replies, _p = self._decide({"multi_device"})
        self.assertEqual(action, "reply_only")
        self.assertIn("ဖုန်း ၃ လုံး", replies[0])  # v1.2.17: 3-phone rule
        self.assertIn("မျှသုံး", replies[0])
        self.assertNotIn("နားမလည်လို့", replies[0])

    def test_device_alone_is_not_multi_device(self):
        # "device မှာ မပေါ်ဘူး" is a not-working complaint, not a
        # sharing question — bare "device" must not fire this.
        self.assertNotIn("multi_device",
                         core.classify("device မှာ မပေါ်ဘူး"))

    # ---- works_ok: short "got it" --------------------------------
    def test_got_it_classifies_works_ok(self):
        # Closer TOme 2026-12-04: "ရပီ မှားချိတ်တာ" (got it, had
        # connected wrongly — self-resolved) got the fallback.
        for t in ("ရပီ", "ရပြီ", "ရပါပြီ", "ရပီ မှားချိတ်တာ",
                  "မှားချိတ်တာ ရသွားပြီ"):
            self.assertIn("works_ok", core.classify(t), t)

    def test_got_it_replies_warm_not_fallback(self):
        action, replies, _p = self._decide({"works_ok"})
        self.assertEqual(action, "reply_only")
        self.assertIn("ဝမ်းသာ", replies[0])
        self.assertNotIn("နားမလည်လို့", replies[0])

    # ---- availability: "is a key available now" ------------------
    def test_availability_classifies(self):
        # Htet Lin Aung 2026-12-04: "SG key ရှိသေးလား" /
        # "key ရောင်းသေးလား" got the unknown fallback.
        for t in ("SG key ရှိသေးလား", "key ရောင်းသေးလား",
                  "ကီး ရောင်းနေသေးလား"):
            self.assertIn("availability", core.classify(t), t)

    def test_availability_guard(self):
        # "ကီး မရှိသေးလား" (isn't the key there yet) is a
        # key-not-received question, never availability.
        self.assertNotIn("availability",
                         core.classify("ကီး မရှိသေးလား"))

    def test_availability_reply_names_server(self):
        _a, replies, _p = self._decide(
            {"availability"}, ctx={"text_server": "SG"})
        self.assertIn("SG ကီးလေး အခု ရှိပါတယ်ဗျ", replies[0])
        self.assertIn("၄,၀၀၀", replies[0])

    def test_availability_reply_generic(self):
        _a, replies, _p = self._decide({"availability"})
        self.assertIn("SG / JP / TH ၃ ခုလုံး ရှိပါတယ်ဗျ", replies[0])
        self.assertIn("၁၀,၀၀၀", replies[0])
        self.assertNotIn("နားမလည်လို့", replies[0])

    # ---- extend_beyond: longer than 3 months ---------------------
    def test_extend_beyond_classifies(self):
        # Nwe Lay 2026-12-04 22:49: "3လထက်တိုးချင်လို kpy
        # ပြန်ပေးပါအုံး ဈေးရောဘယ်လောက်လဲ" got only the price
        # list — no extension answer, no KPay number.
        t = "3လထက်တိုးချင်လိုkpyပြန်ပေးပါအုံးဈေးရောဘယ်လောက်လဲ"
        intents = core.classify(t)
        self.assertIn("extend_beyond", intents)
        self.assertIn("price", intents)
        self.assertIn("payment_methods", intents)

    def test_long_months_classify_extend_beyond(self):
        for t in ("၄ လ ယူမယ်", "၆ လ ယူချင်တယ်", "၅ လ လိုချင်တယ်"):
            self.assertIn("extend_beyond", core.classify(t), t)

    def test_extend_beyond_beats_buy(self):
        # "၆ လ ယူချင်တယ်" is both a buy ask and a beyond-3-months
        # question — the limit answer wins, never a 1–3 month flow.
        _a, replies, _p = self._decide(
            core.classify("၆ လ ယူချင်တယ်"))
        self.assertIn("၃ လအထိပဲ", replies[0])
        self.assertIn("09763423467", replies[0])
        self.assertIn("09668560403", replies[0])
        self.assertNotIn("နားမလည်လို့", replies[0])

    def test_extend_beyond_does_not_fire(self):
        # A plain 3-month buy and a plain renewal are not this.
        self.assertNotIn("extend_beyond", core.classify("၃ လ ယူမယ်"))
        self.assertNotIn("extend_beyond",
                         core.classify("သက်တမ်းထပ်တိုးချင်လို့ပါ"))
        # A calendar month ("၄ လပိုင်း") is not a 4-month plan.
        self.assertNotIn("extend_beyond",
                         core.classify("၄ လပိုင်းမှာ ယူမယ်"))

    def test_renew_still_classifies(self):
        self.assertIn("renew",
                      core.classify("သက်တမ်းထပ်တိုးချင်လို့ပါ"))

    # ---- check_ask: "check it for me" ----------------------------
    def test_check_ask_classifies(self):
        # Nwe Lay 2026-12-04 22:53: "စစ်ကြည့်အုံးနော်" after
        # sending a slip got the unknown fallback.
        for t in ("စစ်ကြည့်အုံးနော်", "စစ်ပေးပါဦး"):
            self.assertIn("check_ask", core.classify(t), t)

    def test_check_ask_replies_asking_what(self):
        action, replies, _p = self._decide({"check_ask"})
        self.assertEqual(action, "reply_only")
        self.assertIn("ဘာလေး စစ်ပေး", replies[0])
        self.assertNotIn("နားမလည်လို့", replies[0])

    def test_gb_check_beats_check_ask(self):
        # "GB စစ်ပေးပါ" is a GB question first — the check_ask
        # branch must never swallow it.
        intents = core.classify("GB စစ်ပေးပါ")
        self.assertIn("gb_check", intents)
        _a, replies, _p = self._decide(intents)
        self.assertIn("Outline app", replies[0])

    # ---- kpy shorthand --------------------------------------------
    def test_kpy_classifies_payment_methods(self):
        self.assertIn("payment_methods",
                      core.classify("kpy ပြန်ပေးပါအုံး"))

    # ---- deliberately untaught ------------------------------------
    def test_garbled_message_stays_unknown(self):
        # Nwe Lay 2026-12-04 22:52: "မကုန်သေကြိုပိဝာ်ထား" is too
        # garbled to teach — the fallback (ask to repeat) is the
        # honest answer, not a guessed intent.
        self.assertEqual(core.classify("မကုန်သေကြိုပိဝာ်ထား"),
                         {"unknown"})


class TestTeachingV1217(unittest.TestCase):
    """v1.2.17 — daily teaching Dec 5–11 (108 plan items,
    watermark 2026-12-04 -> 2026-12-11): real @KHP25 phrases
    that hit the unknown fallback or a wrong intent."""

    def _decide(self, intents, ctx=None, months=None, server=None):
        return core.decide({"name": "Test", "form": None}, intents,
                           months, server, None, ctx or {})

    def _action(self, text, ctx=None):
        return self._decide(core.classify(text), ctx=ctx,
                            months=core.detect_months(text),
                            server=core.detect_server(text))

    # ---- detect_server / detect_months parsing ------------------
    def test_glued_server_forms(self):
        self.assertEqual(core.detect_server("KeyကSg"), "SG")
        self.assertEqual(core.detect_server("SG3လစာ"), "SG")
        self.assertEqual(core.detect_server("SGနဲ့"), "SG")
        self.assertEqual(core.detect_server("JPနဲ့ယူမယ်"), "JP")
        self.assertEqual(core.detect_server("Key က - J P ထဲ က ပါ"),
                         "JP")
        self.assertIsNone(core.detect_server("MSG"))
        self.assertIsNone(core.detect_server("THAI food"))

    def test_server_country_names_and_flags(self):
        self.assertEqual(core.detect_server("Japan တစ်လစာ အကို"),
                         "JP")
        self.assertEqual(core.detect_server("🇸🇬 server ပဲယူပါမယ်"),
                         "SG")
        self.assertEqual(core.detect_server_latest("SG မဟုတ်ဘူး JP"),
                         "JP")

    def test_glued_months_and_phantom_guard(self):
        self.assertEqual(core.detect_months("SG1"), 1)
        self.assertEqual(core.detect_months("SG 2 key"), 2)
        self.assertEqual(core.detect_months("Jp 2စာဗျ"), 2)
        # "သုံးလို့" is the verb "to use", never 3 months.
        self.assertIsNone(core.detect_months("သုံးလို့ရပါတယ်"))
        self.assertIsNone(core.detect_months("key 2 ခု"))
        self.assertIsNone(core.detect_months("SG 3 ယောက်"))

    def test_zwnj_stripped(self):
        self.assertIn("complaint",
                      core.classify("VPNသုံးရတာအဆင်‌မပြေတော့လို့ဗျ"))

    # ---- new intents: escalations --------------------------------
    def test_vless_never_outline_buy(self):
        for t in ("Vless ပဲဝယ်နေကျလေ", "ကျွန်တော်ယူတာက vless keyပါbro"):
            self.assertIn("vless_ask", core.classify(t), t)
            action, replies, _p = self._action(t)
            self.assertEqual(action, "escalate_reply", t)
            self.assertIn("VLESS", replies[0])

    def test_other_vpn_brands(self):
        for t in ("Express VPN အကောင့် ဝယ်လို့ရလား", "Total VPN ရော",
                  "Exprss နင့် outline ဘယ်ဟာကောင်းလဲ့ဗျ"):
            self.assertIn("other_vpn", core.classify(t), t)
            action, replies, _p = self._action(t)
            self.assertEqual(action, "reply_only", t)
            self.assertIn("Outline", replies[0])

    def test_refund_escalates_not_troubleshooting(self):
        t = "မရရင်လည်းငွေပြန်အမ်းပေးလိုက်တော့မယ်ရှင့်"
        self.assertIn("refund", core.classify(t))
        action, _r, _p = self._action(t)
        self.assertEqual(action, "escalate_reply")

    def test_admin_handoff(self):
        action, _r, _p = self._action("Admin နဲ့ ပြောချင်ပါတယ်")
        self.assertEqual(action, "escalate_reply")

    # ---- new intents: reply_only ---------------------------------
    def test_copy_fail_download_how_to_buy(self):
        self.assertIn("copy_fail", core.classify("Copy ယူလို့မရဘူးဗျ"))
        self.assertIn("download_link",
                      core.classify("outline pc download linkလေးရမလား"))
        self.assertIn("download_link",
                      core.classify("Shadowsocksဒေါင်းရမလား"))
        action, replies, _p = self._action(
            "အက် bot နဲ့ ဘယ်လို ဝယ်ရောင်းလုပ်လို့ရလဲ ပြောပြဦးး")
        self.assertEqual(action, "reply_only")
        self.assertIn("slip", replies[0])

    def test_resend_and_send_key_ask(self):
        for t in ("Key လေး ပို့ပေးပါဗျ", "လင့်ပို့ပေးပါဦးရှင့်",
                  "keyပို့ပေးပါဦး", "TH key ပို့ပေးဖို့ ပြောတာပါ"):
            action, _r, _p = self._action(t)
            self.assertEqual(action, "resend_key", t)

    def test_multi_key_any_ok_service_free_month(self):
        self.assertIn("multi_key", core.classify("SG key ၂ခု"))
        self.assertIn("any_ok",
                      core.classify("အဆင်ပြေတဲ့နာမည်နဲ့ရပါတယ်"))
        action, replies, _p = self._action("အာမခံ ရှိလား")
        self.assertIn("လဲပေး", replies[0])
        action, replies, _p = self._action("2လ ၁လ free မရဘူးလား")
        self.assertEqual(action, "reply_only")
        self.assertIn("free လ မရှိပါဘူး", replies[0])
        self.assertNotIn("trial", core.classify("2လ ၁လ free မရဘူးလား")
                         - {"free_month_ask"})

    def test_expiry_account_key_confirm(self):
        for t in ("သက်တမ်းကုန်ခါနီးကြောင့်လား မသိ",
                  "ဒီkeyသက်တမ်းကုန်ပီလားကျိပေးပါဦး",
                  "ညီ Key က သက်တမ်းကုန်တာလား စစ်ကြည့်သေးလားအကို"):
            self.assertIn("expiry_ask", core.classify(t), t)
            self.assertNotIn("buy", core.classify(t), t)
        self.assertIn("account_ask",
                      core.classify("အဲ့ key ဝယ်တဲ့ acc က ဝင်မရတော့လို့ရှင့်"))
        self.assertIn("key_confirm",
                      core.classify("အပေါ်ကkeyတွေမဟုတ်ဘူးလား"))

    def test_server_choice_deictic_swap_consent(self):
        for t in ("ဆာဗာဘယ်လိုရွေးရမလဲ", "SG ပဲ အကောင်းဆုံးမလား",
                  "ဘယ်ဟာပိုအစင်ပြေမယ်လို့ထင်လဲအကို",
                  "Mytel နဲ့ဘယ်ဟာအဆင်ပြေမလဲ"):
            self.assertIn("server_choice", core.classify(t), t)
        self.assertNotIn("mytel_ask",
                         core.classify("Mytel နဲ့ဘယ်ဟာအဆင်ပြေမလဲ"))
        self.assertIn("mytel_ask", core.classify("mytel ရလား"))
        self.assertIn("deictic_server", core.classify("အပေါ်ဆုံးက"))
        self.assertIn("swap_consent",
                      core.classify("ဟုတ် bro အဆင်ပြေသလိုလုပ်ပါဗျ"))
        self.assertIn("swap_ask",
                      core.classify("လဲ ပေးလို့ အဆင်ပြေရင် ဝယ်ဆို ထပ်ဝယ်ပါမယ်"))

    def test_slip_note_try_report_retest(self):
        self.assertIn("slip_note_apology", core.classify(
            "sry bro ဆုံးအောင်မဖတ်မိဘဲ outlineရေးမိသွား"))
        self.assertIn("try_report", core.classify(
            "ဟုတ်သုံးကြည့်ပြီးပြန်ပြောလို့ရမလားအကို"))
        self.assertIn("retest_ask",
                      core.classify("Test ပြန်စမ်းပေးရမှာလား"))

    # ---- guards ---------------------------------------------------
    def test_refusal_question_guard(self):
        got = core.classify("လက်ဆောင် key မပေးတော့ဘူးလား")
        self.assertIn("gift", got)
        self.assertNotIn("refusal", got)
        self.assertIn("refusal", core.classify("မယူတော့ပါဘူး"))

    def test_gift_before_trial(self):
        t = "ဟုတ် အပါတ် free key လေးတစ်ချက်လောက်ပို့ပေးပါဦး"
        action, replies, _p = self._action(t)
        self.assertEqual(action, "reply_only")
        self.assertIn("လက်ဆောင်", replies[0])

    def test_works_ok_yields_to_not_working(self):
        got = core.classify("ခုမ ချိတ်တယ် လိုင်ကထင်သလောက်လည်းမကောင်းဘူးကော")
        self.assertIn("not_working", got)
        self.assertNotIn("works_ok", got)
        got = core.classify("အစမ်းkeyတွေသုံးလို့ရတယ် keyကချိတ်မရလို့")
        self.assertNotIn("trial", got)
        self.assertNotIn("works_ok", got)

    def test_trial_free_vpn_guard(self):
        self.assertNotIn("trial",
                         core.classify("free vpn နဲ့သုံးလို့ရပါတယ်"))

    def test_key_not_received_guards(self):
        self.assertNotIn("key_not_received", core.classify(
            "လ ကုန် ရင် စ ဝယ် မယ် နော် ခုက ၈ ရက် ဆိုတော့ "
            "ဟီုမရောက် သည်မရောက် မှတ်ရခက်လို့"))
        self.assertNotIn("key_not_received", core.classify(
            "စမ်းရသေးဘူး device 10 လုံးလောက်သုံးချင်တာမလို့"))
        self.assertIn("key_not_received",
                      core.classify("အဝယ်ကီးဘယ်မှာလဲ"))
        self.assertIn("key_not_received",
                      core.classify("Key ဝယ်ထားတာလေး လုပ်ပေးပါဦး"))

    def test_buy_for_other_delegation_not_paid_claim(self):
        t = ("1 လ key အဆင်ပြေမယ်ထင်တာလေပို့ထားပေးပါအုံး "
             "iOS users တစ်ဦးကိုပေးချင်လို့")
        got = core.classify(t)
        self.assertIn("buy_for_other", got)
        self.assertNotIn("paid_claim", got)

    def test_confused_before_reseller(self):
        action, replies, _p = self._action(
            "ဘာပြန်ပြောရမှန်းကိုမသိတော့ဘူးရှင့်")
        self.assertEqual(action, "reply_only")
        self.assertIn("တောင်းပန်", replies[0])

    # ---- keyword extensions ---------------------------------------
    def test_buy_forms(self):
        for t in ("Key လိုချင်လို့ bro", "ကီး၀ယ်မယ်", "Key ၀ယ်မု့",
                  "3လအကောင့်ဝယ်ချင်လို", "VPN ဝယ်ချငိလို့ဗျ",
                  "အဆင်ပြေရင်ဝယ်သုံးမှာပါ", "အသစ်ဝယ်ချင်တာ",
                  "ဝယ် မယ် ဗျား", "key ရောင်းပေးပါဦး",
                  "ကီထုတ်ပေးဦးလေရှင့်", "Key ထပ်၀ယ်အုံးမယ်"):
            self.assertIn("buy", core.classify(t), t)

    def test_paid_claim_forms(self):
        for t in ("လွဲပေးလိုက်ပီ", "လွဲလိုက်ပါပြီ", "လွှဲလိုက်ပါပြီ",
                  "3လစာ ငွေလွဲးထားပါတယ်ဆရာ",
                  "ကျနောိ ၃ လစာ ဝယ်ထားတာပါဗျ",
                  "လွဲပိသားလေထက်လွဲရဖို့လာ"):
            self.assertIn("paid_claim", core.classify(t), t)

    def test_works_ok_forms(self):
        for t in ("ခုkeyအဆင်ပြေပါတယ်ဗျ", "သုံးလို့ရပါတယ်",
                  "ပြန်ရတယ်", "အခုတော့ ပြန်ရသွားပီ",
                  "SG နဲ့ဆိုရတယ်ဗျ"):
            self.assertIn("works_ok", core.classify(t), t)

    def test_not_working_forms(self):
        for t in ("ရဘူး", "ရဘုးဗျ စမ်းကြည့် pp",
                  "ညီလေးပေးတဲ့ keyက လိုင်းမတတ်ပါဘူးဆို",
                  "connected ပြနေပေမဲ့", "error ပေါ်နေတယ်",
                  "wifiစက်ပိတ်ပြီးပြန်စမ်းထားတာ မတက်ဘူးဗျ"):
            self.assertIn("not_working", core.classify(t), t)

    def test_trial_forms(self):
        for t in ("မစမ်းရသေးဘူ", "ဘယ်ဟာ စမ်းရမှာလဲ",
                  "ထိုင်း key ခဏသုံးချင်လို့ပါ",
                  "ဟုတ် key စမ်းပြီးလို့ ပို့တာလေ အကို"):
            self.assertIn("trial", core.classify(t), t)

    def test_misc_forms(self):
        self.assertIn("price", core.classify(
            "Key OUTLINE က တစ်လစာ ဘယ်ေလာက်လည်းဗျ"))
        self.assertIn("price",
                      core.classify("3 လ တသောင်းလေးရသေးတယ်မလား"))
        self.assertIn("whoami", core.classify("ကျနော် ကိုမှတ်မိလားဆရာ"))
        self.assertIn("whoami",
                      core.classify("ရောင်းနေကျအကိုမဟုဘူးလား"))
        self.assertIn("how_to_use", core.classify("ဘယ်လိုလုပ်ရမလဲ"))
        self.assertIn("check_ask", core.classify("ကြည့်ပေးပါအုံးဗျ"))
        self.assertIn("check_ask", core.classify("Key ခြေနေလေးအကို"))
        self.assertIn("availability",
                      core.classify("မရတော့တာလားbeo"))
        self.assertIn("greeting", core.classify("မင်္ဂလာ"))
        self.assertIn("complaint",
                      core.classify("မေးတာတခြား ဖြေတာ တခြား"))
        self.assertIn("blessing", core.classify("ရောင်းကောင်းပါစေ"))
        self.assertIn("app_ask", core.classify("V2box happ တို့ ရလား"))
        self.assertIn("gb_check", core.classify(
            "gb ကုန်သွားတာလားဗျ စစ်ကြည့်ပေးပါဦး"))
        self.assertIn("same_code_ask",
                      core.classify("ဒါကိုပြောင်းသုံးရမှာလားဗေ"))
        self.assertIn("how_long", core.classify("ပြန်ပြောပေးအုန်း"))

    def test_multi_device_forms_and_reply(self):
        for t in ("Device ဘယ်နှစ်ခုသုံးလို့ရလဲ",
                  "Devices 3ခုထိသုံးရလား",
                  "Device 10လုံးသုံးလို့ရတယ်ဆို brother",
                  "နောက် devices ဘယ်နှလုံး သုံးလို့ရလဲ"):
            self.assertIn("multi_device", core.classify(t), t)
        _a, replies, _p = self._decide({"multi_device"})
        self.assertIn("ဖုန်း ၃ လုံး", replies[0])

    def test_ack_forms(self):
        for t in ("ကျေးဇူးတင်ပါတယ်", "ကျေးဇူးပါဗျ", "ဟုဆရာ🙏🙏🙏",
                  "ဟုကဲ့ပါ", "ဟုတ်ဗျ", "ဟုတ်ကဲ့ပါဗျာ့",
                  "ဟုတ် ကျေးဇူးပါဗျ", "ဟုတ်ကဲ့ပါအစ်ကို",
                  "ဟု ကျေးဇူးပါနော်", "ဟုတ် ကျေးဇူးတင်ပါတယ်ဗျ",
                  "ကျေးဇူးပါရှင့် သုံးကြည့်လိုက်မယ်နော်",
                  "ကျေဇူးအထူးပါဗျာ့", "ရတယ်ရှင့်"):
            self.assertIn("ack", core.classify(t), t)


class TestSalesServersV1218(unittest.TestCase):
    """v1.2.18 — sales servers matched to the live Family Panel:
    SG PRE6S (3X-UI), TH TH157-OUTLINE (Marzban), JP PRE2J (3X-UI).
    Standing rule: Panel server update/add -> bot update/add too."""

    def test_panels_match_family_panel_sales_servers(self):
        from bot.config import PANELS, VERSION
        self.assertEqual(VERSION, "1.2.18")
        self.assertEqual(PANELS["SG"]["label"], "PRE6S (SG)")
        self.assertEqual(PANELS["SG"]["kind"], "xui")
        self.assertEqual(PANELS["SG"]["share_host"],
                         "khp-pre6s.hi-hi.giize.com")
        self.assertEqual(PANELS["SG"]["share_port"], 1080)
        self.assertEqual(PANELS["TH"]["label"], "TH157-OUTLINE (TH)")
        self.assertEqual(PANELS["TH"]["kind"], "marzban")
        self.assertEqual(PANELS["TH"]["host"],
                         "th157.premiumx.giize.com")
        self.assertEqual(PANELS["TH"]["port"], 1081)
        self.assertEqual(PANELS["JP"]["label"], "PRE2J (JP)")
        self.assertEqual(PANELS["JP"]["kind"], "xui")
        self.assertEqual(PANELS["JP"]["share_port"], 1080)
        self.assertIn("khp-pre2j", PANELS["JP"]["share_host"])

    def test_xui_cookie_is_per_server(self):
        # SG and JP are both 3X-UI now — one shared cookie file
        # would clobber each other's login session.
        self.assertNotEqual(panels.Xui("SG", "pw").cookie,
                            panels.Xui("JP", "pw").cookie)
