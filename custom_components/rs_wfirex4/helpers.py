"""Helper utilities for rs_wfirex4 integration."""

import asyncio
import logging
import re
import socket
import subprocess
import time

from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo, format_mac

from .const import DEFAULT_NAME, DOMAIN, PORT

_LOGGER = logging.getLogger(__name__)

# Discovery Cache: { mac_clean: (resolved_ip, timestamp) }
_DISCOVERY_CACHE = {}
DISCOVERY_COOLDOWN = 300  # 5 minutes


def build_device_info(mac: str, name: str | None = None) -> DeviceInfo:
    """Return DeviceInfo for a device identified by its MAC."""
    return DeviceInfo(
        identifiers={(DOMAIN, mac)},
        manufacturer="RATOC Systems",
        model="RS-WFIREX4",
        name=name or build_default_name_with_mac(mac),
    )


def build_default_name_with_mac(mac: str):
    """Return Default name with last three digits of the MAC address."""
    return f"{DEFAULT_NAME} ({format_mac(mac)[-8:].replace(':', '')})"


async def get_mac_from_arp(ip: str) -> str | None:
    """Get MAC address for a given IP from the OS ARP cache/table."""
    # 1. Try Linux /proc/net/arp
    try:
        with open("/proc/net/arp", "r") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 4 and parts[0] == ip:
                    mac = parts[3]
                    if mac and mac != "00:00:00:00:00:00":
                        return mac.lower().replace("-", ":")
    except FileNotFoundError:
        # 2. Fallback to executing the arp command (e.g. for Windows/macOS local dev)
        try:
            output = await asyncio.to_thread(
                subprocess.check_output, ["arp", "-a"], stderr=subprocess.DEVNULL, timeout=2.0
            )
            text = output.decode("utf-8", errors="ignore")
            for line in text.splitlines():
                if ip in line:
                    mac_match = re.search(r"([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}", line)
                    if mac_match:
                        return mac_match.group(0).lower().replace("-", ":")
        except Exception as e:
            _LOGGER.debug("Error running fallback arp command: %s", e)
    except Exception as e:
        _LOGGER.debug("Error reading ARP table: %s", e)
    return None


async def discover_wfirex_ip(target_mac: str) -> str | None:
    """
    Broadcast a WFIREX discovery packet and resolve the IP address of the device
    with the target MAC address.
    """
    target_mac_clean = target_mac.lower().replace(":", "").replace("-", "")

    def _discover() -> list[str]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(2.0)

        try:
            sock.bind(("", 50002))
        except Exception as e:
            _LOGGER.warning("Could not bind UDP discovery socket to port 50002: %s", e)
            return []

        discovered_ips = []
        try:
            # Discovery payload: AA 00 01 1E 44
            payload = b"\xaa\x00\x01\x1e\x44"
            sock.sendto(payload, ("255.255.255.255", 50001))

            while True:
                try:
                    data, addr = sock.recvfrom(1024)
                    ip = addr[0]
                    if ip not in discovered_ips:
                        discovered_ips.append(ip)
                except socket.timeout:
                    break
        except Exception as e:
            _LOGGER.error("Error during WFIREX discovery broadcast: %s", e)
        finally:
            sock.close()

        return discovered_ips

    discovered_ips = await asyncio.to_thread(_discover)
    _LOGGER.debug("WFIREX UDP discovery returned IPs: %s", discovered_ips)

    for ip in discovered_ips:
        mac = await get_mac_from_arp(ip)
        if mac:
            mac_clean = mac.lower().replace(":", "").replace("-", "")
            if mac_clean == target_mac_clean:
                _LOGGER.debug("Discovery matched MAC %s with IP %s", target_mac, ip)
                return ip

    return None


async def resolve_ip_by_mac(hass: HomeAssistant, mac: str) -> str | None:
    """Resolve IP by MAC address using HomeAssistant's device registry or active UDP discovery."""
    mac = mac.lower()
    mac_clean = mac.replace(":", "").replace("-", "")

    # 1. Check Device Registry
    dev_reg = dr.async_get(hass)
    for device in dev_reg.devices.values():
        for conn in device.connections:
            if conn[1].lower() == mac:
                if device.ip_addresses:
                    ip = device.ip_addresses[0]
                    _LOGGER.debug("Resolved IP %s for MAC %s from device registry", ip, mac)
                    return ip

    # 2. Check Discovery Cache with Cooldown
    now = time.monotonic()
    cache_entry = _DISCOVERY_CACHE.get(mac_clean)
    if cache_entry:
        cached_ip, last_time = cache_entry
        if now - last_time < DISCOVERY_COOLDOWN:
            _LOGGER.debug(
                "Using cached IP %s for MAC %s (cooldown active, remaining: %.1fs)",
                cached_ip,
                mac,
                DISCOVERY_COOLDOWN - (now - last_time),
            )
            return cached_ip

    # 3. Perform active UDP broadcast discovery
    _LOGGER.info("Attempting active UDP broadcast discovery for MAC %s", mac)
    resolved_ip = None
    try:
        resolved_ip = await discover_wfirex_ip(mac)
    except Exception as e:
        _LOGGER.error("Failed during active UDP broadcast discovery: %s", e)

    # 4. Save to Cache
    _DISCOVERY_CACHE[mac_clean] = (resolved_ip, now)
    return resolved_ip


async def async_update_entry_host(hass: HomeAssistant, entry, new_host: str) -> None:
    """Update the stored host (IP address) in the ConfigEntry and hass.data."""
    if entry.data.get(CONF_HOST) != new_host:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_HOST: new_host}
        )
        if DOMAIN in hass.data and entry.entry_id in hass.data[DOMAIN]:
            hass.data[DOMAIN][entry.entry_id][CONF_HOST] = new_host
        _LOGGER.info("Updated host configuration for %s to %s", entry.entry_id, new_host)


async def test_connection(hass: HomeAssistant, host: str, mac: str) -> str | None:
    """
    Try connecting to host:60001.
    If fails, attempt resolve_ip_by_mac and return new IP if successful.
    Return:
      - host (str): confirmed reachable host
      - new_host (str): resolved IP when host=NG but MAC=OK
      - None → connection failed completely
    """

    # 1. First try configured host
    if host:
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, PORT), timeout=5
            )
            writer.close()
            await writer.wait_closed()
            return host
        except Exception:
            _LOGGER.debug("Connection test failed for %s", host)

    # 2. Resolve by MAC (fallback)
    if mac:
        try:
            new_ip = await resolve_ip_by_mac(hass, mac)
            if new_ip:
                _LOGGER.warning("Resolved new IP %s for MAC %s", new_ip, mac)
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(new_ip, PORT), timeout=5
                )
                writer.close()
                await writer.wait_closed()
                return new_ip
        except Exception:
            _LOGGER.debug("Connection test via MAC %s failed", mac)

    return None
