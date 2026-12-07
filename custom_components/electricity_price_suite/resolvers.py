"""Entity target resolution helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, ENTRY_TYPE_PROFILE_LOGGER, ENTRY_TYPE_TIMELINE

if TYPE_CHECKING:
    from .logger_runtime import ProfileLoggerRuntime
    from .runtime import TimelineRuntime


RuntimeMap = dict[str, Any]


@callback
def loaded_runtimes(hass: HomeAssistant) -> RuntimeMap:
    """Return the active entries that can handle actions and profile lookups."""
    return {
        entry.entry_id: entry.runtime_data
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    }


def resolve_timeline_runtime(runtimes: RuntimeMap, target_entity_id: str) -> TimelineRuntime | None:
    """Resolve one timeline runtime from a timeline entity id."""

    for runtime in runtimes.values():
        if runtime.entry.data.get("entry_type", ENTRY_TYPE_TIMELINE) != ENTRY_TYPE_TIMELINE:
            continue
        if target_entity_id == runtime.timeline_entity_id:
            return runtime
    return None


def resolve_plan_target(runtimes: RuntimeMap, target_entity_id: str) -> tuple[TimelineRuntime, str] | None:
    """Resolve one plan target to its owning runtime and plan key."""

    for runtime in runtimes.values():
        if runtime.entry.data.get("entry_type", ENTRY_TYPE_TIMELINE) != ENTRY_TYPE_TIMELINE:
            continue
        for plan_key, payload in runtime.store.get_plans().items():
            planner_slug = str(payload.get("planner_slug", ""))
            device_slug = str(payload.get("device_slug", ""))
            if planner_slug and device_slug and runtime.plan_entity_id(planner_slug, device_slug) == target_entity_id:
                return runtime, plan_key
    return None


def resolve_logger_runtime(
    runtimes: RuntimeMap,
    target_entity_id: str,
) -> tuple[ProfileLoggerRuntime | None, str | None]:
    """Resolve a logger runtime from meta or program profile entities."""

    for runtime in runtimes.values():
        if runtime.entry.data.get("entry_type") != ENTRY_TYPE_PROFILE_LOGGER:
            continue
        if target_entity_id == runtime.meta_entity_id:
            return runtime, None
        for program_key in runtime.program_keys:
            if runtime.profile_entity_id(program_key) == target_entity_id:
                return runtime, program_key
    return None, None
