"""Panel clients for the KHP Telegram sales bot.

3X-UI (SG PRE6S, JP PRE2J) and Marzban (TH TH157-OUTLINE). Ported from
~/workspace/tools/telegram/tg_sales.py — same API calls, same lessons:
- Marzban: PUT an explicit password right after creating (auto-generated
  passwords are NOT applied to the running core).
- 3X-UI: totalGB in BYTES, uuid empty; expiry = named date +1 day 00:00 MM.
- Usage: MAX across inbounds, never sum; /clients/get returns
  {"client": {...}, "inboundIds": [...], "usedTraffic": N}.
- Test-connect every key before sending; on test-fail DELETE + RECREATE.
"""
import base64
import json
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from .config import GB, PANELS
from .sales_core import MM, random_password
from . import testkey


def sanitize_tag(tag):
    """Last line of defence before a tag reaches a panel (v1.2, user
    2026-12-03 04:45): a Marzban/3X-UI client name may only contain
    ASCII letters, digits and underscores — anything else (spaces,
    emoji) is stripped here, so a display name can never 422 a
    create. The double underscore in 'Name__D_M_YYYY' is preserved
    (only disallowed characters are removed, never collapsed)."""
    return re.sub(r"[^0-9A-Za-z_]", "", tag or "") or "Customer"


def curl(args, cookie=None):
    cmd = ["curl", "-sk", "--max-time", "20", "--connect-timeout", "5"]
    if cookie:
        cmd += ["-b", cookie, "-c", cookie]
    cmd += args
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.stdout


class Marzban:
    def __init__(self, server, password):
        self.cfg = PANELS[server]
        self.server = server
        self.base = self.cfg["base"].rstrip("/")
        self.pw = password
        self.token = None

    def login(self):
        data = urllib.parse.urlencode(
            {"username": "kohein", "password": self.pw}).encode()
        with urllib.request.urlopen(
                urllib.request.Request(self.base + "/api/admin/token",
                                       data=data), timeout=20) as resp:
            self.token = json.load(resp)["access_token"]
        return True

    def _req(self, method, path, payload=None):
        if not self.token:
            self.login()
        hdr = {"Authorization": "Bearer " + self.token,
               "Content-Type": "application/json"}
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.base + path, data=body,
                                     headers=hdr, method=method)
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.load(resp)

    def get_user(self, username):
        try:
            return self._req("GET", "/api/user/" +
                             urllib.parse.quote(username))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            raise

    def list_users(self):
        return self._req("GET", "/api/users")

    def find_by_prefix(self, prefix):
        try:
            users = self.list_users().get("users", [])
        except Exception:
            return []
        return [u for u in users
                if u.get("username", "").lower().startswith(
                    prefix.lower())]

    def create_user(self, username, password, expire_sec, data_limit):
        payload = {"username": username,
                   "proxies": {"shadowsocks": {"password": password}},
                   "inbounds": {"shadowsocks": ["Shadowsocks TCP"]},
                   "expire": expire_sec, "data_limit": data_limit,
                   "status": "active"}
        created = self._req("POST", "/api/user", payload)
        # Marzban lesson: PUT the explicit password right after creating.
        self._req("PUT", "/api/user/" + urllib.parse.quote(username),
                  {"proxies": {"shadowsocks": {"password": password}},
                   "status": "active"})
        return self.get_user(username)

    def delete_user(self, username):
        try:
            self._req("DELETE", "/api/user/" + urllib.parse.quote(username))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            raise
        return self.get_user(username) is None

    def set_status(self, username, status):
        """status: 'active' | 'disabled'."""
        return self._req("PUT", "/api/user/" + urllib.parse.quote(username),
                         {"status": status})


class Xui:
    def __init__(self, server, password):
        self.cfg = PANELS[server]
        self.server = server
        self.base = self.cfg["base"] + self.cfg["path"]
        self.pw = password
        self.csrf = None
        self.cookie = f"/tmp/khp_bot_xui_{server.lower()}.txt"

    def login(self):
        curl([f"{self.base}/"], self.cookie)
        out = curl([f"{self.base}/csrf-token"], self.cookie)
        self.csrf = json.loads(out).get("obj", "")
        if not self.csrf:
            raise RuntimeError(f"{self.server} panel: no CSRF token")
        r = subprocess.run(
            ["curl", "-sk", "--max-time", "20", "--connect-timeout", "5",
             "-b", self.cookie, "-c", self.cookie,
             "-X", "POST", f"{self.base}/login",
             "-H", f"X-CSRF-Token: {self.csrf}",
             "--data-urlencode", "username=kohein",
             "--data-urlencode", f"password={self.pw}"],
            capture_output=True, text=True)
        if not json.loads(r.stdout).get("success", False):
            raise RuntimeError(f"{self.server} panel login failed")
        return True

    def api(self, path, data=None):
        headers = [f"X-CSRF-Token: {self.csrf}"] if self.csrf else []
        cmd = [f"{self.base}{path}"]
        if data is not None:
            cmd += ["-H", "Content-Type: application/json", "-d", data]
        for h in headers:
            cmd += ["-H", h]
        out = curl(cmd, self.cookie)
        try:
            return json.loads(out)
        except Exception:
            return {"success": False, "raw": out[:300]}

    def get_client(self, email):
        return self.api(f"/panel/api/clients/get/"
                        f"{urllib.parse.quote(email)}")

    def add_client(self, email, total_gb, expiry_ms):
        payload = json.dumps({
            "client": {"email": email, "totalGB": total_gb,
                       "expiryTime": expiry_ms, "enable": True},
            "inboundIds": [1]})
        return self.api("/panel/api/clients/add", data=payload)

    def del_client(self, email):
        return self.api(f"/panel/api/clients/del/"
                        f"{urllib.parse.quote(email)}")

    def get_inbound(self, inbound_id=1):
        res = self.api(f"/panel/api/inbounds/get/{inbound_id}")
        return res.get("obj", {})

    def find_in_inbound(self, email):
        obj = self.get_inbound(1)
        settings = obj.get("settings", {})
        if isinstance(settings, str):
            settings = json.loads(settings)
        for c in settings.get("clients", []):
            if c.get("email") == email:
                return c, obj.get("remark", "Outline")
        return None, obj.get("remark", "Outline")

    def find_by_prefix(self, prefix):
        obj = self.get_inbound(1)
        settings = obj.get("settings", {})
        if isinstance(settings, str):
            settings = json.loads(settings)
        return [c for c in settings.get("clients", [])
                if c.get("email", "").lower().startswith(
                    prefix.lower())]

    def set_enable(self, email, enable):
        """Enable/disable a client (update call, id as STRING)."""
        res = self.get_client(email)
        client = (res.get("obj") or {}).get("client")
        if not client:
            return False
        client = dict(client)
        client["id"] = str(client["id"])
        client["enable"] = bool(enable)
        out = self.api(f"/panel/api/clients/update/"
                       f"{urllib.parse.quote(email)}",
                       data=json.dumps(client))
        return bool(out.get("success"))


def panel_for(server, pw):
    return Marzban(server, pw) if PANELS[server]["kind"] == "marzban" \
        else Xui(server, pw)


def build_marzban_link(method, password, server, tag):
    cfg = PANELS[server]
    raw = base64.b64encode(f"{method}:{password}".encode()).decode()
    raw = raw.rstrip("=")
    return (f"ss://{raw}@{cfg['host']}:{cfg['port']}"
            f"#{cfg['prefix']}-{tag}")


def build_xui_link(method, password, server, tag, total_gb, expiry_ms):
    cfg = PANELS[server]
    raw = base64.b64encode(f"{method}:{password}".encode()).decode()
    raw = raw.rstrip("=")
    remaining = max(0, expiry_ms - int(time.time() * 1000))
    days = remaining // 86400000
    hours = (remaining % 86400000) // 3600000
    gb = total_gb / GB
    frag = (f"Outline-{tag}-{gb:.2f}GB📊-{days}D,{hours}H⏳")
    frag_enc = urllib.parse.quote(frag, safe="")
    return (f"ss://{raw}@{cfg['share_host']}:{cfg['share_port']}"
            f"?type=tcp#{frag_enc}")


def tag_exists(server, tag, pw):
    """True if a client with this tag already exists on the server."""
    try:
        p = panel_for(server, pw)
        p.login()
        if PANELS[server]["kind"] == "marzban":
            return p.get_user(tag) is not None
        res = p.get_client(tag)
        return bool(res.get("obj"))
    except Exception:
        return False


def unique_tag(server, base_tag, pw):
    """Append 2/3/... if the tag already exists on that server."""
    tag = base_tag
    n = 2
    while tag_exists(server, tag, pw):
        tag = f"{base_tag}{n}"
        n += 1
        if n > 9:
            break
    return tag


def create_on_server(server, tag, total_gb, marz_exp, xui_exp, pw):
    """Create the key on the panel. Returns (ok, link, error)."""
    tag = sanitize_tag(tag)
    cfg = PANELS[server]
    try:
        p = panel_for(server, pw)
        p.login()
        if cfg["kind"] == "marzban":
            user_pw = random_password()
            got = p.create_user(tag, user_pw, marz_exp, total_gb)
            if not got or got.get("status") != "active":
                return False, None, f"marzban create/verify failed: {got}"
            method = got.get("proxies", {}).get("shadowsocks", {}).get(
                "method", "chacha20-ietf-poly1305")
            link = build_marzban_link(method, user_pw, server, tag)
            return True, link, None
        res = p.add_client(tag, total_gb, xui_exp)
        if not res.get("success"):
            return False, None, f"xui add failed: {res}"
        found, _remark = p.find_in_inbound(tag)
        if not found or not found.get("password"):
            return False, None, "xui verify: client not in inbound"
        method = found.get("method", "chacha20-ietf-poly1305")
        link = build_xui_link(method, found["password"], server, tag,
                              found.get("totalGB", total_gb),
                              found.get("expiryTime", xui_exp))
        return True, link, None
    except Exception as exc:  # noqa: BLE001
        return False, None, f"{server} create error: {exc}"


def delete_on_server(server, tag, pw):
    """Delete the key; returns True if gone afterwards."""
    try:
        p = panel_for(server, pw)
        p.login()
        if PANELS[server]["kind"] == "marzban":
            return p.delete_user(tag)
        p.del_client(tag)
        res = p.get_client(tag)
        return not res.get("obj")
    except Exception:
        return False


def test_key(link, expected_ip):
    """Test one ss:// link through a temp sslocal. Returns (ok, ip)."""
    return testkey.test_key(link, expected_ip)


def recover_link(server, tag, pw):
    """Rebuild the ss:// link from the panel record for a tag that
    already exists there. A create call can FAIL even though the key
    landed (v1.2.15, Dec 4 01:00 Khwar Gyi: the Marzban POST timed
    out but the user existed on TH-XI — the loop verified it on the
    panel, test-connected and sent it instead of failing). Returns
    the link, or None when the tag is not on the panel. Never
    raises: a failed lookup is just "not landed"."""
    try:
        p = panel_for(server, pw)
        p.login()
        if PANELS[server]["kind"] == "marzban":
            u = p.get_user(tag)
            if not u:
                return None
            proxies = (u.get("proxies") or {}).get("shadowsocks") or {}
            password = proxies.get("password")
            if not password:
                return None
            method = proxies.get("method", "chacha20-ietf-poly1305")
            return build_marzban_link(method, password, server, tag)
        found, _remark = p.find_in_inbound(tag)
        if not found or not found.get("password"):
            return None
        return build_xui_link(
            found.get("method", "chacha20-ietf-poly1305"),
            found["password"], server, tag,
            found.get("totalGB") or 0, found.get("expiryTime") or 0)
    except Exception:
        return None


def issue_key(plan, pw, dry_run=False):
    """Create + test-connect a key. On test-fail: DELETE + RECREATE once
    with a fresh password (a re-PUT does NOT fix a failed push).
    Returns (ok, link, error). In dry-run mode nothing is created."""
    server = plan["server"]
    tag = sanitize_tag(plan["tag"])
    if dry_run:
        return True, f"<key link for {tag}>", None
    tag = unique_tag(server, tag, pw)
    plan["tag"] = tag
    for attempt in (1, 2):
        ok, link, err = create_on_server(
            server, tag, plan["total_gb"], plan["marzban_expire"],
            plan["xui_expiry_ms"], pw)
        if not ok:
            # A failed create may still have landed (timeout after
            # the panel wrote the user) — check the panel before
            # failing, or a retry would create a DUPLICATE key.
            link = recover_link(server, tag, pw)
            if not link:
                return False, None, err
        ok_test, ip = test_key(link, PANELS[server]["exit_ip"])
        if ok_test:
            return True, link, None
        delete_on_server(server, tag, pw)
    # Both attempts failed: surface the NAMED reason when the test
    # could not run at all (v1.2.1: missing sslocal), so the owner
    # alert says what is actually wrong instead of the generic line.
    return False, None, (testkey.LAST_ERROR
                         or "test-connect failed twice after recreate")


def find_customer_key(base_name, pw):
    """Find a customer's existing key on the 3 sales servers.
    Returns (server, tag, expire_sec_or_ms, total_gb, used_bytes) or None.
    Prefers the state-recorded key (caller checks that first)."""
    for server in ("SG", "TH", "JP"):
        try:
            p = panel_for(server, pw)
            p.login()
            if PANELS[server]["kind"] == "marzban":
                for u in p.find_by_prefix(base_name):
                    return (server, u["username"], u.get("expire"),
                            u.get("data_limit"), u.get("used_traffic", 0))
            else:
                for c in p.find_by_prefix(base_name):
                    got = p.get_client(c["email"])
                    used = 0
                    try:
                        used = got["obj"]["client"].get("usedTraffic", 0)
                    except Exception:
                        pass
                    return (server, c["email"], c.get("expiryTime"),
                            c.get("totalGB"), used)
        except Exception:
            continue
    return None


def get_key_status(server, tag, pw):
    """Live status of one key: (expire_ms, total_gb, used_bytes) or None.
    expire_ms is a Unix-ms timestamp on both panel kinds."""
    import datetime
    try:
        p = panel_for(server, pw)
        p.login()
        if PANELS[server]["kind"] == "marzban":
            u = p.get_user(tag)
            if not u:
                return None
            return (int(u.get("expire", 0)) * 1000,
                    u.get("data_limit") or 0,
                    u.get("used_traffic") or 0)
        res = p.get_client(tag)
        obj = res.get("obj") or {}
        client = obj.get("client") or {}
        if not client:
            return None
        return (client.get("expiryTime") or 0,
                client.get("totalGB") or 0,
                obj.get("usedTraffic") or 0)
    except Exception:
        return None


def swap_key(customer, target_server, pw, dry_run=False, old=None):
    """Swap: DELETE the old key FIRST, then issue the new one on the
    target server with the SAME tag/expiry and remaining GB
    (old GB minus already-used GB). Returns (ok, link, named, error).
    `old` may be a find_customer_key() tuple to skip the lookup."""
    import datetime
    if old is None:
        from .sales_core import clean_tag_name
        old = find_customer_key(clean_tag_name(customer["name"]), pw)
    if dry_run:
        return True, "<swapped key link>", "25_12_2026", None
    if not old:
        return False, None, None, ("old key not found on SG/TH/JP — "
                                   "needs operator")
    old_server, old_tag, old_exp, old_gb, used = old
    if old_server == target_server:
        # Same server: delete + recreate with the same tag.
        pass
    remaining = max(1 * GB, (old_gb or 0) - (used or 0))
    if PANELS[old_server]["kind"] == "marzban":
        named = datetime.datetime.fromtimestamp(
            old_exp, MM).strftime("%d_%m_%Y")
        marz_exp, xui_exp = old_exp, int(
            (datetime.datetime.fromtimestamp(old_exp, MM)
             + datetime.timedelta(days=1)).replace(
                 hour=0, minute=0, second=0, microsecond=0).timestamp()
            * 1000)
    else:
        named = datetime.datetime.fromtimestamp(
            old_exp / 1000, MM).strftime("%d_%m_%Y")
        xui_exp = old_exp
        marz_exp = int(
            datetime.datetime.fromtimestamp(old_exp / 1000, MM).replace(
                hour=23, minute=59, second=0, microsecond=0).timestamp())
    if not delete_on_server(old_server, old_tag, pw):
        return False, None, None, f"could not delete old key {old_tag}"
    plan = {"tag": old_tag, "server": target_server,
            "total_gb": remaining, "marzban_expire": marz_exp,
            "xui_expiry_ms": xui_exp, "named": named,
            "months": 0, "price": 0}
    ok, link, err = issue_key(plan, pw, dry_run)
    if not ok:
        return False, None, None, err
    return True, link, named, None


def check_servers(pw):
    """Panel login health for SG/TH/JP. Returns {server: bool}."""
    out = {}
    for server in ("SG", "TH", "JP"):
        try:
            p = panel_for(server, pw)
            p.login()
            out[server] = True
        except Exception:
            out[server] = False
    return out
