"""Diagnostics for the Ultraheat M-Bus integration.

The raw telegrams are included so that readouts of other meter models can be analysed.
Identification and fabrication numbers are zeroed in the raw telegrams and redacted in
the decoded records. The serial port is redacted as well because its path can contain
the serial number of the reading head. The text of the last error names the port, and
the identifications when another meter answered, so both are replaced there too.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.const import CONF_DEVICE
from homeassistant.core import HomeAssistant

from .coordinator import UltraheatConfigEntry, _canonical_port
from .mbus import InvalidFrameError, Telegram, is_identifying, redact_frame

_REDACTED = "**REDACTED**"


def _telegram(telegram: Telegram) -> dict[str, Any]:
    try:
        frame_hex = redact_frame(telegram.raw).hex(" ")
    except InvalidFrameError:
        frame_hex = None
    return {
        "manufacturer": telegram.manufacturer,
        "version": telegram.version,
        "medium": telegram.medium,
        "access_number": telegram.access_number,
        "status": telegram.status,
        "more_records_follow": telegram.more_records_follow,
        "frame_hex_redacted": frame_hex,
        "records": [
            {
                **{k: v for k, v in asdict(record).items() if k != "value"},
                "value": _REDACTED if is_identifying(record) else str(record.value),
            }
            for record in telegram.records
        ],
    }


def _error(error: BaseException | None, identifying: set[str]) -> str | None:
    """Return the type and text of an error without the port and identifications."""
    if error is None:
        return None
    errors = [error]
    while (cause := errors[-1].__cause__) is not None and cause not in errors:
        errors.append(cause)
    for err in errors:
        # Translated errors carry the port and identifications as placeholders.
        placeholders = getattr(err, "translation_placeholders", None) or {}
        identifying |= {str(value) for value in placeholders.values()}
    text = f"{type(error).__name__}: {error}"
    for value in sorted(filter(None, identifying), key=len, reverse=True):
        text = text.replace(value, _REDACTED)
    return text


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: UltraheatConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    reading = coordinator.data
    port = entry.data.get(CONF_DEVICE, "")
    identifying = {
        port,
        await hass.async_add_executor_job(_canonical_port, port),
        str(entry.unique_id),
    }
    diagnostics: dict[str, Any] = {
        "port": _REDACTED if entry.data.get(CONF_DEVICE) else None,
        "options": dict(entry.options),
        # The reading below is the last successful one, possibly from much earlier.
        "communication": {
            "last_update_success": coordinator.last_update_success,
            "last_error": (
                None
                if coordinator.last_update_success
                else _error(coordinator.last_exception, identifying)
            ),
            "last_answer": coordinator.last_answer.isoformat()
            if coordinator.last_answer
            else None,
            "failures_in_a_row": coordinator.failures_in_a_row,
            "counts": dict(coordinator.counts),
            "state_requests_until_answer": dict(coordinator.wake_attempts),
            "data_requests_until_answer": dict(coordinator.read_attempts),
        },
    }
    if reading is None:  # no answer since the start
        return diagnostics
    return diagnostics | {
        "reading": {
            "meter_state": reading.meter_state,
            "manufacturer": reading.manufacturer,
            "version": reading.version,
            "medium": reading.medium,
            "status": reading.status,
            "heat_energy": reading.heat_energy,
            "volume": reading.volume,
            "power": reading.power,
            "volume_flow": reading.volume_flow,
            "flow_temperature": reading.flow_temperature,
            "return_temperature": reading.return_temperature,
            "temperature_difference": reading.temperature_difference,
            "operating_time": reading.operating_time,
            "error_time": reading.error_time,
            "meter_time": str(reading.meter_time),
            "firmware_version": reading.firmware_version,
            "rolling_frame_optical": reading.rolling_frame_optical,
        },
        "telegrams": [_telegram(t) for t in reading.telegrams],
        # Undecodable frames are not included raw: identifying records in them
        # cannot be located.
        "undecoded": [
            {"length": len(frame), "error": error} for frame, error in reading.undecoded
        ],
    }
