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

    def test_sqlite_persistence_and_filtering(self):
        logger = DeviceEventLogger(storage_path=self.storage_path)
        logger.log(
            "Front Door Button", "zigbee_1", "zigbee", "button_press", "Doorbell Click"
        )
        logger.log("SwitchBot Bot", "ble_bot_1", "ble", "bot_action", "Bot Pressed")
        logger.log("Motion Sensor", "ble_motion_1", "ble", "motion", "Motion Detected")
        logger.log(
            "Cloud Gateway", "cloud_gw", "cloud", "cloud_connected", "Cloud Online"
        )

        # Test total events
        all_events = logger.get_events(limit=10)
        self.assertEqual(len(all_events), 4)

        # Test protocol filtering
        ble_events = logger.get_events(protocol="ble")
        self.assertEqual(len(ble_events), 2)
        for evt in ble_events:
            self.assertEqual(evt["protocol"], "ble")

        zigbee_events = logger.get_events(protocol="zigbee")
        self.assertEqual(len(zigbee_events), 1)
        self.assertEqual(zigbee_events[0]["device_id"], "zigbee_1")

        # Test device ID filtering
        bot_events = logger.get_events(device_id="ble_bot_1")
        self.assertEqual(len(bot_events), 1)
        self.assertEqual(bot_events[0]["device_name"], "SwitchBot Bot")

    def test_sqlite_stats(self):
        logger = DeviceEventLogger(storage_path=self.storage_path)
        logger.log("Btn", "z1", "zigbee", "press", "Press 1")
        logger.log("Btn", "z1", "zigbee", "press", "Press 2")
        logger.log("Bot", "b1", "ble", "action", "Bot on")

        stats = logger.get_stats()
        self.assertEqual(stats["total_events"], 3)
        self.assertEqual(stats["by_protocol"]["zigbee"], 2)
        self.assertEqual(stats["by_protocol"]["ble"], 1)

    def test_sqlite_auto_pruning(self):
        logger = DeviceEventLogger(storage_path=self.storage_path)
        original_cap = logger.MAX_SQLITE_EVENTS
        logger.MAX_SQLITE_EVENTS = 20  # Set lower cap for test
        try:
            for i in range(35):
                logger.log(f"Dev{i}", f"id{i}", "zigbee", "ping", f"Ping {i}")
            stats = logger.get_stats()
            self.assertEqual(stats["total_events"], 20)
            events = logger.get_events(limit=50)
            self.assertEqual(len(events), 20)
            # Most recent event should be Dev34, oldest kept should be Dev15
            self.assertEqual(events[0]["device_name"], "Dev34")
            self.assertEqual(events[-1]["device_name"], "Dev15")
        finally:
            logger.MAX_SQLITE_EVENTS = original_cap

    def test_reopen_sqlite_persistence(self):
        # Log event with first logger instance
        logger1 = DeviceEventLogger(storage_path=self.storage_path)
        logger1.log("Sensor", "s1", "ble", "motion", "Motion Detected")
        self.assertEqual(len(logger1.get_events()), 1)

        # Simulate reboot/restart by instantiating new logger pointing to same storage
        logger2 = DeviceEventLogger(storage_path=self.storage_path)
        events = logger2.get_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["device_name"], "Sensor")
        self.assertEqual(events[0]["event_type"], "motion")


if __name__ == "__main__":
    unittest.main()
