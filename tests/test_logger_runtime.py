"""Verify sampling, rollback and recovery of persisted appliance programs."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components import electricity_price_suite as eps
from custom_components.electricity_price_suite import logger_runtime as logger_module

from test_setup import home_assistant
from test_silver_reliability import METER, METER_ATTRS, call, setup_entry, unload_entry


async def setup_logger(path, monkeypatch, **options):
    hass = await home_assistant(path)
    hass.states.async_set(METER, "1000", {**METER_ATTRS, "unit_of_measurement": "Wh"})
    return hass, await setup_entry(
        hass, monkeypatch, {"entry_type": "profile_logger", "name": "Washer", "energy_entity": METER},
        {"slot_minutes": 1, **options},
    )


def test_logger_samples_and_averages_different_length_runs(tmp_path, monkeypatch):
    async def scenario():
        monkeypatch.setattr(logger_module, "async_track_point_in_utc_time", Mock(return_value=Mock()))
        hass, (entry, runtime, entities) = await setup_logger(tmp_path, monkeypatch)
        clock = datetime(2026, 6, 3, 10, tzinfo=timezone.utc)
        monkeypatch.setattr(logger_module.dt_util, "utcnow", lambda: clock)
        assert (await runtime.async_start("Eco", program_display_name="Energy saving")).ok
        assert runtime.get_program_display_name("eco") == "Energy saving"
        assert len(entities) == 2
        clock += timedelta(minutes=1)
        hass.states.async_set(METER, "1020", {**METER_ATTRS, "unit_of_measurement": "Wh"})
        await runtime.async_handle_scheduled_sample()
        assert runtime.state_attributes["samples_taken"] == 1
        clock += timedelta(seconds=30)
        hass.states.async_set(METER, "1030", {**METER_ATTRS, "unit_of_measurement": "Wh"})
        assert (await runtime.async_finish("eco")).ok
        summary = runtime.get_profile_summary("eco")
        assert summary["slots_kwh"] == pytest.approx([0.02, 0.01])
        assert runtime.get_profile_export("eco", desired_slot_minutes=2)["slots_kwh"] == pytest.approx([0.03])
        assert runtime.get_profile_export("eco", desired_slot_minutes=-1) is None

        assert (await runtime.async_start("eco", program_display_name="Eco")).ok
        assert runtime.get_program_display_name("eco") == "Eco"
        hass.states.async_set(METER, "1070", {**METER_ATTRS, "unit_of_measurement": "Wh"})
        assert (await runtime.async_finish("eco")).ok
        assert runtime.get_profile_summary("eco")["slots_kwh"] == pytest.approx([0.03, 0.005])
        assert runtime.get_profile_runtime_data("eco")["slot_missing_runs"] == [0, 1]

        for _ in range(9):
            assert (await runtime.async_start("eco")).ok
            assert (await runtime.async_finish("eco")).ok
        assert runtime.get_profile_summary("eco")["slot_count"] == 1
        await eps.async_setup(hass, {})
        assert (await call(hass, "manage_profile", target=runtime.meta_entity_id, mode="get"))["programs"] == [
            {"program_key": "eco", "program_name": "Eco"},
        ]
        entities[1].async_remove = AsyncMock()
        assert (await call(hass, "manage_profile", target=runtime.meta_entity_id, mode="delete", program_key="eco"))["ok"]
        await hass.async_block_till_done()
        entities[1].async_remove.assert_awaited_once()
        assert runtime.program_keys == []
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


@pytest.mark.parametrize(("state", "attr", "reason"), [
    (None, {}, "energy_entity_invalid"),
    ("abc", {}, "energy_entity_invalid"),
    ("nan", {}, "energy_entity_invalid"),
    ("10", {"unit_of_measurement": "W"}, "energy_entity_invalid"),
    ("10", {"state_class": "measurement"}, "energy_state_class_invalid"),
    ("unavailable", {}, "energy_unavailable"),
    ("0.8", {}, "energy_counter_decreased"),
    ("5", {}, "max_delta_exceeded"),
])
def test_logger_rejects_bad_meter_readings_and_preserves_learned_profile(
    tmp_path, monkeypatch, state, attr, reason,
):
    async def scenario():
        hass, (entry, runtime, _) = await setup_logger(tmp_path, monkeypatch)
        assert (await runtime.async_start("eco")).ok
        hass.states.async_set(METER, "1.03", METER_ATTRS)
        assert (await runtime.async_finish("eco")).ok
        previous = runtime.get_profile_summary("eco")
        for sample in (False, True):
            assert (await runtime.async_start("eco")).ok
            if state is None:
                hass.states.async_remove(METER)
            else:
                hass.states.async_set(METER, state, {**METER_ATTRS, **attr})
            if sample:
                await runtime.async_handle_scheduled_sample()
            else:
                assert (await runtime.async_finish("eco")).reason == reason
            assert runtime.state == "error"
            assert runtime.state_attributes["reason"].split(":")[0] == reason
            assert runtime.get_profile_summary("eco") == previous
            assert runtime._unsub_sample is None
            hass.states.async_set(METER, "1.03", METER_ATTRS)
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


@pytest.mark.parametrize(("operation", "reason"), [
    ("sample", "sampling_delay_exceeded"), ("reload", "restart_recovery"),
    ("sample_invalid", "invalid_next_sample_at"), ("reload_invalid", "invalid_next_sample_at"),
])
def test_logger_discards_incomplete_run_when_timing_is_no_longer_valid(tmp_path, monkeypatch, operation, reason):
    async def scenario():
        hass, (entry, runtime, _) = await setup_logger(tmp_path, monkeypatch)
        now = datetime.now(timezone.utc)
        monkeypatch.setattr(logger_module.dt_util, "utcnow", lambda: now)
        assert (await runtime.async_start("eco")).ok
        if operation.endswith("_invalid"):
            runtime._data["active_run"]["next_sample_at"] = "invalid"
            await runtime._store.async_save(runtime._data)
        else:
            now += timedelta(minutes=10)
        if operation.startswith("reload"):
            await unload_entry(hass, entry, monkeypatch)
            assert await eps.async_setup_entry(hass, entry)
            runtime = entry.runtime_data
        else:
            await runtime.async_handle_scheduled_sample()
        assert runtime.state_attributes["reason"] == reason
        assert runtime.get_profile_runtime_data("eco")["run_count"] == 0
        assert runtime._unsub_sample is None
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_logger_program_filters_and_mismatches(tmp_path, monkeypatch):
    async def scenario():
        hass, (entry, runtime, _) = await setup_logger(
            tmp_path, monkeypatch, allowed_programs=["eco", "fast"], blocked_programs=["fast"],
        )
        for name, reason in [(None, "program_missing"), ("fast", "program_blocked"), ("other", "program_blocked")]:
            assert (await runtime.async_start(name)).reason == reason
        assert (await runtime.async_start("eco")).ok
        assert (await runtime.async_reset_profile("eco")).reason == "start_while_running"
        assert (await runtime.async_delete_profile("eco")).reason == "start_while_running"
        assert (await runtime.async_start("eco")).reason == "start_while_running"
        for name, reason in [(None, "program_missing"), ("fast", "program_mismatch_finish")]:
            assert (await runtime.async_start("eco")).ok
            assert (await runtime.async_finish(name)).reason == reason
        assert (await runtime.async_abort()).reason == "not_running"
        assert (await runtime.async_start("eco")).ok
        assert (await runtime.async_abort(program_key="fast")).data["reason"] == "program_mismatch"
        assert (await runtime.async_delete_profile(None)).reason == "program_missing"
        assert (await runtime.async_reset_profile(None)).reason == "program_missing"
        assert (await runtime.async_reset_profile("absent")).reason == "profile_not_found"
        assert (await runtime.async_delete_profile("absent")).reason == "profile_not_found"
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())
