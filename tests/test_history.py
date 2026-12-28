"""Tests for the import of the meter's storage values."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
    do_adhoc_statistics,
)

from custom_components.ultraheat_mbus.mbus import MeterReading
from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_change_statistics_unit,
    async_import_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

ENERGY = "sensor.heat_meter_12345678_heat_energy"
VOLUME = "sensor.heat_meter_12345678_volume"
BUTTON = "button.heat_meter_12345678_import_meter_history"
SETUP = datetime(2026, 9, 30, 17, 30, tzinfo=dt_util.UTC)
# The 5-minute periods that complete the hour of the setup and the one after it.
FIRST_HOUR = SETUP.replace(minute=55)
SECOND_HOUR = FIRST_HOUR + timedelta(hours=1)


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    recorder_mock: Recorder, enable_custom_integrations: None
) -> None:
    """Set up the recorder before Home Assistant, then enable the integration."""


async def _statistics(
    hass: HomeAssistant, statistic_id: str, units: dict[str, str] | None = None
) -> list[dict[str, Any]]:
    await async_wait_recording_done(hass)
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        dt_util.utc_from_timestamp(0),
        None,
        {statistic_id},
        "hour",
        units,
        {"state", "sum"},
    )
    return result.get(statistic_id, [])


def _move_to(hass: HomeAssistant, freezer: FrozenDateTimeFactory, time: datetime) -> None:
    """Move the frozen time and run what is due.

    The timers are run here and not left to the event loop. With the time frozen, the
    loop never runs a timer that is due at exactly that instant, such as the 5-minute
    task of the recorder: it spins on it at full speed, and on Linux the recorder
    thread then hardly gets to run until the time moves again.
    """
    freezer.move_to(time)
    async_fire_time_changed(hass, dt_util.utcnow())


async def _record(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, *periods: datetime
) -> None:
    """Let the recorder compile the 5-minute statistics that start at the given times.

    The recorder compiles a period ten seconds after its end; half a minute later the
    integration looks whether there are statistics to import into. The last period of
    an hour completes the hourly statistics too.
    """
    for start in periods:
        end = start + timedelta(minutes=5)
        _move_to(hass, freezer, end + timedelta(seconds=10))
        do_adhoc_statistics(hass, start=start)
        await async_wait_recording_done(hass)
        _move_to(hass, freezer, end + timedelta(seconds=45))
        await hass.async_block_till_done(wait_background_tasks=True)


async def _press(hass: HomeAssistant) -> None:
    await hass.services.async_call("button", "press", {"entity_id": BUTTON}, blocking=True)


def _local(year: int, month: int, day: int, hour: int = 23) -> float:
    """Return the timestamp of a local time in the test time zone."""
    return datetime(year, month, day, hour, tzinfo=dt_util.get_default_time_zone()).timestamp()


def _assert_rising(rows: list[dict[str, Any]]) -> None:
    """The sum never falls; a fall is shown as negative consumption."""
    sums = [row["sum"] for row in rows]
    assert all(later >= earlier - 1e-9 for earlier, later in zip(sums, sums[1:], strict=False))


def _row(rows: list[dict[str, Any]], start: float) -> tuple[float, float]:
    row = next(row for row in rows if row["start"] == start)
    return row["state"], row["sum"]


async def test_history_imported_after_first_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    read_meter: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to(SETUP)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    # Nothing to continue into yet: nothing is imported and the storage is not read.
    assert await _statistics(hass, ENERGY) == []
    assert "history_imported" not in config_entry.data
    assert read_meter.call_count == 1

    await _record(hass, freezer, SETUP)

    energy = await _statistics(hass, ENERGY)
    # The stored values at the month ends are kept exactly ...
    assert _row(energy, _local(2025, 12, 31)) == (0, 0)
    assert _row(energy, _local(2026, 5, 31)) == (66, 66)
    assert _row(energy, _local(2026, 8, 31)) == (123, 123)
    # ... the days in between are interpolated ...
    assert _row(energy, _local(2026, 6, 15)) == (76, 76)
    # ... up to the day before the setup, spread towards the first recorded value.
    assert energy[-1]["start"] == _local(2026, 9, 29)
    assert energy[-1]["state"] == energy[-1]["sum"] == pytest.approx(142.69, abs=0.01)
    assert len(energy) == 273  # one value per day from 31 Dec
    _assert_rising(energy)

    volume = await _statistics(hass, VOLUME)
    assert _row(volume, _local(2026, 8, 31)) == (12.27, 12.27)

    until = datetime(2026, 9, 30, 17, tzinfo=dt_util.UTC).timestamp()
    assert config_entry.data["history_imported"] is True
    assert config_entry.data["history_until"] == {"heat_energy": until, "volume": until}
    assert read_meter.call_args_list[-1].kwargs == {
        "all_telegrams": True,
        "first_only": False,
    }


async def test_recorder_continues_the_imported_sum(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    read_meter: MagicMock,
    reading: MeterReading,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The hours recorded after the import carry on with its sum, not from 0."""
    freezer.move_to(SETUP)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _record(hass, freezer, SETUP)
    assert config_entry.data["history_imported"] is True

    read_meter.return_value = replace(reading, heat_energy=145)
    await _record(hass, freezer, FIRST_HOUR, SECOND_HOUR)

    energy = await _statistics(hass, ENERGY)
    hour = SETUP.replace(minute=0).timestamp()
    # The recorded hours: the sum equals the reading, as in the imported rows. The
    # new reading arrives with the poll after the first hour.
    assert [(row["start"], row["state"], row["sum"]) for row in energy[-2:]] == [
        (hour, 143, 143),
        (hour + 3600, 145, 145),
    ]
    assert energy[-3]["start"] == _local(2026, 9, 29)  # the last imported day
    _assert_rising(energy)

    volume = await _statistics(hass, VOLUME)
    assert volume[-1]["start"] == hour + 3600
    assert volume[-1]["sum"] == pytest.approx(volume[-1]["state"] - volume[0]["state"])
    _assert_rising(volume)


async def test_button_before_the_first_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    read_meter: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Without recorded statistics the button says so and leaves the meter alone."""
    freezer.move_to(SETUP)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    with pytest.raises(HomeAssistantError) as err:
        await _press(hass)

    assert err.value.translation_key == "history_not_ready"
    assert read_meter.call_count == 1  # the readout of the setup
    assert await _statistics(hass, ENERGY) == []


async def test_import_gives_up_without_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    read_meter: MagicMock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sensor that never gets a value does not keep the import waiting for ever."""
    config_entry.add_to_hass(hass)
    with patch("custom_components.ultraheat_mbus._HISTORY_ATTEMPTS", 1):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)

    assert "no statistics of heat meter Landis+Gyr 12345678 yet" in caplog.text
    assert "history_imported" not in config_entry.data
    assert read_meter.call_count == 1


async def test_import_repairs_a_sum_that_started_again(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    read_meter: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """0.3.2 to 0.4.0 imported before anything was recorded; the recorder then began at 0."""
    freezer.move_to("2026-09-30 19:30:00+00:00")
    recorded_start = datetime(2026, 9, 30, 17, tzinfo=dt_util.UTC)
    entry = MockConfigEntry(
        domain="ultraheat_mbus",
        unique_id="12345678",
        data={
            "device": "/dev/ttyUSB0",
            "history_imported": True,
            "history_until": {
                "heat_energy": recorded_start.timestamp(),
                "volume": recorded_start.timestamp(),
            },
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    async_import_statistics(
        hass,
        {
            "mean_type": StatisticMeanType.NONE,
            "has_sum": True,
            "name": None,
            "source": "recorder",
            "statistic_id": ENERGY,
            "unit_class": "energy",
            "unit_of_measurement": "kWh",
        },
        [
            # imported: the month end and the reading in the hour before the setup
            {"start": dt_util.utc_from_timestamp(_local(2026, 8, 31)), "state": 123, "sum": 123},
            {"start": recorded_start - timedelta(hours=1), "state": 141, "sum": 141},
            # recorded by Home Assistant, which started at 0
            {"start": recorded_start, "state": 141, "sum": 0},
            {"start": recorded_start + timedelta(hours=1), "state": 143, "sum": 2},
        ],
    )
    await async_wait_recording_done(hass)

    await _press(hass)

    energy = await _statistics(hass, ENERGY)
    assert [(row["start"], row["state"], row["sum"]) for row in energy[-3:]] == [
        (recorded_start.timestamp() - 3600, 141, 141),
        (recorded_start.timestamp(), 141, 141),
        (recorded_start.timestamp() + 3600, 143, 143),
    ]
    _assert_rising(energy)


async def test_import_with_another_display_unit(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    read_meter: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Showing the sensor in MWh does not change what a later import writes."""
    freezer.move_to(SETUP)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await _record(hass, freezer, SETUP, FIRST_HOUR, SECOND_HOUR)
    before = await _statistics(hass, ENERGY, {"energy": "kWh"})
    assert (before[-1]["state"], before[-1]["sum"]) == (143, 143)

    er.async_get(hass).async_update_entity_options(
        ENERGY, "sensor", {"unit_of_measurement": "MWh"}
    )
    await hass.async_block_till_done()
    assert hass.states.get(ENERGY).state == "0.143"
    await _press(hass)

    assert await _statistics(hass, ENERGY, {"energy": "kWh"}) == before


@pytest.mark.parametrize("change_statistics", [False, True])
async def test_import_into_statistics_in_another_unit(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    read_meter: MagicMock,
    freezer: FrozenDateTimeFactory,
    change_statistics: bool,
) -> None:
    """Statistics that are stored in MWh get the meter's kWh converted."""
    freezer.move_to(SETUP)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    if not change_statistics:
        # The unit is picked before anything is recorded: the statistics start in MWh.
        er.async_get(hass).async_update_entity_options(
            ENERGY, "sensor", {"unit_of_measurement": "MWh"}
        )
        await hass.async_block_till_done()
    await _record(hass, freezer, SETUP, FIRST_HOUR, SECOND_HOUR)
    if change_statistics:
        # Recorded in kWh and converted afterwards, as the developer tools offer it.
        await async_change_statistics_unit(
            hass, ENERGY, new_unit_of_measurement="MWh", old_unit_of_measurement="kWh"
        )
        await async_wait_recording_done(hass)
        await _press(hass)

    stored = await _statistics(hass, ENERGY, {"energy": "MWh"})
    assert _row(stored, _local(2026, 8, 31)) == pytest.approx((0.123, 0.123))
    energy = await _statistics(hass, ENERGY, {"energy": "kWh"})
    assert _row(energy, _local(2026, 5, 31)) == pytest.approx((66, 66))
    assert _row(energy, _local(2026, 8, 31)) == pytest.approx((123, 123))
    assert (energy[-1]["state"], energy[-1]["sum"]) == pytest.approx((143, 143))
    assert energy[-1]["start"] == SETUP.replace(minute=0).timestamp() + 3600
    _assert_rising(energy)


async def test_import_replaces_imported_values_only(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    read_meter: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """An entry from 0.3.0 gets its month blocks spread; recorded consumption stays."""
    freezer.move_to("2026-09-10 12:30:00+00:00")
    entry = MockConfigEntry(
        domain="ultraheat_mbus",
        unique_id="12345678",
        data={"device": "/dev/ttyUSB0", "history_imported": True},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    recorded_start = datetime(2026, 9, 10, 12, tzinfo=dt_util.UTC)
    async_import_statistics(
        hass,
        {
            "mean_type": StatisticMeanType.NONE,
            "has_sum": True,
            "name": None,
            "source": "recorder",
            "statistic_id": ENERGY,
            "unit_class": "energy",
            "unit_of_measurement": "kWh",
        },
        [
            # a month block as imported by 0.3.0
            {"start": dt_util.utc_from_timestamp(_local(2026, 8, 31)), "state": 123, "sum": 993},
            # recorded by Home Assistant
            {"start": recorded_start, "state": 130, "sum": 1000},
            {"start": recorded_start + timedelta(hours=1), "state": 131, "sum": 1001},
        ],
    )
    await async_wait_recording_done(hass)

    for _ in range(2):  # importing again gives the same result
        await hass.services.async_call(
            "button",
            "press",
            {"entity_id": "button.heat_meter_12345678_import_meter_history"},
            blocking=True,
        )
        energy = await _statistics(hass, ENERGY)
        # The sums start at 0 with the oldest value; the recorded ones are shifted.
        assert energy[0]["sum"] == 0
        assert _row(energy, _local(2026, 8, 31)) == (123, 123)
        assert _row(energy, _local(2026, 5, 31)) == (66, 66)
        # 1 to 9 September: the 7 kWh up to the first recorded hour are spread
        assert _row(energy, _local(2026, 9, 5)) == (126.784, 126.784)
        assert [(row["start"], row["state"], row["sum"]) for row in energy[-2:]] == [
            (recorded_start.timestamp(), 130, 130),
            (recorded_start.timestamp() + 3600, 131, 131),
        ]
    assert entry.data["history_until"]["heat_energy"] == recorded_start.timestamp()
