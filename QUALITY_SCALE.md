# Home Assistant Quality Scale

Electricity Price Suite is a custom integration. This checklist tracks the [Home Assistant Core quality rules](https://contributors.home-assistant.io/core/quality-scale/rules/) against the repository. An official Core tier requires review by Home Assistant maintainers.

## Bronze

| Bronze rule | Status | Evidence |
| --- | --- | --- |
| `action-setup` | Done | The actions are registered in [`async_setup`](custom_components/electricity_price_suite/__init__.py). |
| `appropriate-polling` | Done | [Timeline polling](custom_components/electricity_price_suite/runtime.py) follows data coverage and the next day price publication window. Meter samples read the local HA state. |
| `brands` | Done for custom integrations | [Icon and logo](custom_components/electricity_price_suite/brand/) meet the standard image dimensions and ship with the integration. A Core submission would also need [an upstream brands pull request](https://contributors.home-assistant.io/core/quality-scale/brands/). |
| `common-modules` | Done | Shared sensor classes are in [`entity.py`](custom_components/electricity_price_suite/entity.py). The integration uses a dedicated scheduler and has no `DataUpdateCoordinator` subclass. |
| `config-flow` | Done | [UI flows](custom_components/electricity_price_suite/config_flow.py) use selectors and translated field descriptions. New configurations separate sources and meters from options. Editing a legacy entry moves the settings to their corresponding fields. |
| `config-flow-test-coverage` | Done | [Flow tests](tests/test_config_flow.py) exercise creation, options, identity and recovery. [CI](.github/workflows/hassfest.yaml) enforces 100% line coverage of `config_flow.py`. |
| `dependency-transparency` | Done | The [manifest](custom_components/electricity_price_suite/manifest.json) declares no additional runtime packages. Provider adapters are in the repository. |
| `docs-actions` | Done | All EPS actions are listed and described in [Services](README.md#services). |
| `docs-conditions` | Not applicable | EPS registers no integration-specific conditions. |
| `docs-high-level-description` | Done | The [README](README.md) explains the price sources, planner, consumption tracking and profile logger. |
| `docs-installation-instructions` | Done | [Installation](README.md#installation) lists prerequisites and UI steps. |
| `docs-removal-instructions` | Done | [Removal](README.md#removal) describes entry removal, uninstalling and data retention. |
| `docs-triggers` | Not applicable | EPS registers no integration-specific triggers. Examples use standard HA state triggers. |
| `entity-event-setup` | Done | The [logger base entity](custom_components/electricity_price_suite/entity.py) registers listeners on add and releases them on remove. |
| `entity-unique-id` | Done | The [sensor platform](custom_components/electricity_price_suite/sensor.py) assigns stable unique IDs. |
| `has-entity-name` | Done | Both [base entities](custom_components/electricity_price_suite/entity.py) use device-scoped entity names. |
| `runtime-data` | Done | [Setup and unload](custom_components/electricity_price_suite/__init__.py) use `ConfigEntry.runtime_data`. |
| `test-before-configure` | Done | [Config and options flows](custom_components/electricity_price_suite/config_flow.py) validate provider responses and meter readings. |
| `test-before-setup` | Done | [Setup tests](tests/test_setup.py) verify retry, authentication and configuration errors, and use of cached or fallback prices. |
| `unique-config-entry` | Done | Names identify distinct user-defined tariffs or logger instances, and duplicate names within the same entry type are rejected. The same market or meter can intentionally feed different instances. |

## Silver

| Silver rule | Status | Evidence |
| --- | --- | --- |
| `action-exceptions` | Done | [Actions](custom_components/electricity_price_suite/__init__.py) distinguish validation errors from provider, meter and storage errors. A valid optimization with no candidate is a normal result. |
| `config-entry-unloading` | Done | [Reliability tests](tests/test_silver_reliability.py) check unload, a canceled in-flight provider request, and logger reload with state restored from storage. |
| `docs-configuration-parameters` | Done for custom integrations | The [configuration guide](README.md#configuration-flow) identifies settings editable via Configure and explains each field. |
| `docs-installation-parameters` | Done for custom integrations | The [installation guide](README.md#installation) covers prerequisites and links to the setup fields. |
| `entity-unavailable` | Done | [Sensors](custom_components/electricity_price_suite/sensor.py) distinguish loss of live data from a missing value. Valid cached prices, historical totals, and learned profiles stay available. |
| `integration-owner` | Done | The owner is listed in the [manifest](custom_components/electricity_price_suite/manifest.json) and [CODEOWNERS](.github/CODEOWNERS). |
| `log-when-unavailable` | Done | [Reliability tests](tests/test_silver_reliability.py) verify one info log for each provider or meter outage and one for recovery. |
| `parallel-updates` | Done | The [read-only sensor platform](custom_components/electricity_price_suite/sensor.py) explicitly sets `PARALLEL_UPDATES = 0`. |
| `reauthentication-flow` | Done | [Reauthentication](custom_components/electricity_price_suite/config_flow.py) checks and replaces the selected provider token on the existing entry. A fallback can remain in use. |
| `test-coverage` | Done | [CI](.github/workflows/hassfest.yaml) enforces the [Silver threshold](https://contributors.home-assistant.io/core/quality-scale/test-coverage/) of more than 95% line coverage in **every** module, including a check that each module appears in the report. |
