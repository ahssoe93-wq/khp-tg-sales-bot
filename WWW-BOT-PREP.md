# WWW Sale Bot — prep note (2026-12-19, PREP ONLY, not deployed)

Bot: **WWW Outline VPN BOT** @WWWoutlineVPNsales_bot (created by user in
BotFather; user stays owner). WWW @www461 = bot Admin (pending alerts,
/ok /no). Panel v6.3.43 per-reseller API tokens live; www93 token is
scoped to WWW servers only.

## 1. Codebase: what is per-instance today (khp-tg-sales-bot v1.4.0)

Already env-driven (`.env` on sg1, `/opt/khp-sales-bot`): `BOT_TOKEN`,
`OWNER_ID` (default 5405888258), `OWNER_USERNAME` (default KHP25),
`DATA_DIR/STATE_PATH/USED_TXNS_PATH/LOG_PATH`, `PANEL_API_BASE`,
`PANEL_API_TOKEN`, `PANEL_DB_PATH`. State is one JSON file
(`bot/state.py`, path from env) — a second instance needs its own
data dir/state/used-txns/log or customers/pending/txn-reuse mix.

Hardcoded in `bot/config.py` (must become per-instance config):
- `TRIAL_LINKS` SG/JP/TH ss links (KHP SaleBotTrial keys)
- `PANELS` native panel bases/paths/share hosts/exit IPs (legacy,
  mostly unused since v1.4.0 Panel-API migration — verify before reuse)
- `PLANS` {1:400GB/4000, 2:1000/7000, 3:1500/10000, 4:2000/13000,
  5:2500/16000, 6:3000/18000} + `AMOUNT_TO_MONTHS` (slip amount map)
- `PANEL_SERVER_IDS` {SG:3, TH:70, JP:9}
- `PAY_KPAY` / `PAY_WAVE` numbers

Hardcoded in handlers/sales_core (must parameterise):
- Payee names "U Aung Hein Soe" (KPay) / "Than Zaw Oo" (Wave) —
  payment text AND slip OCR recipient matching (`sales_core.py`
  recipient detection, `handlers.py` pay-method decision). WWW slips
  will carry WWW's payee names, so OCR recipient rules are per-instance.
- Branding/texts: "KHP - 25 BOT" welcome, KHP mentions in
  handlers/sales_core/bot.py, trial closing + how-to video link
  (t.me/SSH_and_Injectors/3), trial price list text.
- Owner model is single `OWNER_ID`: `_is_owner`, owner commands scope,
  pending-slip alerts all go to OWNER_ID. WWW instance needs
  ADMIN_ID = WWW's numeric Telegram id (from @www461 — resolve when
  he first /starts the bot; username alone cannot receive alerts),
  while user may keep a super-owner id for /version etc.
- Panel token source `bot/panels.py`: reads admin `api_token` from
  Panel DB meta read-only, unless `PANEL_API_TOKEN` env set. WWW
  instance MUST set `PANEL_API_TOKEN` = www93 scoped token (read from
  Panel DB server-side on sg1 at deploy, never in chat/repo), or it
  would act as admin. Rotation: if admin regenerates www93 token,
  bot env must be updated (or read scoped token from DB by username —
  better: teach panels.py `PANEL_TOKEN_USERNAME=www93` lookup).
- systemd: one unit `khp-sales-bot`, WorkingDirectory
  /opt/khp-sales-bot. Second instance = second unit
  (e.g. `www-sales-bot`) + own env file + own data dir, same code
  checkout or separate checkout. Polling bots do not conflict
  (different tokens).

## 2. WWW live Panel data (read-only, 2026-12-19 ~12:07 Yangon)

Presets (www93, outline = vless): 1mo 250GB 5,000 Ks · 2mo 500GB
9,500 · 3mo 750GB 13,500 · 6mo 1500GB 25,000. No 4/5mo tiers.
Bot PLANS + slip amount map must use exactly these (amounts are
unique, good for slip matching).

WWW-owned server entries (owner=www93), active counts via Panel API:

| id | name | country | type | active/total |
|----|------|---------|------|--------------|
| 85 | WWW-PREMIUM8 | SG | marzban | 52/52 |
| 39 | WWW-TEST-SERVER | SG | xui | 44/46 |
| 45 | WWW-PREMIUM5 | SG | xui | 82/91 |
| 42 | WWW-PREMIUM3 | SG | xui | 102/105 |
| 46 | WWW-PREMIUM7 | SG | xui | 103/103 |
| 43 | WWW-PREMIUM4 | SG | xui | 105/106 |
| 41 | WWW-PREMIUM2 | SG | xui | 85/93 |
| 40 | WWW-PREMIUM1 | SG | xui | 107/107 |
| 44 | WWW-PREMIUM6 | SG | xui | 108/108 |
| 87 | WWW+SBH-JP2 | JP | marzban | 12/12 |
| 63 | ALL-JP2 | JP | xui | 94/96 |
| 65 | SBH-JP-PREMIUM | JP | xui | 111/113 |
| 68 | TH157-OUTLINE | TH | marzban | 7/7 |
| 66 | WWW-TH-VLESS | TH | xui | 93/93 |
| 58 | TH45-OUTLINE | TH | marzban | 133/139 |

Shared-backend flags: WWW+SBH-JP2 also exists as sbh04 entry 86
(shared with SBH, tag attribution applies); ALL-JP2 / SBH-JP-PREMIUM
are legacy shared JP entries; TH157-OUTLINE id 68 is the www93 entry
on the same backend as admin TH sales entry 70. WWW-PREMIUM1–7 are
all >80 active (crowded).

Sales-server candidates (least crowded, WWW-owned):
- SG: **WWW-PREMIUM8 (85)** — 52 active, newest, Marzban.
  (WWW-TEST-SERVER 39 is a test server, not for sales.)
- JP: **WWW+SBH-JP2 (87)** — 12 active, but shared with SBH;
  keys must carry WWW tag attribution. Alternative ALL-JP2 (63)
  94 active, also legacy-shared. No unshared uncrowded JP option.
- TH: **TH157-OUTLINE (68)** — 7 active on www93 entry, same
  backend as KHP TH sales (70); capacity shared with KHP sales.
  Alternative WWW-TH-VLESS (66) 93 active, WWW-only name.

Final SG/JP/TH choice is user/WWW decision.

## 3. Token intake (new bot token → sg1, never in Muse chat)

Existing: admin bot @khp_family_bot (khp-admin-bot.service, code
~/workspace/khp-tg-admin-bot) already runs owner-scoped commands on
sg1; Panel Admin Settings already holds token UI (v6.3.43 reseller
tokens). No existing "paste a bot token" intake.

Recommended: owner-only command in @khp_family_bot, e.g.
`/setbottoken www <token>` — handler checks sender id ==
5405888258, writes token to the WWW instance env file on sg1
(chmod 600), deletes the user's message immediately, replies only
"saved" (never echoes token), token never logged. One small admin-bot
patch; reusable for every future reseller bot.

User steps then: open @khp_family_bot → send
`/setbottoken www <token from BotFather>` → message auto-deletes →
"saved" reply. Token exists only in BotFather, that one Telegram
message (deleted), and the sg1 env file.

Fallback if not building that: user pastes token into Panel Admin
Settings field (new field needed) or Termius SSH paste into env file
— both more steps/error-prone than the admin-bot command.

## 4. Remaining inputs needed

From WWW: KPay number + payee name, Wave number + payee name
(slip OCR recipient matching depends on exact payee names);
confirm sales servers SG/JP/TH (candidates above); trial keys
yes/no (own 3-day trial on his servers + daily rotation, name e.g.
WWWSaleBotTrial); bot profile picture (design approval).
From user: bot token via intake above; confirm WWW admin scope
(pending /ok /no + alerts only, or also broadcast/credit commands);
whether user also receives pending alerts as super-owner.
Technical: resolve @www461 numeric id (he must /start the new bot
once, or admin bot lookup); per-instance config refactor (section 1)
before deploy; www93 scoped token wiring (env or DB lookup).
