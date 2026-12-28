"""Ultraheat heat meters read over the optical M-Bus interface."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging

import serialx

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .const import CONF_HISTORY_IMPORTED, DOMAIN
from .coordinator import MeterChangedError, UltraheatConfigEntry, UltraheatCoordinator
from .history import HistoryNotReadyError, async_import_history
from .mbus import MbusError

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.BUTTON, Platform.SENSOR]

# Home Assistant compiles the 5-minute statistics ten seconds after each boundary.
# The history import looks for them a little later, for up to two hours.
_STATISTICS_PERIOD = timedelta(minutes=5)
_STATISTICS_DELAY = timedelta(seconds=40)
_HISTORY_ATTEMPTS = 24


async def async_setup_entry(hass: HomeAssistant, entry: UltraheatConfigEntry) -> bool:
    """Set up a heat meter from a config entry."""
    coordinator = UltraheatCoordinator(hass, entry)
    # A single attempt: Home Assistant retries a failed setup about every minute, and
    # each attempt wakes the battery-powered meter. If the meter does not answer, the
    # known entities start unavailable and the regular schedule tries again.
    await coordinator.async_refresh()
    if isinstance(err := coordinator.last_exception, MeterChangedError):
        # Retrying does not help and would keep waking the other meter.
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key=err.translation_key,
            translation_placeholders=err.translation_placeholders,
        )
    if coordinator.data is None and not er.async_entries_for_config_entry(
        er.async_get(hass), entry.entry_id
    ):
        # Nothing known about the meter yet, the entities cannot be created.
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="no_answer",
            translation_placeholders={"port": coordinator.port},
        )
    entry.runtime_data = coordinator
    coordinator.async_start_polling()
    entry.async_on_unload(coordinator.async_stop_polling)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if not entry.data.get(CONF_HISTORY_IMPORTED):
        entry.async_create_background_task(
            hass, _async_import_history_once(hass, entry), "ultraheat_mbus history import"
        )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: UltraheatConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_import_history_once(
    hass: HomeAssistant, entry: UltraheatConfigEntry, attempt: int = 1
) -> None:
    """Import the meter's storage values once after the first setup.

    The import aligns to the first statistic that Home Assistant compiled for the
    sensors. Right after the setup there is none, so it is tried again after each
    5-minute boundary; the meter is only read once there is one.

    Reading all telegrams keeps the meter awake for about 20 s, so this is not
    repeated on every start. It is tried again on the next start if it failed.
    """
    try:
        await async_import_history(hass, entry)
    except HistoryNotReadyError:
        if attempt >= _HISTORY_ATTEMPTS:
            _LOGGER.warning(
                "Home Assistant has no statistics of heat meter %s yet; its history is"
                " imported at the next start or with the button",
                entry.title,
            )
            return
        _async_import_history_later(hass, entry, attempt + 1)
    except (HomeAssistantError, MbusError, OSError, TimeoutError, serialx.SerialException) as err:
        _LOGGER.warning("Could not import the history of heat meter %s: %s", entry.title, err)


@callback
def _async_import_history_later(
    hass: HomeAssistant, entry: UltraheatConfigEntry, attempt: int
) -> None:
    """Try the import again once the next 5-minute statistics are compiled."""
    now = dt_util.utcnow()
    boundary = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
    boundary += _STATISTICS_PERIOD

    @callback
    def _import(_now: datetime) -> None:
        entry.async_create_background_task(
            hass,
            _async_import_history_once(hass, entry, attempt),
            "ultraheat_mbus history import",
        )

    entry.async_on_unload(
        async_track_point_in_utc_time(hass, _import, boundary + _STATISTICS_DELAY)
    )
