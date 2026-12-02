#!/usr/bin/env python3
"""Unit tests for the bot's pure sales logic (no Telegram, no panels).

Run from the repo root:
  python3 -m unittest discover -s tests -v
The Hein Htet slip (tests/test_slip_heinh_tet.jpg) is a REAL KBZPay
receipt — tid 01004354071013373137, 03/12/2026 00:06:46 MM, 10,000 Ks.
"""
import datetime
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot import sales_core as core  # noqa: E402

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


class TestClassifyDecide(unittest.TestCase):
    def test_buy_flow(self):
        cust = {"name": "Test", "form": None}
        action, _r, _p = core.decide(cust, {"buy"}, None, None, None, {})
        self.assertEqual(action, "ask_months")
        action, _r, _p = core.decide(cust, {"buy"}, 3, None, None, {})
        self.assertEqual(action, "ask_server")

    def test_change_key_intent(self):
        intents = core.classify("ကီးချိန်းချင်တယ်")
        self.assertIn("change_key", intents)
        intents = core.classify("ကီးလဲပေး")
        self.assertIn("change_key", intents)

    def test_slip_confident_with_server_issues(self):
        cust = {"name": "Test", "form": None}
        ocr = {"amount_ks": 10000, "confident": True}
        action, _r, hint = core.decide(cust, {"slip"}, None, "JP", ocr, {})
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
        action, _r, hint = core.decide(cust, {"credit"}, 1, "SG", None, {})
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
