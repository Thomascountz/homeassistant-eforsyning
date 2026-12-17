"""Import district heat on the day of consumption, independently of sensor states."""

from copy import copy
from datetime import UTC, date, datetime, time, timedelta
import logging
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.unit_conversion import EnergyConverter

from .const import DOMAIN
from .coordinator import EforsyningUpdateCoordinator
from .pyeforsyning.eforsyning import Eforsyning

_LOGGER = logging.getLogger(__name__)
COPENHAGEN = ZoneInfo("Europe/Copenhagen")


@callback
def async_setup_statistics(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: EforsyningUpdateCoordinator
) -> None:
    """Run after successful sensor refreshes, never on their critical path."""
    task = None
    closed_year = None

    async def sync(api: Eforsyning) -> None:
        nonlocal closed_year
        try:
            closed_year = await async_import_heat(hass, entry, api, closed_year)
        except Exception as err:
            _LOGGER.warning(
                "Could not import heat statistics (%s); will retry next refresh",
                type(err).__name__,
            )

    @callback
    def refresh() -> None:
        nonlocal task
        if coordinator.last_update_success and (task is None or task.done()):
            # A manual refresh can replace the client's login and installation
            # while the history requests are still running in the executor.
            task = entry.async_create_background_task(
                hass, sync(copy(coordinator.api)), "eforsyning heat statistics"
            )

    entry.async_on_unload(coordinator.async_add_listener(refresh))


async def async_import_heat(
    hass: HomeAssistant, entry: ConfigEntry, api: Eforsyning, closed_year: int | None
) -> int | None:
    """Revisit the closing year once per load or rollover, the open year every poll."""
    readings = {}
    years = api.heat_billing_years
    for year in years:
        if year == closed_year:
            continue
        try:
            days = await hass.async_add_executor_job(api.get_daily_heat, year)
        except Exception as err:
            _LOGGER.warning(
                "Could not fetch daily heat for billing year %s (%s)",
                year,
                type(err).__name__,
            )
            continue
        readings.update(days)
        if days and year != years[-1]:
            closed_year = year

    if readings:
        await _async_write_days(hass, entry, readings)
    return closed_year


async def _async_write_days(
    hass: HomeAssistant, entry: ConfigEntry, readings: dict[date, float]
) -> None:
    statistic_id = f"{DOMAIN}:heat_energy_{entry.entry_id.lower()}"
    # At one row per day this is a small series. Recorder's existing changes
    # preserve measured days outside the response, including older billing years.
    recorder = get_instance(hass)
    await recorder.async_recorder_ready.wait()

    async def hourly_rows(start, end, types):
        result = await recorder.async_add_executor_job(
            statistics_during_period,
            hass,
            start,
            end,
            {statistic_id},
            "hour",
            None,
            types,
        )
        return result.get(statistic_id, ())

    history = await hourly_rows(datetime.fromtimestamp(0, UTC), None, {"change", "sum"})
    existing = {datetime.fromtimestamp(row["start"], UTC): row for row in history}
    amounts = {start: row["change"] for start, row in existing.items()}
    measured = {
        datetime.combine(day, time.min, COPENHAGEN).astimezone(UTC): kwh
        for day, kwh in readings.items()
    }
    first = min(measured)
    if not existing or first < min(existing):
        amounts[first - timedelta(hours=1)] = 0
    amounts.update(measured)
    for start in measured:
        # Recorder flushes its last daily bucket by advancing 24 hours. On a
        # 25-hour day that is still 23:00 Sunday; carry the sum through that hour.
        closing = start + timedelta(days=1)
        if closing.astimezone(COPENHAGEN).date() == start.astimezone(COPENHAGEN).date():
            amounts[closing] = 0

    total = 0.0
    updates = []
    for start, amount in sorted(amounts.items()):
        total = round(total + amount, 3)
        if start not in existing or total != existing[start]["sum"]:
            updates.append(StatisticData(start=start, sum=total))
    if updates:
        metadata = StatisticMetaData(
            statistic_id=statistic_id,
            source=DOMAIN,
            name=f"{entry.data['entityname']} daily heat",
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
            unit_class=EnergyConverter.UNIT_CLASS,
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
        )
        async_add_external_statistics(hass, metadata, updates)
        # The import may already be off the queue but not committed. Place an
        # unconditional barrier behind it before the next refresh can read sums.
        done = hass.loop.create_future()
        recorder.queue_task(SynchronizeTask(done))
        await done
        written = await hourly_rows(
            updates[0]["start"], updates[-1]["start"] + timedelta(hours=1), {"sum"}
        )
        sums = {row["start"]: row["sum"] for row in written}
        if any(sums.get(row["start"].timestamp()) != row["sum"] for row in updates):
            # Recorder can reschedule a failed database write behind the barrier.
            raise RuntimeError("Heat statistics not yet visible in Recorder")
