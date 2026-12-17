import asyncio
from datetime import UTC, date, datetime
from threading import Event
from unittest.mock import Mock, call

from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.components.recorder.tasks import ImportStatisticsTask
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.eforsyning.const import DOMAIN
from custom_components.eforsyning.statistics import async_import_heat


async def test_late_days_restart_and_revision(recorder_mock, hass, freezer) -> None:
    freezer.move_to("2025-12-18 12:00:00")  # Thursday
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    entry = MockConfigEntry(domain=DOMAIN, data={"entityname": "Heat"})
    statistic_id = f"eforsyning:heat_energy_{entry.entry_id.lower()}"
    monday, tuesday = date(2025, 12, 15), date(2025, 12, 16)
    api = Mock(heat_billing_years=range(2025, 2026))
    years = {2025: {monday: 12, tuesday: 8}}
    api.get_daily_heat.side_effect = years.__getitem__

    async def daily_results():
        await async_wait_recording_done(hass)
        history = await recorder_mock.async_add_executor_job(
            statistics_during_period,
            hass,
            datetime(2025, 12, 13, tzinfo=UTC),
            None,
            {statistic_id},
            "day",
            None,
            {"change", "sum"},
        )
        return [
            (
                dt_util.as_local(dt_util.utc_from_timestamp(row["start"])).date(),
                row["change"],
                row["sum"],
            )
            for row in history[statistic_id]
        ]

    for _ in range(2):  # Fresh importer, same Recorder database.
        closed_year = await async_import_heat(hass, entry, api, None)
        assert await daily_results() == [
            (date(2025, 12, 14), 0, 0),
            (monday, 12, 12),
            (tuesday, 8, 20),
        ]
    # Upgrade in place: the supplier revises Monday and fills a previously
    # missing day. The old Tuesday reading must not be added a second time.
    sunday = date(2025, 12, 14)
    years[2025].update({sunday: 4, monday: 13})
    api.get_daily_heat.reset_mock()
    await async_import_heat(hass, entry, api, closed_year)
    api.get_daily_heat.assert_called_once_with(2025)
    assert (await daily_results())[-3:] == [
        (sunday, 4, 4),
        (monday, 13, 17),
        (tuesday, 8, 25),
    ]


async def test_danish_clock_changes_and_july_rollover(recorder_mock, hass) -> None:
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    entry = MockConfigEntry(domain=DOMAIN, data={"entityname": "Heat"})
    api = Mock(heat_billing_years=range(2024, 2026))
    years = {
        2024: {date(2024, 6, 30): 4},
        2025: {date(2025, 3, 30): 5, date(2025, 3, 31): 6},
        2026: {date(2025, 10, 26): 7, date(2025, 10, 27): 8},
    }
    api.get_daily_heat.side_effect = years.__getitem__
    closed_year = await async_import_heat(hass, entry, api, None)
    await async_wait_recording_done(hass)

    api.heat_billing_years = range(2025, 2027)
    years[2025][date(2025, 6, 30)] = 9
    await async_import_heat(hass, entry, api, closed_year)
    assert api.get_daily_heat.call_args_list == [
        call(2024),
        call(2025),
        call(2025),
        call(2026),
    ]
    await async_wait_recording_done(hass)
    statistic_id = f"eforsyning:heat_energy_{entry.entry_id.lower()}"
    # Energy requests daily changes for a range ending on the 25-hour Sunday.
    daily = await recorder_mock.async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2025, 10, 19, 22, tzinfo=UTC),
        datetime(2025, 10, 26, 22, 59, tzinfo=UTC),
        {statistic_id},
        "day",
        {"energy": "kWh"},
        {"change"},
    )
    assert [
        (
            dt_util.as_local(dt_util.utc_from_timestamp(row["start"])).date(),
            row["change"],
        )
        for row in daily.get(statistic_id, [])
    ] == [(date(2025, 10, 26), 7)]
    history = await recorder_mock.async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2025, 1, 1, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"change", "sum"},
    )
    assert [
        (dt_util.utc_from_timestamp(row["start"]), row["change"], row["sum"])
        for row in history[statistic_id]
    ] == [
        (datetime(2025, 3, 29, 23, tzinfo=UTC), 5, 9),
        (datetime(2025, 3, 30, 22, tzinfo=UTC), 6, 15),
        (datetime(2025, 6, 29, 22, tzinfo=UTC), 9, 24),
        (datetime(2025, 10, 25, 22, tzinfo=UTC), 7, 31),
        (datetime(2025, 10, 26, 22, tzinfo=UTC), 0, 31),
        (datetime(2025, 10, 26, 23, tzinfo=UTC), 8, 39),
    ]


async def test_empty_closing_year_is_retried_until_recorded(
    recorder_mock, hass, monkeypatch
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data={"entityname": "Heat"})
    statistic_id = f"eforsyning:heat_energy_{entry.entry_id.lower()}"
    api = Mock(heat_billing_years=range(2024, 2026))
    years = {2024: {}, 2025: {date(2025, 1, 1): 8}}
    api.get_daily_heat.side_effect = years.__getitem__
    closed = await async_import_heat(hass, entry, api, None)
    assert closed is None
    await async_wait_recording_done(hass)

    years[2024][date(2024, 12, 31)] = 12
    writing = asyncio.Event()
    release = Event()
    run = ImportStatisticsTask.run

    def delayed_write(task, recorder):
        hass.loop.call_soon_threadsafe(writing.set)
        if not release.wait(5):
            raise TimeoutError("Test did not release Recorder")
        run(task, recorder)

    monkeypatch.setattr(ImportStatisticsTask, "run", delayed_write)
    first = asyncio.create_task(async_import_heat(hass, entry, api, closed))
    try:
        await asyncio.wait_for(writing.wait(), timeout=5)
        assert not first.done()
    finally:
        release.set()
        closed = await first
    assert closed == 2024
    # No test-side commit or drain between these two refreshes.
    await async_import_heat(hass, entry, api, closed)
    history = await recorder_mock.async_add_executor_job(
        statistics_during_period,
        hass,
        datetime(2024, 12, 30, 23, tzinfo=UTC),
        None,
        {statistic_id},
        "hour",
        None,
        {"change", "sum"},
    )
    measured = [row for row in history[statistic_id] if row["change"]]
    assert [(row["change"], row["sum"]) for row in measured] == [(12, 12), (8, 20)]
    assert api.get_daily_heat.call_args_list == [
        call(2024),
        call(2025),
        call(2024),
        call(2025),
        call(2025),
    ]
