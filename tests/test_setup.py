"""Load and unload the actual integration and all five HA entity platforms."""

import shutil
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from homeassistant import auth, loader
from homeassistant.config_entries import ConfigEntries, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.bololo.const import DOMAIN


@contextmanager
def isolated_config_directory():
    # Python's 0700 Windows temporary-dir ACL excludes the sandbox's test token.
    parent = Path(__file__).resolve().parent
    directory = parent / f"bololo-ha-test-{uuid4().hex}"
    directory.mkdir()
    try:
        yield str(directory)
    finally:
        if directory.resolve().parent != parent:
            raise RuntimeError("Refusing cleanup outside the test directory")
        shutil.rmtree(directory)


class FullSetupTests(unittest.IsolatedAsyncioTestCase):
    async def test_actual_platform_forwarding_and_unload(self):
        # HA's disk writer uses POSIX fchmod; persistence is outside this test.
        with (
            isolated_config_directory() as config_dir,
            patch("homeassistant.helpers.storage.Store._async_write_data", new=AsyncMock()),
        ):
            source = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
            shutil.copytree(source, Path(config_dir) / "custom_components" / DOMAIN)
            hass = HomeAssistant(config_dir)
            loader.async_setup(hass)
            hass.config_entries = ConfigEntries(hass, {})
            await er.async_load(hass)
            await dr.async_load(hass)
            hass.auth = await auth.auth_manager_from_config(hass, [], [])
            entry = ConfigEntry(
                domain=DOMAIN,
                title="Test BOLOLO account",
                data={"username": "test", "password": "secret", "country_code": "86"},
                options={},
                unique_id="account-1",
                version=1,
                minor_version=1,
                source="user",
                discovery_keys=MappingProxyType({}),
            )
            product_key = "k1mvp9K2mCI000000000000000000000"
            night_mode_unique_id = f"{product_key}_aabbccddeeff_night_mode"
            registry = er.async_get(hass)
            registry.async_get_or_create(
                "select",
                DOMAIN,
                night_mode_unique_id,
                config_entry=entry,
                disabled_by=er.RegistryEntryDisabler.INTEGRATION,
            )
            device = {
                "productKey": product_key,
                "mac": "AA:BB:CC:DD:EE:FF",
                "name": "Kitchen warmer",
            }
            cabinet = {
                "productKey": "k1mvpUrX2eb000000000000000000000",
                "mac": "11:22:33:44:55:66",
                "name": "Kitchen cabinet",
            }
            client = SimpleNamespace(
                uid="account-1",
                async_login=AsyncMock(),
                async_get_devices=AsyncMock(return_value=[device, cabinet]),
                async_get_status=AsyncMock(
                    return_value={
                        "switch": True,
                        "temp_set": 40,
                        "temp_current": 39,
                        "fault": 0.0,
                        "error": 0.0,
                        "status": 1,
                        "work_mode": 0,
                        "auto_switch": False,
                        "night_mode": 0,
                        "storage_time": 4320,
                        "warm_storage_time": 5,
                        "pattern": "tap_water",
                        "status_time": "2026-11-10 12:00:00",
                    }
                ),
                async_control=AsyncMock(),
            )
            try:
                with (
                    patch("custom_components.bololo.BololoClient", return_value=client),
                    patch("custom_components.bololo.async_get_clientsession"),
                    patch("custom_components.bololo._create_lan_client", return_value=None),
                ):
                    await hass.config_entries.async_add(entry)
                    await hass.async_block_till_done()
                self.assertEqual(entry.state, ConfigEntryState.LOADED)
                coordinator = hass.data[DOMAIN][entry.entry_id]
                entries = er.async_entries_for_config_entry(registry, entry.entry_id)
                self.assertTrue(entries)
                self.assertEqual(
                    {item.domain for item in entries},
                    {"switch", "number", "select", "sensor", "binary_sensor"},
                )
                power = next(item for item in entries if item.unique_id.endswith("_switch"))
                self.assertEqual(hass.states.get(power.entity_id).state, "on")
                night_mode = next(
                    item
                    for item in entries
                    if item.unique_id == night_mode_unique_id and item.domain == "switch"
                )
                self.assertIsNone(night_mode.disabled_by)
                self.assertEqual(hass.states.get(night_mode.entity_id).state, "off")
                target = next(item for item in entries if item.unique_id.endswith("_temp_set"))
                self.assertEqual(hass.states.get(target.entity_id).state, "40")
                fault = next(item for item in entries if item.unique_id.endswith("_fault"))
                self.assertEqual(hass.states.get(fault.entity_id).state, "0")
                water_total = next(
                    item for item in entries if item.unique_id.endswith("aabbccddeeff_record")
                )
                self.assertEqual(hass.states.get(water_total.entity_id).state, "unknown")
                error = next(item for item in entries if item.unique_id.endswith("_error"))
                self.assertEqual(hass.states.get(error.entity_id).state, "0")
                storage = next(
                    item for item in entries if item.unique_id.endswith("112233445566_storage_time")
                )
                self.assertEqual(hass.states.get(storage.entity_id).state, "4320")
                self.assertEqual(
                    hass.states.get(storage.entity_id).attributes["unit_of_measurement"], "min"
                )
                source_select = next(
                    item for item in entries if item.unique_id.endswith("_pattern")
                )
                await hass.services.async_call(
                    "switch", "turn_off", {"entity_id": power.entity_id}, blocking=True
                )
                client.async_control.assert_awaited_with(device, {"switch": False})
                for service, value in (("turn_on", 1), ("turn_off", 0)):
                    await hass.services.async_call(
                        "switch", service, {"entity_id": night_mode.entity_id}, blocking=True
                    )
                    client.async_control.assert_awaited_with(device, {"night_mode": value})
                    sent = client.async_control.await_args.args[1]["night_mode"]
                    self.assertIs(type(sent), int)
                client.async_get_status.return_value["night_mode"] = 1
                await coordinator.async_refresh()
                self.assertEqual(hass.states.get(night_mode.entity_id).state, "on")
                await hass.services.async_call(
                    "number",
                    "set_value",
                    {"entity_id": target.entity_id, "value": 41},
                    blocking=True,
                )
                client.async_control.assert_awaited_with(device, {"temp_set": 41})
                await hass.services.async_call(
                    "select",
                    "select_option",
                    {"entity_id": source_select.entity_id, "option": "直饮水"},
                    blocking=True,
                )
                client.async_control.assert_awaited_with(device, {"pattern": "pure_water"})
                cabinet_history = next(
                    item for item in entries if item.unique_id.endswith("_sterilize_history")
                )
                self.assertEqual(hass.states.get(cabinet_history.entity_id).state, "0")
                client.async_get_status.return_value["status"] = 2
                await coordinator.async_refresh()
                self.assertEqual(hass.states.get(cabinet_history.entity_id).state, "0")
                client.async_get_status.return_value["auto_switch"] = True
                await coordinator.async_refresh()
                self.assertEqual(hass.states.get(cabinet_history.entity_id).state, "1")
                client.async_get_status.return_value.update(status=1, auto_switch=False)
                await coordinator.async_refresh()
                state = hass.states.get(cabinet_history.entity_id)
                self.assertEqual(state.state, "1")
                self.assertEqual(state.attributes["records"][0]["outcome"], "ended")
                self.assertFalse(state.attributes["cloud_sync_supported"])
                history_client = SimpleNamespace(
                    async_get_water_history=AsyncMock(
                        return_value={
                            "records": [
                                {"id": index, "date": 1000 + index, "data": '{"waterOutput":120}'}
                                for index in range(80)
                            ],
                            "total": 80,
                        }
                    )
                )
                await coordinator.cloud_history.async_sync(device, history_client)
                coordinator.async_update_listeners()
                state = hass.states.get(water_total.entity_id)
                self.assertEqual(float(state.state), 9600)
                self.assertTrue(state.attributes["total_volume_complete"])
                self.assertEqual(state.attributes["synced_count"], 80)
                self.assertEqual(state.attributes["oldest_record_date"], 1000)
                self.assertTrue(coordinator._listeners)
                self.assertTrue(await hass.config_entries.async_unload(entry.entry_id))
                await hass.async_block_till_done()
                self.assertNotIn(entry.entry_id, hass.data[DOMAIN])
                self.assertFalse(coordinator._listeners)
                self.assertIsNone(coordinator._unsub_refresh)
            finally:
                await hass.async_stop(force=True)


if __name__ == "__main__":
    unittest.main()
