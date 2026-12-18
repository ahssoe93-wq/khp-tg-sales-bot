#!/usr/bin/env python3
"""KHP Telegram sales bot — entrypoint.

Usage:
  python3 bot.py                  Run the bot (polling).
  python3 bot.py --dry-run        Self-test only, no Telegram, no panels
                                  touched for writing: OCRs the test slip,
                                  runs the fraud checks, and does read-only
                                  panel logins. Exits 0 when all pass.
  python3 bot.py --check-panels   Read-only panel login check only.

Secrets come from .env (BOT_TOKEN, PANEL_PASSWORD). Never commit .env.
"""
import argparse
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from bot import handlers, panels, state as state_mod, testkey  # noqa: E402
from bot.config import (BOT_TOKEN, LOG_PATH, PANEL_PASSWORD,  # noqa: E402
                        STATE_PATH, VERSION)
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
    print("== KHP sales bot dry-run self-test ==")
    ok = True

    def check(name, cond):
        nonlocal ok
        print(("  PASS " if cond else "  FAIL ") + name)
        ok = ok and bool(cond)

    slip = os.path.join(HERE, "tests", "test_slip_heinh_tet.jpg")
    if not os.path.exists(slip):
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

    # Read-only panel logins (no clients created).
    if not PANEL_PASSWORD:
        print("  SKIP panel checks (PANEL_PASSWORD not set in .env)")
    else:
        for server in ("SG", "TH", "JP"):
            try:
                p = panels.panel_for(server, PANEL_PASSWORD)
                p.login()
                if panels.PANELS[server]["kind"] == "xui":
                    res = p.get_client("__khp_bot_selftest__")
                    check(f"{server} panel login + read",
                          not (res.get("obj") or {}).get("client"))
                else:
                    check(f"{server} panel login + read",
                          p.get_user("__khp_bot_selftest__") is None)
            except Exception as exc:  # noqa: BLE001
                check(f"{server} panel login + read", False)
                print(f"    error: {exc}")

    # Issue path in dry-run (no panel calls).
    plan = {"tag": "__khp_bot_selftest__", "server": "SG",
            "total_gb": 400 * 1073741824, "marzban_expire": 0,
            "xui_expiry_ms": 0}
    ok_issue, link, _err = panels.issue_key(plan, PANEL_PASSWORD, True)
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
        if not PANEL_PASSWORD:
            print("PANEL_PASSWORD not set in .env")
            return 2
        ups = panels.check_servers(PANEL_PASSWORD)
        for server, up in ups.items():
            print(f"{server}: {'UP' if up else 'DOWN'}")
        return 0 if all(ups.values()) else 1
    if not BOT_TOKEN:
        print("BOT_TOKEN not set — copy .env.example to .env and fill it in.")
        return 2
    if not PANEL_PASSWORD:
        print("PANEL_PASSWORD not set — copy .env.example to .env.")
        return 2
    log.info("starting KHP sales bot v%s (pid %s, state: %s)",
             VERSION, os.getpid(), STATE_PATH)
    # v1.2.12: the AI talk layer (Gemini) was removed by user
    # order — the bot is pure rules. Plain log line, not an error;
    # GEMINI_API_KEY in the VPS .env is simply never read.
    log.info("AI talk layer DISABLED (Gemini removed v1.2.12) — "
             "pure rules only")
    # Startup self-check (v1.2.1): test-connect needs sslocal, and
    # the VPS install leaves it in the venv bin (not on the service
    # PATH). Log where it was found — or an ERROR when it is missing,
    # so a silent test-connect failure is visible in the log at once.
    _sslocal = testkey.resolve_sslocal()
    if _sslocal:
        log.info("test-connect sslocal: %s", _sslocal)
    else:
        log.error("test-connect sslocal MISSING — keys cannot be "
                  "test-connected until sslocal is installed")
    app = handlers.build_app()
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    sys.exit(main())
