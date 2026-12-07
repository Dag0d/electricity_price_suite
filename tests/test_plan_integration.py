"""Verify the planner uses the learning logger and updates data-limited plans."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components import electricity_price_suite as eps
from custom_components.electricity_price_suite import runtime as runtime_module
from custom_components.electricity_price_suite.models import SlotRecord, SourceAttempt

from test_setup import home_assistant, source
from test_silver_reliability import METER, METER_ATTRS, call, setup_entry, unload_entry


def test_planner_reoptimizes_with_estimate_then_uses_learned_profile(tmp_path, monkeypatch):
    async def scenario():
        hass = await home_assistant(tmp_path)
        provider = source()
        first = datetime.now(timezone.utc)
        first = first.replace(minute=first.minute // 15 * 15, second=0, microsecond=0)

        def slot(index, price):
            start = (first + timedelta(minutes=index * 15)).isoformat()
            return SlotRecord(start, price, price, None, provider["id"], 0, True, start)

        initial = [slot(index, 0.4) for index in range(5)]
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(
            return_value=(initial, SourceAttempt(provider["id"], "entsoe", True, len(initial), None)),
        ))
        entry, timeline, _ = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider]}, {"planner_devices": ["Laundry"]},
        )
        hass.states.async_set(METER, "1", METER_ATTRS)
        logger_entry, logger, entities = await setup_entry(
            hass, monkeypatch, {"entry_type": "profile_logger", "name": "Washer", "energy_entity": METER},
        )
        await eps.async_setup(hass, {})
        await call(hass, "manage_profile", target=logger.meta_entity_id, mode="add_estimated_runtimes", items={"eco": 30})
        args = {
            "target": timeline.timeline_entity_id, "planner_name": "Laundry", "device_name": "Washer",
            "profile_logger_entity": logger.meta_entity_id, "program_key": "eco",
            "latest_start": (first + timedelta(hours=4)).isoformat(),
        }
        plan = await call(hass, "optimize_device", **args)
        key = "laundry__washer"
        assert plan["status"] == "ok"
        assert timeline.store.get_plans()[key]["window_truncated_by_data"]
        assert timeline.store.get_plans()[key]["profile_source"] == "estimated_runtime"

        extra_rows = [slot(index, -0.15).to_dict() for index in range(5, 15)]
        await call(hass, "inject_slots", target=timeline.timeline_entity_id, slots=extra_rows)
        updated = timeline.store.get_plans()[key]
        assert updated["best_start"] > plan["best_start"]
        assert updated["best_cost"] == pytest.approx(-0.3)

        await call(hass, "manage_profile_run", target=logger.meta_entity_id, mode="start", program_key="eco")
        hass.states.async_set(METER, "1.25", METER_ATTRS)
        await call(hass, "manage_profile_run", target=logger.meta_entity_id, mode="finish", program_key="eco")
        await call(hass, "manage_plan", target=plan["plan_entity_id"], mode="reoptimize")
        updated = timeline.store.get_plans()[key]
        assert updated["profile_source"] == "profile_logger"
        assert updated["best_cost"] == pytest.approx(-0.15 * 0.25)
        assert updated["profile_meta"]["program_key"] == "eco"
        assert (
            await call(hass, "optimize_device", **{**args, "profile_logger_entity": entities[1].entity_id})
        )["status"] == "ok"

        with pytest.raises(ServiceValidationError, match="profile_logger_not_found"):
            await call(hass, "optimize_device", **{**args, "profile_logger_entity": "sensor.missing"})
        with pytest.raises(ServiceValidationError, match="profile_not_found"):
            await call(hass, "optimize_device", **{**args, "program_key": "missing"})
        await call(hass, "manage_profile", target=logger.meta_entity_id, mode="reset", program_key="eco")
        await call(hass, "manage_profile", target=logger.meta_entity_id, mode="delete_estimated_runtime", program_key="eco")
        assert (await call(hass, "manage_plan", target=plan["plan_entity_id"], mode="reoptimize"))["results"][0]["reason"] == "profile_missing_slots"
        assert (await call(hass, "optimize_device", **args))["reason"] == "profile_missing_slots"
        await call(hass, "manage_plan", target=plan["plan_entity_id"], mode="reset")
        with pytest.raises(ServiceValidationError, match="plan_status_reset"):
            await call(hass, "manage_plan", target=plan["plan_entity_id"], mode="reoptimize")

        assert (await call(hass, "manage_profile", target=logger.meta_entity_id, mode="list_estimated_runtimes"))["count"] == 0
        with pytest.raises(ServiceValidationError, match="unknown timeline"):
            await call(hass, "refresh_timeline", target=logger.meta_entity_id)
        with pytest.raises(ServiceValidationError, match="unknown plan"):
            await call(hass, "manage_plan", target=logger.meta_entity_id, mode="reset")
        await unload_entry(hass, entry, monkeypatch)
        await unload_entry(hass, logger_entry, monkeypatch)

    asyncio.run(scenario())
