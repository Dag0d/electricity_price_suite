# Changelog

All notable changes to this project will be documented in this file.

## 2026.12.3 - 2026-12-07

### Changed
- Publish cost totals, average paid prices, and the plan sensor's `best_cost` with two decimal places. Skip state writes when the rounded value and relevant attributes have not changed.
- Keep the precision of internal cost accounting, plan action responses, current final and market prices, and timeline price data. Sensor update intervals are unchanged.

## 2026.12.2 - 2026-12-07

### Added
- Enable Home Assistant long-term statistics for the current final and market prices and today's average paid price. Month-to-date consumption and costs (with and without fixed fees) publish an explicit local month reset after the final reading of the previous month. Negative prices can reduce cost totals without starting a new cycle. Existing data is not backfilled.
- Add reauthentication for Tibber and ENTSO-E. Home Assistant can replace a rejected API token on the existing entry.

### Changed
- Setup and options validate provider credentials and price responses before saving. Setup can use current prices from the local cache or a working fallback.
- Adopt Home Assistant's config-entry runtime storage and entity listener lifecycle. Existing entity IDs, the 30-second meter sampling, and regular Recorder update intervals are unchanged.
- Document the Bronze and Silver quality-scale rules for this custom integration. CI enforces 100% config flow coverage and more than 95% line coverage per integration module.
- Live sensors report unavailable when their provider or meter cannot supply data. Valid cached prices, closed-period totals and learned profiles remain accessible. Outages and recoveries are logged once each.
- **Automation compatibility:** Invalid action inputs and failed operations now raise Home Assistant errors instead of returning failure payloads. A valid optimization with no suitable window still returns `no-candidate`. Use `continue_on_error: true` where a failed action should not stop an automation.

### Fixed
- Current prices no longer extend beyond the end of their billing slot when a later slot is missing.
- Unloading an entry stops its requests, listeners and timers without a Home Assistant restart.
- Manual price injection with `is_primary: true` keeps all required fields.

## 2026.12.1 - 2026-12-07

### Changed
- Timeline sensors publish only when their values or relevant attributes change. Diagnostic timestamps no longer trigger updates by themselves, and the price series, provider health, and diagnostic timestamps remain available live while staying out of Recorder history.
- Daily and monthly consumption totals, daily and monthly costs with and without fixed fees, and the monthly average paid price publish on ten-minute boundaries. Energy sampling and cost accounting continue every 30 seconds, as do change checks for current-hour consumption, the daily average paid price, and 24-hour power metrics.

## 2026.10.1 - 2026-10-16

### Fixed
- Replaced the deprecated `via_device` parameter with `via_device_id` when linking planner devices to their timeline, resolving the Home Assistant warning ahead of its removal in Home Assistant 2027.8.
- Ensure the timeline device is registered before linking planner devices, including during first-time setup. Existing device and entity identifiers remain unchanged.

## 2026.5.3 - 2026-05-04

### Changed
- Moved the Tibber gross-price override option out of the generic energy-price formula step and into the Tibber provider configuration step, where it is actually relevant.
- Polished German translations for provider and service text so wording is more natural in the Home Assistant UI.

## 2026.5.2 - 2026-05-04

### Added
- Added `schedule_tariff_change` for future tariff and billing-resolution changes, including manual scheduling, absolute-surcharge derivation from sampled final prices, and deletion of not-yet-active entries.
- Added staged preview slots for next-day billing-resolution changes so tomorrow's price curve can be rendered before midnight without exposing the new slot model to planner or consumption logic.
- Added `use_tibber_provider_final_price` to explicitly control whether Tibber gross prices should override EPS formula pricing.

### Changed
- Merged the old `poll_providers` behavior into `refresh_timeline` via `force_fetch`, `source_ids`, and `sources`.
- Compacted historical storage: consumption keeps only today's raw slot rows, older daily values roll into `daily_rollups`, completed months promote into `monthly_rollups`, and historical timeline rows drop unused provider metadata.
- Added full translations for `cleanup_timeline_storage` and `schedule_tariff_change`.

### Fixed
- Fixed ENTSO-E hourly requests by always building `60m` timelines from `15m` source rows when available and by correcting the downstream aggregation path.
- Fixed scheduled billing-resolution transitions so midnight activation, preview promotion, status detection, and auto-poll re-arming work correctly across `15m` and `60m` day boundaries.
- Fixed timeline completeness detection to evaluate slot resolution per day instead of globally, preventing valid `60m` days from being misclassified because older `15m` history was still present.
- Fixed manual tariff scheduling so omitted tariff fields fall back to current active values instead of failing with missing-field errors.
- Fixed negative-price and consumption-metric regression coverage around daily rollups and derived tariff changes.

## 2026.5.1 - 2026-05-01

### Changed
- Renamed the storage maintenance service from `migrate_timeline_storage` to `cleanup_timeline_storage` to match its actual purpose as a general runtime cleanup tool.
- Removed remaining fixed-fee legacy compatibility code and old startup cleanup paths that were only needed for earlier storage/provider formats.

### Fixed
- `min_power_24h_w` no longer uses incomplete 5-minute windows from the active 15-minute block, so the rolling minimum no longer rises spuriously just because a partial live window is still filling.

## 2026.4.12 - 2026-04-30

### Changed
- Reworked power persistence to use compact persisted 15-minute power buckets plus one in-progress aggregation block instead of storing every 30-second power sample.
- Kept 30-second internal sampling for peak detection while persisting only per-quarter-hour average power, 30-second peak power, and minimum 5-minute window power.
- Added startup cleanup that removes obsolete legacy `power_samples` and `power_day` storage payloads from older builds.

## 2026.4.11 - 2026-04-30

### Changed
- Replaced the old `*_power_today_w` sensors with rolling `24h` power sensors for average, maximum, and minimum power.
- `min_power_24h_w` is now derived from a 5-minute rolling average over the last 24 hours instead of a single short interval, which makes low-power readings much more realistic for constant household base load.
- Power tracking now stores compact interval samples for the recent rolling window instead of only day-based summary stats.

## 2026.4.10 - 2026-04-30

### Fixed
- Consumption sampling no longer performs an immediate delta booking during integration startup; the first real reading now waits for the next hard `:00` or `:30` wall-clock boundary.
- Added `preserve_last_snapshot` to the `migrate_timeline_storage` service so one-time midnight cleanups can wipe consumption data while intentionally keeping or dropping the last meter snapshot.

## 2026.4.9 - 2026-04-30

### Fixed
- Updated the ENTSO-E A03 parser to expand omitted equal-price positions both between reported points and from the last reported point through the end of the period, matching the platform's variable-block curve semantics.
- Tightened provider refresh bookkeeping so `attempt_log.rows` now reflects the filtered `today`/`tomorrow` slots actually considered by the timeline rather than raw API payload size.
- Only mark a provider as the last successful/used source when its slots actually improve the stored timeline by inserting or replacing rows.

## 2026.4.8 - 2026-04-30

### Fixed
- Normalized persisted timeline slot timestamps into the Home Assistant local timezone before storing and merging them, so identical provider slots now overwrite correctly even when one source reports UTC timestamps and another reports local offsets.
- Added one-time startup normalization that rewrites older mixed UTC/local slot keys into a single local-time representation and collapses resulting duplicates.
- Kept the internal timeline store under the configured retention window for historical calculations such as `avg_last_3d` and `avg_last_7d`, while the exposed timeline meta sensor continues to communicate only local `today` and `tomorrow` slot data.

## 2026.4.7 - 2026-04-30

### Changed
- Increased the automatic polling cadence for `tomorrow_not_from_provider_1` timelines to every 15 minutes from `12:01` onward, matching the more aggressive `today_only` behavior.
- Automatic timeline refreshes now stop polling already-overridden fallback providers once a better provider has already delivered a complete day, so follow-up refreshes focus only on providers that can still improve the stored data.

### Added
- Added a new `poll_providers` service that can manually poll all configured providers or a selected subset of `source_id`s on demand.

## 2026.4.6 - 2026-04-30

### Fixed
- Tightened day completeness handling for timeline status and refresh decisions so `today` and `tomorrow` are only treated as present when the full expected slot set exists for the configured billing resolution.
- The expected slot count is now derived from the actual local day length, so DST days are handled correctly with `92/100` quarter-hour slots or `23/25` hourly slots.
- Updated the ENTSO-E parser to prefer the SDAC day-ahead sequence by filtering `classificationSequence_AttributeInstanceComponent.position == 1` and falling back to `sequenceNumber == 1` when present.

## 2026.4.5 - 2026-04-30

### Changed
- Added three new day-based power sensors for timelines with consumption tracking:
  - average power today
  - maximum power today
  - minimum power today
- Power values are now derived from the existing 30-second consumption samples and stored as compact day statistics instead of additional raw 30-second history rows.

## 2026.4.4 - 2026-04-30

### Changed
- Increased the automatic provider polling cadence for `today_only` timelines to every 15 minutes from `12:01` onward (`:01`, `:16`, `:31`, `:46`) so tomorrow prices are picked up faster once providers begin publishing them.

### Fixed
- Stopped persisting unpriced 30-second consumption fallback rows in the timeline store.
- Added startup cleanup that removes already persisted unpriced consumption fallback rows from existing timeline stores.

## 2026.4.3 - 2026-04-30

### Changed
- Replaced the old proxy-source setup with a direct provider chain for Tibber, SMARD, Energy-Charts, and ENTSO-E, configured entirely through the timeline config/options flow.
- Split the timeline flow into clearer steps for billing resolution, provider order, energy-price formula, optional consumption tracking, and planner devices.
- Added a separate raw market-price sensor alongside the final current price sensor.
- Switched timeline energy pricing to an explicit market-price pipeline with percentage surcharge, absolute surcharge, and tax handling.
- Updated Tibber handling so the raw energy component is kept as market price while Tibber's API total is used as the authoritative final timeline price.
- Reworked optional consumption tracking to use dedicated sensors for consumption, cost, and average paid price with a new fixed-fee model:
  - monthly fixed fee
  - daily fixed fee
  - fixed-fee tax
  - gross/net toggle
  - current-month mode (`Anteilig` / `Voll`)
- Plans now remain migratable across the new planner structure without touching logger profile storage.

### Fixed
- Current price and current market price now switch exactly on billing slot boundaries instead of staying on the first loaded slot.
- Removed active leftovers from the old `manage_sources` and proxy-source path from the integration, config flow, translations, manual tests, and documentation.
- Added cleanup for legacy provider store payloads that still contained default `slot_mapping` metadata.
- Added a one-time `migrate_timeline_storage` service to clean old timeline runtime data, clear legacy stored sources, and preserve plans while preparing an existing installation for the new direct-provider model.

## 2026.4.2 - 2026-04-28

### Changed
- Added optional timeline consumption and cost tracking from one total-increasing energy entity with dedicated sensors for today, yesterday, current hour, month, and last month.
- Added optional daily or monthly basic-fee handling for cost sensors, including month-to-date basic-fee accumulation for current-month views.
- Added an option to include the configured basic fee in average paid price sensors.
- Updated timeline config/options flow, translations, and README documentation for the new consumption and cost tracking workflow.

### Fixed
- Added cleanup for orphaned planner devices so stale empty planner devices are removed only when they no longer contain any entities.

## 2026.4.1 - 2026-04-27

### Changed
- Added configurable planner devices per timeline and moved plan entities into their own planner devices instead of attaching them directly to the pricing timeline device.
- Linked planner devices back to their owning timeline device via Home Assistant device hierarchy (`via_device`).
- `optimize_device` now requires an explicit `planner_name`, so plan placement is always intentional when multiple planner devices exist on one timeline.
- Updated the plan entity id pattern to `sensor.<timeline_slug>_<planner_slug>_<device_slug>`.
- Removed the redundant `Plan` prefix from plan entity names so planner devices display only the target device names.

## 2026.4.0 - 2026-04-26

### Fixed
- Fixed optimizer candidate threshold handling for negative electricity prices when `prefer_earliest` is enabled.
- Prevented planning failures that previously surfaced as `StopIteration` when the cheapest candidate had a negative total cost.
- Added a regression test covering negative-price planning.

## 2026.3.2 - 2026-03-15

### Changed
- `manage_profile_run mode=start` now accepts an optional `program_display_name` so logger-created profiles can store the exact friendly name supplied by automations instead of falling back to the generic normalized program label.
- This allows HA-driven program variants such as `Night Wash [D]` or `Night Wash [I,D,S]` to remain consistent between plan metadata and newly created logger profiles.

## 2026.3.1 - 2026-03-10

### Changed
- `manage_profile` with `mode=list_estimated_runtimes` now supports an optional `program_key` filter and can return one exact estimated runtime directly.
- Updated service metadata, translations, and README documentation for the filtered estimated-runtime lookup workflow.

## 2026.3.0 - 2026-03-10

### Changed
- Switched the project to a Home Assistant style versioning scheme: `YYYY.M.patch`.
- This release starts the new scheme at `2026.3.0`.
- All previous feature and API changes remain documented in the earlier changelog entries below.

## 2.0.2 - 2026-03-09

### Changed
- Standardized the integration-wide error contract on `reason` instead of mixing `code`, `message`, and `error_reason`.
- Logger service responses now use `reason`, matching timeline and plan service/debug responses.
- Logger meta entities now expose `reason` instead of `error_reason`, so entity state/attribute semantics are consistent across the suite.
- Expanded the tracked manual test harness to cover the consolidated `manage_sources` and `manage_profile` flows more completely.

## 2.0.1 - 2026-03-09

### Changed
- Removed built-in logger persistent notifications from the integration runtime. Logger failures now stay available through entity state and `reason`, so notification policy can be handled entirely in Home Assistant automations.
- Added generic notification automation examples under `examples/` for logger error reporting and plan `no-candidate` reporting.
- Updated manual test documentation to reflect that logger error conditions are now inspected via state and attributes instead of integration-created notifications.

## 2.0.0 - 2026-03-09

### Changed
- Consolidated the public service surface to reduce fragmentation:
  - `manage_sources` now replaces `add_source`, `list_sources`, and `delete_source`
  - `manage_plan` now uses `mode=reset|delete|reoptimize` and replaces the standalone `reoptimize_plan` path
  - `manage_profile_run` now replaces `start_profile_logging`, `finish_profile_logging`, and `abort_profile_logging`
  - `manage_profile` now replaces `get_consumption_profile`, `reset_consumption_profile`, `delete_consumption_profile`, and `manage_estimated_runtime`
- Updated service metadata, translations, and README documentation to describe the new mode-based service model consistently.
- Updated the tracked manual test automations and shared test dashboard to use the consolidated service API.

### Notes
- This release intentionally changes the service API and removes the previous split service names.

## 1.3.0 - 2026-03-09

### Added
- Added `manage_estimated_runtime` for profile logger entries so estimated fallback runtimes can be added, deleted, listed, or cleared per `program_key`.
- Added persisted plan fields `program_key_used` and `program_display_name_used` so automations can execute the exact planned program variant later.

### Changed
- `optimize_device` now accepts optional `program_display_name` for a compact user-facing variant label such as `Auto 2 [I,D,S]`.
- When `profile_logger_entity + program_key` is used, the optimizer now falls back from a missing learned profile to a configured estimated runtime for the same program key before returning `no-candidate`.
- Updated public documentation and service metadata for the new logger runtime management workflow.

## 1.2.0 - 2026-03-08

### Added
- Merged the former standalone consumption profile logger into `electricity_price_suite` as a first-class `profile_logger` entry type.
- Added explicit logger services in the suite domain: `start_profile_logging`, `finish_profile_logging`, `abort_profile_logging`, `get_consumption_profile`, `reset_consumption_profile`, and `delete_consumption_profile`.
- Added shared helper modules for suite-wide datetime handling, profile loading/resampling, logger key normalization, and validation.

### Changed
- The suite now supports two clear config entry types: `timeline` and `profile_logger`.
- `optimize_device` now reads logger profiles directly from internal suite logger runtimes via `profile_logger_entity + program_key` instead of using an external service hop.
- Refactored repeated logger/timeline internals onto shared helper paths so profile export, resampling, datetime formatting, ISO parsing, and logger validation are handled consistently across the suite.
- Standardized logger profile sensor payload building through the runtime instead of rebuilding metadata separately in the sensor layer.

### Fixed
- Removed duplicate profile-response logic from the service layer so `get_consumption_profile` and internal optimizer profile loading now share the same normalized handling for profile existence and invalid resampling requests.
- Reduced repeated UTC/ISO timestamp formatting and parsing paths in storage and runtime code to lower the chance of diverging behavior between logger and timeline subsystems.

## 1.1.1 - 2026-03-07

### Added
- Added `reoptimize_plan` so existing plan entities can be recomputed directly from their stored constraints and current timeline data.

### Changed
- Renamed the persisted plan/debug attribute from `requested_window_end` to `requested_latest_start` so it matches its actual meaning.

### Fixed
- Fixed a regression in the optimizer where `requested_latest_start` was converted to a string too early, causing `datetime` vs `str` comparison failures on normal optimize runs.

## 1.1.0 - 2026-03-07

### Changed
- Reworked the optimizer internals so all runtime window handling is normalized to `earliest_start` and `latest_start` before candidate evaluation.
- Cleaned up the optimizer/runtime split by moving plan persistence and plan re-optimization responsibilities into dedicated helpers while keeping timeline behavior unchanged.
- Renamed the optimizer tolerance input from `epsilon_rel` to `max_extra_cost_percent` for clearer service and UI semantics.
- Removed the unused `dry_run` path from the optimizer service and persisted plan payload.
- Clarified `latest_start` and `latest_finish` as expert overrides in the service documentation and translations.

### Fixed
- Fixed a refactor regression where the optimizer still referenced the removed `ws` variable on successful runs.
- Added a defensive candidate guard so starts at or before `now` are always rejected even if a future refactor touches grid rounding again.
- Improved optimizer validation and failure handling for invalid duration/profile input, invalid absolute deadline timestamps, invalid deadline values, and invalid extra-cost thresholds.
- Improved no-candidate reasoning so plan entities now expose more specific debug reasons such as `all_candidates_in_past` or incomplete price coverage.

### Added
- Expanded the manual test harness with dedicated optimizer validation and failure scenarios in addition to the existing success-path and boundary tests.

## 1.0.2 - 2026-03-07

### Fixed
- Fixed optimizer grid rounding so a calculation performed a few seconds after any valid start-grid boundary no longer returns a start time that is already in the past.
- Fixed the main pricing meta sensor to return a proper numeric-empty state (`None`) instead of the string `unknown` when no numeric value is available.

### Changed
- Added `overwrite` support to `inject_slots` so same-day test data or manual injections can explicitly replace stored day rows.

### Added
- Extended the manual test harness with a dedicated optimizer boundary-edge-case scenario for quarter-hour start validation.

## 1.0.1 - 2026-03-07

### Changed
- Cleaned up runtime structure and internal typing without changing the feature set.
- Split the former monolithic `runtime.py` responsibilities into dedicated runtime, timeline stats, plan manager, and resolver modules.
- Added `overwrite` support to `refresh_timeline` for explicit re-fetches of today and tomorrow.
- Made service responses optional so automations no longer require `response_variable`.

### Added
- Manual test automation, dashboard, and helper documentation under `tests/manual/`.

## 1.0.0 - 2026-03-06

### Added
- Initial release of `electricity_price_suite`.
- Multi-source timeline refresh with priority-based merge behavior.
- Runtime optimizer with per-device persistent plan entities.
- Config flow, options flow, service API, translations (EN/DE), tests, and branding assets.
