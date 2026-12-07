"""Config flow for electricity_price_suite."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.util import slugify

from .const import (
    CONF_ALLOWED_PROGRAMS,
    CONF_AVG_PRICE_INCLUDE_BASIC_FEE,
    CONF_AUTO_CREATE_PROGRAMS,
    CONF_BILLING_SLOT_MINUTES,
    CONF_BLOCKED_PROGRAMS,
    CONF_CACHE_RETENTION_DAYS,
    CONF_CONSUMPTION_ENERGY_ENTITY,
    CONF_CURRENT_MONTH_FIXED_FEE_MODE,
    CONF_ENABLE_CONSUMPTION_TRACKING,
    CONF_ENERGY_ENTITY,
    CONF_ENERGY_SURCHARGE_ABSOLUTE,
    CONF_ENERGY_SURCHARGE_PERCENT,
    CONF_ENERGY_TAX_PERCENT,
    CONF_USE_TIBBER_PROVIDER_FINAL_PRICE,
    CONF_ENTRY_TYPE,
    CONF_FIXED_FEE_DAILY_AMOUNT,
    CONF_FIXED_FEE_MONTHLY_AMOUNT,
    CONF_FIXED_FEE_TAX_PERCENT,
    CONF_FIXED_FEE_VALUES_INCLUDE_TAX,
    CONF_MAX_POWER_KW,
    CONF_NAME,
    CONF_PLANNER_DEVICES,
    CONF_ROUND_DECIMALS,
    CONF_SLUG,
    CONF_SLOT_MINUTES,
    CONF_SOURCE_CHAIN,
    CONF_TIMELINE_NAME,
    DEFAULT_AUTO_CREATE_PROGRAMS,
    DEFAULT_AVG_PRICE_INCLUDE_BASIC_FEE,
    DEFAULT_ENABLE_CONSUMPTION_TRACKING,
    DEFAULT_ENERGY_SURCHARGE_ABSOLUTE,
    DEFAULT_ENERGY_SURCHARGE_PERCENT,
    DEFAULT_ENERGY_TAX_PERCENT,
    DEFAULT_USE_TIBBER_PROVIDER_FINAL_PRICE,
    DEFAULT_CURRENT_MONTH_FIXED_FEE_MODE,
    DEFAULT_FIXED_FEE_DAILY_AMOUNT,
    DEFAULT_FIXED_FEE_MONTHLY_AMOUNT,
    DEFAULT_FIXED_FEE_TAX_PERCENT,
    DEFAULT_FIXED_FEE_VALUES_INCLUDE_TAX,
    DEFAULT_BILLING_SLOT_MINUTES,
    DEFAULT_CACHE_RETENTION_DAYS,
    DEFAULT_MAX_POWER_KW,
    DEFAULT_PLANNER_DEVICES,
    DEFAULT_ROUND_DECIMALS,
    DEFAULT_SLOT_MINUTES,
    DOMAIN,
    ENTRY_TYPE_PROFILE_LOGGER,
    ENTRY_TYPE_TIMELINE,
)
from .providers import PROVIDER_LABELS, TOKEN_PROVIDERS, fetch_from_source, provider_market_areas, provider_supports_billing
from .validation import parse_program_list, validate_energy_entity

CONF_PROVIDER_COUNT = "provider_count"
CONF_PROVIDER_TYPE = "provider_type"
CONF_MULTIPLE_HOMES = "multiple_homes"

PROVIDER_ORDER = ["tibber", "smard", "energy_charts", "entsoe"]


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _int_selector(*, min_value: int = 0, max_value: int | None = None) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(min=min_value, max=max_value, mode=selector.NumberSelectorMode.BOX, step=1)
    )


def _float_selector(*, min_value: float = 0, max_value: float | None = None) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=min_value,
            max=max_value,
            mode=selector.NumberSelectorMode.BOX,
            step="any",
        )
    )


def _program_list_selector() -> selector.SelectSelector:
    return selector.SelectSelector(selector.SelectSelectorConfig(options=[], multiple=True, custom_value=True))


def _planner_list_selector() -> selector.SelectSelector:
    return selector.SelectSelector(selector.SelectSelectorConfig(options=[], multiple=True, custom_value=True))


def _token_selector() -> selector.TextSelector:
    return selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))


def _energy_entity_selector() -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig())


def _current_month_fixed_fee_mode_selector() -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=["prorated", "full"],
            translation_key="current_month_fixed_fee_mode",
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _provider_count_selector() -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=[
                selector.SelectOptionDict(value="1", label="1"),
                selector.SelectOptionDict(value="2", label="2"),
                selector.SelectOptionDict(value="3", label="3"),
                selector.SelectOptionDict(value="4", label="4"),
            ],
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _billing_slot_selector() -> selector.SelectSelector:
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=["15", "60"],
            translation_key="billing_slot_minutes",
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _provider_type_selector(billing_slot_minutes: int) -> selector.SelectSelector:
    options = [
        selector.SelectOptionDict(value=provider_type, label=PROVIDER_LABELS[provider_type])
        for provider_type in PROVIDER_ORDER
        if provider_supports_billing(provider_type, billing_slot_minutes)
    ]
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _market_area_selector(provider_type: str) -> selector.SelectSelector:
    options = [selector.SelectOptionDict(value=item, label=item) for item in provider_market_areas(provider_type)]
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=options,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def parse_name_list(values: list[str] | str | None) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    items: list[str]
    if isinstance(values, str):
        items = [part.strip() for part in values.replace("\n", ",").split(",")]
    else:
        items = list(values or [])
    for value in items:
        name = str(value).strip()
        if not any(character.isalnum() for character in name):
            continue
        slug = slugify(name)
        if slug in seen:
            continue
        seen.add(slug)
        names.append(name)
    return names

class _TimelineProviderFlowMixin:
    def _init_provider_state(self) -> None:
        self._provider_count = 1
        self._provider_index = 0
        self._provider_chain: list[dict[str, Any]] = []
        self._pending_provider: dict[str, Any] = {}

    def _billing_slot_minutes(self) -> int:
        return int(self._draft.get(CONF_BILLING_SLOT_MINUTES, DEFAULT_BILLING_SLOT_MINUTES))

    def _source_id(self, provider_type: str) -> str:
        return f"source_{self._provider_index + 1}_{provider_type}"

    def _current_provider_source(self, provider_type: str | None = None) -> dict[str, Any] | None:
        if self._provider_index < len(getattr(self, "_existing_sources", [])):
            source = self._existing_sources[self._provider_index]
            if provider_type is None or source.get("type") == provider_type:
                return source
        return None

    async def _validate_provider(self, provider_type: str, extra: dict[str, Any]) -> str | None:
        source = {
            "id": self._source_id(provider_type),
            "type": provider_type,
            "priority": self._provider_index,
            "enabled": True,
            "duration_minutes": self._billing_slot_minutes(),
            **extra,
        }
        _, attempt = await fetch_from_source(self.hass, source)
        if not attempt.success:
            if attempt.reason == "no_slots":
                return "no_prices"
            if attempt.reason in {"invalid_auth", "invalid_tibber_home"}:
                return attempt.reason
            return "cannot_connect"
        self._provider_chain.append(source)
        return None

    def _provider_defaults(self, provider_type: str) -> dict[str, Any]:
        source = self._current_provider_source(provider_type) or {}
        return {
            "market_area": source.get("market_area", "DE-LU"),
            "token": source.get("token", ""),
            "home_index": int(source.get("home_index", 0)),
            CONF_MULTIPLE_HOMES: int(source.get("home_index", 0)) > 0,
            CONF_USE_TIBBER_PROVIDER_FINAL_PRICE: _as_bool(
                self._draft.get(
                    CONF_USE_TIBBER_PROVIDER_FINAL_PRICE,
                    DEFAULT_USE_TIBBER_PROVIDER_FINAL_PRICE,
                )
            ),
        }

    def _provider_count_default(self) -> str:
        if getattr(self, "_existing_sources", None):
            return str(max(1, min(4, len(self._existing_sources))))
        return "1"

    def _available_provider_types(self) -> list[str]:
        billing = self._billing_slot_minutes()
        return [provider_type for provider_type in PROVIDER_ORDER if provider_supports_billing(provider_type, billing)]

    def _next_provider_step(self):
        self._provider_index += 1
        self._pending_provider = {}
        if self._provider_index < self._provider_count:
            return self.async_step_provider_type()
        return self.async_step_timeline_energy_pricing()

    async def async_step_provider_count(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            self._provider_count = int(user_input[CONF_PROVIDER_COUNT])
            self._provider_index = 0
            self._provider_chain = []
            self._pending_provider = {}
            return await self.async_step_provider_type()
        schema = vol.Schema({
            vol.Required(CONF_PROVIDER_COUNT, default=self._provider_count_default()): _provider_count_selector(),
        })
        return self.async_show_form(step_id="provider_count", data_schema=schema, errors={})

    async def async_step_provider_type(self, user_input: dict[str, Any] | None = None):
        available = self._available_provider_types()
        if user_input is not None:
            provider_type = str(user_input[CONF_PROVIDER_TYPE])
            if provider_type == "tibber":
                return await self.async_step_provider_tibber()
            if provider_type == "smard":
                return await self.async_step_provider_smard()
            if provider_type == "energy_charts":
                return await self.async_step_provider_energy_charts()
            return await self.async_step_provider_entsoe()
        default_type = None
        existing = self._current_provider_source()
        if existing and existing.get("type") in available:
            default_type = existing["type"]
        if default_type is None:
            default_type = available[0]
        schema = vol.Schema({
            vol.Required(CONF_PROVIDER_TYPE, default=default_type): _provider_type_selector(self._billing_slot_minutes()),
        })
        return self.async_show_form(step_id="provider_type", data_schema=schema, errors={})

    async def async_step_provider_tibber(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        defaults = self._provider_defaults("tibber")
        if user_input is not None:
            token = str(user_input.get("token", "") or "").strip()
            self._draft[CONF_USE_TIBBER_PROVIDER_FINAL_PRICE] = _as_bool(
                user_input.get(
                    CONF_USE_TIBBER_PROVIDER_FINAL_PRICE,
                    defaults[CONF_USE_TIBBER_PROVIDER_FINAL_PRICE],
                )
            )
            if not token:
                errors["token"] = "required"
            elif _as_bool(user_input.get(CONF_MULTIPLE_HOMES, False)):
                self._pending_provider = {"token": token}
                return await self.async_step_provider_tibber_home()
            elif error := await self._validate_provider("tibber", {"token": token, "home_index": 0}):
                errors["base"] = error
            else:
                return await self._next_provider_step()
        return self._show_tibber_form(defaults, errors)

    def _show_tibber_form(self, defaults: dict[str, Any], errors: dict[str, str]):
        schema = vol.Schema({
            vol.Required("token", default=defaults["token"]): _token_selector(),
            vol.Required(CONF_MULTIPLE_HOMES, default=defaults[CONF_MULTIPLE_HOMES]): selector.BooleanSelector(),
            vol.Required(
                CONF_USE_TIBBER_PROVIDER_FINAL_PRICE,
                default=defaults[CONF_USE_TIBBER_PROVIDER_FINAL_PRICE],
            ): selector.BooleanSelector(),
        })
        return self.async_show_form(step_id="provider_tibber", data_schema=schema, errors=errors)

    async def async_step_provider_tibber_home(self, user_input: dict[str, Any] | None = None):
        defaults = self._provider_defaults("tibber")
        errors: dict[str, str] = {}
        if user_input is not None:
            error = await self._validate_provider(
                "tibber",
                {
                    "token": self._pending_provider["token"],
                    "home_index": int(user_input.get("home_index", 0)),
                },
            )
            if error is None:
                return await self._next_provider_step()
            if error == "invalid_auth":
                defaults[CONF_MULTIPLE_HOMES] = True
                return self._show_tibber_form(defaults, {"base": error})
            errors["base"] = error
        schema = vol.Schema({
            vol.Required("home_index", default=defaults["home_index"]): _int_selector(min_value=0, max_value=20),
        })
        return self.async_show_form(step_id="provider_tibber_home", data_schema=schema, errors=errors)

    async def async_step_provider_smard(self, user_input: dict[str, Any] | None = None):
        return await self._async_step_market_provider("smard", user_input)

    async def async_step_provider_energy_charts(self, user_input: dict[str, Any] | None = None):
        return await self._async_step_market_provider("energy_charts", user_input)

    async def async_step_provider_entsoe(self, user_input: dict[str, Any] | None = None):
        return await self._async_step_market_provider("entsoe", user_input)

    async def _async_step_market_provider(self, provider_type: str, user_input: dict[str, Any] | None):
        errors: dict[str, str] = {}
        defaults = self._provider_defaults(provider_type)
        requires_token = provider_type == "entsoe"
        if user_input is not None:
            source = {"market_area": user_input["market_area"]}
            if requires_token:
                source["token"] = user_input["token"].strip()
            if requires_token and not source["token"]:
                errors["token"] = "required"
            elif error := await self._validate_provider(provider_type, source):
                errors["base"] = error
            else:
                return await self._next_provider_step()
        schema = {vol.Required("market_area", default=defaults["market_area"]): _market_area_selector(provider_type)}
        if requires_token:
            schema[vol.Required("token", default=defaults["token"])] = _token_selector()
        return self.async_show_form(step_id=f"provider_{provider_type}", data_schema=vol.Schema(schema), errors=errors)

    async def async_step_timeline_energy_pricing(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        defaults = self._energy_pricing_defaults()
        if user_input is not None:
            self._draft.update(
                {
                    CONF_ENERGY_SURCHARGE_PERCENT: float(user_input[CONF_ENERGY_SURCHARGE_PERCENT]),
                    CONF_ENERGY_SURCHARGE_ABSOLUTE: float(user_input[CONF_ENERGY_SURCHARGE_ABSOLUTE]),
                    CONF_ENERGY_TAX_PERCENT: float(user_input[CONF_ENERGY_TAX_PERCENT]),
                }
            )
            return await self.async_step_timeline_consumption()
        schema_dict: dict[Any, Any] = {
            vol.Required(CONF_ENERGY_SURCHARGE_PERCENT, default=defaults[CONF_ENERGY_SURCHARGE_PERCENT]): _float_selector(min_value=0, max_value=500),
            vol.Required(CONF_ENERGY_SURCHARGE_ABSOLUTE, default=defaults[CONF_ENERGY_SURCHARGE_ABSOLUTE]): _float_selector(min_value=0, max_value=5),
            vol.Required(CONF_ENERGY_TAX_PERCENT, default=defaults[CONF_ENERGY_TAX_PERCENT]): _float_selector(min_value=0, max_value=100),
        }
        schema = vol.Schema(schema_dict)
        return self.async_show_form(step_id="timeline_energy_pricing", data_schema=schema, errors=errors)

    async def async_step_timeline_consumption(self, user_input: dict[str, Any] | None = None):
        defaults = self._consumption_defaults()
        if user_input is not None:
            enabled = _as_bool(user_input.get(CONF_ENABLE_CONSUMPTION_TRACKING, False))
            self._draft[CONF_ENABLE_CONSUMPTION_TRACKING] = enabled
            if enabled:
                return await self.async_step_timeline_consumption_details()
            self._draft.update(
                {
                    CONF_CONSUMPTION_ENERGY_ENTITY: "",
                    CONF_FIXED_FEE_MONTHLY_AMOUNT: DEFAULT_FIXED_FEE_MONTHLY_AMOUNT,
                    CONF_FIXED_FEE_DAILY_AMOUNT: DEFAULT_FIXED_FEE_DAILY_AMOUNT,
                    CONF_FIXED_FEE_TAX_PERCENT: DEFAULT_FIXED_FEE_TAX_PERCENT,
                    CONF_FIXED_FEE_VALUES_INCLUDE_TAX: DEFAULT_FIXED_FEE_VALUES_INCLUDE_TAX,
                    CONF_CURRENT_MONTH_FIXED_FEE_MODE: DEFAULT_CURRENT_MONTH_FIXED_FEE_MODE,
                    CONF_AVG_PRICE_INCLUDE_BASIC_FEE: DEFAULT_AVG_PRICE_INCLUDE_BASIC_FEE,
                }
            )
            return await self.async_step_timeline_planner()
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_ENABLE_CONSUMPTION_TRACKING,
                    default=defaults[CONF_ENABLE_CONSUMPTION_TRACKING],
                ): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="timeline_consumption", data_schema=schema, errors={})

    async def async_step_timeline_consumption_details(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        defaults = self._consumption_defaults()
        if user_input is not None:
            consumption_energy_entity = str(user_input.get(CONF_CONSUMPTION_ENERGY_ENTITY, "") or "").strip()
            if not consumption_energy_entity:
                errors[CONF_CONSUMPTION_ENERGY_ENTITY] = "required"
            elif (energy_error := validate_energy_entity(self.hass, consumption_energy_entity)) is not None:
                errors[CONF_CONSUMPTION_ENERGY_ENTITY] = energy_error
            else:
                self._draft.update(
                    {
                        CONF_ENABLE_CONSUMPTION_TRACKING: True,
                        CONF_CONSUMPTION_ENERGY_ENTITY: consumption_energy_entity,
                        CONF_FIXED_FEE_MONTHLY_AMOUNT: float(
                            user_input.get(CONF_FIXED_FEE_MONTHLY_AMOUNT, DEFAULT_FIXED_FEE_MONTHLY_AMOUNT)
                        ),
                        CONF_FIXED_FEE_DAILY_AMOUNT: float(
                            user_input.get(CONF_FIXED_FEE_DAILY_AMOUNT, DEFAULT_FIXED_FEE_DAILY_AMOUNT)
                        ),
                        CONF_FIXED_FEE_TAX_PERCENT: float(
                            user_input.get(CONF_FIXED_FEE_TAX_PERCENT, DEFAULT_FIXED_FEE_TAX_PERCENT)
                        ),
                        CONF_FIXED_FEE_VALUES_INCLUDE_TAX: _as_bool(
                            user_input.get(CONF_FIXED_FEE_VALUES_INCLUDE_TAX, DEFAULT_FIXED_FEE_VALUES_INCLUDE_TAX)
                        ),
                        CONF_CURRENT_MONTH_FIXED_FEE_MODE: str(
                            user_input.get(
                                CONF_CURRENT_MONTH_FIXED_FEE_MODE,
                                DEFAULT_CURRENT_MONTH_FIXED_FEE_MODE,
                            )
                        ),
                        CONF_AVG_PRICE_INCLUDE_BASIC_FEE: _as_bool(
                            user_input.get(CONF_AVG_PRICE_INCLUDE_BASIC_FEE, DEFAULT_AVG_PRICE_INCLUDE_BASIC_FEE)
                        ),
                    }
                )
                return await self.async_step_timeline_planner()
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_CONSUMPTION_ENERGY_ENTITY,
                    default=defaults[CONF_CONSUMPTION_ENERGY_ENTITY] or "",
                ): _energy_entity_selector(),
                vol.Required(
                    CONF_FIXED_FEE_MONTHLY_AMOUNT,
                    default=defaults[CONF_FIXED_FEE_MONTHLY_AMOUNT],
                ): _float_selector(min_value=0, max_value=1000),
                vol.Required(
                    CONF_FIXED_FEE_DAILY_AMOUNT,
                    default=defaults[CONF_FIXED_FEE_DAILY_AMOUNT],
                ): _float_selector(min_value=0, max_value=100),
                vol.Required(
                    CONF_FIXED_FEE_TAX_PERCENT,
                    default=defaults[CONF_FIXED_FEE_TAX_PERCENT],
                ): _float_selector(min_value=0, max_value=100),
                vol.Required(
                    CONF_FIXED_FEE_VALUES_INCLUDE_TAX,
                    default=defaults[CONF_FIXED_FEE_VALUES_INCLUDE_TAX],
                ): selector.BooleanSelector(),
                vol.Required(
                    CONF_CURRENT_MONTH_FIXED_FEE_MODE,
                    default=defaults[CONF_CURRENT_MONTH_FIXED_FEE_MODE],
                ): _current_month_fixed_fee_mode_selector(),
                vol.Required(CONF_AVG_PRICE_INCLUDE_BASIC_FEE, default=defaults[CONF_AVG_PRICE_INCLUDE_BASIC_FEE]): selector.BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="timeline_consumption_details", data_schema=schema, errors=errors)

    async def async_step_timeline_planner(self, user_input: dict[str, Any] | None = None):
        defaults = self._planner_defaults()
        if user_input is not None:
            self._draft[CONF_PLANNER_DEVICES] = parse_name_list(user_input.get(CONF_PLANNER_DEVICES, []))
            return self._finish_timeline_entry()
        schema = vol.Schema({
            vol.Optional(CONF_PLANNER_DEVICES, default=defaults): _planner_list_selector(),
        })
        return self.async_show_form(step_id="timeline_planner", data_schema=schema, errors={})


    def _energy_pricing_defaults(self) -> dict[str, Any]:
        return {
            CONF_ENERGY_SURCHARGE_PERCENT: self._draft.get(CONF_ENERGY_SURCHARGE_PERCENT, DEFAULT_ENERGY_SURCHARGE_PERCENT),
            CONF_ENERGY_SURCHARGE_ABSOLUTE: self._draft.get(CONF_ENERGY_SURCHARGE_ABSOLUTE, DEFAULT_ENERGY_SURCHARGE_ABSOLUTE),
            CONF_ENERGY_TAX_PERCENT: self._draft.get(CONF_ENERGY_TAX_PERCENT, DEFAULT_ENERGY_TAX_PERCENT),
        }

    def _consumption_defaults(self) -> dict[str, Any]:
        energy_entity = self._draft.get(CONF_CONSUMPTION_ENERGY_ENTITY, "")
        return {
            CONF_ENABLE_CONSUMPTION_TRACKING: _as_bool(self._draft.get(
                CONF_ENABLE_CONSUMPTION_TRACKING, bool(energy_entity) or DEFAULT_ENABLE_CONSUMPTION_TRACKING
            )),
            CONF_CONSUMPTION_ENERGY_ENTITY: energy_entity,
            CONF_FIXED_FEE_MONTHLY_AMOUNT: self._draft.get(CONF_FIXED_FEE_MONTHLY_AMOUNT, DEFAULT_FIXED_FEE_MONTHLY_AMOUNT),
            CONF_FIXED_FEE_DAILY_AMOUNT: self._draft.get(CONF_FIXED_FEE_DAILY_AMOUNT, DEFAULT_FIXED_FEE_DAILY_AMOUNT),
            CONF_FIXED_FEE_TAX_PERCENT: self._draft.get(CONF_FIXED_FEE_TAX_PERCENT, DEFAULT_FIXED_FEE_TAX_PERCENT),
            CONF_FIXED_FEE_VALUES_INCLUDE_TAX: _as_bool(self._draft.get(
                CONF_FIXED_FEE_VALUES_INCLUDE_TAX, DEFAULT_FIXED_FEE_VALUES_INCLUDE_TAX
            )),
            CONF_CURRENT_MONTH_FIXED_FEE_MODE: self._draft.get(CONF_CURRENT_MONTH_FIXED_FEE_MODE, DEFAULT_CURRENT_MONTH_FIXED_FEE_MODE),
            CONF_AVG_PRICE_INCLUDE_BASIC_FEE: _as_bool(self._draft.get(
                CONF_AVG_PRICE_INCLUDE_BASIC_FEE, DEFAULT_AVG_PRICE_INCLUDE_BASIC_FEE
            )),
        }

    def _planner_defaults(self) -> list[str]:
        return self._draft.get(CONF_PLANNER_DEVICES, DEFAULT_PLANNER_DEVICES)

    def _timeline_entry_settings(self) -> tuple[dict[str, Any], dict[str, Any]]:
        consumption = self._consumption_defaults()
        data = {
            CONF_SOURCE_CHAIN: self._provider_chain,
            CONF_CONSUMPTION_ENERGY_ENTITY: consumption.pop(CONF_CONSUMPTION_ENERGY_ENTITY),
        }
        options = {
            **self._energy_pricing_defaults(),
            **consumption,
            CONF_BILLING_SLOT_MINUTES: self._draft[CONF_BILLING_SLOT_MINUTES],
            CONF_CACHE_RETENTION_DAYS: self._draft[CONF_CACHE_RETENTION_DAYS],
            CONF_ROUND_DECIMALS: self._draft[CONF_ROUND_DECIMALS],
            CONF_USE_TIBBER_PROVIDER_FINAL_PRICE: _as_bool(self._draft.get(
                CONF_USE_TIBBER_PROVIDER_FINAL_PRICE, DEFAULT_USE_TIBBER_PROVIDER_FINAL_PRICE
            )),
            CONF_PLANNER_DEVICES: self._planner_defaults(),
        }
        return data, options


class ElectricityPriceSuiteConfigFlow(_TimelineProviderFlowMixin, config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        self._draft: dict[str, Any] = {}
        self._existing_sources: list[dict[str, Any]] = []
        self._init_provider_state()

    async def async_step_reauth(self, _entry_data: dict[str, Any]):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None):
        entry = self._get_reauth_entry()
        settings = {**entry.data, **entry.options}
        chain = settings.get(CONF_SOURCE_CHAIN, [])
        sources = {
            str(index): {
                **source,
                "id": source.get("id", f"source_{index}"),
                "duration_minutes": int(settings.get(CONF_BILLING_SLOT_MINUTES, DEFAULT_BILLING_SLOT_MINUTES)),
            }
            for index, source in enumerate(chain)
            if source.get("enabled", True) and source.get("type") in TOKEN_PROVIDERS
        }
        if not sources:
            return self.async_abort(reason="no_token_provider")

        rejected_source = self.context.get("provider_id")
        selected = next(
            (key for key, source in sources.items() if source["id"] == rejected_source),
            next(iter(sources)),
        )
        errors: dict[str, str] = {}
        if user_input is not None:
            selected = user_input["provider"]
            token = user_input["token"].strip()
            if not token:
                errors["token"] = "required"
            else:
                _, attempt = await fetch_from_source(self.hass, {**sources[selected], "token": token})
                if attempt.success:
                    new_chain = list(chain)
                    new_chain[int(selected)] = {**chain[int(selected)], "token": token}
                    options = dict(entry.options)
                    options.pop(CONF_SOURCE_CHAIN, None)
                    return self.async_update_reload_and_abort(
                        entry, data_updates={CONF_SOURCE_CHAIN: new_chain}, options=options,
                    )
                errors["base"] = {
                    "invalid_auth": "invalid_auth",
                    "invalid_tibber_home": "invalid_tibber_home",
                    "no_slots": "no_prices",
                }.get(attempt.reason, "cannot_connect")

        provider_options = [
            selector.SelectOptionDict(value=key, label=f"{int(key) + 1}. {PROVIDER_LABELS[source['type']]}")
            for key, source in sources.items()
        ]
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({
                vol.Required("provider", default=selected): selector.SelectSelector(
                    selector.SelectSelectorConfig(options=provider_options, mode=selector.SelectSelectorMode.DROPDOWN)
                ),
                vol.Required("token"): _token_selector(),
            }),
            errors=errors,
        )

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            self._draft = {CONF_ENTRY_TYPE: user_input[CONF_ENTRY_TYPE]}
            if user_input[CONF_ENTRY_TYPE] == ENTRY_TYPE_PROFILE_LOGGER:
                return await self.async_step_profile_logger()
            return await self.async_step_timeline_core()
        schema = vol.Schema({
            vol.Required(CONF_ENTRY_TYPE, default=ENTRY_TYPE_TIMELINE): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[ENTRY_TYPE_TIMELINE, ENTRY_TYPE_PROFILE_LOGGER],
                    translation_key="entry_type",
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        })
        return self.async_show_form(step_id="user", data_schema=schema, errors={})

    async def async_step_timeline_core(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            title = str(user_input[CONF_TIMELINE_NAME]).strip()
            if not title:
                errors[CONF_TIMELINE_NAME] = "required"
            else:
                await self.async_set_unique_id(f"{ENTRY_TYPE_TIMELINE}_{slugify(title)}")
                self._abort_if_unique_id_configured()
                self._draft.update(
                    {
                        CONF_TIMELINE_NAME: title,
                        CONF_BILLING_SLOT_MINUTES: int(user_input[CONF_BILLING_SLOT_MINUTES]),
                        CONF_CACHE_RETENTION_DAYS: int(user_input[CONF_CACHE_RETENTION_DAYS]),
                        CONF_ROUND_DECIMALS: int(user_input[CONF_ROUND_DECIMALS]),
                    }
                )
                self._init_provider_state()
                return await self.async_step_provider_count()
        schema = vol.Schema({
            vol.Required(CONF_TIMELINE_NAME): selector.TextSelector(),
            vol.Required(CONF_BILLING_SLOT_MINUTES, default=str(DEFAULT_BILLING_SLOT_MINUTES)): _billing_slot_selector(),
            vol.Required(CONF_CACHE_RETENTION_DAYS, default=DEFAULT_CACHE_RETENTION_DAYS): _int_selector(min_value=1, max_value=365),
            vol.Required(CONF_ROUND_DECIMALS, default=DEFAULT_ROUND_DECIMALS): _int_selector(min_value=0, max_value=8),
        })
        return self.async_show_form(step_id="timeline_core", data_schema=schema, errors=errors)

    def _finish_timeline_entry(self):
        title = self._draft[CONF_TIMELINE_NAME]
        data, options = self._timeline_entry_settings()
        data.update({CONF_ENTRY_TYPE: ENTRY_TYPE_TIMELINE, CONF_TIMELINE_NAME: title})
        return self.async_create_entry(title=title, data=data, options=options)

    async def async_step_profile_logger(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        if user_input is not None:
            title = user_input[CONF_NAME].strip()
            energy_entity = user_input[CONF_ENERGY_ENTITY].strip()
            slot_minutes = int(user_input[CONF_SLOT_MINUTES])
            max_power_kw = float(user_input[CONF_MAX_POWER_KW])
            if not title:
                errors[CONF_NAME] = "required"
            elif not energy_entity:
                errors[CONF_ENERGY_ENTITY] = "required"
            elif slot_minutes <= 0:
                errors[CONF_SLOT_MINUTES] = "invalid"
            elif max_power_kw <= 0:
                errors[CONF_MAX_POWER_KW] = "invalid"
            elif (energy_error := validate_energy_entity(self.hass, energy_entity)) is not None:
                errors[CONF_ENERGY_ENTITY] = energy_error
            else:
                slug = slugify(title)
                await self.async_set_unique_id(f"{ENTRY_TYPE_PROFILE_LOGGER}_{slug}")
                self._abort_if_unique_id_configured()
                data = {
                    CONF_ENTRY_TYPE: ENTRY_TYPE_PROFILE_LOGGER,
                    CONF_NAME: title,
                    CONF_ENERGY_ENTITY: energy_entity,
                    CONF_SLUG: slug,
                }
                options = {
                    CONF_SLOT_MINUTES: slot_minutes,
                    CONF_MAX_POWER_KW: max_power_kw,
                    CONF_AUTO_CREATE_PROGRAMS: _as_bool(user_input[CONF_AUTO_CREATE_PROGRAMS]),
                    CONF_ALLOWED_PROGRAMS: parse_program_list(user_input.get(CONF_ALLOWED_PROGRAMS, [])),
                    CONF_BLOCKED_PROGRAMS: parse_program_list(user_input.get(CONF_BLOCKED_PROGRAMS, [])),
                }
                return self.async_create_entry(title=title, data=data, options=options)
        schema = vol.Schema({
            vol.Required(CONF_NAME): selector.TextSelector(),
            vol.Required(CONF_ENERGY_ENTITY): selector.EntitySelector(selector.EntitySelectorConfig()),
            vol.Required(CONF_SLOT_MINUTES, default=DEFAULT_SLOT_MINUTES): _int_selector(min_value=1, max_value=120),
            vol.Required(CONF_MAX_POWER_KW, default=DEFAULT_MAX_POWER_KW): _float_selector(min_value=0.001, max_value=50),
            vol.Required(CONF_AUTO_CREATE_PROGRAMS, default=DEFAULT_AUTO_CREATE_PROGRAMS): selector.BooleanSelector(),
            vol.Optional(CONF_ALLOWED_PROGRAMS, default=[]): _program_list_selector(),
            vol.Optional(CONF_BLOCKED_PROGRAMS, default=[]): _program_list_selector(),
        })
        return self.async_show_form(step_id="profile_logger", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return ElectricityPriceSuiteOptionsFlow(config_entry)


class ElectricityPriceSuiteOptionsFlow(_TimelineProviderFlowMixin, config_entries.OptionsFlow):
    def __init__(self, config_entry):
        self._config_entry = config_entry
        self._draft: dict[str, Any] = {}
        self._existing_sources: list[dict[str, Any]] = []
        self._init_provider_state()

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        entry_type = self._config_entry.data.get(CONF_ENTRY_TYPE, ENTRY_TYPE_TIMELINE)
        if entry_type == ENTRY_TYPE_PROFILE_LOGGER:
            return await self.async_step_profile_logger(user_input)
        current = {**self._config_entry.data, **self._config_entry.options}
        self._draft = dict(current)
        self._existing_sources = list(current.get(CONF_SOURCE_CHAIN, []))
        self._init_provider_state()
        return await self.async_step_timeline_core(user_input)

    async def async_step_timeline_core(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            self._draft.update(
                {
                    CONF_BILLING_SLOT_MINUTES: int(user_input[CONF_BILLING_SLOT_MINUTES]),
                    CONF_CACHE_RETENTION_DAYS: int(user_input[CONF_CACHE_RETENTION_DAYS]),
                    CONF_ROUND_DECIMALS: int(user_input[CONF_ROUND_DECIMALS]),
                }
            )
            self._init_provider_state()
            return await self.async_step_provider_count()
        current = {**self._config_entry.data, **self._config_entry.options}
        schema = vol.Schema({
            vol.Required(
                CONF_BILLING_SLOT_MINUTES,
                default=str(current.get(CONF_BILLING_SLOT_MINUTES, DEFAULT_BILLING_SLOT_MINUTES)),
            ): _billing_slot_selector(),
            vol.Required(CONF_CACHE_RETENTION_DAYS, default=current.get(CONF_CACHE_RETENTION_DAYS, DEFAULT_CACHE_RETENTION_DAYS)): _int_selector(min_value=1, max_value=365),
            vol.Required(CONF_ROUND_DECIMALS, default=current.get(CONF_ROUND_DECIMALS, DEFAULT_ROUND_DECIMALS)): _int_selector(min_value=0, max_value=8),
        })
        return self.async_show_form(step_id="timeline_core", data_schema=schema, errors={})

    def _save_settings(self, data: dict[str, Any], options: dict[str, Any]):
        entry = self._config_entry
        existing_data = {key: value for key, value in entry.data.items() if key not in options}
        if self.hass.config_entries.async_update_entry(entry, data={**existing_data, **data}, options=options):
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(title="", data=None)

    def _finish_timeline_entry(self):
        return self._save_settings(*self._timeline_entry_settings())

    async def async_step_profile_logger(self, user_input: dict[str, Any] | None = None):
        errors: dict[str, str] = {}
        current = {**self._config_entry.data, **self._config_entry.options}
        if user_input is not None:
            slot_minutes = int(user_input[CONF_SLOT_MINUTES])
            max_power_kw = float(user_input[CONF_MAX_POWER_KW])
            if slot_minutes <= 0:
                errors[CONF_SLOT_MINUTES] = "invalid"
            elif max_power_kw <= 0:
                errors[CONF_MAX_POWER_KW] = "invalid"
            elif (energy_error := validate_energy_entity(self.hass, user_input[CONF_ENERGY_ENTITY].strip())) is not None:
                errors[CONF_ENERGY_ENTITY] = energy_error
            else:
                return self._save_settings({CONF_ENERGY_ENTITY: user_input[CONF_ENERGY_ENTITY].strip()}, {
                    CONF_SLOT_MINUTES: slot_minutes,
                    CONF_MAX_POWER_KW: max_power_kw,
                    CONF_AUTO_CREATE_PROGRAMS: _as_bool(user_input[CONF_AUTO_CREATE_PROGRAMS]),
                    CONF_ALLOWED_PROGRAMS: parse_program_list(user_input.get(CONF_ALLOWED_PROGRAMS, [])),
                    CONF_BLOCKED_PROGRAMS: parse_program_list(user_input.get(CONF_BLOCKED_PROGRAMS, [])),
                })
        schema = vol.Schema({
            vol.Required(CONF_ENERGY_ENTITY, default=current[CONF_ENERGY_ENTITY]): selector.EntitySelector(selector.EntitySelectorConfig()),
            vol.Required(CONF_SLOT_MINUTES, default=current.get(CONF_SLOT_MINUTES, DEFAULT_SLOT_MINUTES)): _int_selector(min_value=1, max_value=120),
            vol.Required(CONF_MAX_POWER_KW, default=current.get(CONF_MAX_POWER_KW, DEFAULT_MAX_POWER_KW)): _float_selector(min_value=0.001, max_value=50),
            vol.Required(CONF_AUTO_CREATE_PROGRAMS, default=current.get(CONF_AUTO_CREATE_PROGRAMS, DEFAULT_AUTO_CREATE_PROGRAMS)): selector.BooleanSelector(),
            vol.Optional(CONF_ALLOWED_PROGRAMS, default=current.get(CONF_ALLOWED_PROGRAMS, [])): _program_list_selector(),
            vol.Optional(CONF_BLOCKED_PROGRAMS, default=current.get(CONF_BLOCKED_PROGRAMS, [])): _program_list_selector(),
        })
        return self.async_show_form(step_id="profile_logger", data_schema=schema, errors=errors)
