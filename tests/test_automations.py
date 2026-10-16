import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock

from sinric_bridge.sinric_hub import LocalAutomationEngine


class TestLocalAutomationEngine(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.rules_path = os.path.join(self.temp_dir, "test_automations.json")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_initial_state_empty(self):
        engine = LocalAutomationEngine(storage_path=self.rules_path)
        self.assertEqual(engine.get_rules(), [])

    def test_save_and_reload_rule(self):
        engine = LocalAutomationEngine(storage_path=self.rules_path)
        rule = {
            "id": "rule_doorbell_bot",
            "name": "Doorbell presses SwitchBot Bot",
            "enabled": True,
            "trigger": {
                "protocol": "zigbee",
                "device_id": "Hallway Button",
                "property": "action",
                "value": "single",
            },
            "actions": [
                {
                    "type": "ble_bot",
                    "target": "e8:76:c3:c6:71:25",
                    "value": True,
                }
            ],
        }
        saved = engine.save_rule(rule)
        self.assertEqual(saved["id"], "rule_doorbell_bot")
        self.assertEqual(len(engine.get_rules()), 1)

        # Verify atomic persistence to JSON file
        self.assertTrue(os.path.exists(self.rules_path))
        with open(self.rules_path) as f:
            persisted = json.load(f)
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0]["name"], "Doorbell presses SwitchBot Bot")

        # Simulate cold restart: instantiate new engine pointing to same storage
        engine2 = LocalAutomationEngine(storage_path=self.rules_path)
        self.assertEqual(len(engine2.get_rules()), 1)
        self.assertEqual(engine2.get_rules()[0]["id"], "rule_doorbell_bot")

    def test_toggle_and_delete_rule(self):
        engine = LocalAutomationEngine(storage_path=self.rules_path)
        rule = {"id": "r1", "name": "Rule 1", "enabled": True}
        engine.save_rule(rule)

        # Toggle to disabled
        self.assertTrue(engine.toggle_rule("r1", False))
        self.assertFalse(engine.get_rule("r1")["enabled"])

        # Delete rule
        self.assertTrue(engine.delete_rule("r1"))
        self.assertEqual(engine.get_rules(), [])
        self.assertFalse(engine.delete_rule("r1"))

    def test_evaluate_and_trigger_cross_protocol(self):
        hub_mock = MagicMock()
        hub_mock.loop = None
        hub_mock.event_logger = MagicMock()
        hub_mock.mqtt_client = MagicMock()

        engine = LocalAutomationEngine(hub=hub_mock, storage_path=self.rules_path)
        rule = {
            "id": "auto_motion_light",
            "name": "Night Motion turns on Zigbee Lamp",
            "enabled": True,
            "trigger": {
                "protocol": "ble",
                "device_id": "B0:E9:FE:57:8D:D6",
                "property": "motion",
                "value": True,
            },
            "conditions": [
                {"property": "light", "op": "==", "value": "dark"}
            ],
            "actions": [
                {
                    "type": "zigbee_set",
                    "target": "Hallway Lamp",
                    "value": True,
                }
            ],
        }
        engine.save_rule(rule)

        # 1. Event where light is bright -> should NOT trigger
        evt_day = {
            "protocol": "ble",
            "device_id": "B0:E9:FE:57:8D:D6",
            "device_name": "Hallway Motion",
            "property": "motion",
            "value": True,
            "motion": True,
            "light": "bright",
        }
        res_day = engine.evaluate_and_execute(evt_day)
        self.assertEqual(len(res_day), 0)

        # 2. Event where motion is True and light is dark -> should trigger!
        evt_night = {
            "protocol": "ble",
            "device_id": "B0:E9:FE:57:8D:D6",
            "device_name": "Hallway Motion",
            "property": "motion",
            "value": True,
            "motion": True,
            "light": "dark",
        }
        res_night = engine.evaluate_and_execute(evt_night)
        self.assertEqual(len(res_night), 1)
        self.assertEqual(res_night[0]["id"], "auto_motion_light")

        # Verify action dispatched to MQTT and audit logged
        hub_mock.event_logger.log.assert_called_once()
        log_call = hub_mock.event_logger.log.call_args[1]
        self.assertEqual(log_call["protocol"], "automation")
        self.assertEqual(log_call["status"], "success")

    def test_evaluate_zigbee_to_ble_bot(self):
        hub_mock = MagicMock()
        hub_mock.loop = None
        hub_mock.event_logger = MagicMock()
        hub_mock.trigger_ble_bot = MagicMock()

        engine = LocalAutomationEngine(hub=hub_mock, storage_path=self.rules_path)
        rule = {
            "id": "btn_bot",
            "name": "Button clicks Bot",
            "enabled": True,
            "trigger": {
                "protocol": "zigbee",
                "device_id": "Hallway Button",
                "property": "action",
                "value": "single",
            },
            "actions": [
                {
                    "type": "ble_bot",
                    "target": "e8:76:c3:c6:71:25",
                    "value": True,
                }
            ],
        }
        engine.save_rule(rule)

        evt_btn = {
            "protocol": "zigbee",
            "device_id": "Hallway Button",
            "device_name": "Hallway Button",
            "property": "action",
            "value": "single",
        }
        res = engine.evaluate_and_execute(evt_btn)
        self.assertEqual(len(res), 1)
        hub_mock.event_logger.log.assert_called_once()

    def test_evaluate_zigbee_to_ble_bulb(self):
        hub_mock = MagicMock()
        hub_mock.loop = None
        hub_mock.event_logger = MagicMock()
        hub_mock.trigger_ble_device = MagicMock()

        engine = LocalAutomationEngine(hub=hub_mock, storage_path=self.rules_path)
        rule = {
            "id": "btn_bulb",
            "name": "Button turns on Govee Bulb",
            "enabled": True,
            "trigger": {
                "protocol": "zigbee",
                "device_id": "Hallway Button",
                "property": "action",
                "value": "single",
            },
            "actions": [
                {
                    "type": "ble_bulb",
                    "target": "D6:50:84:46:66:30",
                    "profile": "bulb_govee",
                    "command": "on",
                    "brightness": 80,
                }
            ],
        }
        engine.save_rule(rule)

        evt = {
            "protocol": "zigbee",
            "device_id": "Hallway Button",
            "device_name": "Hallway Button",
            "property": "action",
            "value": "single",
        }
        res = engine.evaluate_and_execute(evt)
        self.assertEqual(len(res), 1)
        hub_mock.trigger_ble_device.assert_called_once_with(
            "D6:50:84:46:66:30",
            action="on",
            profile="bulb_govee",
            brightness=80,
        )

    def test_evaluate_zigbee_to_ble_plug(self):
        hub_mock = MagicMock()
        hub_mock.loop = None
        hub_mock.event_logger = MagicMock()
        hub_mock.trigger_ble_device = MagicMock()

        engine = LocalAutomationEngine(hub=hub_mock, storage_path=self.rules_path)
        rule = {
            "id": "btn_plug",
            "name": "Motion turns off Tuya Plug",
            "enabled": True,
            "trigger": {
                "protocol": "ble",
                "device_id": "B0:E9:FE:57:8D:D6",
                "property": "motion",
                "value": False,
            },
            "actions": [
                {
                    "type": "ble_plug",
                    "target": "38:2C:E5:58:FB:01",
                    "command": "off",
                }
            ],
        }
        engine.save_rule(rule)

        evt = {
            "protocol": "ble",
            "device_id": "B0:E9:FE:57:8D:D6",
            "device_name": "Motion Sensor",
            "property": "motion",
            "value": False,
            "motion": False,
        }
        res = engine.evaluate_and_execute(evt)
        self.assertEqual(len(res), 1)
        hub_mock.trigger_ble_device.assert_called_once_with(
            "38:2C:E5:58:FB:01",
            action="off",
            profile="tuya_ble",
        )


if __name__ == "__main__":
    unittest.main()
