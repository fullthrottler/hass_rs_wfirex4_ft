"""rs_wfirex4 integration entrypoints."""

from __future__ import annotations

import logging
import os
import xml.etree.ElementTree as ET
from datetime import timedelta

import voluptuous as vol

from homeassistant.components.persistent_notification import async_create
from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import CONF_HOST, CONF_MAC
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.device_registry import format_mac
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN
from .helpers import test_connection
from .sensor import Wfirex4Fetcher

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "remote", "button"]


def parse_ratoc_xml(xml_path: str) -> dict[str, dict[str, str]]:
    """Parse Ratoc Smart Remote XML export file."""
    if not os.path.exists(xml_path):
        raise FileNotFoundError(f"File not found: {xml_path}")

    tree = ET.parse(xml_path)
    root = tree.getroot()

    imported_codes = {}
    for remocon in root.findall("remocon"):
        header = remocon.find("header")
        if header is None:
            continue
        remocon_name = header.find("remoconname")
        if remocon_name is None or not remocon_name.text:
            continue
        device_name = remocon_name.text.strip()

        device_codes = {}
        for signal in remocon.findall("signal"):
            for button in signal.findall("button"):
                button_name_el = button.find("buttonname")
                code_el = button.find("code")
                if button_name_el is not None and code_el is not None:
                    name = button_name_el.text
                    code = code_el.text
                    if name and code:
                        device_codes[name.strip()] = code.strip()

        if device_codes:
            if device_name not in imported_codes:
                imported_codes[device_name] = {}
            imported_codes[device_name].update(device_codes)

    return imported_codes


async def async_setup(hass: HomeAssistant, config: dict):
    """Set up the integration via YAML and register custom services."""

    async def async_import_remote_xml_service(call: ServiceCall):
        """Import remote codes from Ratoc XML export file."""
        config_entry_id = call.data["config_entry_id"]
        xml_path = call.data["xml_path"]

        # Get config entry
        entry = hass.config_entries.async_get_entry(config_entry_id)
        if not entry:
            _LOGGER.error("Config entry %s not found", config_entry_id)
            async_create(
                hass,
                f"Selected device (Config Entry ID: {config_entry_id}) not found.",
                title="Ratoc XML Import Failed",
                notification_id="rs_wfirex4_import_failed",
            )
            return

        # Resolve to absolute path if relative to HA config directory
        if not os.path.isabs(xml_path):
            xml_path = hass.config.path(xml_path)

        _LOGGER.debug("Importing Ratoc XML codes from %s", xml_path)

        try:
            imported_codes = await hass.async_add_executor_job(parse_ratoc_xml, xml_path)
        except FileNotFoundError:
            _LOGGER.error("Ratoc XML export file not found at %s", xml_path)
            async_create(
                hass,
                f"XML file not found at {xml_path}.",
                title="Ratoc XML Import Failed",
                notification_id="rs_wfirex4_import_failed",
            )
            return
        except Exception as err:
            _LOGGER.exception("Failed to parse Ratoc XML export file %s", xml_path)
            async_create(
                hass,
                f"Failed to parse XML file: {err}",
                title="Ratoc XML Import Failed",
                notification_id="rs_wfirex4_import_failed",
            )
            return

        # Load existing codes, merge and save
        from homeassistant.helpers.storage import Store
        store = Store(hass, 1, "rs_wfirex4_codes")
        existing_codes = await store.async_load() or {}

        # Merge
        for device_name, device_codes in imported_codes.items():
            if device_name not in existing_codes:
                existing_codes[device_name] = {}
            existing_codes[device_name].update(device_codes)

        await store.async_save(existing_codes)

        # Update active remote entities
        remotes = hass.data.get(DOMAIN, {}).get("remotes", [])
        for remote in remotes:
            remote.update_codes(existing_codes)

        # Dynamically add new button entities for the selected device
        button_add_entities_dict = hass.data.get(DOMAIN, {}).get("button_add_entities", {})
        added_buttons_dict = hass.data.get(DOMAIN, {}).get("added_buttons", {})

        if config_entry_id in button_add_entities_dict:
            add_entities = button_add_entities_dict[config_entry_id]
            added_set = added_buttons_dict.setdefault(config_entry_id, set())

            mac = format_mac(entry.data.get(CONF_MAC))
            config_name = entry.data.get("name")

            from .button import Wfirex4ButtonEntity
            new_entities = []
            for device_name, device_codes in existing_codes.items():
                for command_name in device_codes.keys():
                    unique_key = f"{device_name}_{command_name}"
                    if unique_key not in added_set:
                        new_entities.append(
                            Wfirex4ButtonEntity(
                                hass, mac, device_name, command_name, config_name
                            )
                        )
                        added_set.add(unique_key)
            if new_entities:
                add_entities(new_entities)

        # Notify success
        devices_summary = ", ".join(
            f"{dev} ({len(cmds)} commands)" for dev, cmds in imported_codes.items()
        )
        _LOGGER.info("Successfully imported codes from %s: %s", xml_path, devices_summary)
        async_create(
            hass,
            f"Successfully imported codes from {xml_path}.\n\nImported devices: {devices_summary}",
            title="Ratoc XML Import Successful",
            notification_id="rs_wfirex4_import_success",
        )

    # Register the service
    hass.services.async_register(
        DOMAIN,
        "import_remote_xml",
        async_import_remote_xml_service,
        schema=vol.Schema(
            {
                vol.Required("config_entry_id"): cv.string,
                vol.Required("xml_path"): cv.string,
            }
        ),
    )

    if DOMAIN not in config:
        return True

    for entry_conf in config[DOMAIN]:
        hass.async_create_task(
            hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_IMPORT},
                data=entry_conf,
            )
        )

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up config entry with connection check BEFORE forwarding platforms."""

    hass.data.setdefault(
        DOMAIN,
        {
            "coordinators": {},
            "fetchers": {},
        },
    )

    host = entry.data.get(CONF_HOST, "")
    mac = format_mac(entry.data.get(CONF_MAC, ""))

    # -----------------------
    # 1. Check connection
    # -----------------------
    try:
        reachable_host = await test_connection(hass, host, mac)
    except Exception as err:
        _LOGGER.exception("Unexpected error during pre-setup connection test")
        raise ConfigEntryNotReady from err

    if not reachable_host:
        # Home Assistant は自動リトライするので OK
        raise ConfigEntryNotReady("Device not reachable during setup")

    # -----------------------
    # 2. Save if IP changed
    # -----------------------
    if reachable_host != host:
        new_data = {**entry.data, CONF_HOST: reachable_host}
        hass.config_entries.async_update_entry(entry, data=new_data)
        host = reachable_host
        _LOGGER.info("Updated host for %s to %s", entry.entry_id, host)

    # Save entry data for platforms (remote/sensor).
    # Use the latest host value so platforms (especially remote) don't use stale IP.
    hass.data[DOMAIN][entry.entry_id] = {**entry.data, CONF_HOST: host}

    # -----------------------
    # 3. Prepare sensor coordinator (BEFORE forwarding platforms)
    # -----------------------
    # NOTE: remote platform does not require fetcher/coordinator, but sensor does.
    if "sensor" in PLATFORMS:
        opts = entry.options

        scan_interval = opts.get("scan_interval", 60)
        temp_offset = opts.get("temp_offset", entry.data.get("temp_offset", 0.0))
        humi_offset = opts.get("humi_offset", entry.data.get("humi_offset", 0.0))

        fetcher = hass.data[DOMAIN]["fetchers"].get(mac)
        if not fetcher:
            fetcher = hass.data[DOMAIN]["fetchers"][mac] = Wfirex4Fetcher(
                host,
                mac,
                temp_offset,
                humi_offset,
                scan_interval,
                entry,
                hass,
            )
        else:
            # Update existing fetcher with latest config
            fetcher.apply_config(
                host=host,
                temp_offset=temp_offset,
                humi_offset=humi_offset,
                scan_interval=scan_interval,
                entry=entry,
                hass=hass,
            )

        coordinator = hass.data[DOMAIN]["coordinators"].get(mac)
        if not coordinator:
            coordinator = hass.data[DOMAIN]["coordinators"][mac] = (
                DataUpdateCoordinator(
                    hass,
                    _LOGGER,
                    name=entry.title or mac,
                    update_interval=timedelta(seconds=scan_interval),
                    update_method=fetcher.get_sensor_data,
                )
            )
        else:
            coordinator.update_interval = timedelta(seconds=scan_interval)

        # IMPORTANT: If first refresh fails, raise ConfigEntryNotReady HERE
        # (before async_forward_entry_setups), otherwise HA will warn.
        try:
            await coordinator.async_config_entry_first_refresh()
        except Exception as err:
            raise ConfigEntryNotReady from err

    # -----------------------
    # 4. Forward platforms
    # -----------------------
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry):
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok
