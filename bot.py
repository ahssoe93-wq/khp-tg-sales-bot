#!/usr/bin/env python3
"""KHP Telegram sales bot — entrypoint.

Usage:
  python3 bot.py                  Run the bot (polling).
  python3 bot.py --dry-run        Self-test only, no Telegram, no panels
                                  touched for writing: OCRs the test slip,
                                  runs the fraud checks, and does read-only
                                  panel logins. Exits 0 when all pass.
  python3 bot.py --check-panels   Read-only panel login check only.

Secrets come from .env (BOT_TOKEN). Panel API token is read
from the Panel DB on the same VPS — never commit it.
"""
import argparse
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from bot import handlers, panels, state as state_mod  # noqa: E402
from bot.config import (BOT_TOKEN, IS_WWW, LOG_PATH, PLANS,  # noqa: E402
                        STATE_PATH, VERSION, VERSION_LABEL)
from bot.sales_core import _qr_payload, ocr_slip, txn_counts, used_txns  # noqa: E402


def setup_logging():
    os.makedirs(os.path.dirname(LOG_PATH) or ".", exist_ok=True)
    handler = RotatingFileHandler(LOG_PATH, maxBytes=5 * 1024 * 1024,
                                  backupCount=3, encoding="utf-8")
    fmt = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s")
    handler.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    root.addHandler(console)


def dry_run():
    """Self-test: OCR + fraud checks on the real Hein Htet slip, plus
    read-only panel logins. Nothing is created, sent or written."""
    print("== %s dry-run self-test =="
          % ("KHP sales bot" if not IS_WWW else VERSION_LABEL))
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("  PASS " if cond else "  FAIL ") + name)
        ok = ok and bool(cond)

    slip = os.path.join(HERE, "tests", "test_slip_heinh_tet.jpg")
    if IS_WWW:
        # The fixture slip is a KHP-payee receipt; WWW payees
        # differ, so the OCR checks below cannot pass there.
        print("  SKIP slip test (KHP fixture, WWW instance)")
    elif not os.path.exists(slip):
        print("  SKIP slip test (tests/test_slip_heinh_tet.jpg missing)")
    else:
        r = ocr_slip(slip)
        check("OCR amount 10000", r.get("amount_ks") == 10000)
        check("OCR recipient U Aung Hein Soe",
              r.get("recipient") == "U Aung Hein Soe")
        check("OCR date 03/12/2026", r.get("date") == "03/12/2026")
        check("OCR confident", r.get("confident") is True)
        check("QR check match", r.get("qr_check") == "match")
        check("QR date == printed date",
              r.get("qr_date") == "03/12/2026"
              and not r.get("qr_date_mismatch"))
        payload = _qr_payload(r.get("qr_text"))
        check("KPRSC tid 01004354071013373137",
              payload and payload.get("tid") == "01004354071013373137")
        check("QR not expired (exp 02/01/2027)",
              r.get("qr_expired") is False
              and r.get("qr_exp_date") == "02/01/2027")
        st = state_mod.load()
        check("reuse check hits used txn",
              "01004354071013373137" in used_txns(st))
        check("reuse check ignores fresh txn",
              "01009999999999999999" not in used_txns(st))
        # v1.2.12: the fraud registry itself must load — a bot
        # running without the seed has NO reuse protection.
        counts = txn_counts(st)
        check("seed txns loaded (>100)", counts["seed_ok"] is True
              and (counts["seed"] or 0) > 100)
        check("seed contains Kyaw Myo Lynn txn",
              "01004354071028280707" in used_txns(st))

    # Read-only Family Panel API check (v1.4.0: bot issues via
    # Panel API on localhost; no native panels, no clients created).
    try:
        ups = panels.check_servers(None)
        for server in ("SG", "TH", "JP"):
            check(f"{server} Panel API clients read", ups.get(server))
    except Exception as exc:  # noqa: BLE001
        check("Panel API clients read", False)
        print(f"    error: {exc}")

    # Issue path in dry-run (no panel calls).
    plan = {"tag": "__khp_bot_selftest__", "server": "SG",
            "total_gb": PLANS[1][0], "marzban_expire": 0,
            "xui_expiry_ms": 0}
    ok_issue, link, _err = panels.issue_key(plan, None, True)
    check("issue_key dry-run path", ok_issue and link.startswith("<key"))
    print("RESULT:", "ALL PASS" if ok else "FAILURES — see above")
    return 0 if ok else 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--check-panels", action="store_true")
    args = parser.parse_args()
    setup_logging()
    log = logging.getLogger("khp_bot")
    if args.dry_run:
        return dry_run()
    if args.check_panels:
        ups = panels.check_servers(None)
        for server, up in ups.items():
            print(f"{server}: {'UP' if up else 'DOWN'}")
        return 0 if all(ups.values()) else 1
    if not BOT_TOKEN:
        print("BOT_TOKEN not set — copy .env.example to .env and fill it in.")
        return 2
    log.info("starting %s v%s (pid %s, state: %s)",
             "KHP sales bot" if not IS_WWW else VERSION_LABEL,
             VERSION, os.getpid(), STATE_PATH)
    # v1.2.12: the AI talk layer (Gemini) was removed by user
    # order — the bot is pure rules. Plain log line, not an error;
    # GEMINI_API_KEY in the VPS .env is simply never read.
    log.info("AI talk layer DISABLED (Gemini removed v1.2.12) — "
             "pure rules only")
    # v1.4.0: issuing/test-connect go through the Family Panel
    # API on localhost — no native panels, no sslocal.
    log.info("Panel API base: %s", panels.PANEL_API_BASE)
    app = handlers.build_app()
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    sys.exit(main())
