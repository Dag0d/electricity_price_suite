"""Verify Recorder metadata and the month-end publishing sequence."""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.sensor import recorder as ha_statistics
from homeassistant.core import State

from custom_components.electricity_price_suite import consumption_stats, runtime as runtime_module, store as store_module, timeline_stats
from custom_components.electricity_price_suite.const import MONTHLY_TOTAL_METRICS
from custom_components.electricity_price_suite.models import SlotRecord, SourceAttempt
from custom_components.electricity_price_suite.sensor import TimelineConsumptionSensor

from test_setup import home_assistant, source
from test_silver_reliability import METER, METER_ATTRS, setup_entry, unload_entry


def test_recorder_statistics_count_negative_costs_and_monthly_resets(tmp_path, monkeypatch):
    async def scenario():
        class Clock(datetime):
            now_utc = datetime(2026, 6, 30, 21, 59, 30, tzinfo=timezone.utc)

            @classmethod
            def now(cls, tz=None):
                return cls.now_utc.astimezone(tz)

        for module in (runtime_module, store_module, timeline_stats, consumption_stats):
            monkeypatch.setattr(module, "datetime", Clock)
        monkeypatch.setattr(runtime_module, "async_track_point_in_time", Mock(return_value=Mock()))
        hass = await home_assistant(tmp_path)
        hass.config.time_zone = "Europe/Berlin"
        provider = source()
        midnight = datetime(2026, 6, 30, 22, tzinfo=timezone.utc)
        june_start = datetime(2026, 5, 31, 22, tzinfo=timezone.utc)
        hass.states.async_set(METER, "10.0", METER_ATTRS)
        slots = [
            SlotRecord(start.isoformat(), price, price, None, provider["id"], 0, True, start.isoformat())
            for start, price in ((midnight - timedelta(minutes=15), -0.5), (midnight, 0.3))
        ]
        monkeypatch.setattr(runtime_module, "fetch_from_source", AsyncMock(
            return_value=(slots, SourceAttempt(provider["id"], "entsoe", True, len(slots), None)),
        ))
        entry, runtime, entities = await setup_entry(
            hass, monkeypatch, {"source_chain": [provider], "consumption_energy_entity": METER},
            {"fixed_fee_monthly_amount": 31, "current_month_fixed_fee_mode": "full"},
        )
        measurements = [
            runtime.current_price_sensor, runtime.current_market_price_sensor,
            runtime.consumption_sensors["avg_paid_price_today"],
        ]
        totals = {key: runtime.consumption_sensors[key] for key in MONTHLY_TOTAL_METRICS}
        selected = [*measurements, *totals.values()]
        assert {entity.entity_id for entity in entities if entity.state_class} == {
            entity.entity_id for entity in selected
        }
        assert all(entity.state_class == "measurement" and entity.last_reset is None for entity in measurements)
        assert all(entity.state_class == "total" and entity.last_reset == june_start for entity in totals.values())

        histories = {entity.entity_id: [] for entity in selected}

        def capture(entity):
            return State(
                entity.entity_id,
                str(entity.native_value),
                {
                    **(entity.capability_attributes or {}),
                    **(entity.state_attributes or {}),
                    "device_class": entity.device_class,
                    "unit_of_measurement": entity.native_unit_of_measurement,
                },
                last_changed=Clock.now_utc,
            )

        for entity in selected:
            entity.hass = hass
            await entity.async_added_to_hass()
            entity.async_write_ha_state = lambda entity=entity: histories[entity.entity_id].append(capture(entity))

        start = (midnight - timedelta(hours=1)).isoformat()
        runtime.store.add_consumption_slot(
            start_time=start, end_time=(midnight - timedelta(minutes=45)).isoformat(),
            consumption_kwh=1, price_per_kwh=0.2, energy_cost=0.2,
        )
        await runtime._handle_consumption_sample(Clock.now_utc)
        assert totals["cost_month"].native_value == 0.2
        assert measurements[2].native_value == 0.2

        Clock.now_utc = midnight
        hass.states.async_set(METER, "10.2", METER_ATTRS)
        await runtime._handle_scheduled_time_update(midnight)
        assert totals["cost_month"].last_reset == june_start
        await runtime._handle_consumption_sample(midnight)
        expected = {
            "consumption_month_kwh": [1.0, 1.2, 0.0],
            "cost_month": [0.2, 0.1, 0.0],
            "cost_month_incl_basic_fee": [31.2, 31.1, 31.0],
        }
        for key, entity in totals.items():
            states = histories[entity.entity_id]
            assert [float(state.state) for state in states] == pytest.approx(expected[key])
            assert [datetime.fromisoformat(state.attributes["last_reset"]) for state in states] == [
                june_start, june_start, midnight,
            ]

        for entity in selected:
            state = capture(entity)
            hass.states.async_set(entity.entity_id, state.state, state.attributes)
        monkeypatch.setattr(ha_statistics, "get_instance", lambda _: SimpleNamespace(entity_filter=None))
        monkeypatch.setattr(ha_statistics.statistics, "get_metadata_with_session", lambda *_, **__: {})
        monkeypatch.setattr(ha_statistics.statistics, "get_latest_short_term_statistics_with_session", lambda *_, **__: {})
        monkeypatch.setattr(
            ha_statistics.history, "get_full_significant_states_with_session",
            lambda *_, entity_ids, **__: {entity_id: histories[entity_id] for entity_id in entity_ids if entity_id in histories},
        )
        compiled = await hass.async_add_executor_job(
            ha_statistics.compile_statistics,
            hass, None, midnight - timedelta(minutes=5), midnight + timedelta(minutes=5), {},
        )
        by_entity = {row["meta"]["statistic_id"]: row for row in compiled.platform_stats if row["meta"]["statistic_id"] in histories}
        assert by_entity[totals["consumption_month_kwh"].entity_id]["stat"]["sum"] == pytest.approx(0.2)
        assert by_entity[totals["cost_month"].entity_id]["stat"]["sum"] == pytest.approx(-0.1)
        assert by_entity[totals["cost_month_incl_basic_fee"].entity_id]["stat"]["sum"] == pytest.approx(30.9)
        for entity in measurements:
            assert not by_entity[entity.entity_id]["meta"]["has_sum"]
            assert "mean" in by_entity[entity.entity_id]["stat"]
        await unload_entry(hass, entry, monkeypatch)

    asyncio.run(scenario())


def test_identical_monthly_values_publish_the_new_reset_once():
    june = datetime(2026, 6, 1, tzinfo=timezone.utc)
    july = datetime(2026, 7, 1, tzinfo=timezone.utc)
    runtime = SimpleNamespace(
        entry=SimpleNamespace(entry_id="test"),
        currency="EUR",
        consumption_entity_id=lambda key: f"sensor.test_{key}",
        latest_consumption_metrics={"month_started_at": june, "cost_month_incl_basic_fee": 31.0},
        meter_available=True,
        price_data_available=True,
    )
    entity = TimelineConsumptionSensor(runtime, "cost_month_incl_basic_fee", "cost_month_incl_basic_fee", "money")
    entity.hass = object()
    entity.async_write_ha_state = Mock()
    entity.async_write_if_changed()
    entity.async_write_if_changed()
    entity.async_write_ha_state.assert_called_once()

    runtime.latest_consumption_metrics["month_started_at"] = july
    entity.async_write_if_changed()
    entity.async_write_if_changed()
    assert entity.native_value == 31.0
    assert entity.state_attributes == {"last_reset": july.isoformat()}
    assert entity.async_write_ha_state.call_count == 2
