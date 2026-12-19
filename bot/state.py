"""Bot state — one JSON file, saved atomically after every mutation
so nothing is lost on restart.

{
  "customers": {user_id: {name, username, form, months, server,
                          stage, troubleshot, last_seen_ms}},
  "issued_keys": [{tag, server, months, gb, expiry_ms, buyer_user_id,
                   buyer_name, issued_ms, txn, pay, amount_ks,
                   credit: bool, reminded_3d: bool, reminded_1d: bool}],
  "pending_slips": [{id, user_id, name, msg_id, photo_path, ocr,
                     queued_ms, reason}],
  "credit_queue": [{buyer_user_id, buyer_name, key_tag, server, months,
                    amount_ks, expiry, issued_ms, paid,
                    day1_ms, day2_ms, day3_ms, usage_log: []}],
  "swaps": [{old_tag, new_tag, server_old, server_new, buyer_user_id,
             buyer_name, swapped_ms, reason}],
  "server_down": {"SG": {"since_ms": ...}, ...},
  "server_down_notified": [{user_id, name, server, notified_ms}],
  "daily": {"YYYY-MM-DD": {"kpay": int, "wave": int, "aya": int,
                           "sales": [..],
                           "swaps": [..]}},
  "broadcast_pending": {owner_id: {text, count, at_ms}}  (confirm step)
}
"""
import json
import os
import threading

from .config import STATE_PATH

_LOCK = threading.Lock()


def _default():
    return {"customers": {}, "issued_keys": [], "pending_slips": [],
            "credit_queue": [], "swaps": [], "server_down": {},
            "server_down_notified": [], "daily": {},
            "broadcast_pending": {}, "incident_alerts": [],
            "failed_slips": {}}


def load():
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as fh:
                st = json.load(fh)
            for k, v in _default().items():
                st.setdefault(k, v)
            return st
        except Exception:
            pass
    return _default()


def save(st):
    """Atomic save (write temp + replace). Thread-safe."""
    with _LOCK:
        os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(st, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_PATH)


def today_key(st=None):
    import datetime
    from .sales_core import MM
    return datetime.datetime.now(MM).strftime("%Y-%m-%d")


def daily(st):
    """Today's daily-sales bucket (created on demand)."""
    key = today_key()
    return st["daily"].setdefault(
        key, {"kpay": 0, "wave": 0, "aya": 0, "sales": [],
              "swaps": []})
