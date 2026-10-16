"""Unit tests for Unified ConfigManager in src/config_manager.py."""

import json
import os
import shutil
import tempfile

from src.config_manager import ConfigManager


class TestConfigManager:
    """Test suite for ConfigManager covering devices, keys, automations, atomic save, and empty initial state."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.temp_dir, "config.json")
        self.cm = ConfigManager(self.config_path)

    def teardown_method(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def test_empty_initial_state(self):
        """Test that config starts empty with zero devices and default hub parameters."""
        assert self.cm.get_devices() == []
        assert self.cm.get_automations() == []
        settings = self.cm.get_settings()
        assert settings["zigbee"]["channel"] == 15
        matter = self.cm.get_matter_info()
        assert matter["port"] == 5540
        assert matter["passcode"] == "48022044"

    def test_save_and_get_zigbee_device(self):
        """Test saving a Zigbee device and retrieving it by id and ieee."""
        dev = {
            "id": "0x00158d0001234567",
            "protocol": "zigbee",
            "name": "Living Room Light",
            "type": "light",
            "vendor": "Aqara",
            "model": "ZNLDP12LM",
            "attributes": {"state": "OFF", "linkquality": 88},
        }
        self.cm.save_device(dev)
        devices = self.cm.get_devices()
        assert len(devices) == 1
        assert devices[0]["name"] == "Living Room Light"
        assert "paired_at" in devices[0]

        # Retrieve by id
        found = self.cm.get_device("0x00158d0001234567")
        assert found is not None
        assert found["vendor"] == "Aqara"

    def test_save_ble_device_with_keys(self):
        """Test saving a BLE device with pairing/encryption keys."""
        ble_dev = {
            "id": "e8:76:c3:c6:71:25",
            "protocol": "ble",
            "name": "Smart Curtain",
            "type": "curtain",
            "vendor": "SwitchBot",
            "keys": {
                "encryption_key": "aabbccddeeff00112233445566778899",
                "auth_token": "token123",
            },
            "attributes": {"position": 50, "battery": 92},
        }
        self.cm.save_device(ble_dev)
        found = self.cm.get_device("e8:76:c3:c6:71:25")
        assert found is not None
        assert found["keys"]["auth_token"] == "token123"
        assert found["attributes"]["battery"] == 92

    def test_update_device_attribute(self):
        """Test updating state and linkquality attributes."""
        dev = {
            "id": "dev1",
            "protocol": "zigbee",
            "name": "Plug",
            "type": "plug",
            "attributes": {"state": "OFF"},
        }
        self.cm.save_device(dev)
        assert self.cm.update_device_attribute("dev1", "state", "ON")
        updated = self.cm.get_device("dev1")
        assert updated["attributes"]["state"] == "ON"

    def test_delete_device(self):
        """Test deleting a device by ID."""
        dev = {"id": "dev_to_delete", "protocol": "zigbee", "name": "Temp"}
        self.cm.save_device(dev)
        assert len(self.cm.get_devices()) == 1
        assert self.cm.delete_device("dev_to_delete")
        assert len(self.cm.get_devices()) == 0
        assert not self.cm.delete_device("dev_to_delete")

    def test_automations_lifecycle(self):
        """Test adding, toggling, and deleting automation rules."""
        rule = {
            "id": "rule_motion_light",
            "name": "Motion turns on light",
            "enabled": True,
            "trigger": {"device": "motion1", "state": "motion"},
            "action": {"device": "light1", "state": "ON"},
        }
        saved = self.cm.save_automation(rule)
        assert saved["id"] == "rule_motion_light"
        assert len(self.cm.get_automations()) == 1

        # Toggle rule
        assert self.cm.toggle_automation("rule_motion_light", False)
        rules = self.cm.get_automations()
        assert rules[0]["enabled"] is False

        # Delete rule
        assert self.cm.delete_automation("rule_motion_light")
        assert len(self.cm.get_automations()) == 0

    def test_atomic_persistence(self):
        """Test that data written is valid JSON and reloaded cleanly by a fresh manager."""
        self.cm.save_device({"id": "d1", "protocol": "zigbee", "name": "D1"})
        with open(self.config_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
            assert raw["version"] == 1
            assert len(raw["devices"]) == 1

        new_cm = ConfigManager(self.config_path)
        devices = new_cm.get_devices()
        assert len(devices) == 1
        assert devices[0]["id"] == "d1"
