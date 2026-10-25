"""Unit tests for bridge/ble_bridge.py (BLEBridge daemon & Theengs integration)."""

import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from bridge.ble_bridge import BLEBridge


class TestBLEBridge(unittest.IsolatedAsyncioTestCase):
    """Test suite for BLEBridge daemon and telemetry parsing."""

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.test_dir.name, "config.json")
        self.sensor_file = os.path.join(self.test_dir.name, "sensor_state.json")

        self.sample_config = {
            "devices": [
                {
                    "name": "Hallway Motion",
                    "mac": "AA:BB:CC:DD:EE:FF",
                    "protocol": "ble",
                    "type": "motion",
                },
                {
                    "name": "Study Bot",
                    "mac": "11:22:33:44:55:66",
                    "protocol": "ble",
                    "type": "switch",
                    "profile": "switchbot",
                },
            ]
        }
        with open(self.config_path, "w") as f:
            json.dump(self.sample_config, f)

    def tearDown(self):
        self.test_dir.cleanup()

    def test_decode_motion_payload(self):
        """Verify SwitchBot motion sensor SCAN_RSP payload decoding."""
        bridge = BLEBridge(config_path=self.config_path)

        # Mock payload containing 3dfd service data:
        # 0x02, 0x01, 0x06 (Flags)
        # 0x09, 0x16, 0x3d, 0xfd, 0x73, 0x40, 0x64, 0x00, 0x00, 0x02
        # (UUID 0xFD3D, model 's'=0x73, status bit 6=1 (motion), battery=100%, light=2 (bright))
        payload = bytes.fromhex("02010609163dfd734064000002")
        is_motion, battery, light = bridge.decode_motion_payload(payload)

        self.assertTrue(is_motion)
        self.assertEqual(battery, 100)
        self.assertEqual(light, "bright")

        # Clear motion payload (bit 6 = 0, light = 1 -> dark)
        payload_clear = bytes.fromhex("02010609163dfd730055000001")
        is_motion2, battery2, light2 = bridge.decode_motion_payload(payload_clear)
        self.assertFalse(is_motion2)
        self.assertEqual(battery2, 85)
        self.assertEqual(light2, "dark")

    def test_publish_telemetry_caching_and_matter_bridge(self):
        """Verify telemetry is cached to JSON and bridged to Matterbridge topic."""
        with patch("bridge.ble_bridge.SENSOR_STATE_FILE", self.sensor_file):
            bridge = BLEBridge(config_path=self.config_path)
            bridge.mqtt_client = MagicMock()
            bridge.mqtt_connected = True

            bridge.publish_telemetry("AA:BB:CC:DD:EE:FF", {"motion": True, "battery": 95})

            # Check cache file
            self.assertTrue(os.path.exists(self.sensor_file))
            with open(self.sensor_file, "r") as f:
                data = json.load(f)
            self.assertIn("AA:BB:CC:DD:EE:FF", data)
            self.assertTrue(data["AA:BB:CC:DD:EE:FF"]["motion"])
            self.assertEqual(data["AA:BB:CC:DD:EE:FF"]["battery"], 95)

            # Check MQTT publishes:
            # 1. State topic: iot-hub/ble/AA:BB:CC:DD:EE:FF/state
            # 2. Matterbridge topic: zigbee2mqtt/Hallway Motion
            calls = bridge.mqtt_client.publish.call_args_list
            topics = [c[0][0] for c in calls]
            self.assertIn("iot-hub/ble/AA:BB:CC:DD:EE:FF/state", topics)
            self.assertIn("zigbee2mqtt/Hallway Motion", topics)

    async def test_handle_actuator_command(self):
        """Verify outgoing actuation executes ble_ctl."""
        bridge = BLEBridge(config_path=self.config_path)

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(return_value=(b"Success", b""))

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc) as mock_exec:
            success = await bridge.handle_actuator_command("11:22:33:44:55:66", {"action": "press"})
            self.assertTrue(success)
            self.assertTrue(mock_exec.called)
            args = mock_exec.call_args[0]
            self.assertIn("--mac", args)
            self.assertIn("11:22:33:44:55:66", args)
            self.assertIn("--action", args)
            self.assertIn("press", args)

    def test_matterbridge_device_definitions_and_sync(self):
        """Verify BLE devices are formatted with Matterbridge-compatible Z2M definitions."""
        bridge = BLEBridge(config_path=self.config_path)
        bridge.mqtt_client = MagicMock()
        bridge.mqtt_connected = True

        # Test definition generator for switch
        bot_def = bridge.generate_ble_matter_definition({
            "name": "Study Bot",
            "mac": "11:22:33:44:55:66",
            "type": "switch",
        })
        self.assertEqual(bot_def["friendly_name"], "Study Bot")
        self.assertEqual(bot_def["ieee_address"], "0x112233445566")
        self.assertEqual(bot_def["definition"]["exposes"][0]["type"], "switch")

        # Test definition generator for motion sensor
        motion_def = bridge.generate_ble_matter_definition({
            "name": "Hallway Motion",
            "mac": "AA:BB:CC:DD:EE:FF",
            "type": "motion",
        })
        self.assertEqual(motion_def["definition"]["exposes"][0]["name"], "occupancy")

        # Test sync into zigbee2mqtt/bridge/devices
        existing_z2m = [
            {"friendly_name": "Coordinator", "type": "Coordinator"}
        ]
        bridge.sync_matterbridge_devices(existing_z2m)

        self.assertTrue(bridge.mqtt_client.publish.called)
        call_args = bridge.mqtt_client.publish.call_args
        topic = call_args[0][0]
        payload = json.loads(call_args[0][1])

        self.assertEqual(topic, "zigbee2mqtt/bridge/devices")
        names = [d["friendly_name"] for d in payload]
        self.assertIn("Coordinator", names)
        self.assertIn("Hallway Motion", names)
        self.assertIn("Study Bot", names)


if __name__ == "__main__":
    unittest.main()
