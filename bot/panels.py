"""Family Panel API client (v1.4.0, user order 2026-12-19).

The Sale Bot no longer touches native Marzban/3X-UI panels.
Buy / renew / change / delete / status / health all go through
the KHP Family Panel key APIs, so Panel rules apply: sales are
counted in the Panel sales list (channel tg, actual price),
credit counts only when paid, a server change is a Panel move
(same expiry, remaining GB, never a sale).

Bot and Panel run on the same VPS (sg1): the API is called on
localhost (gunicorn 127.0.0.1:5000), so domain/DNS state never
matters. The api_token is read read-only from the Panel DB meta
table at call time (rotation auto-follows) and is never logged.
PANEL_API_BASE / PANEL_API_TOKEN / PANEL_DB_PATH env overrides
exist for tests and local runs.

v1.5.0 reseller instances: PANEL_TOKEN_USERNAME=<reseller>
(e.g. www93) reads that reseller's scoped token from Panel DB
meta key 'api_token:<username>' (Panel v6.3.43 storage, verified
live) — NEVER the admin 'api_token'. PANEL_API_TOKEN env still
wins when set. With neither set, the admin token is read exactly
as before (KHP instance).
"""
import datetime
import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import GB, PANEL_SERVER_IDS, PANELS

PANEL_API_BASE = os.environ.get("PANEL_API_BASE",
                                "http://127.0.0.1:5000")
PANEL_DB_PATH = os.environ.get("PANEL_DB_PATH",
                               "/opt/khp-panel/khp_panel.db")


class PanelApiError(Exception):
    pass


def _token():
    tok = os.environ.get("PANEL_API_TOKEN") or ""
    if tok:
        return tok
    username = (os.environ.get("PANEL_TOKEN_USERNAME") or "").strip()
    # Reseller instance: scoped token only. A missing scoped token
    # is a hard error — falling back to the admin token would let
    # a reseller bot act as admin.
    key = "api_token:%s" % username if username else "api_token"
    try:
        db = sqlite3.connect("file:%s?mode=ro" % PANEL_DB_PATH,
                             uri=True, timeout=5)
        try:
            row = db.execute(
                "SELECT value FROM meta WHERE key=?", (key,)
            ).fetchone()
        finally:
            db.close()
    except Exception as exc:  # noqa: BLE001
        raise PanelApiError("panel token unreadable: %s" % exc)
    if not row or not row[0]:
        raise PanelApiError("panel %s missing" % key)
    return row[0]


def _call(method, path, payload=None, timeout=60):
    data = json.dumps(payload).encode() if payload is not None \
        else None
    req = urllib.request.Request(PANEL_API_BASE + path, data=data,
                                 method=method)
    req.add_header("Authorization", "Bearer " + _token())
    if payload is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        raise PanelApiError("panel %s %s -> HTTP %s: %s"
                            % (method, path, exc.code, body[:200]))
    except Exception as exc:  # noqa: BLE001
        raise PanelApiError("panel %s %s failed: %s"
                            % (method, path, exc))
    try:
        out = json.loads(body)
    except ValueError:
        raise PanelApiError("panel %s %s: non-JSON reply"
                            % (method, path))
    if isinstance(out, dict) and out.get("ok") is False:
        raise PanelApiError("panel %s %s: %s"
                            % (method, path,
                               out.get("error") or "not ok"))
    return out


def _sid(server):
    return PANEL_SERVER_IDS[server]


def _q(name):
    return urllib.parse.quote(name, safe="")


def clients(server):
    out = _call("GET", "/api/server/%d/clients" % _sid(server))
    return out.get("clients") or []


def find_client(server, tag):
    for c in clients(server):
        if c.get("name") == tag:
            return c
    return None


def diagnose(server, tag):
    """Panel-side test-connect probe (Key Doctor ssprobe)."""
    return _call("POST", "/api/server/%d/clients/%s/diagnose"
                 % (_sid(server), _q(tag)), {})


def _test_connect_ok(server, tag):
    """(ok, detail) from the Panel diagnose test_connect check."""
    try:
        out = diagnose(server, tag)
    except PanelApiError as exc:
        return False, str(exc)
    for chk in out.get("checks") or []:
        if chk.get("key") == "test_connect":
            return bool(chk.get("ok")), chk.get("detail") or ""
    return False, "diagnose gave no test_connect check"


def _named_from_iso(iso):
    try:
        d = datetime.date.fromisoformat(str(iso)[:10])
        return "%d_%d_%d" % (d.day, d.month, d.year)
    except ValueError:
        return str(iso or "")


def issue_key(plan, pw=None, dry_run=False):
    """Create a bought/renew/credit key via Panel add-key.

    plan: sales_core.plan_key dict (+ credit/dont_count flags).
    On success plan is updated in place with the Panel name,
    expiry and limit. The key is test-connected through the
    Panel diagnose probe before it may be sent; a failed probe
    deletes the created key again so an owner /ok retry can
    never double-issue or double-count the sale.
    Returns (ok, link, err)."""
    if dry_run:
        return True, "<key dry-run %s>" % plan.get("tag"), None
    server = plan["server"]
    months = int(plan["months"])
    gb = int(plan["total_gb"] // GB)
    # Exact term: 30 days per month (user terms 30/60/90/120/
    # 150/180) — Panel preset expiry is calendar months, so the
    # expiry date is always sent explicitly.
    expiry_date = (datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=6, minutes=30))
    ).date() + datetime.timedelta(days=30 * months)).isoformat()
    if plan.get("renew_tag") and not plan.get("credit"):
        return _renew_via_edit(plan, server, months, gb)
    payload = {
        "name": plan.get("base_name")
                or str(plan.get("tag", "")).split("__")[0],
        "months": months,
        "gb": gb,
        "expiry_date": expiry_date,
        "actual_price": int(plan["price"]),
        "channel": "tg",
        "credit": bool(plan.get("credit")),
        "dont_count": bool(plan.get("dont_count")),
    }
    try:
        out = _call("POST", "/api/server/%d/add-key" % _sid(server),
                    payload)
    except PanelApiError as exc:
        return False, None, str(exc)
    name = out.get("name")
    link = out.get("link")
    if not name or not link:
        return False, None, "panel add-key reply missing name/link"
    # Mis-price guard: never ship a sale the Panel recorded at a
    # different price/GB than the customer paid for.
    if int(out.get("price_ks") or 0) != int(plan["price"]) \
            or int(out.get("gb") or 0) != gb:
        try:
            delete_on_server(server, name)
        except Exception:  # noqa: BLE001
            pass
        return False, None, (
            "panel recorded price/gb mismatch for %s "
            "(price_ks=%s gb=%s, want %s/%s) — key deleted"
            % (name, out.get("price_ks"), out.get("gb"),
               plan["price"], gb))
    ok, detail = _test_connect_ok(server, name)
    if not ok:
        try:
            delete_on_server(server, name)
        except Exception:  # noqa: BLE001
            pass
        return False, None, ("test-connect failed for %s: %s "
                             "— key deleted" % (name, detail))
    plan["tag"] = name
    plan["named"] = _named_from_iso(out.get("expiry"))
    if out.get("expiry_ts"):
        plan["xui_expiry_ms"] = int(out["expiry_ts"]) * 1000
    if out.get("limit"):
        plan["total_gb"] = int(out["limit"])
    return True, link, None


def _renew_via_edit(plan, server, months, gb):
    """Paid renewal = Panel edit with extend_months: books the
    extension sale on the payment day (Panel rule), expiry =
    old expiry + 30*months (early renewal keeps remaining days;
    already-expired restarts from today), GB reset to the full
    tier. The plain /renew endpoint records NO sale — never use
    it for paid renewals. Falls back to a fresh add-key only
    when the old key is not in the Panel list at all."""
    tag = plan["renew_tag"]
    try:
        cur = find_client(server, tag)
    except PanelApiError as exc:
        return False, None, str(exc)
    if not cur:
        plan = dict(plan)
        plan.pop("renew_tag", None)
        return issue_key(plan)
    mm = datetime.timezone(datetime.timedelta(hours=6, minutes=30))
    today = datetime.datetime.now(mm).date()
    old_exp = cur.get("expiry") or 0
    base = today
    if old_exp:
        old_date = datetime.datetime.fromtimestamp(old_exp, mm).date()
        # 3X-UI expiry is named-date+1 00:00; Marzban 23:59 named.
        if old_date > today:
            base = old_date - datetime.timedelta(days=1) \
                if PANELS[server]["kind"] == "xui" else old_date
    new_date = base + datetime.timedelta(days=30 * months)
    payload = {"extend_months": months, "months": months,
               "gb": gb, "expiry_date": new_date.isoformat(),
               "actual_price": int(plan["price"]),
               "channel": "tg",
               "dont_count": bool(plan.get("dont_count"))}
    try:
        out = _call("POST", "/api/server/%d/clients/%s/edit"
                    % (_sid(server), _q(tag)), payload)
    except PanelApiError as exc:
        return False, None, str(exc)
    name = out.get("name") or tag
    link = out.get("link")
    if not link:
        return False, None, "panel edit reply missing link"
    if not plan.get("dont_count") and \
            not out.get("extension_sale_recorded"):
        return False, None, ("renewed %s but Panel recorded no "
                             "extension sale" % name)
    # Fresh full GB for the new term (edit preserves lifetime
    # used against the new limit otherwise).
    try:
        _call("POST", "/api/server/%d/clients/%s/gb-reset"
              % (_sid(server), _q(name)), {})
    except PanelApiError as exc:
        return False, None, "gb-reset after renew failed: %s" % exc
    ok, detail = _test_connect_ok(server, name)
    if not ok:
        return False, None, ("renewed %s but test-connect "
                             "failed: %s" % (name, detail))
    plan["tag"] = name
    plan["named"] = _named_from_iso(new_date.isoformat())
    if out.get("expiry"):
        plan["xui_expiry_ms"] = int(out["expiry"]) * 1000
    plan["total_gb"] = gb * GB
    return True, link, None


def credit_dismiss(server, tag):
    """Remove a Panel credit debt without touching the key —
    used when the bot settles a credit with a fresh paid key
    (the paid key is the counted sale; the debt must not linger
    in the Panel CREDIT list)."""
    out = _call("POST", "/api/credits/dismiss",
                {"server_id": _sid(server), "name": tag})
    return bool(out.get("ok"))


def swap_key(customer, target_server, pw=None, dry_run=False,
             old=None):
    """Server change = Panel move-key (same expiry, remaining GB,
    never a sale; old key keeps 24h grace per Panel rules).
    old = (old_server, tag, ...). Returns (ok, link, new_name,
    err); new_name may carry the Marzban GB segment."""
    if dry_run:
        return True, "<key dry-run>", (old or [None, ""])[1], None
    old_server, tag = old[0], old[1]
    try:
        if target_server == old_server:
            out = _call("GET", "/api/server/%d/link/%s"
                        % (_sid(old_server), _q(tag)))
            name, link = tag, out.get("link")
        else:
            try:
                out = _call(
                    "POST", "/api/server/%d/clients/%s/move"
                    % (_sid(old_server), _q(tag)),
                    {"target_server_id": _sid(target_server)})
            except PanelApiError as exc:
                if "client not found" not in str(exc):
                    raise
                # A key created seconds ago can miss the Panel's
                # cached backend list — refresh it and retry once.
                clients(old_server)
                time.sleep(2)
                out = _call(
                    "POST", "/api/server/%d/clients/%s/move"
                    % (_sid(old_server), _q(tag)),
                    {"target_server_id": _sid(target_server)})
            name, link = out.get("name") or tag, out.get("link")
    except PanelApiError as exc:
        return False, None, None, str(exc)
    if not link:
        return False, None, None, "panel move reply missing link"
    ok, detail = _test_connect_ok(target_server, name)
    if not ok:
        # The move itself succeeded in the Panel — never undo a
        # customer key over a probe failure; escalate instead.
        return False, None, name, (
            "moved %s -> %s but test-connect failed: %s"
            % (tag, target_server, detail))
    return True, link, name, None


def get_key_status(server, tag, pw=None):
    """(expiry_ms, total_bytes, used_bytes) or None."""
    try:
        c = find_client(server, tag)
    except PanelApiError:
        return None
    if not c:
        return None
    return (int((c.get("expiry") or 0) * 1000),
            int(c.get("limit") or 0), int(c.get("used") or 0))


def delete_on_server(server, tag, pw=None):
    out = _call("POST", "/api/server/%d/delete-key" % _sid(server),
                {"name": tag})
    return bool(out.get("ok"))


def set_enabled(server, tag, enable):
    out = _call("POST", "/api/server/%d/clients/%s/toggle"
                % (_sid(server), _q(tag)), {"enable": bool(enable)})
    return bool(out.get("ok"))


def check_servers(pw=None):
    """{server: bool} — Panel API clients read per sales server
    (a live backend fetch in the Panel, so a down native server
    reads as DOWN here too)."""
    ups = {}
    for server in PANELS:
        try:
            clients(server)
            ups[server] = True
        except Exception:  # noqa: BLE001
            ups[server] = False
    return ups


def find_customer_key(base_name, pw=None):
    """Latest-expiry key named base_name__* on any sales server,
    as (server, tag, expiry_ms, limit, used) or None."""
    best = None
    for server in PANELS:
        try:
            rows = clients(server)
        except PanelApiError:
            continue
        for c in rows:
            if str(c.get("name", "")).startswith(base_name + "__"):
                cand = (server, c["name"],
                        int((c.get("expiry") or 0) * 1000),
                        int(c.get("limit") or 0),
                        int(c.get("used") or 0))
                if best is None or cand[2] > best[2]:
                    best = cand
    return best
