"""Tests for the diagnostics download."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
import json
from unittest.mock import MagicMock

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.ultraheat_mbus.diagnostics import async_get_config_entry_diagnostics
from custom_components.ultraheat_mbus.mbus import (
    MeterReading,
    NoResponseError,
    extract_long_frames,
    parse_readout,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .conftest import PORT

IDENTIFYING = ("12345678", "87654321")


async def test_diagnostics_contain_no_identification(
    hass: HomeAssistant, config_entry: MockConfigEntry, read_meter: MagicMock
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    serialized = json.dumps(diagnostics)

    for number in IDENTIFYING:
        assert number not in serialized
        # BCD as transmitted, in the hex notation of the export
        assert bytes.fromhex(number)[::-1].hex(" ") not in serialized
    assert "by-id" not in serialized
    assert diagnostics["reading"]["heat_energy"] == 143
    assert diagnostics["communication"]["last_update_success"] is True
    assert diagnostics["communication"]["counts"]["answered"] == 1

    # The exported telegrams can be analysed again with the same parser.
    stream = b"".join(bytes.fromhex(t["frame_hex_redacted"]) for t in diagnostics["telegrams"])
    assert len(extract_long_frames(stream)) == 7
    assert parse_readout(stream).heat_energy == 143


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        (
            NoResponseError("only the echo"),
            "UpdateFailed: Error reading heat meter on **REDACTED**: only the echo",
        ),
        (
            FileNotFoundError(2, "No such file or directory", PORT),
            "UpdateFailed: Error reading heat meter on **REDACTED**:"
            " [Errno 2] No such file or directory: '**REDACTED**'",
        ),
        (
            None,  # another meter answers
            "MeterChangedError: The meter on **REDACTED** reports the identification"
            " **REDACTED** instead of **REDACTED**.",
        ),
    ],
)
async def test_last_error_contains_no_port_or_identification(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    read_meter: MagicMock,
    reading: MeterReading,
    failure: Exception | None,
    expected: str,
) -> None:
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    if failure is None:
        read_meter.return_value = replace(reading, identification="99999999")
    else:
        read_meter.side_effect = failure
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=16))
    await hass.async_block_till_done(wait_background_tasks=True)

    diagnostics = await async_get_config_entry_diagnostics(hass, config_entry)
    serialized = json.dumps(diagnostics)

    assert diagnostics["communication"]["last_update_success"] is False
    assert diagnostics["communication"]["last_error"].startswith(expected)
    for text in (PORT, "by-id", "usb-test", *IDENTIFYING, "99999999"):
        assert text not in serialized
