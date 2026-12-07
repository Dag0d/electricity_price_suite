"""Exercise the setup and options forms with the Home Assistant flow classes."""

import asyncio
from types import MappingProxyType
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import AbortFlow, FlowResultType

from custom_components.electricity_price_suite import config_flow as flows
from custom_components.electricity_price_suite.const import DOMAIN
from custom_components.electricity_price_suite.models import SourceAttempt

METER = "sensor.energy"
METER_ATTRIBUTES = {"unit_of_measurement": "kWh", "state_class": "total_increasing"}
CORE = {"billing_slot_minutes": "15", "cache_retention_days": 7, "round_decimals": 4}
PRICING = {"energy_surcharge_percent": 2.0, "energy_surcharge_absolute": 0.1, "energy_tax_percent": 19.0}
LOGGER = {"name": "Washer", "energy_entity": METER, "slot_minutes": 1,
          "max_power_kw": 4.0, "auto_create_programs": True}


def run(test):
    asyncio.run(test())


def entry_from(result):
    return ConfigEntry(
        data=result["data"], options=result["options"], domain=DOMAIN,
        title=result["title"], unique_id=result["context"]["unique_id"],
        source="user", version=1, minor_version=1,
        discovery_keys=MappingProxyType({}), subentries_data=None,
    )


class Wizard:
    def __init__(self, path, monkeypatch):
        self.hass = HomeAssistant(str(path))
        self.hass.config_entries = ConfigEntries(self.hass, {})
        self.hass.states.async_set(METER, "10", METER_ATTRIBUTES)
        self.reload = Mock()
        monkeypatch.setattr(self.hass.config_entries, "async_schedule_reload", self.reload)
        self.reasons = []
        self.fetch = AsyncMock(side_effect=self.provider_response)
        monkeypatch.setattr(flows, "fetch_from_source", self.fetch)

    async def provider_response(self, hass, source):
        reason = self.reasons.pop(0) if self.reasons else None
        return [], SourceAttempt(source["id"], source["type"], reason is None, 1, reason)

    def setup(self):
        return self.bind(flows.ElectricityPriceSuiteConfigFlow())

    def options(self, entry):
        self.hass.config_entries._entries[entry.entry_id] = entry
        return self.bind(flows.ElectricityPriceSuiteConfigFlow.async_get_options_flow(entry))

    def bind(self, flow):
        flow.hass = self.hass
        flow.handler = DOMAIN
        flow.flow_id = "eps-test"
        flow.context = {"source": "user"}
        return flow


def form(result, step, errors=None):
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == step
    assert result["errors"] == (errors or {})


def test_reauth_updates_only_the_selected_provider(tmp_path, monkeypatch):
    async def scenario():
        wizard = Wizard(tmp_path, monkeypatch)
        provider_chain = [
            {"id": "primary", "type": "tibber", "home_index": 1, "token": "first"},
            {"id": "backup", "type": "entsoe", "market_area": "DE-LU", "token": "second"},
            {"id": "public", "type": "smard"},
        ]
        entry = entry_from({
            "title": "Home", "context": {"unique_id": "timeline_home"}, "data": {},
            "options": {"billing_slot_minutes": 60, "source_chain": provider_chain},
        })
        wizard.hass.config_entries._entries[entry.entry_id] = entry
        flow = wizard.setup()
        flow.context = {"source": "reauth", "entry_id": entry.entry_id, "provider_id": "backup"}
        first_form = await flow.async_step_reauth(entry.data)
        form(first_form, "reauth_confirm")
        assert first_form["data_schema"]({"token": "new"})["provider"] == "1"
        form(await flow.async_step_reauth_confirm({"provider": "1", "token": " "}),
             "reauth_confirm", {"token": "required"})
        for reason, error in [
            ("invalid_auth", "invalid_auth"), ("invalid_tibber_home", "invalid_tibber_home"),
            ("no_slots", "no_prices"), ("cannot_connect", "cannot_connect"),
        ]:
            wizard.reasons.append(reason)
            form(await flow.async_step_reauth_confirm({"provider": "1", "token": "wrong"}),
                 "reauth_confirm", {"base": error})
            assert dict(entry.options)["source_chain"][1]["token"] == "second"
        result = await flow.async_step_reauth_confirm({"provider": "1", "token": " new "})
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reauth_successful"
        assert entry.data["source_chain"] == [provider_chain[0], {**provider_chain[1], "token": "new"}, provider_chain[2]]
        assert entry.options == {"billing_slot_minutes": 60}
        assert entry.unique_id == "timeline_home"
        assert wizard.fetch.call_args.args[1]["duration_minutes"] == 60
        wizard.reload.assert_called_once_with(entry.entry_id)

        wizard.hass.config_entries.async_update_entry(entry, data={"source_chain": [provider_chain[2]]})
        result = await flow.async_step_reauth(entry.data)
        assert result["reason"] == "no_token_provider"
    run(scenario)


async def start_timeline(flow, count="1"):
    form(await flow.async_step_user(), "user")
    form(await flow.async_step_user({"entry_type": "timeline"}), "timeline_core")
    form(await flow.async_step_timeline_core({**CORE, "timeline_name": " "}),
         "timeline_core", {"timeline_name": "required"})
    form(await flow.async_step_timeline_core({**CORE, "timeline_name": "Home"}), "provider_count")
    form(await flow.async_step_provider_count({"provider_count": count}), "provider_type")


async def finish_timeline(flow, *, consumption=False):
    form(await flow.async_step_timeline_energy_pricing(PRICING), "timeline_consumption")
    result = await flow.async_step_timeline_consumption({"enable_consumption_tracking": consumption})
    if consumption:
        form(result, "timeline_consumption_details")
        for entity, error in (("", "required"), ("sensor.missing", "invalid_energy_entity")):
            form(await flow.async_step_timeline_consumption_details({"consumption_energy_entity": entity}),
                 "timeline_consumption_details", {"consumption_energy_entity": error})
        result = await flow.async_step_timeline_consumption_details({"consumption_energy_entity": METER})
    form(result, "timeline_planner")
    return await flow.async_step_timeline_planner({"planner_devices": [" Washer ", "washer", "", "!"]})


def test_timeline_setup_recovers_and_saves_provider_chain(tmp_path, monkeypatch):
    async def scenario():
        wizard = Wizard(tmp_path, monkeypatch)
        flow = wizard.setup()
        await start_timeline(flow, "4")
        form(await flow.async_step_provider_type({"provider_type": "tibber"}), "provider_tibber")
        form(await flow.async_step_provider_tibber({"token": " "}), "provider_tibber", {"token": "required"})
        form(await flow.async_step_provider_tibber({"token": "old", "multiple_homes": 1}), "provider_tibber_home")
        wizard.reasons.extend(["invalid_auth", "invalid_tibber_home"])
        form(await flow.async_step_provider_tibber_home({"home_index": 1}), "provider_tibber", {"base": "invalid_auth"})
        form(await flow.async_step_provider_tibber({"token": "new", "multiple_homes": True,
                    "use_tibber_provider_final_price": "off"}), "provider_tibber_home")
        form(await flow.async_step_provider_tibber_home({"home_index": 9}), "provider_tibber_home", {"base": "invalid_tibber_home"})
        form(await flow.async_step_provider_tibber_home({"home_index": 1}), "provider_type")
        for provider, error, expected in (("smard", "cannot_connect", "cannot_connect"),
                                          ("energy_charts", "no_slots", "no_prices"),
                                          ("entsoe", "invalid_auth", "invalid_auth")):
            step = f"provider_{provider}"
            form(await flow.async_step_provider_type({"provider_type": provider}), step)
            method = getattr(flow, f"async_step_{step}")
            config = {"market_area": "DE-LU"}
            if provider == "entsoe":
                form(await method({**config, "token": ""}), step, {"token": "required"})
                config["token"] = "test-token"
            wizard.reasons.append(error)
            form(await method(config), step, {"base": expected})
            form(await method(config), "timeline_energy_pricing" if provider == "entsoe" else "provider_type")
        result = await finish_timeline(flow, consumption=True)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["context"]["unique_id"] == "timeline_home"
        assert result["data"]["consumption_energy_entity"] == METER
        assert [p["type"] for p in result["data"]["source_chain"]] == ["tibber", "smard", "energy_charts", "entsoe"]
        assert result["options"]["use_tibber_provider_final_price"] is False
        assert result["options"]["planner_devices"] == ["Washer"]
        first = entry_from(result)
        wizard.hass.config_entries._entries[first.entry_id] = first
        with pytest.raises(AbortFlow, match="already_configured"):
            await wizard.setup().async_step_timeline_core({**CORE, "timeline_name": "home"})
    run(scenario)


def test_timeline_options_preserve_identity_and_reload(tmp_path, monkeypatch):
    async def scenario():
        wizard = Wizard(tmp_path, monkeypatch)
        flow = wizard.setup()
        await start_timeline(flow)
        form(await flow.async_step_provider_type({"provider_type": "tibber"}), "provider_tibber")
        wizard.reasons.append("invalid_auth")
        form(await flow.async_step_provider_tibber({"token": "old"}), "provider_tibber", {"base": "invalid_auth"})
        form(await flow.async_step_provider_tibber({"token": "ok"}), "timeline_energy_pricing")
        entry = entry_from(await finish_timeline(flow))
        wizard.hass.config_entries._entries[entry.entry_id] = entry
        wizard.hass.config_entries.async_update_entry(
            entry, data={**entry.data, **entry.options}, options={}
        )
        options = wizard.options(entry)
        form(await options.async_step_init(), "timeline_core")
        form(await options.async_step_timeline_core({**CORE, "billing_slot_minutes": "60"}), "provider_count")
        form(await options.async_step_provider_count({"provider_count": "1"}), "provider_type")
        form(await options.async_step_provider_type({"provider_type": "entsoe"}), "provider_entsoe")
        form(await options.async_step_provider_entsoe({"market_area": "DE-LU", "token": "new"}), "timeline_energy_pricing")
        await finish_timeline(options)
        assert entry.unique_id == "timeline_home"
        assert entry.data["source_chain"][0]["token"] == "new"
        assert entry.options["billing_slot_minutes"] == 60
        assert "billing_slot_minutes" not in entry.data
        wizard.reload.assert_called_once_with(entry.entry_id)
        wizard.reload.reset_mock()
        await options.async_step_timeline_planner({"planner_devices": "Washer\nwasher"})
        wizard.reload.assert_not_called()
    run(scenario)


def test_logger_setup_and_options_recover_from_meter_errors(tmp_path, monkeypatch):
    async def scenario():
        wizard = Wizard(tmp_path, monkeypatch)
        flow = wizard.setup()
        form(await flow.async_step_user({"entry_type": "profile_logger"}), "profile_logger")
        for key, value, error in (("name", " ", "required"), ("energy_entity", " ", "required"),
                                  ("slot_minutes", 0, "invalid"), ("max_power_kw", 0, "invalid"),
                                  ("energy_entity", "sensor.missing", "invalid_energy_entity")):
            form(await flow.async_step_profile_logger({**LOGGER, key: value}), "profile_logger", {key: error})
        result = await flow.async_step_profile_logger(LOGGER)
        assert result["context"]["unique_id"] == "profile_logger_washer"
        assert result["data"]["energy_entity"] == METER
        entry = entry_from(result)
        options = wizard.options(entry)
        with pytest.raises(AbortFlow, match="already_configured"):
            await wizard.setup().async_step_profile_logger(LOGGER)
        form(await options.async_step_init(), "profile_logger")
        for key, value, error in (("slot_minutes", 0, "invalid"), ("max_power_kw", 0, "invalid"),
                                  ("energy_entity", "sensor.missing", "invalid_energy_entity")):
            form(await options.async_step_profile_logger({**LOGGER, key: value}), "profile_logger", {key: error})
        for attrs, state, error in ((METER_ATTRIBUTES, "unavailable", "non_numeric_energy_state"),
                                   ({**METER_ATTRIBUTES, "unit_of_measurement": "W"}, "10", "unsupported_energy_unit"),
                                   ({**METER_ATTRIBUTES, "state_class": "measurement"}, "10", "invalid_energy_state_class")):
            wizard.hass.states.async_set(METER, state, attrs)
            form(await options.async_step_profile_logger(LOGGER), "profile_logger", {"energy_entity": error})
        wizard.hass.states.async_set(METER, "10", METER_ATTRIBUTES)
        assert (await options.async_step_profile_logger({**LOGGER, "max_power_kw": 5}))["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options["max_power_kw"] == 5
        wizard.reload.assert_called_once_with(entry.entry_id)
    run(scenario)
