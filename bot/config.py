"""Configuration for the Telegram sales bot (KHP + reseller instances).

All secrets come from the server .env file — NEVER commit them.
Copy .env.example to .env on the VPS and fill it in.

v1.5.0: INSTANCE env selects the per-instance config — "khp"
(default, behaviour identical to v1.4.0) or "www" (WWW reseller
instance: WWW branding/plans/payment numbers, WWW Panel servers,
scoped Panel token via PANEL_TOKEN_USERNAME, trial links from env).
"""
import os

from dotenv import load_dotenv

load_dotenv()

INSTANCE = (os.environ.get("INSTANCE", "khp") or "khp").strip().lower()
if INSTANCE not in ("khp", "www"):
    raise ValueError("unknown INSTANCE %r (want 'khp' or 'www')"
                     % INSTANCE)
IS_WWW = INSTANCE == "www"

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
if not BOT_TOKEN and os.environ.get("BOT_TOKEN_FILE"):
    # Token intake (admin bot /setbottoken) writes the token to a
    # 600-perm file instead of the env file; read it from there.
    # KHP default unchanged: no BOT_TOKEN_FILE, no file read.
    try:
        with open(os.environ["BOT_TOKEN_FILE"],
                  encoding="utf-8") as _fh:
            BOT_TOKEN = _fh.read().strip()
    except OSError:
        BOT_TOKEN = ""
OWNER_ID = int(os.environ.get("OWNER_ID", "5405888258") or 5405888258)
# Instance admin: receives pending-slip / incident alerts and can
# run every owner command (/ok /no /broadcast ...). OWNER_ID stays
# super-owner with the same commands. KHP default: admin IS the
# owner, so v1.4.0 routing is unchanged.
ADMIN_ID = int(os.environ.get("ADMIN_ID", "") or
               (8666315741 if IS_WWW else OWNER_ID))
OWNER_USERNAME = (os.environ.get("OWNER_USERNAME", "") or
                  ("www461" if IS_WWW else "KHP25")).lstrip("@")

# Bot version — bump on every release. /version reports it, so a
# stale process on the VPS is visible from the chat alone.
VERSION = "1.5.0"
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "data"))
STATE_PATH = os.environ.get(
    "STATE_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                 "data", "state.json"))
USED_TXNS_PATH = os.environ.get(
    "USED_TXNS_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                 "data", "used_txns.json"))
# v1.2.9: read-only seed of the manual sales' txns (see sales_core).
USED_TXNS_SEED_PATH = os.environ.get(
    "USED_TXNS_SEED_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                 "data", "used_txns_seed.json"))
LOG_PATH = os.environ.get(
    "LOG_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                 "data", "bot.log"))
SSLOCAL_BIN = os.environ.get("SSLOCAL_BIN", "sslocal")
FORWARDER_PATH = os.environ.get(
    "FORWARDER_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                 "tools", "forwarder.py"))

# Branding (customer-facing). WWW texts must never say KHP.
BRAND = "WWW - Outline VPN" if IS_WWW else "KHP - 25"
BRAND_SHORT = "WWW" if IS_WWW else "KHP"
BRAND_OUTLINE = "WWW - Outline VPN" if IS_WWW else "KHP Outline VPN"
BOT_DISPLAY = "WWW Outline VPN BOT" if IS_WWW else "KHP - 25 BOT"
VERSION_LABEL = "WWW Outline VPN BOT" if IS_WWW else "KHP Sales Bot"

# Trial keys.
if IS_WWW:
    # WWW trial links come from env only (issued on WWW servers,
    # rotated by wiring TRIAL_LINK_* in the unit env). Empty
    # default = trial gate closed — KHP links must NEVER leak
    # into the WWW bot.
    TRIAL_LINKS = {
        "SG": os.environ.get("TRIAL_LINK_SG", "") or "",
        "JP": os.environ.get("TRIAL_LINK_JP", "") or "",
        "TH": os.environ.get("TRIAL_LINK_TH", "") or "",
    }
else:
    # The three links the owner himself publishes in his Telegram
    # Business auto-reply (read from away_msg.json 2026-12-03).
    # The owner rotates these himself; update here when he rotates
    # them.
    TRIAL_LINKS = {
        "SG": 'ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTo5NDNhYTFkZDdmMjk0NzMzOWJhODM4YzQzY2ZhZWMwZQ@khp-pre6s.hi-hi.giize.com:1080?type=tcp#SaleBotTrialSG_200GB_22_12_2026',
        "JP": 'ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTo2ZjM2OWQxN2FiMGM0ODdhYTk0N2M2YTk3Nzg5MmNmZA@khp-pre2j-telegram-khp25-viber-09773510813.thankyouall.giize.com:1080?type=tcp#SaleBotTrialJP_200GB_22_12_2026',
        "TH": 'ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTo3NmEzZWs3OHRpdXFxdTY0@th157.premiumx.giize.com:1081#SaleBotTrialTH_200GB_22_12_2026',
    }

# Sales servers ONLY — never SG-Gift / JP-Gift.
if IS_WWW:
    # WWW-owned Panel entries (all Marzban): SG WWW-PREMIUM8
    # (id 85), TH TH157-OUTLINE www93 entry (id 68), JP
    # WWW+SBH-JP2 (id 87). Native-panel fields are legacy (the
    # bot issues through the Family Panel API since v1.4.0);
    # kind/label are what panels.py / health_job still read.
    PANELS = {
        "SG": {"kind": "marzban", "label": "WWW-PREMIUM8 (SG)"},
        "TH": {"kind": "marzban", "label": "TH157-OUTLINE (TH)"},
        "JP": {"kind": "marzban", "label": "WWW+SBH-JP2 (JP)"},
    }
    PANEL_SERVER_IDS = {"SG": 85, "TH": 68, "JP": 87}
else:
    PANELS = {
        # v1.2.18 (2026-12-19): matched to the live KHP Family
        # Panel sales servers — SG PRE6S (Panel id 3), TH
        # TH157-OUTLINE (id 70), JP PRE2J (id 9). Standing rule:
        # whenever a server is updated/added in the Panel,
        # update/add it here too.
        "SG": {"kind": "xui", "base": "https://pre6s.khp25555.bond:2053",
               "path": "/Ny8gjj9TrSWN1jhiC2",
               "share_host": "khp-pre6s.hi-hi.giize.com",
               "share_port": 1080,
               "exit_ip": "45.119.200.21",
               "label": "PRE6S (SG)"},
        "TH": {"kind": "marzban",
               "base": "http://th157.premiumx.giize.com:8001",
               "host": "th157.premiumx.giize.com", "port": 1081,
               "exit_ip": "157.85.98.70", "prefix": "TH",
               "label": "TH157-OUTLINE (TH)"},
        "JP": {"kind": "xui", "base": "https://premium2j.khp2555.bond:2053",
               "path": "/Zs7UY0UAR4dR5AxPcH",
               "share_host": ("khp-pre2j-telegram-khp25-viber-09773510813"
                              ".thankyouall.giize.com"),
               "share_port": 1080,
               "exit_ip": "38.143.181.71",
               "label": "PRE2J (JP)"},
    }
    # Panel entry ids of the sales servers (Family Panel API, v1.4.0).
    PANEL_SERVER_IDS = {"SG": 3, "TH": 70, "JP": 9}
SERVER_FLAGS = {"SG": "🇸🇬", "JP": "🇯🇵", "TH": "🇹🇭"}

GB = 1073741824
if IS_WWW:
    # WWW presets (www93, verified live 2026-12-19): no 4/5 tiers.
    PLANS = {1: (250 * GB, 5000), 2: (500 * GB, 9500),
             3: (750 * GB, 13500), 6: (1500 * GB, 25000)}
else:
    # v1.4.0 (user 2026-12-19): 4/5/6-month plans added.
    PLANS = {1: (400 * GB, 4000), 2: (1000 * GB, 7000),
             3: (1500 * GB, 10000), 4: (2000 * GB, 13000),
             5: (2500 * GB, 16000), 6: (3000 * GB, 18000)}
AMOUNT_TO_MONTHS = {price: m for m, (_gb, price) in PLANS.items()}

# Payment methods: (label, number, payee, OCR recipient aliases).
# Aliases are matched in order against the lowercased OCR text —
# WWW KPay payee "U Chan Hlaing Soe" must be tried before the
# Wave payee "Chan Hlaing Soe" it contains. AYApay (WWW only):
# slips are never auto-issued (see sales_core/handlers) — the
# number is shown, a human /ok decides.
if IS_WWW:
    PAYMENT_METHODS = (
        ("KPay", "09696448339", "U Chan Hlaing Soe",
         ("u chan hlaing soe",)),
        ("Wave", "09696448339", "Chan Hlaing Soe",
         ("chan hlaing soe",)),
        ("AYApay", "09458065036", "Su Sandi Aung",
         ("su sandi aung",)),
    )
else:
    PAYMENT_METHODS = (
        ("KPay", "09763423467", "U Aung Hein Soe",
         ("aung hein soe", "u aung hein")),
        ("Wave", "09668560403", "Than Zaw Oo",
         ("than zaw oo",)),
    )
PAY_KPAY = PAYMENT_METHODS[0][1]
PAY_WAVE = PAYMENT_METHODS[1][1]
PAY_AYA = PAYMENT_METHODS[2][1] if len(PAYMENT_METHODS) > 2 else ""
RECIPIENT_TO_PAY = {payee: label
                    for label, _num, payee, _a in PAYMENT_METHODS}
