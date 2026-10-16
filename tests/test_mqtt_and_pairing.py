import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from sinric_bridge.sinric_hub import LocalMQTTClient, SinricHubBridge


class TestMQTTAndPairing(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.devices_path = os.path.join(self.temp_dir, "sinric_devices.json")
        self.config_path = os.path.join(self.temp_dir, "sinric_config.json")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_mqtt_publish_state(self):
        mqtt_cli = LocalMQTTClient()
        mock_client = MagicMock()
        mqtt_cli.client = mock_client
        mqtt_cli.connected = True

        mqtt_cli.publish_state("ble", "E8:76:C3:C6:71:25", {"state": True}, retain=True)
        mock_client.publish.assert_called_once()
        topic, payload = mock_client.publish.call_args[0]
        self.assertEqual(topic, "iot-hub/ble/E8:76:C3:C6:71:25/state")
        self.assertIn('"state": true', payload)
        self.assertTrue(mock_client.publish.call_args[1].get("retain"))

    def test_mqtt_publish_event(self):
        mqtt_cli = LocalMQTTClient()
        mock_client = MagicMock()
        mqtt_cli.client = mock_client
        mqtt_cli.connected = True

        event_data = {
            "id": "evt_123",
            "protocol": "zigbee",
            "title": "Button Press",
        }
        mqtt_cli.publish_event(event_data)
        mock_client.publish.assert_called_once()
        topic, payload = mock_client.publish.call_args[0]
        self.assertEqual(topic, "iot-hub/events")
        self.assertIn('"id": "evt_123"', payload)
        self.assertFalse(mock_client.publish.call_args[1].get("retain"))

    def test_mqtt_ha_discovery_payloads(self):
        mqtt_cli = LocalMQTTClient()
        mock_client = MagicMock()
        mqtt_cli.client = mock_client
        mqtt_cli.connected = True

        # BLE switch
        dev_switch = {
            "name": "Desk Lamp Bot",
            "type": "switch",
            "protocol": "ble",
            "mac": "aa:bb:cc:dd:ee:ff",
            "sinric_id": "sid_switch",
        }
        mqtt_cli.publish_ha_discovery(dev_switch)
        call_topic = mock_client.publish.call_args[0][0]
        self.assertIn("homeassistant/switch/iot_hub/aabbccddeeff/config", call_topic)

        # Zigbee button
        dev_button = {
            "name": "Wall Button",
            "type": "button",
            "protocol": "zigbee",
            "ieee": "11:22:33:44:55:66:77:88",
            "sinric_id": "sid_btn",
        }
        mqtt_cli.publish_ha_discovery(dev_button)
        call_topic = mock_client.publish.call_args[0][0]
        self.assertIn(
            "homeassistant/sensor/iot_hub/1122334455667788_action/config", call_topic
        )

    def test_mqtt_permit_join_open_and_close(self):
        hub_mock = MagicMock()
        hub_mock.zigbee = MagicMock()
        hub_mock.loop = None
        hub_mock.event_logger = MagicMock()

        mqtt_cli = LocalMQTTClient(hub=hub_mock)
        mqtt_cli.connected = True

        # Open permit join
        msg = MagicMock()
        msg.topic = "iot-hub/permit_join"
        msg.payload = json.dumps({"duration": 120}).encode("utf-8")
        mqtt_cli._on_message(None, None, msg)

        hub_mock.zigbee.permit_join.assert_called_with(120)
        hub_mock.set_led_pairing.assert_called_once()
        hub_mock.event_logger.log.assert_called_once()

        # Close permit join
        hub_mock.reset_mock()
        msg.payload = json.dumps({"duration": 0}).encode("utf-8")
        mqtt_cli._on_message(None, None, msg)

        hub_mock.zigbee.permit_join.assert_called_with(0)
        hub_mock.set_led_normal.assert_called_once()

    def test_device_persistence_lifecycle(self):
        initial_config = {
            "sinricpro": {"app_key": "k", "app_secret": "s"},
            "devices": [
                {
                    "name": "Original Device",
                    "type": "switch",
                    "protocol": "ble",
                    "mac": "11:22:33:44:55:66",
                    "sinric_id": "sid_1",
                }
            ],
        }
        with open(self.config_path, "w") as f:
            json.dump(initial_config, f)
        with open(self.devices_path, "w") as f:
            json.dump(initial_config["devices"], f)

        with patch.dict(
            os.environ,
            {"SINRIC_CONFIG": self.config_path, "SINRIC_DEVICES": self.devices_path},
        ):
            hub = SinricHubBridge(initial_config)
            self.assertEqual(len(hub.devices), 1)

            # Add new Zigbee device
            new_zigbee = {
                "name": "Third Reality Button",
                "type": "button",
                "protocol": "zigbee",
                "ieee": "ff:ff:b4:0e:06:03:3e:a8",
                "sinric_id": "sid_btn_new",
            }
            hub.devices.append(new_zigbee)
            hub.persist_devices()

            # Verify persisted to files
            self.assertTrue(os.path.exists(self.devices_path))
            with open(self.devices_path) as f:
                saved = json.load(f)
            self.assertEqual(len(saved), 2)
            self.assertEqual(saved[1]["name"], "Third Reality Button")

            # Verify survival across a cold restart simulation
            from sinric_bridge.sinric_hub import load_config

            reloaded_cfg = load_config()
            self.assertEqual(len(reloaded_cfg["devices"]), 2)
            self.assertEqual(
                reloaded_cfg["devices"][1]["ieee"], "ff:ff:b4:0e:06:03:3e:a8"
            )

    def test_z2m_message_bridges_to_sinric(self):
        hub_mock = MagicMock()
        hub_mock.loop = None
        hub_mock.devices = [
            {
                "name": "Hallway Button",
                "type": "button",
                "protocol": "zigbee",
                "sinric_id": "sid_btn_123",
                "ieee": "ff:ff:b4:0e:06:03:3e:a8",
            }
        ]
        hub_mock.send_sensor_event = MagicMock()
        hub_mock.automation_engine = MagicMock()

        mqtt_cli = LocalMQTTClient(hub=hub_mock)
        mqtt_cli.connected = True

        # Simulate incoming Zigbee2MQTT single click message
        msg_mock = MagicMock()
        msg_mock.topic = "zigbee2mqtt/Hallway Button"
        msg_mock.payload = json.dumps({"action": "single", "battery": 95}).encode(
            "utf-8"
        )

        mqtt_cli._on_message(None, None, msg_mock)

        # Verify automation engine evaluated
        hub_mock.automation_engine.evaluate_and_execute.assert_called_once()
        evt_ctx = hub_mock.automation_engine.evaluate_and_execute.call_args[0][0]
        self.assertEqual(evt_ctx["device_id"], "Hallway Button")
        self.assertEqual(evt_ctx["property"], "action")
        self.assertEqual(evt_ctx["value"], "single")

    def test_z2m_bridge_permit_join_and_device_event(self):
        hub_mock = MagicMock()
        hub_mock.loop = None
        hub_mock.event_logger = MagicMock()
        hub_mock.z2m_permit_active = False
        hub_mock.z2m_permit_until = 0.0

        mqtt_cli = LocalMQTTClient(hub=hub_mock)
        mqtt_cli.connected = True

        # 1. Test bridge permit_join response (True)
        msg_permit = MagicMock()
        msg_permit.topic = "zigbee2mqtt/bridge/response/permit_join"
        msg_permit.payload = json.dumps(
            {"data": {"time": 180, "value": True}, "status": "ok"}
        ).encode("utf-8")
        mqtt_cli._on_message(None, None, msg_permit)

        self.assertTrue(hub_mock.z2m_permit_active)
        self.assertGreater(hub_mock.z2m_permit_until, 0)
        hub_mock.set_led_pairing.assert_called_once()

        # 2. Test bridge permit_join response (False)
        hub_mock.reset_mock()
        msg_close = MagicMock()
        msg_close.topic = "zigbee2mqtt/bridge/response/permit_join"
        msg_close.payload = json.dumps(
            {"data": {"value": False}, "status": "ok"}
        ).encode("utf-8")
        mqtt_cli._on_message(None, None, msg_close)

        self.assertFalse(hub_mock.z2m_permit_active)
        self.assertEqual(hub_mock.z2m_permit_until, 0.0)
        hub_mock.set_led_normal.assert_called_once()

        # 3. Test bridge event (device_joined)
        hub_mock.reset_mock()
        msg_event = MagicMock()
        msg_event.topic = "zigbee2mqtt/bridge/event"
        msg_event.payload = json.dumps(
            {
                "type": "device_joined",
                "data": {
                    "friendly_name": "Living Room Switch",
                    "ieee_address": "0x00124b001cd4abcd",
                },
            }
        ).encode("utf-8")
        mqtt_cli._on_message(None, None, msg_event)

        hub_mock.event_logger.log.assert_called_once()
        log_kwargs = hub_mock.event_logger.log.call_args[1]
        self.assertEqual(log_kwargs["event_type"], "device_joined")
        self.assertEqual(log_kwargs["device_name"], "Living Room Switch")
        self.assertEqual(log_kwargs["device_id"], "0x00124b001cd4abcd")


if __name__ == "__main__":
    unittest.main()
