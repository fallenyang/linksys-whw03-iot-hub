"""Unit tests for services/sinric_service.py (Sinric Pro cloud upstream connector)."""

import base64
import hashlib
import hmac
import json
import os
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock

from services.sinric_service import SinricService


class TestSinricService(unittest.IsolatedAsyncioTestCase):
    """Test suite for SinricService cloud bridge."""

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.test_dir.name, "config.json")

        self.sample_config = {
            "sinricpro": {
                "app_key": "dummy_app_key",
                "app_secret": "my_secret_token",
            },
            "devices": [
                {
                    "name": "Porch Switch",
                    "ieee": "00:12:4b:00:11:22:33:44",
                    "protocol": "zigbee",
                    "type": "switch",
                    "sinric_id": "sinric_sw_1",
                },
                {
                    "name": "Office Bot",
                    "mac": "AA:BB:CC:11:22:33",
                    "protocol": "ble",
                    "type": "switch",
                    "sinric_id": "sinric_bot_2",
                },
            ],
        }
        with open(self.config_path, "w") as f:
            json.dump(self.sample_config, f)

    def tearDown(self):
        self.test_dir.cleanup()

    def test_message_signature(self):
        """Verify HMAC-SHA256 signature conforms to Sinric Pro protocol specifications."""
        svc = SinricService(config_path=self.config_path)
        payload = {
            "action": "setPowerState",
            "deviceId": "sinric_sw_1",
            "value": {"state": "On"},
        }
        signed_raw = svc.sign_message(payload)
        signed_dict = json.loads(signed_raw)

        self.assertIn("signature", signed_dict)
        self.assertIn("HMAC", signed_dict["signature"])

        # Manually compute expected HMAC
        payload_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        expected_sig = base64.b64encode(
            hmac.new(b"my_secret_token", payload_bytes, hashlib.sha256).digest()
        ).decode()
        self.assertEqual(signed_dict["signature"]["HMAC"], expected_sig)

    async def test_handle_cloud_set_power_state_zigbee(self):
        """Verify cloud setPowerState command forwards to zigbee2mqtt/<device>/set."""
        svc = SinricService(config_path=self.config_path)
        svc.mqtt_client = MagicMock()
        svc.mqtt_connected = True

        mock_ws = AsyncMock()

        cloud_msg = json.dumps({
            "action": "setPowerState",
            "payload": {
                "deviceId": "sinric_sw_1",
                "value": {"state": "On"},
            },
        })

        await svc.handle_cloud_message(mock_ws, cloud_msg)

        # Verify MQTT publish
        svc.mqtt_client.publish.assert_called_with(
            "zigbee2mqtt/Porch Switch/set",
            json.dumps({"state": "ON"}),
        )

        # Verify WebSocket response
        self.assertTrue(mock_ws.send.called)
        resp_json = json.loads(mock_ws.send.call_args[0][0])
        self.assertEqual(resp_json["header"]["responseFor"], "setPowerState")
        self.assertTrue(resp_json["payload"]["success"])

    async def test_handle_cloud_set_power_state_ble(self):
        """Verify cloud setPowerState command forwards to iot-hub/ble/<mac>/set."""
        svc = SinricService(config_path=self.config_path)
        svc.mqtt_client = MagicMock()
        svc.mqtt_connected = True

        mock_ws = AsyncMock()

        cloud_msg = json.dumps({
            "action": "setPowerState",
            "payload": {
                "deviceId": "sinric_bot_2",
                "value": {"state": "Off"},
            },
        })

        await svc.handle_cloud_message(mock_ws, cloud_msg)

        # Verify MQTT publish for BLE
        svc.mqtt_client.publish.assert_called_with(
            "iot-hub/ble/AA:BB:CC:11:22:33/set",
            json.dumps({"state": "OFF", "action": "off"}),
        )

    async def test_send_sensor_event(self):
        """Verify send_sensor_event formats and sends payload."""
        svc = SinricService(config_path=self.config_path)
        mock_ws = AsyncMock()
        svc.ws = mock_ws

        success = await svc.send_sensor_event("sinric_sw_1", "motion", {"state": "detected"})
        self.assertTrue(success)
        self.assertTrue(mock_ws.send.called)
        sent_dict = json.loads(mock_ws.send.call_args[0][0])
        self.assertEqual(sent_dict["payload"]["action"], "motion")
        self.assertEqual(sent_dict["payload"]["deviceId"], "sinric_sw_1")


if __name__ == "__main__":
    unittest.main()
