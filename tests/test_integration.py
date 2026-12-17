from datetime import date
from unittest.mock import AsyncMock, Mock, patch

import pytest
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.eforsyning.const import DOMAIN, HEATING_ENERGY_SENSOR_TYPES
from custom_components.eforsyning.coordinator import EforsyningUpdateCoordinator
from custom_components.eforsyning.pyeforsyning.eforsyning import Eforsyning, HTTPFailed
from custom_components.eforsyning.sensor import EforsyningSensor


def test_statistics_share_sensor_refresh_across_january_rollover(freezer) -> None:
    freezer.move_to("2026-01-08")
    api = Eforsyning("user", "password", "supplier", False, False)
    api._latest_year = 2025
    api._latest_year_begin = "01-01-2025"
    api._move_in_date = date(2025, 1, 1)

    def day(start, end, amount, **flags):
        return {
            "FraDatoStr": f"0{start}-01-2026",
            "TilDatoStr": f"0{end}-01-2026",
            "Tempfrem": "",
            "TempRetur": "",
            "Forv_Retur": "",
            "Afkoling": "",
            "ForventetAflaesningENG1": "",
            "ForventetForbrugENG1": "999",
            "ForventetAflaesningM3": "",
            "ForventetForbrugM3": "",
            "TForbrugsTaellevaerk": [
                {
                    "IndexNavn": "ENG1",
                    "Enhed_Txt": "kWh",
                    "Start": "",
                    "Slut": "",
                    "Forbrug": amount,
                },
                {
                    "IndexNavn": "M3",
                    "Enhed_Txt": "M3",
                    "Start": "",
                    "Slut": "",
                    "Forbrug": "",
                },
            ],
            **flags,
        }

    daily = {
        "AarStart": "01-01-2026",
        "AarSlut": "31-12-2026",
        "ForbrugsLinjer": {
            "AntLinjer": "3",
            "TForbrugsLinje": [
                day(1, 2, "12", Fiktiv="False"),
                day(2, 3, "7,5", Fiktiv="True"),
                day(3, 4, "0"),
            ],
        },
    }
    with (
        patch.multiple(
            api,
            _get_ebrugerinfo=Mock(),
            _get_installations=Mock(),
            _get_latest_year=Mock(),
            _parse_result_totals_line=Mock(return_value={"Temp-Return": 0}),
            _get_billing_details=Mock(),
            _parse_result_billing=Mock(return_value={}),
        ),
        patch.object(api, "_get_time_series", side_effect=[{}, daily]) as fetch,
    ):
        data = api.get_latest()
        assert list(api.heat_billing_years) == [2025, 2026]
        assert api.get_daily_heat(2026) == {
            date(2026, 1, 1): 12,
            date(2026, 1, 2): 7.5,
            date(2026, 1, 3): 0,
        }
        assert fetch.call_count == 2  # Annual totals and one daily request.

    description = next(d for d in HEATING_ENERGY_SENSOR_TYPES if d.key == "energy-used")
    sensor = EforsyningSensor("Heat", Mock(data=data), description, "test")
    assert sensor.extra_state_attributes["data"] == [
        {"date": "2026-01-02", "value": 12, "calculated": False},
        {"date": "2026-01-03", "value": 7.5, "calculated": True},
        {"date": "2026-01-04", "value": 0},
    ]


def test_integration_can_be_imported() -> None:
    # This is a deliberately cheap smoke test: pytest collects this file and
    # proves the integration package can be imported before HA starts it.
    assert DOMAIN == "eforsyning"


@pytest.mark.parametrize("water", (True, False))
async def test_setup_entry_uses_mocked_api(
    recorder_mock, hass, enable_custom_integrations, water, caplog
) -> None:
    # MockConfigEntry is the test equivalent of an entry created in HA's UI.
    # Version 3 is the current entry version, so this test exercises setup
    # rather than the legacy migration path.
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            "username": "user",
            "password": "password",
            "supplierid": "supplier",
            "entityname": "Test heating",
            "billing_period_skew": False,
            "is_water_supply": water,
        },
    )
    entry.add_to_hass(hass)

    def history_unavailable(year):
        try:
            raise ConnectionError("https://example.invalid/?id=test-only-token")
        except ConnectionError as err:
            raise HTTPFailed("History is unavailable") from err

    class FakeApi:
        heat_billing_years = range(2025, 2026)
        get_daily_heat = Mock(side_effect=history_unavailable)

        # The integration calls these methods from an executor. The fake keeps
        # the same synchronous API while returning deterministic test data.
        def __init__(self, *args) -> None:
            pass

        def authenticate(self) -> bool:
            return True

        def get_latest(self) -> dict[str, float]:
            return {"water-start": 1.0}

    with (
        # The integration module imported Eforsyning directly, so patch that
        # module-level name with the fake client used by this setup test.
        patch("custom_components.eforsyning.Eforsyning", FakeApi),
        # Platform setup is a separate concern. Mock forwarding so the test
        # can inspect coordinator data without constructing every sensor.
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new=AsyncMock(),
        ) as forward_setups,
    ):
        # async_setup loads the integration, creates the coordinator, and
        # stores it in hass.data. The first refresh runs as a background
        # task, so wait for pending tasks to finish before asserting.
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    # The fake API result crossed the same coordinator boundary as real data.
    assert hass.data[DOMAIN][entry.entry_id]["coordinator"].data == {"water-start": 1.0}
    # AsyncMock records awaits, so this verifies that platform setup was handed
    # off exactly once after the coordinator became ready.
    forward_setups.assert_awaited_once()
    if water:
        FakeApi.get_daily_heat.assert_not_called()
    else:
        FakeApi.get_daily_heat.assert_called_once_with(2025)
        assert "billing year 2025 (HTTPFailed)" in caplog.text
        assert "test-only-token" not in caplog.text


class ScriptedApi:
    """Fake API client whose methods return or raise what the test gives."""

    def __init__(self, authenticate, get_latest=None) -> None:
        self._authenticate = authenticate
        self._get_latest = get_latest

    def authenticate(self):
        if isinstance(self._authenticate, Exception):
            raise self._authenticate
        return self._authenticate

    def get_latest(self):
        if isinstance(self._get_latest, Exception):
            raise self._get_latest
        return self._get_latest


def make_coordinator(hass, api) -> EforsyningUpdateCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data={"supplierid": "supplier"})
    return EforsyningUpdateCoordinator(hass, api, entry)


@pytest.mark.parametrize(
    "api",
    [
        # A network problem while logging in is temporary.
        ScriptedApi(HTTPFailed("unreachable")),
        # So is a network problem while fetching the data.
        ScriptedApi(True, HTTPFailed("timeout")),
    ],
)
async def test_network_problems_are_temporary(hass, api) -> None:
    # UpdateFailed makes the sensors unavailable but keeps the regular
    # updates going. ConfigEntryAuthFailed would stop them.
    with pytest.raises(UpdateFailed):
        await make_coordinator(hass, api)._async_update_data()


async def test_rejected_credentials_are_an_auth_failure(hass) -> None:
    with pytest.raises(ConfigEntryAuthFailed):
        await make_coordinator(hass, ScriptedApi(False))._async_update_data()


async def test_successful_update_returns_data(hass) -> None:
    api = ScriptedApi(True, {"water-start": 1.0})
    coordinator = make_coordinator(hass, api)
    assert await coordinator._async_update_data() == {"water-start": 1.0}
