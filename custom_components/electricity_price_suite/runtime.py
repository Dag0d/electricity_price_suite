"""Runtime objects for electricity_price_suite."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
import math
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.helpers.start import async_at_started
from homeassistant.util import slugify
from homeassistant.util import dt as dt_util

from .consumption_stats import build_consumption_metrics
from .const import (
    ATTR_PRICE_PER_KWH,
    ATTR_START_TIME,
    CONF_AVG_PRICE_INCLUDE_BASIC_FEE,
    CONF_BILLING_SLOT_MINUTES,
    CONF_CACHE_RETENTION_DAYS,
    CONF_CONSUMPTION_ENERGY_ENTITY,
    CONF_CURRENT_MONTH_FIXED_FEE_MODE,
    CONF_ENABLE_CONSUMPTION_TRACKING,
    CONF_ENERGY_SURCHARGE_ABSOLUTE,
    CONF_ENERGY_SURCHARGE_PERCENT,
    CONF_ENERGY_TAX_PERCENT,
    CONF_FIXED_FEE_DAILY_AMOUNT,
    CONF_FIXED_FEE_MONTHLY_AMOUNT,
    CONF_FIXED_FEE_TAX_PERCENT,
    CONF_FIXED_FEE_VALUES_INCLUDE_TAX,
    CONF_PLANNER_DEVICES,
    CONF_SOURCE_CHAIN,
    CONF_ROUND_DECIMALS,
    DEFAULT_AVG_PRICE_INCLUDE_BASIC_FEE,
    DEFAULT_BILLING_SLOT_MINUTES,
    DEFAULT_CONSUMPTION_RETENTION_DAYS,
    DEFAULT_CURRENT_MONTH_FIXED_FEE_MODE,
    DEFAULT_ENABLE_CONSUMPTION_TRACKING,
    DEFAULT_ENERGY_SURCHARGE_ABSOLUTE,
    DEFAULT_ENERGY_SURCHARGE_PERCENT,
    DEFAULT_ENERGY_TAX_PERCENT,
    DEFAULT_USE_TIBBER_PROVIDER_FINAL_PRICE,
    DEFAULT_FIXED_FEE_DAILY_AMOUNT,
    DEFAULT_FIXED_FEE_MONTHLY_AMOUNT,
    DEFAULT_FIXED_FEE_TAX_PERCENT,
    DEFAULT_FIXED_FEE_VALUES_INCLUDE_TAX,
    DEFAULT_PLANNER_DEVICES,
    DEFAULT_ROUND_DECIMALS,
    DOMAIN,
    MONTHLY_TOTAL_METRICS,
    CONF_USE_TIBBER_PROVIDER_FINAL_PRICE,
)
from .models import PlanPayload, PlanResult, SlotRecord, SourceConfig, TariffChangeScheduleEntry, TimelineStats, utc_now_iso
from .optimizer import optimize_runtime
from .plan_manager import (
    build_no_candidate_result,
    build_plan_payload,
    build_reset_payload,
    load_profile_logger_profile,
    reoptimize_plan_payload,
)
from .providers import TOKEN_PROVIDERS, fetch_from_source, normalize_slots, provider_supports_billing
from .resolvers import loaded_runtimes, resolve_logger_runtime
from .store import TimelineStore
from .tariff_schedule import (
    derive_absolute_surcharge_from_final_prices,
    parse_effective_from,
    parse_final_price_lines,
    round_absolute_surcharge,
)
from .timeline_stats import (
    build_timeline_stats,
    current_price_coverage_end,
    day_is_complete,
    detect_billing_slot_minutes,
    filter_slots_for_missing_days,
    filter_today_tomorrow_slots,
    has_primary_tomorrow_rows,
    missing_today_tomorrow_primary,
    parse_iso_local,
    pending_primary,
)
from .time_utils import format_iso, parse_iso_aware

_LOGGER = logging.getLogger(__name__)

_TEN_MINUTE_METRICS = frozenset(
    {
        "consumption_today_kwh",
        "cost_today",
        "cost_today_incl_basic_fee",
        "avg_paid_price_month",
    }
) | MONTHLY_TOTAL_METRICS


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}

class TimelineRuntime:
    """One runtime timeline bound to one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.timeline_id = entry.entry_id
        self.timeline_name = entry.title
        self.timeline_slug = slugify(self.timeline_name)

        self.timezone = hass.config.time_zone
        self.currency = "EUR"
        self.billing_slot_minutes = int(
            entry.options.get(
                CONF_BILLING_SLOT_MINUTES,
                entry.data.get(CONF_BILLING_SLOT_MINUTES, DEFAULT_BILLING_SLOT_MINUTES),
            )
        )
        self.round_decimals = int(
            entry.options.get(CONF_ROUND_DECIMALS, entry.data.get(CONF_ROUND_DECIMALS, DEFAULT_ROUND_DECIMALS))
        )
        self.source_chain = list(
            entry.options.get(CONF_SOURCE_CHAIN, entry.data.get(CONF_SOURCE_CHAIN, []))
        )
        self.consumption_energy_entity = str(
            entry.options.get(
                CONF_CONSUMPTION_ENERGY_ENTITY,
                entry.data.get(CONF_CONSUMPTION_ENERGY_ENTITY, ""),
            )
            or ""
        ).strip()
        self.enable_consumption_tracking = _as_bool(
            entry.options.get(
                CONF_ENABLE_CONSUMPTION_TRACKING,
                entry.data.get(
                    CONF_ENABLE_CONSUMPTION_TRACKING,
                    bool(self.consumption_energy_entity) or DEFAULT_ENABLE_CONSUMPTION_TRACKING,
                ),
            )
        )
        self.energy_surcharge_percent = float(
            entry.options.get(
                CONF_ENERGY_SURCHARGE_PERCENT,
                entry.data.get(CONF_ENERGY_SURCHARGE_PERCENT, DEFAULT_ENERGY_SURCHARGE_PERCENT),
            )
        )
        self.energy_surcharge_absolute = float(
            entry.options.get(
                CONF_ENERGY_SURCHARGE_ABSOLUTE,
                entry.data.get(CONF_ENERGY_SURCHARGE_ABSOLUTE, DEFAULT_ENERGY_SURCHARGE_ABSOLUTE),
            )
        )
        self.energy_tax_percent = float(
            entry.options.get(
                CONF_ENERGY_TAX_PERCENT,
                entry.data.get(CONF_ENERGY_TAX_PERCENT, DEFAULT_ENERGY_TAX_PERCENT),
            )
        )
        self.use_tibber_provider_final_price = _as_bool(
            entry.options.get(
                CONF_USE_TIBBER_PROVIDER_FINAL_PRICE,
                entry.data.get(CONF_USE_TIBBER_PROVIDER_FINAL_PRICE, DEFAULT_USE_TIBBER_PROVIDER_FINAL_PRICE),
            )
        )
        self.fixed_fee_monthly_amount = float(
            entry.options.get(
                CONF_FIXED_FEE_MONTHLY_AMOUNT,
                entry.data.get(CONF_FIXED_FEE_MONTHLY_AMOUNT, DEFAULT_FIXED_FEE_MONTHLY_AMOUNT),
            )
        )
        self.fixed_fee_daily_amount = float(
            entry.options.get(
                CONF_FIXED_FEE_DAILY_AMOUNT,
                entry.data.get(CONF_FIXED_FEE_DAILY_AMOUNT, DEFAULT_FIXED_FEE_DAILY_AMOUNT),
            )
        )
        self.fixed_fee_tax_percent = float(
            entry.options.get(
                CONF_FIXED_FEE_TAX_PERCENT,
                entry.data.get(CONF_FIXED_FEE_TAX_PERCENT, DEFAULT_FIXED_FEE_TAX_PERCENT),
            )
        )
        self.fixed_fee_values_include_tax = bool(
            entry.options.get(
                CONF_FIXED_FEE_VALUES_INCLUDE_TAX,
                entry.data.get(CONF_FIXED_FEE_VALUES_INCLUDE_TAX, DEFAULT_FIXED_FEE_VALUES_INCLUDE_TAX),
            )
        )
        self.current_month_fixed_fee_mode = str(
            entry.options.get(
                CONF_CURRENT_MONTH_FIXED_FEE_MODE,
                entry.data.get(CONF_CURRENT_MONTH_FIXED_FEE_MODE, DEFAULT_CURRENT_MONTH_FIXED_FEE_MODE),
            )
        )
        self.avg_price_include_basic_fee = bool(
            entry.options.get(
                CONF_AVG_PRICE_INCLUDE_BASIC_FEE,
                entry.data.get(CONF_AVG_PRICE_INCLUDE_BASIC_FEE, DEFAULT_AVG_PRICE_INCLUDE_BASIC_FEE),
            )
        )
        self.planner_devices = self._normalize_planner_devices(
            entry.options.get(CONF_PLANNER_DEVICES, entry.data.get(CONF_PLANNER_DEVICES, DEFAULT_PLANNER_DEVICES))
        )
        retention = int(
            entry.options.get(
                CONF_CACHE_RETENTION_DAYS,
                entry.data.get(CONF_CACHE_RETENTION_DAYS, 7),
            )
        )
        self.store = TimelineStore(hass, self.timeline_id, retention)

        self.timeline_sensor = None
        self.current_price_sensor = None
        self.current_market_price_sensor = None
        self.status_sensor = None
        self.consumption_sensors: dict[str, Any] = {}
        self.plan_sensors: dict[str, Any] = {}
        self._add_entities = None
        self._unsub_scheduled_update = None
        self._unsub_scheduled_poll = None
        self._unsub_consumption_sample = None
        self._updates_started = False
        self._provider_availability: dict[str, bool] = {}
        self._rejected_provider_ids: set[str] = set()
        self._meter_available = True

        self.latest_stats = TimelineStats(
            state=None,
            attributes={},
            current_price=None,
            current_price_start_time=None,
            current_market_price=None,
            current_market_price_start_time=None,
            status="no_data",
        )
        self.latest_consumption_metrics: dict[str, Any] = {}
        self._last_ten_minute_bucket: str | None = None

    def _current_tariff_payload(self) -> dict[str, Any]:
        return {
            CONF_BILLING_SLOT_MINUTES: int(self.billing_slot_minutes),
            CONF_ENERGY_SURCHARGE_PERCENT: float(self.energy_surcharge_percent),
            CONF_ENERGY_SURCHARGE_ABSOLUTE: float(self.energy_surcharge_absolute),
            CONF_ENERGY_TAX_PERCENT: float(self.energy_tax_percent),
            CONF_USE_TIBBER_PROVIDER_FINAL_PRICE: bool(self.use_tibber_provider_final_price),
            CONF_FIXED_FEE_MONTHLY_AMOUNT: float(self.fixed_fee_monthly_amount),
            CONF_FIXED_FEE_DAILY_AMOUNT: float(self.fixed_fee_daily_amount),
            CONF_FIXED_FEE_TAX_PERCENT: float(self.fixed_fee_tax_percent),
            CONF_FIXED_FEE_VALUES_INCLUDE_TAX: bool(self.fixed_fee_values_include_tax),
            CONF_CURRENT_MONTH_FIXED_FEE_MODE: str(self.current_month_fixed_fee_mode),
        }

    def _source_chain_with_billing(self, billing_slot_minutes: int) -> list[SourceConfig]:
        updated: list[SourceConfig] = []
        for idx, source in enumerate(self.source_chain):
            normalized = self._normalize_source(dict(source), idx)
            normalized["duration_minutes"] = int(billing_slot_minutes)
            updated.append(normalized)
        return updated

    def _apply_runtime_tariff_payload(self, payload: dict[str, Any]) -> None:
        self.billing_slot_minutes = int(payload.get(CONF_BILLING_SLOT_MINUTES, self.billing_slot_minutes))
        self.energy_surcharge_percent = float(payload.get(CONF_ENERGY_SURCHARGE_PERCENT, self.energy_surcharge_percent))
        self.energy_surcharge_absolute = float(payload.get(CONF_ENERGY_SURCHARGE_ABSOLUTE, self.energy_surcharge_absolute))
        self.energy_tax_percent = float(payload.get(CONF_ENERGY_TAX_PERCENT, self.energy_tax_percent))
        self.use_tibber_provider_final_price = bool(
            payload.get(CONF_USE_TIBBER_PROVIDER_FINAL_PRICE, self.use_tibber_provider_final_price)
        )
        self.fixed_fee_monthly_amount = float(payload.get(CONF_FIXED_FEE_MONTHLY_AMOUNT, self.fixed_fee_monthly_amount))
        self.fixed_fee_daily_amount = float(payload.get(CONF_FIXED_FEE_DAILY_AMOUNT, self.fixed_fee_daily_amount))
        self.fixed_fee_tax_percent = float(payload.get(CONF_FIXED_FEE_TAX_PERCENT, self.fixed_fee_tax_percent))
        self.fixed_fee_values_include_tax = bool(payload.get(CONF_FIXED_FEE_VALUES_INCLUDE_TAX, self.fixed_fee_values_include_tax))
        self.current_month_fixed_fee_mode = str(
            payload.get(CONF_CURRENT_MONTH_FIXED_FEE_MODE, self.current_month_fixed_fee_mode)
        )

    def _tariff_payload_after_change(
        self,
        base: dict[str, Any],
        change: TariffChangeScheduleEntry,
    ) -> dict[str, Any]:
        updated = dict(base)
        for key in (
            CONF_ENERGY_SURCHARGE_PERCENT,
            CONF_ENERGY_SURCHARGE_ABSOLUTE,
            CONF_ENERGY_TAX_PERCENT,
            CONF_USE_TIBBER_PROVIDER_FINAL_PRICE,
            CONF_FIXED_FEE_MONTHLY_AMOUNT,
            CONF_FIXED_FEE_DAILY_AMOUNT,
            CONF_FIXED_FEE_TAX_PERCENT,
            CONF_FIXED_FEE_VALUES_INCLUDE_TAX,
            CONF_CURRENT_MONTH_FIXED_FEE_MODE,
            CONF_BILLING_SLOT_MINUTES,
        ):
            if key in change and change.get(key) is not None:
                updated[key] = change[key]
        return updated

    def _effective_tariff_payload_for_date(self, target_day: date) -> dict[str, Any]:
        payload = self._current_tariff_payload()
        for change in self.store.get_scheduled_tariff_changes():
            effective_from = parse_effective_from(change.get("effective_from"))
            if effective_from <= target_day:
                payload = self._tariff_payload_after_change(payload, change)
        return payload

    def _scheduled_resolution_change_cutoff(self) -> date | None:
        tz = ZoneInfo(self.timezone)
        today = datetime.now(tz).date()
        current_billing = int(self.billing_slot_minutes)
        cutoff: date | None = None
        for change in self.store.get_scheduled_tariff_changes():
            effective_from = parse_effective_from(change.get("effective_from"))
            changed_billing = int(change.get(CONF_BILLING_SLOT_MINUTES) or current_billing)
            if effective_from > today and changed_billing != current_billing:
                if cutoff is None or effective_from < cutoff:
                    cutoff = effective_from
        return cutoff

    def _should_defer_due_schedule_activation(self, now: datetime) -> bool:
        if not self.has_consumption_tracking:
            return False
        if now.hour != 0 or now.minute != 0:
            return False
        today = now.date()
        for change in self.store.get_scheduled_tariff_changes():
            if parse_effective_from(change.get("effective_from")) <= today:
                return True
        return False

    def _should_force_formula_for_date(self, target_day: date) -> bool:
        raw = self.store.get_force_formula_from()
        if not raw:
            return False
        try:
            effective_from = parse_effective_from(raw)
        except ValueError:
            return False
        return target_day >= effective_from

    async def _persist_active_tariff_payload(
        self,
        payload: dict[str, Any],
        *,
        effective_from: date | None = None,
    ) -> None:
        new_billing = int(payload[CONF_BILLING_SLOT_MINUTES])
        new_sources = self._source_chain_with_billing(new_billing)
        merged_options = dict(self.entry.options)
        merged_options.update(payload)
        self.hass.config_entries.async_update_entry(self.entry, options=merged_options)
        self.source_chain = new_sources
        self.store.replace_sources(new_sources)
        if effective_from is not None:
            current_force = self.store.get_force_formula_from()
            if current_force:
                current_date = parse_effective_from(current_force)
                if effective_from < current_date:
                    self.store.set_force_formula_from(effective_from.isoformat())
            else:
                self.store.set_force_formula_from(effective_from.isoformat())
        self._apply_runtime_tariff_payload(payload)

    def _reprice_stored_slots_from_date(self, start_date: date) -> int:
        tz = ZoneInfo(self.timezone)
        updated: list[SlotRecord] = []
        changed = 0
        for row in self.store.get_slots():
            parsed = parse_iso_local(row["start_time"], tz)
            if parsed is None:
                continue
            local_day = parsed.date()
            market_price = float(row["market_price_per_kwh"])
            final_price = float(row["price_per_kwh"])
            provider_final = row.get("provider_final_price_per_kwh")
            if local_day >= start_date:
                payload = self._effective_tariff_payload_for_date(local_day)
                final_price = (
                    (
                        market_price * (1.0 + (float(payload[CONF_ENERGY_SURCHARGE_PERCENT]) / 100.0))
                        + float(payload[CONF_ENERGY_SURCHARGE_ABSOLUTE])
                    )
                    * (1.0 + (float(payload[CONF_ENERGY_TAX_PERCENT]) / 100.0))
                )
                provider_final = None
                changed += 1
            updated.append(
                SlotRecord(
                    start_time=str(row["start_time"]),
                    market_price_per_kwh=market_price,
                    price_per_kwh=final_price,
                    provider_final_price_per_kwh=(float(provider_final) if provider_final is not None else None),
                    source_id=str(row.get("source_id", "")),
                    source_priority=int(row.get("source_priority", 9999)),
                    is_primary_source=bool(row.get("is_primary_source", False)),
                    observed_at=str(row.get("observed_at", "")),
                )
            )
        if changed:
            self.store.replace_slots(updated)
        return changed

    async def _refresh_staged_slots_for_date(
        self,
        *,
        target_date: date,
        billing_slot_minutes: int,
        force_fetch: bool,
    ) -> dict[str, int]:
        if target_date != (datetime.now(ZoneInfo(self.timezone)).date() + timedelta(days=1)):
            return {"inserted": 0, "replaced": 0, "ignored": 0}

        active_sources = self._enabled_sources(self._source_chain_with_billing(billing_slot_minutes))
        if not active_sources:
            return {"inserted": 0, "replaced": 0, "ignored": 0}

        merged_debug: dict[str, int] = {"inserted": 0, "replaced": 0, "ignored": 0}
        for source in active_sources:
            if not force_fetch and int(source.get("priority", 9999)) > 0:
                best_priority = self._best_complete_priority_for_day(target_date)
                if best_priority is not None and int(source.get("priority", 9999)) >= best_priority:
                    continue
            slots, attempt = await fetch_from_source(self.hass, source)
            self._record_provider_attempt(source, attempt.success, attempt.reason)
            if not slots:
                continue
            slots = self._filter_today_tomorrow_slots(slots)
            slots = [
                slot
                for slot in slots
                if (parsed := parse_iso_local(slot.start_time, ZoneInfo(self.timezone))) is not None
                and parsed.date() == target_date
            ]
            if not slots:
                continue
            slots = self._finalize_slot_records(slots)
            merged = self.store.upsert_staged_slots(slots)
            for key in merged_debug:
                merged_debug[key] += merged[key]
        self._request_provider_reauth()
        return merged_debug

    async def _apply_due_scheduled_tariff_changes(self) -> dict[str, Any] | None:
        tz = ZoneInfo(self.timezone)
        today = datetime.now(tz).date()
        changes = self.store.get_scheduled_tariff_changes()
        due = [change for change in changes if parse_effective_from(change.get("effective_from")) <= today]
        if not due:
            return None

        previous_billing = int(self.billing_slot_minutes)
        payload = self._current_tariff_payload()
        for change in due:
            payload = self._tariff_payload_after_change(payload, change)
        changed_billing = int(payload[CONF_BILLING_SLOT_MINUTES])

        await self._persist_active_tariff_payload(payload, effective_from=today)
        remaining = [change for change in changes if parse_effective_from(change.get("effective_from")) > today]
        self.store.replace_scheduled_tariff_changes(remaining)

        cleared_rows = 0
        repriced_rows = 0
        promoted_rows = 0
        if changed_billing != previous_billing:
            cleared_rows = self.store.clear_slots_from_date(self.timezone, today)
            promoted_rows = self.store.promote_staged_slots_for_date(self.timezone, today)
            self.store.clear_staged_slots_for_dates(self.timezone, {today})
            await self.store.async_save()
            if promoted_rows == 0:
                await self.async_refresh_timeline(
                    override_sources=None,
                    only_today_tomorrow=True,
                    overwrite=False,
                    force_fetch=True,
                    apply_schedules=False,
                )
        else:
            repriced_rows = self._reprice_stored_slots_from_date(today)
            await self.store.async_save()

        await self._rebuild_from_store()
        return {
            "applied_changes": len(due),
            "effective_from": today.isoformat(),
            "repriced_rows": repriced_rows,
            "cleared_rows": cleared_rows,
            "promoted_rows": promoted_rows,
            "billing_slot_minutes": int(self.billing_slot_minutes),
        }

    def _finalize_slot_records(self, slots: list[SlotRecord]) -> list[SlotRecord]:
        tz = ZoneInfo(self.timezone)
        finalized: list[SlotRecord] = []
        for slot in slots:
            parsed_start = parse_iso_aware(slot.start_time)
            local_start = format_iso(parsed_start.astimezone(tz)) if parsed_start is not None else slot.start_time
            local_day = parsed_start.astimezone(tz).date() if parsed_start is not None else datetime.now(tz).date()
            payload = self._effective_tariff_payload_for_date(local_day)
            market_price = float(slot.market_price_per_kwh)
            use_provider_final = (
                slot.provider_final_price_per_kwh is not None
                and self.use_tibber_provider_final_price
                and str(slot.source_id).startswith("source_")
                and "tibber" in str(slot.source_id)
                and not self._should_force_formula_for_date(local_day)
            )
            final_price = (
                float(slot.provider_final_price_per_kwh)
                if use_provider_final
                else (
                    (
                        market_price * (1.0 + (float(payload[CONF_ENERGY_SURCHARGE_PERCENT]) / 100.0))
                        + float(payload[CONF_ENERGY_SURCHARGE_ABSOLUTE])
                    )
                    * (1.0 + (float(payload[CONF_ENERGY_TAX_PERCENT]) / 100.0))
                )
            )
            finalized.append(
                SlotRecord(
                    start_time=local_start,
                    market_price_per_kwh=market_price,
                    price_per_kwh=final_price,
                    provider_final_price_per_kwh=(
                        slot.provider_final_price_per_kwh if use_provider_final else None
                    ),
                    source_id=slot.source_id,
                    source_priority=slot.source_priority,
                    is_primary_source=slot.is_primary_source,
                    observed_at=slot.observed_at,
                )
            )
        return finalized

    def _normalize_planner_devices(self, raw: Any) -> list[str]:
        items = raw if isinstance(raw, list) else []
        normalized: list[str] = []
        seen: set[str] = set()
        for item in items:
            name = str(item).strip()
            if not name:
                continue
            slug = slugify(name)
            if not slug or slug in seen:
                continue
            seen.add(slug)
            normalized.append(name)
        return normalized

    def resolve_planner(self, planner_name: str | None) -> tuple[str, str] | None:
        name = str(planner_name or "").strip()
        if not name:
            return None
        requested_slug = slugify(name)
        if not requested_slug:
            return None
        for configured_name in self.planner_devices:
            configured_slug = slugify(configured_name)
            if configured_name == name or configured_slug == requested_slug:
                return configured_name, configured_slug
        return None

    def plan_key(self, planner_slug: str, device_slug: str) -> str:
        return f"{planner_slug}__{device_slug}"

    def _detect_billing_slot_minutes(self, rows: list[dict[str, float | str]]) -> int:
        return detect_billing_slot_minutes(rows, self.timezone, self.billing_slot_minutes)

    async def async_initialize(self) -> None:
        await self.store.async_load()
        normalized_slot_timezones = self.store.normalize_slot_timezones(self.timezone)
        normalized_staged_slot_timezones = self.store.normalize_staged_slot_timezones(self.timezone)
        pruned_unpriced_consumption = self.store.purge_unpriced_consumption_slots()
        compacted_consumption_slots = self.store.compact_old_consumption_slots_to_daily_rollups(self.timezone)
        promoted_completed_months = self.store.promote_completed_months_from_daily_rollups(self.timezone)
        compacted_historical_slots = self.store.compact_historical_slot_metadata(self.timezone)
        purged_old_staged_slots = self.store.purge_old_staged_slots(self.timezone)
        if CONF_SOURCE_CHAIN not in self.entry.options and CONF_SOURCE_CHAIN not in self.entry.data:
            self.source_chain = self.store.get_sources()
        configured_sources = self._source_chain_with_billing(self.billing_slot_minutes)
        sources_changed = configured_sources != self.store.get_sources()
        if sources_changed:
            self.store.replace_sources(configured_sources)
        if (
            sources_changed
            or pruned_unpriced_consumption
            or compacted_consumption_slots
            or promoted_completed_months
            or compacted_historical_slots
            or normalized_slot_timezones
            or normalized_staged_slot_timezones
            or purged_old_staged_slots
        ):
            await self.store.async_save()
        await self._apply_due_scheduled_tariff_changes()
        await self._rebuild_from_store()
        if self.has_consumption_tracking:
            self._set_meter_availability(self._read_consumption_energy_kwh() is not None)

    @callback
    def start_updates(self, *, refresh_on_start: bool) -> None:
        self._updates_started = True
        self._schedule_next_time_update()
        self._schedule_next_poll_update()
        self._schedule_next_consumption_sample()

        async def finish_startup(_hass: HomeAssistant) -> None:
            if not self._updates_started:
                return
            if refresh_on_start:
                await self._handle_scheduled_poll(datetime.now(ZoneInfo(self.timezone)))
            else:
                await self._maybe_reoptimize_plans_after_data_update()
                self._request_provider_reauth()

        @callback
        def finish_startup_when_loaded(hass: HomeAssistant) -> None:
            self.entry.async_create_background_task(hass, finish_startup(hass), "EPS startup refresh")

        self.entry.async_on_unload(async_at_started(self.hass, finish_startup_when_loaded))

    async def async_shutdown(self) -> None:
        self._updates_started = False
        if self._unsub_scheduled_update is not None:
            self._unsub_scheduled_update()
            self._unsub_scheduled_update = None
        if self._unsub_scheduled_poll is not None:
            self._unsub_scheduled_poll()
            self._unsub_scheduled_poll = None
        if self._unsub_consumption_sample is not None:
            self._unsub_consumption_sample()
            self._unsub_consumption_sample = None

    def register_add_entities(self, add_entities: Any) -> None:
        self._add_entities = add_entities

    async def async_cleanup_orphan_planner_devices(self) -> None:
        entity_registry = er.async_get(self.hass)
        device_registry = dr.async_get(self.hass)
        current_identifiers = {
            self.plan_device_identifier(slugify(planner_name))
            for planner_name in self.planner_devices
        }
        planner_prefix = f"{self.entry.entry_id}:{self.timeline_slug}:planner:"

        for device in dr.async_entries_for_config_entry(device_registry, self.entry.entry_id):
            planner_identifier = next(
                (
                    identifier
                    for identifier in device.identifiers
                    if identifier[0] == DOMAIN and identifier[1].startswith(planner_prefix)
                ),
                None,
            )
            if planner_identifier is None:
                continue
            if planner_identifier in current_identifiers:
                continue
            if er.async_entries_for_device(entity_registry, device.id, include_disabled_entities=True):
                continue
            device_registry.async_remove_device(device.id)

    async def _rebuild_from_store(self) -> None:
        self.latest_stats = self._compute_timeline_stats()
        self.latest_consumption_metrics = self._compute_consumption_metrics()
        self._schedule_next_time_update()
        self._schedule_next_poll_update()

    def _normalize_source(self, source: dict[str, Any], fallback_priority: int) -> SourceConfig:
        normalized: SourceConfig = dict(source)
        normalized.setdefault("id", f"source_{fallback_priority}")
        normalized.setdefault("priority", fallback_priority)
        normalized.setdefault("enabled", True)
        return normalized

    def _enabled_sources(self, override_sources: list[Any] | None = None) -> list[SourceConfig]:
        if override_sources and all(isinstance(item, dict) for item in override_sources):
            chain = [
                self._normalize_source(dict(item), idx)
                for idx, item in enumerate(override_sources)
                if item.get("enabled", True)
            ]
            chain.sort(key=lambda s: int(s.get("priority", 9999)))
            return chain

        chain = [
            self._normalize_source(s, idx)
            for idx, s in enumerate(self.store.get_sources() or self.source_chain)
            if s.get("enabled", True)
        ]
        chain.sort(key=lambda s: int(s.get("priority", 9999)))
        if override_sources:
            wanted = set(override_sources)
            chain = [s for s in chain if str(s.get("id")) in wanted]
        return chain

    @property
    def price_data_available(self) -> bool:
        return (
            self.latest_stats.current_price is not None
            or any(
                self._provider_availability.get(str(source["id"]), True)
                for source in self._enabled_sources()
            )
        )

    @property
    def meter_available(self) -> bool:
        return self._meter_available

    def _set_meter_availability(self, available: bool) -> None:
        if available != self._meter_available:
            _LOGGER.info("Consumption meter for %s is %s", self.timeline_slug, "available again" if available else "unavailable")
            self._meter_available = available

    def _record_provider_attempt(self, source: SourceConfig, success: bool, reason: str | None) -> None:
        source_id = str(source.get("id"))
        self.store.set_source_health(source_id, success, reason)
        if not any(
            item.get("id") == source_id
            and item.get("type") == source.get("type")
            and item.get("token") == source.get("token")
            for item in self._enabled_sources()
        ):
            return
        available = success or reason == "no_slots"
        previous = self._provider_availability.get(source_id, True)
        self._provider_availability[source_id] = available
        if available != previous:
            _LOGGER.info("Price provider %s for %s is %s", source_id, self.timeline_slug, "available again" if available else "unavailable")

        if reason == "invalid_auth" and source.get("type") in TOKEN_PROVIDERS:
            self._rejected_provider_ids.add(source_id)
        elif available:
            self._rejected_provider_ids.discard(source_id)

    def _request_provider_reauth(self) -> None:
        if self._updates_started and self._rejected_provider_ids:
            self.entry.async_start_reauth(self.hass, context={"provider_id": min(self._rejected_provider_ids)})

    @callback
    def _track_update(self, when: datetime, handler, *, background: bool = False):
        @callback
        def run(now: datetime) -> None:
            if not self._updates_started:
                return
            if background:
                self.entry.async_create_background_task(self.hass, handler(now), "EPS price refresh")
            else:
                self.entry.async_create_task(self.hass, handler(now), "EPS timeline update")

        return async_track_point_in_time(self.hass, run, dt_util.as_utc(when))

    async def async_refresh_timeline(
        self,
        *,
        override_sources: list[Any] | None,
        only_today_tomorrow: bool = True,
        overwrite: bool = False,
        force_fetch: bool = False,
        apply_schedules: bool = True,
    ) -> dict[str, Any]:
        if apply_schedules:
            await self._apply_due_scheduled_tariff_changes()
        attempt_log: list[dict[str, Any]] = []
        merged_debug: dict[str, int] = {"inserted": 0, "replaced": 0, "ignored": 0}
        used_sources: list[str] = []
        fetched_source_chain = False
        active_sources = self._enabled_sources(override_sources)
        cleared_rows = 0

        if not active_sources:
            reason = "unknown_source_ids" if override_sources else "no_sources_configured"
            self.latest_stats = self._compute_timeline_stats()
            self._schedule_next_poll_update()
            return {
                "status": "no_data",
                "timeline_entity": self.timeline_entity_id,
                "timeline_status": self.latest_stats.status,
                "used_source": None,
                "used_sources": [],
                "attempt_log": [],
                "rows_today": self.latest_stats.attributes.get("today_rows", 0),
                "rows_tomorrow": self.latest_stats.attributes.get("tomorrow_rows", 0),
                "has_primary_data_for_tomorrow": self._has_primary_tomorrow_rows(),
                "pending_primary": self._pending_primary(),
                "merge_debug": merged_debug,
                "last_source_chain_fetch_at": self.store.last_source_chain_fetch_at,
                "cleared_rows": cleared_rows,
                "reason": reason,
                "requested_source_ids": list(override_sources or []),
                "hint": "Configure providers via the timeline config flow.",
            }

        if overwrite and only_today_tomorrow:
            tz = ZoneInfo(self.timezone)
            today = datetime.now(tz).date()
            tomorrow = today + timedelta(days=1)
            cleared_rows = self.store.clear_slots_for_dates(self.timezone, {today, tomorrow})
            self.store.clear_staged_slots_for_dates(self.timezone, {today, tomorrow})
            need_today, need_tomorrow = True, True
        else:
            need_today, need_tomorrow = self._missing_today_tomorrow_primary()

        cutoff_date = self._scheduled_resolution_change_cutoff()
        if cutoff_date == (datetime.now(ZoneInfo(self.timezone)).date() + timedelta(days=1)):
            need_tomorrow = False

        for source in active_sources:
            # If primary already covers both days, no fallback query is needed.
            if force_fetch is False and need_today is False and need_tomorrow is False:
                break
            if force_fetch is False and not self._should_poll_source(source, need_today, need_tomorrow):
                continue

            slots, attempt = await fetch_from_source(self.hass, source)
            fetched_source_chain = True
            self._record_provider_attempt(source, attempt.success, attempt.reason)

            if not slots:
                attempt_log.append(attempt.to_dict())
                continue

            if only_today_tomorrow:
                slots = self._filter_today_tomorrow_slots(slots)
            if cutoff_date is not None:
                slots = [
                    slot
                    for slot in slots
                    if (
                        (parsed := parse_iso_local(slot.start_time, ZoneInfo(self.timezone))) is not None
                        and parsed.date() < cutoff_date
                    )
                ]
            filtered_attempt = attempt.to_dict()
            filtered_attempt["rows"] = len(slots)
            attempt_log.append(filtered_attempt)
            if not slots:
                continue

            slots = self._finalize_slot_records(slots)

            # For fallback sources, keep only days still missing on primary level.
            if int(source.get("priority", 9999)) > 0:
                slots = self._filter_slots_for_missing_days(slots, need_today, need_tomorrow)
                if not slots:
                    continue

            used_source = str(source.get("id"))
            merged = self.store.upsert_slots(slots)
            for key in merged_debug:
                merged_debug[key] += merged[key]
            if merged["inserted"] > 0 or merged["replaced"] > 0:
                self.store.set_last_successful_source(used_source)
                used_sources.append(used_source)
                if int(source.get("priority", 9999)) == 0:
                    self.store.set_last_primary_refresh()
            need_today, need_tomorrow = self._missing_today_tomorrow_primary()

        staged_merge_debug = {"inserted": 0, "replaced": 0, "ignored": 0}
        if only_today_tomorrow and cutoff_date == (datetime.now(ZoneInfo(self.timezone)).date() + timedelta(days=1)):
            staged_billing = int(self._effective_tariff_payload_for_date(cutoff_date)[CONF_BILLING_SLOT_MINUTES])
            staged_merge_debug = await self._refresh_staged_slots_for_date(
                target_date=cutoff_date,
                billing_slot_minutes=staged_billing,
                force_fetch=force_fetch,
            )

        self.store.purge_old_slots(self.timezone)
        self.store.purge_old_staged_slots(self.timezone)
        self.store.compact_historical_slot_metadata(self.timezone)
        if fetched_source_chain:
            self.store.set_last_source_chain_fetch()
        await self.store.async_save()

        self.latest_stats = self._compute_timeline_stats()
        if self._updates_started:
            self._request_provider_reauth()
            await self._maybe_reoptimize_plans_after_data_update()
        self._schedule_next_poll_update()

        has_rows = bool(self.store.get_slots())
        rows_today = self.latest_stats.attributes.get("today_rows", 0)
        rows_tomorrow = self.latest_stats.attributes.get("tomorrow_rows", 0)

        has_primary_tomorrow = self._has_primary_tomorrow_rows()
        pending_primary = self._pending_primary()

        status = "ok" if has_rows else "no_data"

        _LOGGER.debug(
            "timeline refresh %s: status=%s used_sources=%s pending_primary=%s merged=%s",
            self.timeline_slug,
            status,
            used_sources,
            pending_primary,
            merged_debug,
        )

        return {
            "status": status,
            "timeline_entity": self.timeline_entity_id,
            "timeline_status": self.latest_stats.status,
            "used_source": used_sources[0] if used_sources else None,
            "used_sources": used_sources,
            "attempt_log": attempt_log,
            "rows_today": rows_today,
            "rows_tomorrow": rows_tomorrow,
            "has_primary_data_for_tomorrow": has_primary_tomorrow,
            "pending_primary": pending_primary,
            "merge_debug": merged_debug,
            "staged_merge_debug": staged_merge_debug,
            "last_source_chain_fetch_at": self.store.last_source_chain_fetch_at,
            "cleared_rows": cleared_rows,
        }

    def _best_complete_priority_for_day(self, target_day: date) -> int | None:
        rows = self.store.get_slots()
        if not rows:
            return None
        tz = ZoneInfo(self.timezone)
        priorities = sorted(
            {
                int(row.get("source_priority", 9999))
                for row in rows
                if (dt := parse_iso_local(row["start_time"], tz)) is not None and dt.date() == target_day
            }
        )
        for priority in priorities:
            day_rows = [row for row in rows if int(row.get("source_priority", 9999)) == priority]
            if day_is_complete(day_rows, target_day, tz, self.billing_slot_minutes):
                return priority
        return None

    def _should_poll_source(self, source: SourceConfig, need_today: bool, need_tomorrow: bool) -> bool:
        priority = int(source.get("priority", 9999))
        tz = ZoneInfo(self.timezone)
        today = datetime.now(tz).date()
        tomorrow = today + timedelta(days=1)

        if need_today:
            best_today = self._best_complete_priority_for_day(today)
            if best_today is None or priority < best_today:
                return True

        if need_tomorrow:
            best_tomorrow = self._best_complete_priority_for_day(tomorrow)
            if best_tomorrow is None or priority < best_tomorrow:
                return True

        return False

    async def async_cleanup_timeline_storage(
        self,
        *,
        planner_name: str | None,
        preserve_plans: bool,
        clear_sources: bool,
        clear_slots: bool,
        clear_consumption: bool,
        preserve_last_snapshot: bool,
        dry_run: bool,
    ) -> dict[str, Any]:
        fallback_planner_name = str(planner_name or "").strip() or (
            self.planner_devices[0] if self.planner_devices else "Geräteplanung"
        )
        fallback_planner_slug = slugify(fallback_planner_name)

        plans_before = self.store.get_plans()
        migrated_plans: dict[str, PlanPayload] = {}
        migrated_plan_count = 0
        deleted_plan_count = 0

        if preserve_plans:
            for plan_key, payload in plans_before.items():
                plan_payload = dict(payload)
                changed = False

                device_name = str(
                    plan_payload.get("device_name")
                    or plan_payload.get("device_slug")
                    or plan_key.split("__")[-1]
                    or "device"
                ).strip()
                device_slug = str(plan_payload.get("device_slug") or "").strip() or slugify(device_name)

                resolved_planner_name = str(plan_payload.get("planner_name") or "").strip() or fallback_planner_name
                resolved_planner_slug = str(plan_payload.get("planner_slug") or "").strip() or slugify(
                    resolved_planner_name
                )

                if plan_payload.get("device_name") != device_name:
                    plan_payload["device_name"] = device_name
                    changed = True
                if plan_payload.get("device_slug") != device_slug:
                    plan_payload["device_slug"] = device_slug
                    changed = True
                if plan_payload.get("planner_name") != resolved_planner_name:
                    plan_payload["planner_name"] = resolved_planner_name
                    changed = True
                if plan_payload.get("planner_slug") != resolved_planner_slug:
                    plan_payload["planner_slug"] = resolved_planner_slug
                    changed = True

                migrated_plans[plan_key] = plan_payload
                if changed:
                    migrated_plan_count += 1
        else:
            deleted_plan_count = len(plans_before)

        summary = self.store.clear_runtime_state(
            clear_slots=clear_slots,
            clear_sources=clear_sources,
            clear_consumption=clear_consumption,
            preserve_last_snapshot=preserve_last_snapshot,
            dry_run=dry_run,
        )
        summary.update(
            {
                "preserved_plans": len(migrated_plans) if preserve_plans else 0,
                "deleted_plans": deleted_plan_count,
                "migrated_plans": migrated_plan_count,
                "fallback_planner_name": fallback_planner_name,
                "fallback_planner_slug": fallback_planner_slug,
                "dry_run": bool(dry_run),
            }
        )

        if dry_run:
            return summary

        if preserve_plans:
            self.store.replace_plans(migrated_plans)
        else:
            self.store.replace_plans({})

        await self.store.async_save()

        if not preserve_plans:
            self.plan_sensors.clear()
        else:
            for plan_key, payload in migrated_plans.items():
                if plan_key in self.plan_sensors:
                    self.plan_sensors[plan_key].async_update_from_payload(payload)

        await self._rebuild_from_store()
        self._write_time_based_sensors(publish_ten_minute_metrics=clear_consumption)
        return summary

    async def async_schedule_tariff_change(
        self,
        *,
        mode: str,
        effective_from: str,
        energy_surcharge_percent: float | None,
        energy_tax_percent: float | None,
        fixed_fee_monthly_amount: float | None,
        fixed_fee_daily_amount: float | None,
        fixed_fee_tax_percent: float | None,
        fixed_fee_values_include_tax: bool | None,
        current_month_fixed_fee_mode: str | None,
        billing_slot_minutes: int | None,
        energy_surcharge_absolute: float | None,
        final_price_lines: str | None,
        sequence_start: str | None,
    ) -> dict[str, Any]:
        effective_day = parse_effective_from(effective_from)
        tz = ZoneInfo(self.timezone)
        today = datetime.now(tz).date()

        if mode == "delete":
            if effective_day <= today:
                raise ValueError("cannot_delete_active_or_past_schedule")
            existing_change = next(
                (
                    change
                    for change in self.store.get_scheduled_tariff_changes()
                    if str(change.get("effective_from")) == effective_day.isoformat()
                ),
                None,
            )
            deleted = self.store.delete_scheduled_tariff_change(effective_day.isoformat())
            if not deleted:
                raise ValueError("scheduled_change_not_found")
            self.store.clear_staged_slots_for_dates(self.timezone, {effective_day})
            remaining = self.store.get_scheduled_tariff_changes()
            current_force = self.store.get_force_formula_from()
            next_force = remaining[0]["effective_from"] if remaining else None
            if current_force:
                try:
                    current_force_date = parse_effective_from(current_force)
                except ValueError:
                    current_force_date = None
                if current_force_date is not None and current_force_date <= today:
                    next_force = current_force
            self.store.set_force_formula_from(next_force)
            repriced_rows = self._reprice_stored_slots_from_date(effective_day)
            await self.store.async_save()
            deleted_billing = int(existing_change.get(CONF_BILLING_SLOT_MINUTES) or self.billing_slot_minutes) if isinstance(existing_change, dict) else self.billing_slot_minutes
            if deleted_billing != self.billing_slot_minutes:
                await self.async_refresh_timeline(
                    override_sources=None,
                    only_today_tomorrow=True,
                    overwrite=False,
                    force_fetch=True,
                    apply_schedules=False,
                )
            await self._rebuild_from_store()
            self.write_state_entities()
            return {
                "status": "deleted",
                "timeline_entity": self.timeline_entity_id,
                "effective_from": effective_day.isoformat(),
                "scheduled_count": len(remaining),
                "repriced_rows": repriced_rows,
            }

        resolved_energy_surcharge_percent = (
            float(self.energy_surcharge_percent)
            if energy_surcharge_percent is None
            else float(energy_surcharge_percent)
        )
        resolved_energy_surcharge_absolute = (
            float(self.energy_surcharge_absolute)
            if energy_surcharge_absolute is None
            else float(energy_surcharge_absolute)
        )
        resolved_energy_tax_percent = (
            float(self.energy_tax_percent)
            if energy_tax_percent is None
            else float(energy_tax_percent)
        )

        requested_billing = int(billing_slot_minutes or self.billing_slot_minutes)
        if requested_billing not in {15, 60}:
            raise ValueError("unsupported_billing_slot_minutes")

        for source in self.source_chain:
            provider_type = str(source.get("type") or "").strip()
            if provider_type and not provider_supports_billing(provider_type, requested_billing):
                raise ValueError(f"provider_does_not_support_billing:{provider_type}:{requested_billing}")

        change: TariffChangeScheduleEntry = {
            "effective_from": effective_day.isoformat(),
            "mode": str(mode),
            CONF_ENERGY_SURCHARGE_PERCENT: resolved_energy_surcharge_percent,
            CONF_ENERGY_TAX_PERCENT: resolved_energy_tax_percent,
            CONF_FIXED_FEE_MONTHLY_AMOUNT: float(
                self.fixed_fee_monthly_amount if fixed_fee_monthly_amount is None else fixed_fee_monthly_amount
            ),
            CONF_FIXED_FEE_DAILY_AMOUNT: float(
                self.fixed_fee_daily_amount if fixed_fee_daily_amount is None else fixed_fee_daily_amount
            ),
            CONF_FIXED_FEE_TAX_PERCENT: float(
                self.fixed_fee_tax_percent if fixed_fee_tax_percent is None else fixed_fee_tax_percent
            ),
            CONF_FIXED_FEE_VALUES_INCLUDE_TAX: bool(
                self.fixed_fee_values_include_tax if fixed_fee_values_include_tax is None else fixed_fee_values_include_tax
            ),
            CONF_CURRENT_MONTH_FIXED_FEE_MODE: str(
                self.current_month_fixed_fee_mode
                if current_month_fixed_fee_mode is None
                else current_month_fixed_fee_mode
            ),
            CONF_BILLING_SLOT_MINUTES: requested_billing,
            "created_at": utc_now_iso(),
        }

        derived_summary: dict[str, Any] = {}
        if mode == "manual":
            change[CONF_ENERGY_SURCHARGE_ABSOLUTE] = round_absolute_surcharge(
                resolved_energy_surcharge_absolute
            )
        elif mode == "derive_absolute_from_final_prices":
            parsed_lines = parse_final_price_lines(
                effective_from=effective_day,
                timezone_name=self.timezone,
                billing_slot_minutes=requested_billing,
                final_price_lines=str(final_price_lines or ""),
                sequence_start=sequence_start,
            )
            tz = ZoneInfo(self.timezone)
            active_day_rows = [
                row
                for row in self.store.get_slots()
                if (parsed := parse_iso_local(row["start_time"], tz)) is not None and parsed.date() == effective_day
            ]
            staged_day_rows = [
                row
                for row in self.store.get_staged_slots()
                if (parsed := parse_iso_local(row["start_time"], tz)) is not None and parsed.date() == effective_day
            ]
            day_rows = staged_day_rows or active_day_rows
            if requested_billing == 60:
                grouped: dict[datetime, list[float]] = {}
                for row in day_rows:
                    parsed = parse_iso_local(row["start_time"], tz)
                    if parsed is None:
                        continue
                    bucket = parsed.replace(minute=0, second=0, microsecond=0)
                    grouped.setdefault(bucket, []).append(float(row["market_price_per_kwh"]))
                market_prices_by_start = {
                    format_iso(bucket, timespec="seconds"): sum(values) / float(len(values))
                    for bucket, values in grouped.items()
                    if values
                }
            else:
                market_prices_by_start = {
                    str(row["start_time"]): float(row["market_price_per_kwh"])
                    for row in day_rows
                }
            derived_summary = derive_absolute_surcharge_from_final_prices(
                market_prices_by_start=market_prices_by_start,
                final_prices=parsed_lines,
                surcharge_percent=resolved_energy_surcharge_percent,
                tax_percent=resolved_energy_tax_percent,
            )
            change[CONF_ENERGY_SURCHARGE_ABSOLUTE] = round_absolute_surcharge(
                derived_summary["derived_absolute_surcharge"]
            )
            change["derived_samples_total"] = int(derived_summary["samples_total"])
            change["derived_samples_used"] = int(derived_summary["samples_used"])
        else:
            raise ValueError("unsupported_schedule_mode")

        self.store.upsert_scheduled_tariff_change(change)
        current_force = self.store.get_force_formula_from()
        if current_force:
            if effective_day < parse_effective_from(current_force):
                self.store.set_force_formula_from(effective_day.isoformat())
        else:
            self.store.set_force_formula_from(effective_day.isoformat())

        applied_summary: dict[str, Any] | None = None
        repriced_rows = 0
        await self.store.async_save()
        if effective_day <= today:
            applied_summary = await self._apply_due_scheduled_tariff_changes()
        else:
            if requested_billing != self.billing_slot_minutes:
                self.store.clear_staged_slots_for_dates(self.timezone, {effective_day})
                self.store.clear_slots_from_date(self.timezone, effective_day)
                await self.store.async_save()
                if effective_day == (today + timedelta(days=1)):
                    await self._refresh_staged_slots_for_date(
                        target_date=effective_day,
                        billing_slot_minutes=requested_billing,
                        force_fetch=True,
                    )
            repriced_rows = self._reprice_stored_slots_from_date(effective_day)
            await self.store.async_save()
        await self._rebuild_from_store()
        self.write_state_entities()
        return {
            "status": "ok",
            "timeline_entity": self.timeline_entity_id,
            "mode": mode,
            "effective_from": effective_day.isoformat(),
            "scheduled_count": len(self.store.get_scheduled_tariff_changes()),
            "energy_surcharge_absolute": float(change[CONF_ENERGY_SURCHARGE_ABSOLUTE]),
            "billing_slot_minutes": requested_billing,
            "repriced_rows": repriced_rows,
            "derived": derived_summary or None,
            "applied": applied_summary,
        }

    async def async_inject_slots(
        self,
        *,
        slots_payload: list[dict[str, Any]],
        source_name: str,
        source_priority: int,
        is_primary: bool,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        source = {
            "id": source_name,
            "priority": source_priority,
            "slot_mapping": {"time_key": ATTR_START_TIME, "price_key": ATTR_PRICE_PER_KWH},
        }
        normalized = normalize_slots(slots_payload, source)
        normalized = self._finalize_slot_records(normalized)
        if not normalized:
            raise ValueError("No valid price slots were supplied")
        if is_primary:
            normalized = [
                SlotRecord(
                    start_time=s.start_time,
                    market_price_per_kwh=s.market_price_per_kwh,
                    price_per_kwh=s.price_per_kwh,
                    provider_final_price_per_kwh=s.provider_final_price_per_kwh,
                    source_id=s.source_id,
                    source_priority=s.source_priority,
                    is_primary_source=True,
                    observed_at=s.observed_at,
                )
                for s in normalized
            ]

        cleared_rows = 0
        if overwrite and normalized:
            tz = ZoneInfo(self.timezone)
            dates = {
                dt.date()
                for slot in normalized
                if (dt := parse_iso_local(slot.start_time, tz)) is not None
            }
            cleared_rows = self.store.clear_slots_for_dates(self.timezone, dates)

        merged = self.store.upsert_slots(normalized)
        self.store.set_last_successful_source(source_name)
        if is_primary or int(source_priority) == 0:
            self.store.set_last_primary_refresh()
        self.store.purge_old_slots(self.timezone)
        await self.store.async_save()

        self.latest_stats = self._compute_timeline_stats()
        self._schedule_next_time_update()
        self._schedule_next_poll_update()
        await self._maybe_reoptimize_plans_after_data_update()

        _LOGGER.info(
            "slots injected %s: source=%s merged=%s",
            self.timeline_slug,
            source_name,
            merged,
        )

        return {
            "status": "ok",
            "timeline_entity": self.timeline_entity_id,
            "rows_received": len(normalized),
            "merge_debug": merged,
            "pending_primary": self._pending_primary(),
            "cleared_rows": cleared_rows,
        }

    async def async_optimize_device(
        self,
        *,
        planner_name: str,
        device_name: str,
        duration_minutes: float | None,
        energy_profile: list[float] | None,
        profile_slot_minutes: int | None,
        billing_slot_minutes: int | None,
        profile_logger_entity: str | None,
        program_key: str | None,
        program_display_name: str | None,
        align_start_to_billing_slot: bool,
        max_extra_cost_percent: float,
        prefer_earliest: bool,
        start_mode: str,
        start_in_minutes: float,
        deadline_mode: str,
        deadline_minutes: float | None,
        latest_start: str | None,
        latest_finish: str | None,
    ) -> dict[str, Any]:
        resolved_planner = self.resolve_planner(planner_name)
        if resolved_planner is None:
            raise ValueError(f"unknown planner: {planner_name}")
        planner_name, planner_slug = resolved_planner
        profile_source = "service_payload"
        profile_meta: dict[str, Any] | None = None
        program_key_used = program_key
        program_display_name_used = program_display_name

        if profile_logger_entity:
            logger_runtime, implicit_program_key = resolve_logger_runtime(
                loaded_runtimes(self.hass),
                profile_logger_entity,
            )
            if logger_runtime is None:
                raise ValueError("profile_logger_not_found")
            effective_program_key = program_key or implicit_program_key
            (
                loaded_profile,
                loaded_duration,
                loaded_slot_minutes,
                profile_meta,
                load_reason,
            ) = load_profile_logger_profile(
                logger_runtime,
                profile_logger_entity=profile_logger_entity,
                program_key=effective_program_key,
            )
            program_key_used = effective_program_key
            program_display_name_used = (
                program_display_name
                or logger_runtime.get_program_display_name(effective_program_key)
            )
            if load_reason is not None:
                estimated_runtime = logger_runtime.get_estimated_runtime_minutes(effective_program_key)
                if estimated_runtime is not None:
                    duration_minutes = estimated_runtime
                    energy_profile = None
                    profile_slot_minutes = None
                    profile_source = "estimated_runtime"
                    profile_meta = {
                        "entity_id": profile_logger_entity,
                        "program_key": effective_program_key,
                        "program_name": program_display_name_used,
                        "estimated_runtime_minutes": estimated_runtime,
                    }
                else:
                    if load_reason in {"missing_program_key", "profile_not_found"}:
                        raise ValueError(load_reason)
                    result = self._build_no_candidate_result(load_reason)
                    return await self._persist_plan_result(
                        planner_name=planner_name,
                        device_name=device_name,
                        result=result,
                        deadline_mode=deadline_mode,
                        deadline_minutes=deadline_minutes,
                        latest_start=latest_start,
                        latest_finish=latest_finish,
                        max_extra_cost_percent=max_extra_cost_percent,
                        prefer_earliest=prefer_earliest,
                        align_start_to_billing_slot=align_start_to_billing_slot,
                        profile_source="profile_logger",
                        profile_meta=profile_meta,
                        program_key_used=program_key_used,
                        program_display_name_used=program_display_name_used,
                    )
            else:
                energy_profile = loaded_profile
                duration_minutes = loaded_duration
                profile_slot_minutes = loaded_slot_minutes
                profile_source = "profile_logger"

        slot_rows = self._slot_dicts_for_optimizer()
        bill_slot = int(billing_slot_minutes or self._detect_billing_slot_minutes(slot_rows))

        result = optimize_runtime(
            slots=slot_rows,
            timezone_name=self.timezone,
            billing_slot_minutes=bill_slot,
            duration_minutes=duration_minutes,
            energy_profile=energy_profile,
            profile_slot_minutes=profile_slot_minutes,
            max_extra_cost_percent=max_extra_cost_percent,
            prefer_earliest=prefer_earliest,
            start_mode=start_mode,
            start_in_minutes=start_in_minutes,
            deadline_mode=deadline_mode,
            deadline_minutes=deadline_minutes,
            latest_start=latest_start,
            latest_finish=latest_finish,
            align_start_to_billing_slot=align_start_to_billing_slot,
            reference_time=None,
        )

        if result.reason and result.reason.startswith(("invalid_", "missing_")):
            raise ValueError(result.reason)
        return await self._persist_plan_result(
            planner_name=planner_name,
            device_name=device_name,
            result=result,
            deadline_mode=deadline_mode,
            deadline_minutes=deadline_minutes,
            latest_start=latest_start,
            latest_finish=latest_finish,
            max_extra_cost_percent=max_extra_cost_percent,
            prefer_earliest=prefer_earliest,
            align_start_to_billing_slot=align_start_to_billing_slot,
            profile_source=profile_source,
            profile_meta=profile_meta,
            program_key_used=program_key_used,
            program_display_name_used=program_display_name_used,
        )

    async def _persist_plan_result(
        self,
        *,
        planner_name: str,
        device_name: str,
        result: PlanResult,
        deadline_mode: str,
        deadline_minutes: float | None,
        latest_start: str | None,
        latest_finish: str | None,
        max_extra_cost_percent: float,
        prefer_earliest: bool,
        align_start_to_billing_slot: bool,
        profile_source: str,
        profile_meta: dict[str, Any] | None,
        program_key_used: str | None,
        program_display_name_used: str | None,
    ) -> dict[str, Any]:
        planner_slug = slugify(planner_name)
        device_slug = slugify(device_name)
        plan_key = self.plan_key(planner_slug, device_slug)
        entity_id = self.plan_entity_id(planner_slug, device_slug)

        plan_payload = build_plan_payload(
            planner_name=planner_name,
            planner_slug=planner_slug,
            device_name=device_name,
            device_slug=device_slug,
            result=result,
            deadline_mode=deadline_mode,
            deadline_minutes=deadline_minutes,
            latest_start=latest_start,
            latest_finish=latest_finish,
            max_extra_cost_percent=max_extra_cost_percent,
            prefer_earliest=prefer_earliest,
            align_start_to_billing_slot=align_start_to_billing_slot,
            profile_source=profile_source,
            profile_meta=profile_meta,
            program_key_used=program_key_used,
            program_display_name_used=program_display_name_used,
            timeline_entity_id=self.timeline_entity_id,
            timezone_name=self.timezone,
        )

        self.store.set_plan(plan_key, plan_payload)
        await self.store.async_save()

        if plan_key in self.plan_sensors:
            self.plan_sensors[plan_key].async_update_from_payload(plan_payload)
        elif self._add_entities is not None:
            sensor = self._create_plan_sensor(plan_key, plan_payload)
            self.plan_sensors[plan_key] = sensor
            self._add_entities([sensor])

        return {
            "status": result.status,
            "plan_entity_id": entity_id,
            "best_start": result.best_start,
            "best_end": result.best_end,
            "best_cost": result.best_cost,
            "reason": result.reason,
        }

    async def async_manage_plan(self, *, plan_key: str, reset: bool, delete: bool) -> dict[str, Any]:
        plans = self.store.get_plans()
        existing = plans.get(plan_key)
        planner_slug = str(existing.get("planner_slug")) if existing else ""
        device_slug = str(existing.get("device_slug")) if existing else ""
        entity_id = self.plan_entity_id(planner_slug, device_slug) if existing else None

        if existing is None:
            return {
                "status": "not_found",
                "plan_entity_id": None,
                "reason": "plan_not_found",
            }

        if delete:
            self.store.delete_plan(plan_key)
            await self.store.async_save()
            self.plan_sensors.pop(plan_key, None)
            registry = er.async_get(self.hass)
            unique_id = f"{self.entry.entry_id}_plan_{plan_key}"
            stale_entity = registry.async_get_entity_id("sensor", DOMAIN, unique_id)
            if stale_entity:
                registry.async_remove(stale_entity)
            return {
                "status": "deleted",
                "plan_entity_id": entity_id,
                "reason": "manual_delete",
            }

        payload = self._build_reset_payload(
            planner_name=str(existing.get("planner_name", "")),
            planner_slug=str(existing.get("planner_slug", "")),
            device_name=str(existing.get("device_name", device_slug)),
            device_slug=device_slug,
        )
        self.store.set_plan(plan_key, payload)
        await self.store.async_save()

        if plan_key in self.plan_sensors:
            self.plan_sensors[plan_key].async_update_from_payload(payload)

        return {
            "status": "reset",
            "plan_entity_id": entity_id,
            "reason": "manual_reset",
        }

    async def async_reoptimize_plan(self, *, plan_key: str) -> dict[str, Any]:
        plans = self.store.get_plans()
        payload = plans.get(plan_key)
        planner_slug = str(payload.get("planner_slug")) if payload else ""
        device_slug = str(payload.get("device_slug")) if payload else ""
        entity_id = self.plan_entity_id(planner_slug, device_slug) if payload else None

        if payload is None:
            return {
                "status": "not_found",
                "plan_entity_id": None,
                "reason": "plan_not_found",
            }

        if payload.get("status") != "ok":
            return {
                "status": "not_reoptimized",
                "plan_entity_id": entity_id,
                "reason": f"plan_status_{payload.get('status', 'unknown')}",
            }

        result, profile_source, profile_meta = self._reoptimize_plan_result(payload)
        return await self._persist_plan_result(
            planner_name=str(payload.get("planner_name", "")),
            device_name=str(payload.get("device_name", device_slug)),
            result=result,
            deadline_mode=str(payload.get("deadline_mode", "none")),
            deadline_minutes=(
                float(payload.get("deadline_minutes"))
                if payload.get("deadline_minutes") is not None
                else None
            ),
            latest_start=payload.get("latest_start"),
            latest_finish=payload.get("latest_finish"),
            max_extra_cost_percent=float(payload.get("max_extra_cost_percent", 1.0)),
            prefer_earliest=bool(payload.get("prefer_earliest", True)),
            align_start_to_billing_slot=bool(payload.get("align_start_to_billing_slot", False)),
            profile_source=profile_source,
            profile_meta=profile_meta,
            program_key_used=payload.get("program_key_used"),
            program_display_name_used=payload.get("program_display_name_used"),
        )

    def _build_reset_payload(
        self,
        *,
        planner_name: str,
        planner_slug: str,
        device_name: str,
        device_slug: str,
    ) -> PlanPayload:
        return build_reset_payload(
            planner_name,
            planner_slug,
            device_name,
            device_slug,
            self.timeline_entity_id,
            self.timezone,
        )

    def _build_no_candidate_result(self, reason: str) -> PlanResult:
        return build_no_candidate_result(self.timezone, reason)

    def _current_price_coverage_end(self) -> datetime | None:
        return current_price_coverage_end(
            self.store.get_slots(),
            self.timezone,
            DEFAULT_BILLING_SLOT_MINUTES,
        )

    async def _maybe_reoptimize_plans_after_data_update(self) -> None:
        coverage_end = self._current_price_coverage_end()
        if coverage_end is None:
            return

        tz = ZoneInfo(self.timezone)
        now = datetime.now(tz)

        for plan_key, payload in list(self.store.get_plans().items()):
            if payload.get("status") != "ok":
                continue
            if not bool(payload.get("window_truncated_by_data")):
                continue

            best_start = parse_iso_local(str(payload.get("best_start")), tz)
            if best_start is None or now >= best_start:
                continue

            prev_coverage = parse_iso_local(str(payload.get("price_coverage_end_at_compute")), tz)
            if prev_coverage is not None and coverage_end <= prev_coverage:
                continue

            requested_latest_start = payload.get("requested_latest_start")
            if not isinstance(requested_latest_start, str) or not requested_latest_start:
                continue

            try:
                result, profile_source, profile_meta = self._reoptimize_plan_result(payload)
            except Exception as err:  # pragma: no cover - defensive
                _LOGGER.debug("plan re-optimize failed for %s/%s: %s", self.timeline_slug, plan_key, err, exc_info=True)
                continue

            await self._persist_plan_result(
                planner_name=str(payload.get("planner_name", "")),
                device_name=str(payload.get("device_name", payload.get("device_slug", plan_key))),
                result=result,
                deadline_mode=str(payload.get("deadline_mode", "none")),
                deadline_minutes=(
                    float(payload.get("deadline_minutes"))
                    if payload.get("deadline_minutes") is not None
                    else None
                ),
                latest_start=payload.get("latest_start"),
                latest_finish=payload.get("latest_finish"),
                max_extra_cost_percent=float(payload.get("max_extra_cost_percent", 1.0)),
                prefer_earliest=bool(payload.get("prefer_earliest", True)),
                align_start_to_billing_slot=bool(payload.get("align_start_to_billing_slot", False)),
                profile_source=profile_source,
                profile_meta=profile_meta,
                program_key_used=payload.get("program_key_used"),
                program_display_name_used=payload.get("program_display_name_used"),
            )
            _LOGGER.info(
                "re-optimized plan %s/%s because price coverage extended to %s",
                self.timeline_slug,
                plan_key,
                format_iso(coverage_end, timespec="minutes"),
            )

    def _slot_dicts_for_optimizer(self) -> list[dict[str, float | str]]:
        return [
            {
                "start_time": item["start_time"],
                "market_price_per_kwh": item.get("market_price_per_kwh", item["price_per_kwh"]),
                "price_per_kwh": item["price_per_kwh"],
            }
            for item in self.store.get_slots()
        ]

    def _reoptimize_plan_result(
        self,
        payload: PlanPayload,
    ) -> tuple[PlanResult, str, dict[str, Any] | None]:
        profile_source = str(payload.get("profile_source", "service_payload"))
        profile_meta = payload.get("profile_meta")

        if profile_source in {"profile_logger", "estimated_runtime"} and isinstance(profile_meta, dict):
            profile_logger_entity = profile_meta.get("entity_id")
            program_key = profile_meta.get("program_key")
            if isinstance(profile_logger_entity, str) and isinstance(program_key, str):
                logger_runtime, implicit_program_key = resolve_logger_runtime(
                    loaded_runtimes(self.hass),
                    profile_logger_entity,
                )
                if logger_runtime is not None:
                    (
                        energy_profile,
                        duration_minutes,
                        profile_slot_minutes,
                        current_profile_meta,
                        load_reason,
                    ) = load_profile_logger_profile(
                        logger_runtime,
                        profile_logger_entity=profile_logger_entity,
                        program_key=program_key or implicit_program_key,
                    )
                    if load_reason is None:
                        return (
                            reoptimize_plan_payload(
                                slots=self._slot_dicts_for_optimizer(),
                                payload=payload,
                                timezone_name=self.timezone,
                                duration_minutes=duration_minutes,
                                energy_profile=energy_profile,
                                profile_slot_minutes=profile_slot_minutes,
                            ),
                            "profile_logger",
                            current_profile_meta,
                        )
                    estimated_runtime = logger_runtime.get_estimated_runtime_minutes(program_key or implicit_program_key)
                    if estimated_runtime is not None:
                        return (
                            reoptimize_plan_payload(
                                slots=self._slot_dicts_for_optimizer(),
                                payload=payload,
                                timezone_name=self.timezone,
                                duration_minutes=estimated_runtime,
                                energy_profile=None,
                                profile_slot_minutes=None,
                            ),
                            "estimated_runtime",
                            {
                                "entity_id": profile_logger_entity,
                                "program_key": program_key or implicit_program_key,
                                "program_name": payload.get("program_display_name_used"),
                                "estimated_runtime_minutes": estimated_runtime,
                            },
                        )
                    return self._build_no_candidate_result(load_reason), "profile_logger", current_profile_meta
                return self._build_no_candidate_result("profile_logger_not_found"), profile_source, profile_meta
            return self._build_no_candidate_result("missing_profile_logger_metadata"), profile_source, profile_meta

        return (
            reoptimize_plan_payload(
                slots=self._slot_dicts_for_optimizer(),
                payload=payload,
                timezone_name=self.timezone,
            ),
            profile_source,
            profile_meta if isinstance(profile_meta, dict) else None,
        )

    @property
    def has_consumption_tracking(self) -> bool:
        return self.enable_consumption_tracking and bool(self.consumption_energy_entity)

    def _read_consumption_energy_kwh(self) -> float | None:
        if not self.has_consumption_tracking:
            return None
        state = self.hass.states.get(self.consumption_energy_entity)
        if state is None:
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        unit = state.attributes.get("unit_of_measurement")
        if unit == UnitOfEnergy.WATT_HOUR:
            return value / 1000.0
        if unit == UnitOfEnergy.KILO_WATT_HOUR:
            return value
        return None

    def _price_segments(self) -> list[tuple[datetime, datetime, float]]:
        tz = ZoneInfo(self.timezone)
        rows = self.store.get_slots()
        slot_minutes = self._detect_billing_slot_minutes(rows)
        segments: list[tuple[datetime, datetime, float]] = []
        for row in rows:
            start = parse_iso_local(row["start_time"], tz)
            if start is None:
                continue
            segments.append(
                (
                    start,
                    start + timedelta(minutes=slot_minutes),
                    float(row["price_per_kwh"]),
                )
            )
        return segments

    def _book_consumption_delta(
        self,
        *,
        start: datetime,
        end: datetime,
        delta_kwh: float,
    ) -> bool:
        if delta_kwh <= 0:
            return False

        segments = self._price_segments()
        total_seconds = max((end - start).total_seconds(), 0.0)
        if total_seconds <= 0:
            return False

        booked = False
        booked_seconds = 0.0
        for seg_start, seg_end, price in segments:
            overlap_start = max(start, seg_start)
            overlap_end = min(end, seg_end)
            overlap_seconds = (overlap_end - overlap_start).total_seconds()
            if overlap_seconds <= 0:
                continue
            share = delta_kwh * (overlap_seconds / total_seconds)
            if share <= 0:
                continue
            self.store.add_consumption_slot(
                start_time=format_iso(seg_start, timespec="seconds"),
                end_time=format_iso(seg_end, timespec="seconds"),
                consumption_kwh=share,
                price_per_kwh=price,
                energy_cost=share * price,
            )
            booked = True
            booked_seconds += overlap_seconds

        remaining_seconds = max(total_seconds - booked_seconds, 0.0)
        if remaining_seconds > 0:
            _LOGGER.debug(
                "skipped unpriced consumption remainder for %s: %.6f kWh over %.1f seconds",
                self.timeline_slug,
                delta_kwh * (remaining_seconds / total_seconds),
                remaining_seconds,
            )
        return booked

    async def _async_update_consumption_metrics(self, *, sample_now: bool) -> None:
        if not self.has_consumption_tracking:
            self.latest_consumption_metrics = {}
            return

        tz = ZoneInfo(self.timezone)
        now = datetime.now(tz)
        current_energy_kwh = self._read_consumption_energy_kwh()
        self._set_meter_availability(current_energy_kwh is not None)
        snapshot = self.store.get_consumption_last_snapshot()

        if current_energy_kwh is None:
            self.latest_consumption_metrics = self._compute_consumption_metrics()
            return

        if sample_now and snapshot is not None:
            prev_taken = parse_iso_local(snapshot.get("taken_at"), tz)
            prev_energy = snapshot.get("energy_kwh")
            if prev_taken is not None and isinstance(prev_energy, (int, float)):
                delta = float(current_energy_kwh) - float(prev_energy)
                duration_seconds = max((now - prev_taken).total_seconds(), 0.0)
                if duration_seconds > 0 and delta >= 0:
                    power_w = (delta * 1000.0) / (duration_seconds / 3600.0)
                    self._aggregate_power_interval(
                        start=prev_taken,
                        end=now,
                        delta_kwh=delta,
                        power_w=power_w,
                    )
                if delta > 0:
                    self._book_consumption_delta(start=prev_taken, end=now, delta_kwh=delta)

        self.store.set_consumption_last_snapshot(
            taken_at=format_iso(now, timespec="seconds"),
            energy_kwh=current_energy_kwh,
        )
        self.store.compact_old_consumption_slots_to_daily_rollups(self.timezone)
        self.store.purge_old_consumption_slots(
            self.timezone,
            DEFAULT_CONSUMPTION_RETENTION_DAYS,
        )
        self.store.promote_completed_months_from_daily_rollups(self.timezone)
        self.store.purge_old_power_buckets(
            self.timezone,
            26,
        )
        self.store.compact_historical_slot_metadata(self.timezone)
        await self.store.async_save()
        self.latest_consumption_metrics = self._compute_consumption_metrics()

    @property
    def timeline_entity_id(self) -> str:
        return f"sensor.{self.timeline_slug}_pricing_meta"

    @property
    def status_entity_id(self) -> str:
        return f"sensor.{self.timeline_slug}_status"

    def consumption_entity_id(self, metric_key: str) -> str:
        suffix = metric_key
        for prefix in ("consumption_", "cost_", "avg_paid_price_"):
            if suffix.startswith(prefix):
                suffix = suffix
                break
        return f"sensor.{self.timeline_slug}_{suffix}"

    def plan_entity_id(self, planner_slug: str, device_slug: str) -> str:
        return f"sensor.{self.timeline_slug}_{planner_slug}_{device_slug}"

    def timeline_device_identifier(self) -> tuple[str, str]:
        return (DOMAIN, f"{self.entry.entry_id}:{self.timeline_slug}")

    def plan_device_identifier(self, planner_slug: str) -> tuple[str, str]:
        return (DOMAIN, f"{self.entry.entry_id}:{self.timeline_slug}:planner:{planner_slug}")

    def build_device_info(self) -> dict[str, Any]:
        return {
            "identifiers": {self.timeline_device_identifier()},
            "name": self.timeline_name,
            "manufacturer": "Electricity Price Suite",
            "model": "Price Timeline",
        }

    def build_plan_device_info(self, planner_name: str, planner_slug: str) -> dict[str, Any]:
        timeline_device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id,
            **self.build_device_info(),
        )
        return {
            "identifiers": {self.plan_device_identifier(planner_slug)},
            "name": f"{self.timeline_name} {planner_name}".strip(),
            "manufacturer": "Electricity Price Suite",
            "model": "Optimization Planner",
            "via_device_id": timeline_device.id,
        }

    def _compute_timeline_stats(self) -> TimelineStats:
        return build_timeline_stats(
            store=self.store,
            timezone_name=self.timezone,
            currency=self.currency,
            round_decimals=self.round_decimals,
            fallback_slot_minutes=self.billing_slot_minutes,
            energy_surcharge_percent=self.energy_surcharge_percent,
            energy_surcharge_absolute=self.energy_surcharge_absolute,
            energy_tax_percent=self.energy_tax_percent,
            previous_attributes=self.latest_stats.attributes,
        )

    def _compute_consumption_metrics(self, *, reference_time: datetime | None = None) -> dict[str, Any]:
        if not self.has_consumption_tracking:
            return {}
        return build_consumption_metrics(
            slots=self.store.get_consumption_slots(),
            daily_rollups=self.store.get_consumption_daily_rollups(),
            monthly_rollups=self.store.get_consumption_monthly_rollups(),
            power_buckets=self.store.get_consumption_power_buckets(),
            power_active_block=self.store.get_consumption_power_active_block(),
            timezone_name=self.timezone,
            round_decimals=self.round_decimals,
            fixed_fee_monthly_amount=self.fixed_fee_monthly_amount,
            fixed_fee_daily_amount=self.fixed_fee_daily_amount,
            fixed_fee_tax_percent=self.fixed_fee_tax_percent,
            fixed_fee_values_include_tax=self.fixed_fee_values_include_tax,
            current_month_fixed_fee_mode=self.current_month_fixed_fee_mode,
            avg_price_include_basic_fee=self.avg_price_include_basic_fee,
            consumption_energy_entity=self.consumption_energy_entity,
            reference_time=reference_time,
        )

    def _floor_to_minutes(self, dt_value: datetime, minutes: int) -> datetime:
        minute = (dt_value.minute // minutes) * minutes
        return dt_value.replace(minute=minute, second=0, microsecond=0)

    def _ensure_power_active_block(self, bucket_start: datetime, bucket_end: datetime) -> dict[str, Any]:
        block = self.store.get_consumption_power_active_block()
        expected_start = format_iso(bucket_start, timespec="seconds")
        expected_end = format_iso(bucket_end, timespec="seconds")
        if isinstance(block, dict) and block.get("start_time") == expected_start:
            if block.get("end_time") != expected_end:
                block["end_time"] = expected_end
            return block

        if isinstance(block, dict):
            self._finalize_power_block(block)

        new_block: dict[str, Any] = {
            "start_time": expected_start,
            "end_time": expected_end,
            "energy_kwh_total": 0.0,
            "duration_seconds_total": 0.0,
            "max_power_w": 0.0,
            "min_5m_power_w": None,
            "window_stats": {},
            "observed_at": format_iso(datetime.now(ZoneInfo(self.timezone)), timespec="seconds"),
        }
        self.store.set_consumption_power_active_block(block=new_block)
        return new_block

    def _finalize_power_block(self, block: dict[str, Any]) -> None:
        duration_seconds_total = float(block.get("duration_seconds_total", 0.0) or 0.0)
        energy_kwh_total = float(block.get("energy_kwh_total", 0.0) or 0.0)
        max_power_w = float(block.get("max_power_w", 0.0) or 0.0)
        window_stats = block.get("window_stats") or {}
        if duration_seconds_total <= 0 or not isinstance(window_stats, dict):
            self.store.set_consumption_power_active_block(block=None)
            return

        avg_power_w = (energy_kwh_total * 1000.0) / (duration_seconds_total / 3600.0)
        min_values: list[float] = []
        for window in window_stats.values():
            window_seconds = float(window.get("duration_seconds", 0.0) or 0.0)
            window_energy = float(window.get("energy_kwh", 0.0) or 0.0)
            if window_seconds < 300.0:
                continue
            min_values.append((window_energy * 1000.0) / (window_seconds / 3600.0))
        if not min_values:
            min_values = [avg_power_w]

        self.store.add_consumption_power_bucket(
            start_time=str(block["start_time"]),
            end_time=str(block["end_time"]),
            avg_power_w=avg_power_w,
            max_power_w=max_power_w,
            min_5m_power_w=min(min_values),
        )
        self.store.set_consumption_power_active_block(block=None)

    def _aggregate_power_interval(self, *, start: datetime, end: datetime, delta_kwh: float, power_w: float) -> None:
        total_seconds = max((end - start).total_seconds(), 0.0)
        if total_seconds <= 0:
            return

        cursor = start
        while cursor < end:
            bucket_start = self._floor_to_minutes(cursor, 15)
            bucket_end = bucket_start + timedelta(minutes=15)
            overlap_end = min(end, bucket_end)
            overlap_seconds = (overlap_end - cursor).total_seconds()
            if overlap_seconds <= 0:
                break

            share_kwh = delta_kwh * (overlap_seconds / total_seconds)
            block = self._ensure_power_active_block(bucket_start, bucket_end)
            block["energy_kwh_total"] = float(block.get("energy_kwh_total", 0.0) or 0.0) + share_kwh
            block["duration_seconds_total"] = float(block.get("duration_seconds_total", 0.0) or 0.0) + overlap_seconds
            block["max_power_w"] = max(float(block.get("max_power_w", 0.0) or 0.0), float(power_w))
            window_stats = block.setdefault("window_stats", {})

            window_cursor = cursor
            while window_cursor < overlap_end:
                window_start = self._floor_to_minutes(window_cursor, 5)
                window_end = window_start + timedelta(minutes=5)
                window_overlap_end = min(overlap_end, window_end)
                window_overlap_seconds = (window_overlap_end - window_cursor).total_seconds()
                if window_overlap_seconds <= 0:
                    break
                window_share_kwh = share_kwh * (window_overlap_seconds / overlap_seconds)
                window_key = format_iso(window_start, timespec="seconds")
                window = window_stats.setdefault(window_key, {"energy_kwh": 0.0, "duration_seconds": 0.0})
                window["energy_kwh"] = float(window.get("energy_kwh", 0.0) or 0.0) + window_share_kwh
                window["duration_seconds"] = float(window.get("duration_seconds", 0.0) or 0.0) + window_overlap_seconds
                window_cursor = window_overlap_end

            block["observed_at"] = format_iso(datetime.now(ZoneInfo(self.timezone)), timespec="seconds")
            self.store.set_consumption_power_active_block(block=block)

            if overlap_end >= bucket_end:
                self._finalize_power_block(block)

            cursor = overlap_end

    def _filter_today_tomorrow_slots(self, slots: list[SlotRecord]) -> list[SlotRecord]:
        return filter_today_tomorrow_slots(slots, self.timezone)

    def _missing_today_tomorrow_primary(self) -> tuple[bool, bool]:
        return missing_today_tomorrow_primary(self.store.get_slots(), self.timezone, self.billing_slot_minutes)

    def _filter_slots_for_missing_days(
        self,
        slots: list[SlotRecord],
        need_today: bool,
        need_tomorrow: bool,
    ) -> list[SlotRecord]:
        return filter_slots_for_missing_days(slots, need_today, need_tomorrow, self.timezone)

    def _write_time_based_sensors(self, *, publish_ten_minute_metrics: bool = False) -> None:
        for sensor in (
            self.timeline_sensor,
            self.status_sensor,
            self.current_price_sensor,
            self.current_market_price_sensor,
        ):
            if sensor is not None:
                sensor.async_write_if_changed()
        for metric, sensor in self.consumption_sensors.items():
            if publish_ten_minute_metrics or sensor.availability_changed or metric not in _TEN_MINUTE_METRICS:
                sensor.async_write_if_changed()

    @callback
    def write_state_entities(self) -> None:
        self._write_time_based_sensors()

    @callback
    def _schedule_next_time_update(self) -> None:
        if not self._updates_started:
            return
        if self._unsub_scheduled_update is not None:
            self._unsub_scheduled_update()
            self._unsub_scheduled_update = None

        next_update = self._next_time_update_dt()
        self._unsub_scheduled_update = self._track_update(next_update, self._handle_scheduled_time_update)

    def _next_time_update_dt(self) -> datetime:
        tz = ZoneInfo(self.timezone)
        now = datetime.now(tz)
        slot_minutes = 60 if self.billing_slot_minutes == 60 else 15
        current_slot_minute = (now.minute // slot_minutes) * slot_minutes
        current_boundary = now.replace(minute=current_slot_minute, second=0, microsecond=0)
        next_boundary = current_boundary + timedelta(minutes=slot_minutes)
        if next_boundary <= now:
            next_boundary = now + timedelta(minutes=slot_minutes)
            next_boundary = next_boundary.replace(second=0, microsecond=0)
        return next_boundary

    async def _handle_scheduled_time_update(self, _now: datetime) -> None:
        local_now = _now.astimezone(ZoneInfo(self.timezone))
        if self._should_defer_due_schedule_activation(local_now) or self._is_month_rollover_sample(local_now):
            # The midnight meter sample closes the old billing period before publishing the new one.
            self._schedule_next_time_update()
            self._schedule_next_poll_update()
            return

        await self._apply_due_scheduled_tariff_changes()
        self.latest_stats = self._compute_timeline_stats()
        if self.has_consumption_tracking:
            self.latest_consumption_metrics = self._compute_consumption_metrics()
        self._write_time_based_sensors()
        self._schedule_next_time_update()
        self._schedule_next_poll_update()

    @callback
    def _schedule_next_poll_update(self) -> None:
        if not self._updates_started:
            return
        if self._unsub_scheduled_poll is not None:
            self._unsub_scheduled_poll()
            self._unsub_scheduled_poll = None

        next_poll = self._next_poll_dt(self.latest_stats.status)
        if next_poll is None:
            return

        self._unsub_scheduled_poll = self._track_update(next_poll, self._handle_scheduled_poll, background=True)

    def _next_poll_dt(self, status: str) -> datetime | None:
        tz = ZoneInfo(self.timezone)
        now = datetime.now(tz)

        def next_minute_mark(minute_marks: tuple[int, ...], from_dt: datetime) -> datetime:
            for minute in minute_marks:
                candidate = from_dt.replace(minute=minute, second=0, microsecond=0)
                if candidate > from_dt:
                    return candidate
            return (from_dt + timedelta(hours=1)).replace(
                minute=minute_marks[0],
                second=0,
                microsecond=0,
            )

        if status in {"no_data", "tomorrow_only"}:
            return next_minute_mark((1, 31), now)

        if status in {"today_only", "today_and_tomorrow_preview", "tomorrow_not_from_provider_1"}:
            start_window = now.replace(hour=12, minute=1, second=0, microsecond=0)
            if now < start_window:
                return start_window
            end_window = now.replace(hour=23, minute=46, second=0, microsecond=0)
            if now > end_window:
                return (now + timedelta(days=1)).replace(hour=12, minute=1, second=0, microsecond=0)
            return next_minute_mark((1, 16, 31, 46), now)

        return None

    async def _handle_scheduled_poll(self, _now: datetime) -> None:
        await self.async_refresh_timeline(override_sources=None)
        self._write_time_based_sensors()
        self._schedule_next_poll_update()

    @callback
    def _schedule_next_consumption_sample(self) -> None:
        if not self._updates_started:
            return
        if self._unsub_consumption_sample is not None:
            self._unsub_consumption_sample()
            self._unsub_consumption_sample = None
        if not self.has_consumption_tracking:
            return

        tz = ZoneInfo(self.timezone)
        now = datetime.now(tz)
        next_second = 30 if now.second < 30 else 60
        next_sample = now.replace(microsecond=0)
        if next_second == 60:
            next_sample = (next_sample + timedelta(minutes=1)).replace(second=0)
        else:
            next_sample = next_sample.replace(second=30)
        if next_sample <= now:
            next_sample = now + timedelta(seconds=30)
        self._unsub_consumption_sample = self._track_update(next_sample, self._handle_consumption_sample)

    async def _handle_consumption_sample(self, _now: datetime) -> None:
        local_now = _now.astimezone(ZoneInfo(self.timezone))
        closes_month = self._is_month_rollover_sample(local_now)
        await self._async_update_consumption_metrics(sample_now=True)
        if closes_month:
            self._publish_closed_month(local_now)
        if self._should_defer_due_schedule_activation(local_now):
            await self._apply_due_scheduled_tariff_changes()
        ten_minute_bucket = local_now.replace(
            minute=local_now.minute // 10 * 10, second=0, microsecond=0
        ).isoformat()
        self._write_time_based_sensors(
            publish_ten_minute_metrics=ten_minute_bucket != self._last_ten_minute_bucket
        )
        self._last_ten_minute_bucket = ten_minute_bucket
        self._schedule_next_consumption_sample()

    def _is_month_rollover_sample(self, local_now: datetime) -> bool:
        if local_now.day != 1 or local_now.hour != 0 or local_now.minute != 0:
            return False
        previous_month = self.latest_consumption_metrics.get("month_started_at")
        return previous_month is not None and previous_month.date() < local_now.date()

    def _publish_closed_month(self, local_now: datetime) -> None:
        month_start = local_now.replace(second=0, microsecond=0)
        new_metrics = self.latest_consumption_metrics
        self.latest_consumption_metrics = self._compute_consumption_metrics(
            reference_time=month_start - timedelta(microseconds=1)
        )
        try:
            for metric in MONTHLY_TOTAL_METRICS:
                if (sensor := self.consumption_sensors.get(metric)) is not None:
                    sensor.async_write_if_changed()
        finally:
            self.latest_consumption_metrics = new_metrics

    def _has_primary_tomorrow_rows(self) -> bool:
        return has_primary_tomorrow_rows(self.store.get_slots(), self.timezone, self.billing_slot_minutes)

    def _pending_primary(self) -> bool:
        return pending_primary(self.store.get_slots(), self.timezone, self.billing_slot_minutes)

    def _create_plan_sensor(self, plan_key: str, payload: PlanPayload):
        from .sensor import PlanSensor

        return PlanSensor(self, plan_key, payload)
