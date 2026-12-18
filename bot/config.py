"""Configuration for the KHP Telegram sales bot.

All secrets come from the server .env file — NEVER commit them.
Copy .env.example to .env on the VPS and fill it in.
"""
import os

from dotenv import load_dotenv

load_dotenv()

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
OWNER_ID = int(os.environ.get("OWNER_ID", "5405888258") or 5405888258)
OWNER_USERNAME = os.environ.get("OWNER_USERNAME", "KHP25")

# Bot version — bump on every release. /version reports it, so a
# stale process on the VPS is visible from the chat alone.
VERSION = "1.4.0"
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

# Trial keys — the three links the owner himself publishes in his
# Telegram Business auto-reply (read from away_msg.json 2026-12-03).
# The owner rotates these himself; update here when he rotates them.
TRIAL_LINKS = {
    "SG": 'ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTo5NDNhYTFkZDdmMjk0NzMzOWJhODM4YzQzY2ZhZWMwZQ@khp-pre6s.hi-hi.giize.com:1080?type=tcp#SaleBotTrialSG_200GB_22_12_2026',
    "JP": 'ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTo2ZjM2OWQxN2FiMGM0ODdhYTk0N2M2YTk3Nzg5MmNmZA@khp-pre2j-telegram-khp25-viber-09773510813.thankyouall.giize.com:1080?type=tcp#SaleBotTrialJP_200GB_22_12_2026',
    "TH": 'ss://Y2hhY2hhMjAtaWV0Zi1wb2x5MTMwNTo3NmEzZWs3OHRpdXFxdTY0@th157.premiumx.giize.com:1081#SaleBotTrialTH_200GB_22_12_2026',
}

# Sales servers ONLY — never SG-Gift / JP-Gift.
PANELS = {
    # v1.2.18 (2026-12-19): matched to the live KHP Family Panel
    # sales servers — SG PRE6S (Panel id 3), TH TH157-OUTLINE
    # (id 70), JP PRE2J (id 9). Standing rule: whenever a server
    # is updated/added in the Panel, update/add it here too.
    "SG": {"kind": "xui", "base": "https://pre6s.khp25555.bond:2053",
           "path": "/Ny8gjj9TrSWN1jhiC2",
           "share_host": "khp-pre6s.hi-hi.giize.com", "share_port": 1080,
           "exit_ip": "45.119.200.21",
           "label": "PRE6S (SG)"},
    "TH": {"kind": "marzban", "base": "http://th157.premiumx.giize.com:8001",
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

GB = 1073741824
# v1.4.0 (user 2026-12-19): 4/5/6-month plans added.
PLANS = {1: (400 * GB, 4000), 2: (1000 * GB, 7000),
         3: (1500 * GB, 10000), 4: (2000 * GB, 13000),
         5: (2500 * GB, 16000), 6: (3000 * GB, 18000)}
AMOUNT_TO_MONTHS = {price: m for m, (_gb, price) in PLANS.items()}
# Panel entry ids of the sales servers (Family Panel API, v1.4.0).
PANEL_SERVER_IDS = {"SG": 3, "TH": 70, "JP": 9}
SERVER_FLAGS = {"SG": "🇸🇬", "JP": "🇯🇵", "TH": "🇹🇭"}
PAY_KPAY = "09763423467"
PAY_WAVE = "09668560403"
