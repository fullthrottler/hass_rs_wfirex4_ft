"""Support for WFIREX button command entities."""
from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.button import ButtonEntity
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.storage import Store

from .const import DOMAIN
from .helpers import build_device_info

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities):
    """Set up WFIREX buttons from a config entry."""
    data = hass.data[DOMAIN][entry.entry_id]
    mac = format_mac(data.get(CONF_MAC))
    config_name = data.get("name")

    # Store async_add_entities and track added buttons
    hass.data[DOMAIN].setdefault("button_add_entities", {})[entry.entry_id] = async_add_entities
    hass.data[DOMAIN].setdefault("added_buttons", {})[entry.entry_id] = set()

    # Load codes
    store = Store(hass, 1, "rs_wfirex4_codes")
    codes = await store.async_load() or {}

    entities = []
    added_set = hass.data[DOMAIN]["added_buttons"][entry.entry_id]
    for device_name, device_codes in codes.items():
        for command_name in device_codes.keys():
            unique_key = f"{device_name}_{command_name}"
            if unique_key not in added_set:
                entities.append(
                    Wfirex4ButtonEntity(
                        hass, mac, device_name, command_name, config_name
                    )
                )
                added_set.add(unique_key)

    if entities:
        async_add_entities(entities)


class Wfirex4ButtonEntity(ButtonEntity):
    """Representation of a WFIREX command button."""

    def __init__(
        self,
        hass: HomeAssistant,
        mac: str,
        device_name: str,
        command_name: str,
        config_name: str,
    ):
        """Initialize the button."""
        self.hass = hass
        self._mac = mac
        self._device_name = device_name
        self._command_name = command_name

        # Name in UI: e.g. "テレビ 電源"
        self._attr_name = f"{device_name} {command_name}"

        # Unique ID
        mac_clean = mac.replace(":", "").replace("-", "")
        self._attr_unique_id = f"wfirex4_{mac_clean}_{device_name}_{command_name}"

        # Group under the physical WFIREX device
        self._attr_device_info = build_device_info(mac, config_name)

    async def async_added_to_hass(self):
        """Register entity when added to HA."""
        self.hass.data[DOMAIN].setdefault("button_entities", []).append(self)

    async def async_will_remove_from_hass(self):
        """Unregister entity when removed."""
        if "button_entities" in self.hass.data[DOMAIN]:
            if self in self.hass.data[DOMAIN]["button_entities"]:
                self.hass.data[DOMAIN]["button_entities"].remove(self)

    async def async_press(self) -> None:
        """Press the button."""
        remotes = self.hass.data[DOMAIN].get("remotes", [])
        remote_entity = next((r for r in remotes if r._mac == self._mac), None)
        if remote_entity:
            # We call the async_send_command method on the remote entity
            await remote_entity.async_send_command(
                command=[self._command_name],
                device=self._device_name,
            )
        else:
            _LOGGER.error(
                "Could not find matching WFIREX transceiver for MAC %s to send command %s",
                self._mac,
                self._command_name,
            )
