"""The electricity_price_suite integration."""

from __future__ import annotations

from functools import wraps
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed, ConfigEntryError, ConfigEntryNotReady, HomeAssistantError, ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv

from .const import (
    ABORT_REASON_MANUAL,
    ALLOWED_ABORT_REASONS,
    ATTR_SLOTS,
    CONF_ENTRY_TYPE,
    DEFAULT_MAX_EXTRA_COST_PERCENT,
    DEFAULT_PREFER_EARLIEST,
    DOMAIN,
    ENTRY_TYPE_PROFILE_LOGGER,
    ENTRY_TYPE_TIMELINE,
    PLATFORMS,
    SERVICE_CLEANUP_TIMELINE_STORAGE,
    SERVICE_INJECT_SLOTS,
    SERVICE_SCHEDULE_TARIFF_CHANGE,
    SERVICE_MANAGE_PROFILE,
    SERVICE_MANAGE_PLAN,
    SERVICE_MANAGE_PROFILE_RUN,
    SERVICE_OPTIMIZE_DEVICE,
    SERVICE_REFRESH_TIMELINE,
)
from .logger_runtime import ProfileLoggerRuntime
from .resolvers import loaded_runtimes, resolve_logger_runtime, resolve_plan_target, resolve_timeline_runtime
from .runtime import TimelineRuntime
from .validation import validate_energy_entity

EPSConfigEntry = ConfigEntry[TimelineRuntime | ProfileLoggerRuntime]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

REFRESH_SCHEMA = vol.Schema({
    **cv.TARGET_SERVICE_FIELDS,
    vol.Optional("sources"): [dict],
    vol.Optional("source_ids"): [cv.string],
    vol.Optional("overwrite", default=False): cv.boolean,
    vol.Optional("force_fetch", default=False): cv.boolean,
})


CLEANUP_TIMELINE_STORAGE_SCHEMA = vol.Schema({
    **cv.TARGET_SERVICE_FIELDS,
    vol.Optional("planner_name"): cv.string,
    vol.Optional("preserve_plans", default=True): cv.boolean,
    vol.Optional("clear_sources", default=True): cv.boolean,
    vol.Optional("clear_slots", default=True): cv.boolean,
    vol.Optional("clear_consumption", default=True): cv.boolean,
    vol.Optional("preserve_last_snapshot", default=False): cv.boolean,
    vol.Optional("dry_run", default=False): cv.boolean,
})
SCHEDULE_TARIFF_CHANGE_SCHEMA = vol.Schema({
    **cv.TARGET_SERVICE_FIELDS,
    vol.Required("mode"): vol.In(["manual", "derive_absolute_from_final_prices", "delete"]),
    vol.Required("effective_from"): cv.string,
    vol.Optional("energy_surcharge_percent"): vol.Coerce(float),
    vol.Optional("energy_tax_percent"): vol.Coerce(float),
    vol.Optional("energy_surcharge_absolute"): vol.Coerce(float),
    vol.Optional("fixed_fee_monthly_amount"): vol.Coerce(float),
    vol.Optional("fixed_fee_daily_amount"): vol.Coerce(float),
    vol.Optional("fixed_fee_tax_percent"): vol.Coerce(float),
    vol.Optional("fixed_fee_values_include_tax"): cv.boolean,
    vol.Optional("current_month_fixed_fee_mode"): vol.In(["prorated", "full"]),
    vol.Optional("billing_slot_minutes"): vol.Coerce(int),
    vol.Optional("final_price_lines"): cv.string,
    vol.Optional("sequence_start"): cv.string,
})
INJECT_SCHEMA = vol.Schema({**cv.TARGET_SERVICE_FIELDS, vol.Required(ATTR_SLOTS): [dict], vol.Optional("source_name", default="manual_inject"): cv.string, vol.Optional("source_priority", default=9999): vol.Coerce(int), vol.Optional("is_primary", default=False): cv.boolean, vol.Optional("overwrite", default=False): cv.boolean})
OPTIMIZE_SCHEMA = vol.Schema({
    **cv.TARGET_SERVICE_FIELDS,
    vol.Required("planner_name"): cv.string,
    vol.Required("device_name"): cv.string,
    vol.Optional("duration_minutes"): vol.Coerce(float),
    vol.Optional("energy_profile"): [vol.Coerce(float)],
    vol.Optional("profile_slot_minutes"): vol.Coerce(int),
    vol.Optional("billing_slot_minutes"): vol.Coerce(int),
    vol.Optional("profile_logger_entity"): cv.entity_id,
    vol.Optional("program_key"): cv.string,
    vol.Optional("program_display_name"): cv.string,
    vol.Optional("align_start_to_billing_slot", default=False): cv.boolean,
    vol.Optional("max_extra_cost_percent", default=DEFAULT_MAX_EXTRA_COST_PERCENT): vol.All(vol.Coerce(float), vol.Range(min=0)),
    vol.Optional("prefer_earliest", default=DEFAULT_PREFER_EARLIEST): cv.boolean,
    vol.Optional("start_mode", default="now"): vol.In(["now", "in"]),
    vol.Optional("start_in_minutes", default=0.0): vol.Coerce(float),
    vol.Optional("deadline_mode", default="none"): vol.In(["none", "start_within", "finish_within"]),
    vol.Optional("deadline_minutes"): vol.Coerce(float),
    vol.Optional("latest_start"): cv.string,
    vol.Optional("latest_finish"): cv.string,
})
MANAGE_PLAN_SCHEMA = vol.Schema({**cv.TARGET_SERVICE_FIELDS, vol.Required("mode"): vol.In(["reset", "delete", "reoptimize"])})
LOGGER_MANAGE_RUN_SCHEMA = vol.Schema({
    **cv.TARGET_SERVICE_FIELDS,
    vol.Required("mode"): vol.In(["start", "finish", "abort"]),
    vol.Optional("reason", default=ABORT_REASON_MANUAL): vol.In(ALLOWED_ABORT_REASONS),
    vol.Optional("program_key"): cv.string,
    vol.Optional("program_display_name"): cv.string,
})
LOGGER_MANAGE_PROFILE_SCHEMA = vol.Schema({
    **cv.TARGET_SERVICE_FIELDS,
    vol.Required("mode"): vol.In([
        "get",
        "reset",
        "delete",
        "add_estimated_runtimes",
        "list_estimated_runtimes",
        "delete_estimated_runtime",
        "clear_estimated_runtimes",
    ]),
    vol.Optional("items"): dict,
    vol.Optional("program_key"): cv.string,
    vol.Optional("desired_slot_minutes"): vol.All(vol.Coerce(int), vol.Range(min=1)),
    vol.Optional("debug", default=False): cv.boolean,
})


def _action_handler(handler):
    @wraps(handler)
    async def handle(call: ServiceCall) -> dict[str, Any]:
        try:
            return await handler(call)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        except OSError as err:
            raise HomeAssistantError("EPS could not read or write its local storage") from err

    return handle


def _validate_profile_response(response: dict[str, Any]) -> dict[str, Any]:
    if response["ok"]:
        return response
    reason = response["reason"]
    if reason in {
        "energy_unavailable", "energy_entity_invalid", "energy_state_class_invalid",
        "energy_counter_decreased", "max_delta_exceeded", "sampling_delay_exceeded",
    }:
        raise HomeAssistantError(reason)
    raise ServiceValidationError(reason)


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    @callback
    def _write_timeline_entities(runtime: TimelineRuntime) -> None:
        runtime.write_state_entities()

    def _get_single_target_entity(call: ServiceCall, error_message: str) -> str:
        raw = call.data.get("entity_id")
        if raw is None:
            raise ServiceValidationError(error_message)
        entity_ids = [raw] if isinstance(raw, str) else list(raw)
        if len(entity_ids) != 1:
            raise ServiceValidationError(error_message)
        return entity_ids[0]

    def _get_target_entities(call: ServiceCall, error_message: str) -> list[str]:
        raw = call.data.get("entity_id")
        if raw is None:
            raise ServiceValidationError(error_message)
        entity_ids = [raw] if isinstance(raw, str) else list(raw)
        if not entity_ids:
            raise ServiceValidationError(error_message)
        return entity_ids

    def _resolve_timeline(call: ServiceCall) -> TimelineRuntime:
        entity_id = _get_single_target_entity(call, "exactly one timeline target entity is required")
        runtime = resolve_timeline_runtime(loaded_runtimes(hass), entity_id)
        if runtime is None:
            raise ServiceValidationError(f"unknown timeline target: {entity_id}")
        return runtime

    def _resolve_logger(call: ServiceCall) -> tuple[ProfileLoggerRuntime, str | None]:
        entity_id = _get_single_target_entity(call, "exactly one logger target entity is required")
        runtime, implicit_program_key = resolve_logger_runtime(loaded_runtimes(hass), entity_id)
        if runtime is None:
            raise ServiceValidationError(f"unknown logger target: {entity_id}")
        return runtime, implicit_program_key

    async def handle_refresh(call: ServiceCall) -> dict[str, Any]:
        runtime = _resolve_timeline(call)
        override_sources = call.data.get("sources")
        source_ids = call.data.get("source_ids")
        if override_sources and source_ids:
            raise ServiceValidationError("sources and source_ids cannot be used together")
        response = await runtime.async_refresh_timeline(
            override_sources=override_sources if override_sources is not None else source_ids,
            overwrite=call.data["overwrite"],
            force_fetch=call.data["force_fetch"],
        )
        _write_timeline_entities(runtime)
        if response.get("reason") in {"unknown_source_ids", "no_sources_configured"}:
            raise ServiceValidationError(response["reason"])
        if response["status"] == "no_data" or not runtime.price_data_available:
            raise HomeAssistantError("No price data could be retrieved from the configured providers")
        return response

    async def handle_inject(call: ServiceCall) -> dict[str, Any]:
        runtime = _resolve_timeline(call)
        response = await runtime.async_inject_slots(
            slots_payload=call.data[ATTR_SLOTS],
            source_name=call.data["source_name"],
            source_priority=call.data["source_priority"],
            is_primary=call.data["is_primary"],
            overwrite=call.data["overwrite"],
        )
        _write_timeline_entities(runtime)
        return response

    async def handle_cleanup_timeline_storage(call: ServiceCall) -> dict[str, Any]:
        runtime = _resolve_timeline(call)
        response = await runtime.async_cleanup_timeline_storage(
            planner_name=call.data.get("planner_name"),
            preserve_plans=bool(call.data["preserve_plans"]),
            clear_sources=bool(call.data["clear_sources"]),
            clear_slots=bool(call.data["clear_slots"]),
            clear_consumption=bool(call.data["clear_consumption"]),
            preserve_last_snapshot=bool(call.data["preserve_last_snapshot"]),
            dry_run=bool(call.data["dry_run"]),
        )
        _write_timeline_entities(runtime)
        return response

    async def handle_schedule_tariff_change(call: ServiceCall) -> dict[str, Any]:
        runtime = _resolve_timeline(call)
        response = await runtime.async_schedule_tariff_change(
            mode=call.data["mode"],
            effective_from=call.data["effective_from"],
            energy_surcharge_percent=call.data.get("energy_surcharge_percent"),
            energy_tax_percent=call.data.get("energy_tax_percent"),
            fixed_fee_monthly_amount=call.data.get("fixed_fee_monthly_amount"),
            fixed_fee_daily_amount=call.data.get("fixed_fee_daily_amount"),
            fixed_fee_tax_percent=call.data.get("fixed_fee_tax_percent"),
            fixed_fee_values_include_tax=call.data.get("fixed_fee_values_include_tax"),
            current_month_fixed_fee_mode=call.data.get("current_month_fixed_fee_mode"),
            billing_slot_minutes=call.data.get("billing_slot_minutes"),
            energy_surcharge_absolute=call.data.get("energy_surcharge_absolute"),
            final_price_lines=call.data.get("final_price_lines"),
            sequence_start=call.data.get("sequence_start"),
        )
        _write_timeline_entities(runtime)
        return response

    async def handle_optimize(call: ServiceCall) -> dict[str, Any]:
        runtime = _resolve_timeline(call)
        profile_logger_entity = call.data.get("profile_logger_entity")
        program_key = call.data.get("program_key")
        if profile_logger_entity and not program_key:
            raise ServiceValidationError("program_key is required when profile_logger_entity is set")
        if not profile_logger_entity and call.data.get("duration_minutes") is None and not call.data.get("energy_profile"):
            raise ServiceValidationError("either duration_minutes/energy_profile or profile_logger_entity + program_key is required")
        response = await runtime.async_optimize_device(
            planner_name=call.data["planner_name"],
            device_name=call.data["device_name"],
            duration_minutes=call.data.get("duration_minutes"),
            energy_profile=call.data.get("energy_profile"),
            profile_slot_minutes=call.data.get("profile_slot_minutes"),
            billing_slot_minutes=call.data.get("billing_slot_minutes"),
            profile_logger_entity=profile_logger_entity,
            program_key=program_key,
            program_display_name=call.data.get("program_display_name"),
            align_start_to_billing_slot=call.data["align_start_to_billing_slot"],
            max_extra_cost_percent=call.data["max_extra_cost_percent"],
            prefer_earliest=call.data["prefer_earliest"],
            start_mode=call.data["start_mode"],
            start_in_minutes=call.data["start_in_minutes"],
            deadline_mode=call.data["deadline_mode"],
            deadline_minutes=call.data.get("deadline_minutes"),
            latest_start=call.data.get("latest_start"),
            latest_finish=call.data.get("latest_finish"),
        )
        return response

    async def handle_manage_plan(call: ServiceCall) -> dict[str, Any]:
        mode = call.data["mode"]
        target_entities = _get_target_entities(call, "target with one or more plan entities is required")
        runtimes = loaded_runtimes(hass)
        resolved_targets = []
        for entity_id in target_entities:
            resolved = resolve_plan_target(runtimes, entity_id)
            if resolved is None:
                raise ServiceValidationError(f"unknown plan target: {entity_id}")
            resolved_targets.append(resolved)
        managed: list[dict[str, Any]] = []
        for runtime, plan_key in resolved_targets:
            if mode == "reoptimize":
                managed.append(await runtime.async_reoptimize_plan(plan_key=plan_key))
            else:
                managed.append(
                    await runtime.async_manage_plan(
                        plan_key=plan_key,
                        reset=(mode == "reset"),
                        delete=(mode == "delete"),
                    )
                )
            if managed[-1]["status"] in {"not_found", "not_reoptimized"}:
                raise ServiceValidationError(managed[-1]["reason"])
        return {"results": managed}

    async def handle_manage_profile_run(call: ServiceCall) -> dict[str, Any]:
        runtime, implicit_program_key = _resolve_logger(call)
        mode = call.data["mode"]
        program_key = call.data.get("program_key") or implicit_program_key
        if mode == "start":
            result = await runtime.async_start(
                program_key,
                program_display_name=call.data.get("program_display_name"),
            )
        elif mode == "finish":
            result = await runtime.async_finish(program_key)
        elif mode == "abort":
            result = await runtime.async_abort(call.data.get("reason", ABORT_REASON_MANUAL), program_key)
        else:
            raise ServiceValidationError(f"unsupported profile run mode: {mode}")
        return _validate_profile_response(result.as_dict())

    async def handle_manage_profile(call: ServiceCall) -> dict[str, Any]:
        runtime, implicit_program_key = _resolve_logger(call)
        mode = call.data["mode"]
        program_key = call.data.get("program_key") or implicit_program_key
        if mode == "get":
            if program_key is None:
                return {"ok": True, "programs": runtime.get_program_list()}
            return _validate_profile_response(runtime.get_profile_service_response(
                program_key,
                desired_slot_minutes=call.data.get("desired_slot_minutes"),
                debug=bool(call.data.get("debug", False)),
            ))
        if mode == "reset":
            result = await runtime.async_reset_profile(program_key)
            return _validate_profile_response(result.as_dict())
        if mode == "delete":
            result = await runtime.async_delete_profile(program_key)
            return _validate_profile_response(result.as_dict())
        if mode == "add_estimated_runtimes":
            if not call.data.get("items"):
                raise ServiceValidationError("items is required for mode=add_estimated_runtimes")
            return _validate_profile_response(await runtime.async_manage_estimated_runtime(mode="add", items=call.data["items"]))
        if mode == "list_estimated_runtimes":
            return _validate_profile_response(await runtime.async_manage_estimated_runtime(mode="list", program_key=program_key))
        if mode == "delete_estimated_runtime":
            if not program_key:
                raise ServiceValidationError("program_key is required for mode=delete_estimated_runtime")
            return _validate_profile_response(await runtime.async_manage_estimated_runtime(mode="delete", program_key=program_key))
        if mode == "clear_estimated_runtimes":
            return await runtime.async_manage_estimated_runtime(mode="clear")
        raise ServiceValidationError(f"unsupported profile mode: {mode}")

    service_defs = [
        (SERVICE_REFRESH_TIMELINE, handle_refresh, REFRESH_SCHEMA),
        (SERVICE_CLEANUP_TIMELINE_STORAGE, handle_cleanup_timeline_storage, CLEANUP_TIMELINE_STORAGE_SCHEMA),
        (SERVICE_SCHEDULE_TARIFF_CHANGE, handle_schedule_tariff_change, SCHEDULE_TARIFF_CHANGE_SCHEMA),
        (SERVICE_INJECT_SLOTS, handle_inject, INJECT_SCHEMA),
        (SERVICE_OPTIMIZE_DEVICE, handle_optimize, OPTIMIZE_SCHEMA),
        (SERVICE_MANAGE_PLAN, handle_manage_plan, MANAGE_PLAN_SCHEMA),
        (SERVICE_MANAGE_PROFILE_RUN, handle_manage_profile_run, LOGGER_MANAGE_RUN_SCHEMA),
        (SERVICE_MANAGE_PROFILE, handle_manage_profile, LOGGER_MANAGE_PROFILE_SCHEMA),
    ]
    for name, func, schema in service_defs:
        hass.services.async_register(DOMAIN, name, _action_handler(func), schema=schema, supports_response=SupportsResponse.OPTIONAL)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: EPSConfigEntry) -> bool:
    runtime = (
        ProfileLoggerRuntime(hass, entry)
        if entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_TIMELINE) == ENTRY_TYPE_PROFILE_LOGGER
        else TimelineRuntime(hass, entry)
    )
    try:
        if isinstance(runtime, ProfileLoggerRuntime):
            error = validate_energy_entity(hass, runtime.energy_entity)
            if error in {"invalid_energy_entity", "non_numeric_energy_state"}:
                raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="meter_not_ready")
            if error is not None:
                raise ConfigEntryError(translation_domain=DOMAIN, translation_key="invalid_meter")
        await runtime.async_initialize()
        refresh_on_start = False
        if isinstance(runtime, TimelineRuntime):
            refresh_on_start = await _async_check_timeline_setup(runtime)
        entry.runtime_data = runtime
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        if isinstance(runtime, TimelineRuntime):
            await runtime.async_cleanup_orphan_planner_devices()
            runtime.start_updates(refresh_on_start=refresh_on_start)
    except BaseException:
        await runtime.async_shutdown()
        raise
    return True


async def _async_check_timeline_setup(runtime: TimelineRuntime) -> bool:
    """Verify today's data and return whether the network refresh can wait until start."""
    if runtime.latest_stats.current_price is not None:
        return True
    result = await runtime.async_refresh_timeline(override_sources=None)
    if runtime.latest_stats.current_price is not None:
        return False
    if result.get("reason") == "no_sources_configured":
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key="no_sources_configured")
    reasons = {attempt["reason"] for attempt in result["attempt_log"]}
    permanent = {
        "invalid_auth", "invalid_tibber_home", "no_tibber_homes", "missing_market_area",
        "unsupported_market_area", "unsupported_duration", "unsupported_source_type",
    }
    if reasons and reasons <= permanent:
        if "invalid_auth" in reasons:
            raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="provider_invalid_auth")
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key="provider_configuration_error")
    raise ConfigEntryNotReady(translation_domain=DOMAIN, translation_key="provider_not_ready")


async def async_unload_entry(hass: HomeAssistant, entry: EPSConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_shutdown()
    return True
