---
name: droidec-parity
description: Verify Droidets behavior consistently across Discord, Telegram and web where the feature exists, especially multi-unit alias lookup, HotBot plate import and Territory War battle-log filters. Run offline regression first; use verified TEST for live smoke only when needed.
---

# Droidets parity

1. Identify the shared behavior, canonical IDs and platform entry points. Don't invent matching UI: Discord uses autocomplete slots in /юнит; Telegram accepts an ordered comma-separated list in /unit; the web equivalent for alias resolution is the /tb/squads form, not a stats card. Compare canonical IDs and rules, not presentation.
2. Run the existing tests from the project root, using temporary SQLite and synthetic Comlink responses. For new regressions add the smallest shared fixture and drive each supported adapter. Assert ordering, no duplicated roster reads, and no partial apply on an invalid import when relevant.
3. For live-only behavior, identify the TEST bot/site, Comlink endpoint, account, guild and role before using test data. Exercise only TEST with a designated sample. A passing fixture is not live verification; report missing access as a blocker. No PROD rollout, command sync, real channels or live data mutation as part of this skill.

## Regression entry points

- Multi-unit names: `python -B -X utf8 -m unittest discover -s tests -p test_unit_alias_parity.py -v`. Telegram ambiguity/resume and five-unit limit: `tests/test_telegram_unit_squad.py`.
- Optional browser smoke: `python -B -X utf8 scripts/check_browser_unit_aliases.py`. Use installed Playwright/Chrome only. It submits the actual form and checks ordered results using temporary SQLite and an isolated browser context with intercepted requests; no real website or account.
- HotBot import: `tests/test_hotbot_import.py` and `tests/test_plate_import_dm.py`. Check first forwarded message → correct batch boundary → preview and apply; ensure adjacent groups aren't merged, duplicate delivery doesn't duplicate the plate, and thresholds/priority use requirements rather than current mods.
- TW battle log: `tests/test_tw_battle_log_filters.py`. Reuse saved/anonymized fights; compare the eligible records (opponent before zone choice; outcome after merging start/final; zone, outcome, attacker combined) before comparing Discord and web output. If an adapter lacks the view, mark it not applicable.

Report the commands and outcome, the surfaces actually covered, fixture vs TEST evidence, and any checks left unverified.
