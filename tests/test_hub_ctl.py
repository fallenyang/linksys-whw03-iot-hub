"""Unit tests for hub_ctl utility commands."""

import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from src.config_manager import ConfigManager


class TestHubCtlCommands(unittest.TestCase):
    """Test suite for hub_ctl CLI commands."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.temp_dir, "config.json")
        self.cm = ConfigManager(self.config_path)

    def tearDown(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def test_hub_ctl_get_and_save_config(self):
        """Test hub_ctl get-config and save-config via ConfigManager."""
        with patch.dict(os.environ, {"IOT_HUB_CONFIG_PATH": self.config_path}):
            # Test empty devices list
            self.assertEqual(self.cm.get_devices(), [])

            # Save device via config manager
            self.cm.save_device(
                {"id": "test_switch", "protocol": "zigbee", "name": "Switch 1"}
            )
            devs = self.cm.get_devices()
            self.assertEqual(len(devs), 1)
            self.assertEqual(devs[0]["name"], "Switch 1")

    def test_hub_ctl_device_removal(self):
        """Test device deletion."""
        with patch.dict(os.environ, {"IOT_HUB_CONFIG_PATH": self.config_path}):
            self.cm.save_device(
                {"id": "removable_device", "protocol": "zigbee", "name": "Plug"}
            )
            self.assertTrue(self.cm.delete_device("removable_device"))
            self.assertEqual(self.cm.get_devices(), [])


if __name__ == "__main__":
    unittest.main()
