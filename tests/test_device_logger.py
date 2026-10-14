import json
import os
import shutil
import tempfile
import unittest

from sinric_bridge.sinric_hub import DeviceEventLogger


class TestDeviceEventLogger(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.storage_path = os.path.join(self.temp_dir, "test_events.json")

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_initial_state_empty(self):
        logger = DeviceEventLogger(storage_path=self.storage_path)
        self.assertEqual(logger.get_events(), [])

    def test_log_event_and_persist(self):
        logger = DeviceEventLogger(storage_path=self.storage_path)
        evt = logger.log(
            device_name="Front Door Button",
            device_id="00:12:4b:00:23:45:67:89",
            protocol="zigbee",
            event_type="button_press",
            title="Doorbell Button Pressed",
            detail="Physical button click detected.",
            status="success",
            icon="🔔",
        )
        self.assertEqual(len(logger.get_events()), 1)
        self.assertEqual(evt["device_name"], "Front Door Button")
        self.assertEqual(evt["protocol"], "zigbee")
        self.assertTrue(os.path.exists(self.storage_path))

        with open(self.storage_path) as f:
            persisted = json.load(f)
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0]["id"], evt["id"])

    def test_reverse_chronological_ordering(self):
        logger = DeviceEventLogger(storage_path=self.storage_path)
        logger.log("Dev1", "id1", "ble", "motion", "Motion 1")
        logger.log("Dev2", "id2", "ble", "motion", "Motion 2")
        events = logger.get_events()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0]["device_name"], "Dev2")
        self.assertEqual(events[1]["device_name"], "Dev1")

    def test_max_events_rolling_cap(self):
        logger = DeviceEventLogger(storage_path=self.storage_path)
        for i in range(250):
            logger.log(f"Dev{i}", f"id{i}", "zigbee", "ping", f"Ping {i}")
        events = logger.get_events()
        self.assertEqual(len(events), DeviceEventLogger.MAX_EVENTS)
        self.assertEqual(events[0]["device_name"], "Dev249")
        self.assertEqual(events[-1]["device_name"], "Dev50")

    def test_clear_events(self):
        logger = DeviceEventLogger(storage_path=self.storage_path)
        logger.log("Dev1", "id1", "zigbee", "press", "Press")
        self.assertEqual(len(logger.get_events()), 1)
        logger.clear()
        self.assertEqual(logger.get_events(), [])
        with open(self.storage_path) as f:
            persisted = json.load(f)
        self.assertEqual(persisted, [])

    def test_corrupted_file_recovery(self):
        with open(self.storage_path, "w") as f:
            f.write("{invalid json[[[")
        logger = DeviceEventLogger(storage_path=self.storage_path)
        self.assertEqual(logger.get_events(), [])
        logger.log("Dev1", "id1", "cloud", "command", "Voice Command")
        self.assertEqual(len(logger.get_events()), 1)


if __name__ == "__main__":
    unittest.main()
