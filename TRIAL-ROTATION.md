# Sale Bot trial-key rotation (daily, ည ၁၂:၀၀ Asia/Yangon)

Owner order 2026-12-19 03:47: Muse issues the Sale Bot trial keys from the
KHP Family Panel, wires them into @KHP_Sales_Bot `/trial`, and rotates them
daily at midnight. Trial size: **200GB, 3 days**, name contains **SaleBot**.

## Servers (verify live first — standing rule: bot servers match the Panel)

| Code | Server | Panel entry id |
|------|--------|----------------|
| SG | PRE6S | 3 |
| TH | TH157-OUTLINE | 70 |
| JP | PRE2J | 9 |

If a sales server changed in the Panel, update the bot config first
(`bot/config.py` PANELS) and use the new entry id here.

## Procedure (verbatim for the midnight cron agent)

Helper: `H=~/workspace/custom-connectors/custom.khp-panel-api/bin/khp_panel_api.py`

1. **Verify + check duplicates.** For each id 3/70/9 run
   `python3 $H clients <id>` and confirm the server name matches the table.
   If a `SaleBotTrial<CODE>__<expiry>` key for the target expiry already
   exists (retry of a half-finished run), reuse it — never issue a duplicate.
2. **Expiry rule.** Expiry date = issue date + 3 days (Asia/Yangon).
   Example: issued 2026-12-19 → `--expiry-date 2026-12-22`
   (Panel sets end of that date; name suffix `__22_12_2026`).
3. **Issue via Panel API only** (never native Marzban/3X-UI panels),
   one command per server:

   ```bash
   python3 $H add-key 3  SaleBotTrialSG --gb 200 --expiry-date <YYYY-MM-DD> --channel tg --dont-count
   python3 $H add-key 70 SaleBotTrialTH --gb 200 --expiry-date <YYYY-MM-DD> --channel tg --dont-count
   python3 $H add-key 9  SaleBotTrialJP --gb 200 --expiry-date <YYYY-MM-DD> --channel tg --dont-count
   ```

   `--dont-count` is mandatory: a trial key is never a sale.
   Capture each returned link into a temp file — never print full links
   in chat/logs/reports.
4. **Verify each key** in `clients <id>`: name
   `SaleBotTrial<CODE>__<D_M_YYYY>`, status active, expiry = end of the
   expiry date. Then test-connect each key with the Panel's own
   panel-side probe (Key Doctor, ssprobe since v6.2.66):
   `python3 $H diagnose <id> SaleBotTrial<CODE>__<D_M_YYYY>` — the
   `test_connect` check must be `ok: true` with latency/exit IP.
   The VM Shadowsocks rig is broken (2026-12-10, sandbox egress), so
   never use it for this and never claim MATCH from it; the diagnose
   probe is the test-connect. If diagnose itself fails, verify via
   Panel record + share host/port and report test-connect as
   unverified.
5. **Wire into the bot.** Replace `TRIAL_LINKS` in `bot/config.py`
   (SG/JP/TH) with the three new links. The `/trial` gate
   (`_trial_links_current`) opens only when every link's host matches the
   current sales-server share host — if the gate stays closed, a link or
   server is wrong; fix before deploying.
6. **Test.** Run the trial tests from the repo root
   (`~/workspace/tools/telegram/venv/bin/python -m unittest tests.test_flow -k trial`)
   — must pass, including `test_configured_trial_links_are_current`.
7. **Deploy.** Commit, push to GitHub `ahssoe93-wq/khp-tg-sales-bot`
   (established API flow; no local git remote), pull on sg1 via
   SSH/Tailscale, `systemctl restart khp-sales-bot`. Verify service
   active, journal clean, Telegram getMe ok, pending_update_count 0.
8. **Old keys.** Do NOT delete previous SaleBot trial keys still within
   validity — customers may be using them. Expired SaleBot trial keys may
   be deleted via `python3 $H delete-key <id> <full_name>` after verifying
   expiry from Panel data (panel auto-cleanup also handles expired keys).
9. **Report** to the KHP 25 SALE BOT chat: key names (not links),
   servers, 200GB, expiry date, verification result, /trial gate open.

## Failure handling

- If issuing fails on one server: retry once after re-listing that server
  (the first attempt may have landed). If it still fails, keep the old
  link for that server in config only if it is still valid; never ship a
  dead/expired link. Report 🔴 naming the failed server and what was
  verified — never report a server down from one check alone.
- If the Panel API token is rejected (401/403): stop, report 🔴, do not
  fall back to native panels.
- Never rotate the Telegram auto-reply trial keys or touch customer keys
  in this job — Sale Bot trial keys only.

## WWW Sale Bot trial keys (@WWWoutlineVPNSales_Bot)

Same rules as above, WWW instance: servers SG WWW-PREMIUM8 id 85,
TH TH157-OUTLINE (www93 entry) id 68, JP WWW+SBH-JP2 id 87.
Names `WWWBotTrialSG/TH/JP`, 200GB, 3 days, `dont_count`, issued
with the **www93 scoped Panel token only** (meta `api_token:www93`,
read server-side on sg1 — never the admin token, never in chat).
Links live only in `/opt/www-sales-bot/trial-links.env` on sg1
(chmod 600, `TRIAL_LINK_SG/TH/JP`), loaded by the www-sales-bot
unit; never commit WWW trial links to the repo. Diagnose
test-connect each key before wiring, keep still-valid old keys,
report key names only. Daily rotation cron for WWW: not yet
created (2026-12-19) — create when user orders.
First issue 2026-12-19: WWWBotTrialSG/TH/JP__22_12_2026, all
diagnose test_connect OK.
