"""Import the meter's due-date and monthly storage values into the statistics.

The values go into the long-term statistics of the heat energy and volume sensors, so
the energy dashboard shows the months before the integration was set up. The meter only
stores monthly values; the consumption between two of them is spread evenly over the
days, so the daily views show an average instead of one block per month.

Only times before the first statistic recorded by Home Assistant are imported. The sums
start at 0 with the oldest imported value, as Home Assistant counts the first sum of a
statistic as consumption; the running sum of the recorded statistics is shifted to match,
which leaves their hourly consumption unchanged. The first recorded hour is kept in the
config entry, so importing again replaces the imported values and changes nothing else.

Home Assistant keeps that running sum in the 5-minute statistics and continues it from
there. An import therefore needs at least one of them: without one there is nothing to
shift, and the recorder would start again at 0 after the imported values.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, time, timedelta
import logging
from typing import Literal, NamedTuple

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    get_metadata,
    statistics_during_period,
)
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.const import CONF_DEVICE, UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import (
    BaseUnitConverter,
    EnergyConverter,
    VolumeConverter,
)

from .const import CONF_HISTORY_IMPORTED, CONF_HISTORY_UNTIL, DOMAIN
from .coordinator import UltraheatConfigEntry, async_read_meter
from .mbus import StoredValue

_LOGGER = logging.getLogger(__name__)

# sensor key -> (value, unit of the meter values, converter of the unit class)
_SENSORS: dict[
    str, tuple[Callable[[StoredValue], float | None], str, type[BaseUnitConverter]]
] = {
    "heat_energy": (
        lambda stored: stored.heat_energy,
        UnitOfEnergy.KILO_WATT_HOUR,
        EnergyConverter,
    ),
    "volume": (
        lambda stored: stored.volume,
        UnitOfVolume.CUBIC_METERS,
        VolumeConverter,
    ),
}


class HistoryNotReadyError(HomeAssistantError):
    """Home Assistant has not compiled a statistic of the meter's sensors yet."""

    def __init__(self) -> None:
        """Initialize with the translated message."""
        super().__init__(translation_domain=DOMAIN, translation_key="history_not_ready")


async def async_import_history(hass: HomeAssistant, entry: UltraheatConfigEntry) -> int:
    """Read the meter's storage and import it; return the number of imported values.

    Raises HistoryNotReadyError, before the meter is read, as long as Home Assistant
    has no statistics of the meter's sensors.
    """
    if "recorder" not in hass.config.components:
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="recorder_not_loaded"
        )
    registry = er.async_get(hass)
    recorded = [
        await _async_first_recorded(hass, entity_id, None, unit, converter)
        for key, (_, unit, converter) in _SENSORS.items()
        if (
            entity_id := registry.async_get_entity_id(
                SENSOR_DOMAIN, DOMAIN, f"{entry.unique_id}_{key}"
            )
        )
    ]
    if not any(recorded):
        # Reading all telegrams keeps the meter awake for about 20 s. Do not spend
        # that on an import that cannot be aligned yet.
        raise HistoryNotReadyError
    reading = await async_read_meter(hass, entry.data[CONF_DEVICE], all_telegrams=True)
    if reading.identification != entry.unique_id:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="meter_changed",
            translation_placeholders={
                "port": entry.data[CONF_DEVICE],
                "expected": str(entry.unique_id),
                "found": reading.identification,
            },
        )
    stored_until: dict[str, float] = dict(entry.data.get(CONF_HISTORY_UNTIL, {}))
    imported = 0
    for key, (value_fn, unit, converter) in _SENSORS.items():
        entity_id = registry.async_get_entity_id(
            SENSOR_DOMAIN, DOMAIN, f"{reading.identification}_{key}"
        )
        current = getattr(reading, key)
        if entity_id is None or current is None:
            continue
        values = [
            (stored.time, value)
            for stored in reading.history
            if (value := value_fn(stored)) is not None
        ]
        if key in stored_until:
            recorded_from: datetime | None = dt_util.utc_from_timestamp(stored_until[key])
        elif entry.data.get(CONF_HISTORY_IMPORTED):
            # Imported by 0.3.0, which did not keep the hour: Home Assistant records
            # the sensor from the hour in which the entry was created.
            recorded_from = entry.created_at.replace(minute=0, second=0, microsecond=0)
        else:
            recorded_from = None
        first = await _async_first_recorded(hass, entity_id, recorded_from, unit, converter)
        if first is None:
            # Nothing recorded for this sensor yet; a later import takes care of it.
            continue
        rows, until, adjustment = _rows(values, first)
        stored_until[key] = until.timestamp()
        if not rows:
            continue
        metadata = await _async_metadata(hass, entity_id, unit, converter.UNIT_CLASS)
        if adjustment:
            # The unit is the one of the adjustment; Home Assistant converts it.
            get_instance(hass).async_adjust_statistics(entity_id, until, adjustment, unit)
        async_import_statistics(hass, metadata, _in_unit(rows, unit, metadata, converter))
        imported += len(rows)
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_HISTORY_IMPORTED: True, CONF_HISTORY_UNTIL: stored_until},
    )
    _LOGGER.info("Imported %d statistics of heat meter %s", imported, entry.title)
    return imported


def _start(time: datetime) -> datetime:
    """Return the start of the statistics hour of a meter time.

    The meter clock carries no time zone; it runs on local standard time.
    """
    local = time.replace(tzinfo=dt_util.get_default_time_zone())
    return dt_util.as_utc(local).replace(minute=0, second=0, microsecond=0)


def _daily(
    points: list[tuple[datetime, float]], end: tuple[datetime, float]
) -> list[tuple[datetime, float]]:
    """Add a value for the end of each day between the points, interpolated linearly.

    The points are kept; the end point itself is not returned.
    """
    zone = dt_util.get_default_time_zone()
    result: list[tuple[datetime, float]] = []
    for (start, value), (next_start, next_value) in zip(points, [*points[1:], end], strict=True):
        result.append((start, value))
        day = dt_util.as_local(start).date() + timedelta(days=1)
        while (moment := dt_util.as_utc(datetime.combine(day, time(23), zone))) < next_start:
            share = (moment - start) / (next_start - start)
            result.append((moment, round(value + (next_value - value) * share, 3)))
            day += timedelta(days=1)
    return result


class _FirstRecorded(NamedTuple):
    """The first statistic that Home Assistant recorded for a sensor."""

    hour: datetime  # start of the hour it belongs to
    state: float  # in the unit of the meter values
    sum: float


async def _async_first_recorded(
    hass: HomeAssistant,
    statistic_id: str,
    recorded_from: datetime | None,
    unit: str,
    converter: type[BaseUnitConverter],
) -> _FirstRecorded | None:
    """Return the first recorded statistic from the given hour on, or None.

    In the first hour after the setup there are only 5-minute statistics. They carry
    the running sum that the recorder continues, so they are enough to align to.

    The values are requested in the unit of the meter values: without that, Home
    Assistant returns them in the unit the user picked for the entity.
    """
    start = recorded_from or dt_util.utc_from_timestamp(0)
    period: Literal["hour", "5minute"]
    for period in ("hour", "5minute"):
        existing = await get_instance(hass).async_add_executor_job(
            statistics_during_period,
            hass,
            start,
            None,
            {statistic_id},
            period,
            {converter.UNIT_CLASS: unit},
            {"state", "sum"},
        )
        if not (recorded := existing.get(statistic_id)):
            continue
        first = recorded[0]
        if (state := first.get("state")) is None or (total := first.get("sum")) is None:
            return None
        hour = dt_util.utc_from_timestamp(first["start"]).replace(
            minute=0, second=0, microsecond=0
        )
        return _FirstRecorded(hour, state, total)
    return None


def _rows(
    values: list[tuple[datetime, float]], first: _FirstRecorded
) -> tuple[list[StatisticData], datetime, float]:
    """Return the rows to import, the first recorded hour and the sum adjustment for it.

    The rows end before the first recorded hour and are spread towards its value. The
    adjustment shifts the sums from that hour on so that they continue the imported
    sums, which start at 0.
    """
    until = first.hour
    points = [(_start(time), value) for time, value in values]
    points = [point for point in points if point[0] < until]
    if not points:
        return [], until, 0.0
    base = points[0][1]
    return (
        [
            StatisticData(start=start, state=value, sum=round(value - base, 6))
            for start, value in _daily(points, (until, first.state))
        ],
        until,
        round(first.state - base - first.sum, 6),
    )


def _in_unit(
    rows: list[StatisticData],
    unit: str,
    metadata: StatisticMetaData,
    converter: type[BaseUnitConverter],
) -> list[StatisticData]:
    """Convert the rows to the unit the statistic is stored in, if that is another one."""
    stored_unit = metadata["unit_of_measurement"]
    if stored_unit is None or stored_unit == unit:
        return rows
    convert = converter.converter_factory(unit, stored_unit)
    return [
        StatisticData(
            start=row["start"], state=convert(row["state"]), sum=convert(row["sum"])
        )
        for row in rows
    ]


async def _async_metadata(
    hass: HomeAssistant, statistic_id: str, unit: str, unit_class: str
) -> StatisticMetaData:
    """Return the metadata of the sensor's statistics, or what the sensor will use."""
    existing = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids={statistic_id})
    )
    if statistic_id in existing:
        return existing[statistic_id][1]
    return StatisticMetaData(
        mean_type=StatisticMeanType.NONE,
        has_sum=True,
        name=None,
        source="recorder",
        statistic_id=statistic_id,
        unit_class=unit_class,
        unit_of_measurement=unit,
    )
