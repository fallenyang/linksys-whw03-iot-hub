"""Unit tests for bridge/hub_core.py (HubCoreCoordinator, IPC socket, and Local MQTT)."""

import asyncio
import json
import os
import tempfile
import unittest
from unittest.mock import patch

from bridge.hub_core import (
    HubCoreCoordinator,
)


class TestHubCore(unittest.IsolatedAsyncioTestCase):
    """Test suite for HubCoreCoordinator local middleware."""

    def setUp(self):
        self.test_dir = tempfile.TemporaryDirectory()
        self.config_path = os.path.join(self.test_dir.name, "config.json")
        self.sock_path = os.path.join(self.test_dir.name, "test_hub.sock")
        self.db_path = os.path.join(self.test_dir.name, "events.sqlite")

        # Initial config
        self.sample_config = {
            "sinricpro": {"app_key": "test_app_key", "app_secret": "test_app_secret"},
            "devices": [
                {
                    "name": "Front Door Bot",
                    "mac": "C8:93:46:12:34:56",
                    "protocol": "ble",
                    "type": "switch",
                    "sinric_id": "sinric_bot_1",
                },
                {
                    "name": "Kitchen Button",
                    "ieee": "00:12:4b:00:11:22:33:44",
                    "protocol": "zigbee",
                    "type": "button",
                    "sinric_id": "sinric_btn_1",
                },
            ],
        }
        with open(self.config_path, "w") as f:
            json.dump(self.sample_config, f)

    def tearDown(self):
        self.test_dir.cleanup()

    async def test_coordinator_initialization(self):
        """Verify coordinator loads devices and initializes engines."""
        coord = HubCoreCoordinator(config_path=self.config_path)
        self.assertEqual(len(coord.devices), 2)
        dev_name, proto = coord.find_device_name("C8:93:46:12:34:56")
        self.assertEqual(dev_name, "Front Door Bot")
        self.assertEqual(proto, "ble")

        creds = coord.get_credentials()
        self.assertEqual(creds["app_key"], "test_app_key")
        self.assertEqual(creds["app_secret"], "test_app_secret")

    async def test_ipc_permit_join_and_stop(self):
        """Verify IPC socket commands for pairing control."""
        with patch("bridge.hub_core.IPC_SOCKET_PATH", self.sock_path):
            coord = HubCoreCoordinator(config_path=self.config_path)

            server = await asyncio.start_unix_server(coord.handle_ipc_client, path=self.sock_path)
            try:
                # 1. Test permit_join
                reader, writer = await asyncio.open_unix_connection(self.sock_path)
                writer.write(json.dumps({"cmd": "permit_join", "duration": 60}).encode("utf-8") + b"\n")
                await writer.drain()
                resp_line = await reader.readline()
                resp = json.loads(resp_line.decode("utf-8"))
                writer.close()
                await writer.wait_closed()

                self.assertTrue(resp.get("success"))
                self.assertEqual(resp.get("permit_remaining"), 60)
                self.assertTrue(coord.z2m_permit_active)

                # 2. Test status command
                reader, writer = await asyncio.open_unix_connection(self.sock_path)
                writer.write(json.dumps({"cmd": "status"}).encode("utf-8") + b"\n")
                await writer.drain()
                resp_line = await reader.readline()
                resp = json.loads(resp_line.decode("utf-8"))
                writer.close()
                await writer.wait_closed()

                self.assertTrue(resp.get("success"))
                self.assertTrue(resp.get("permit_active"))
                self.assertEqual(len(resp.get("devices")), 2)

                # 3. Test permit_stop
                reader, writer = await asyncio.open_unix_connection(self.sock_path)
                writer.write(json.dumps({"cmd": "permit_stop"}).encode("utf-8") + b"\n")
                await writer.drain()
                resp_line = await reader.readline()
                resp = json.loads(resp_line.decode("utf-8"))
                writer.close()
                await writer.wait_closed()

                self.assertTrue(resp.get("success"))
                self.assertEqual(resp.get("permit_remaining"), 0)
                self.assertFalse(coord.z2m_permit_active)

            finally:
                server.close()
                await server.wait_closed()

    async def test_ipc_device_management(self):
        """Verify save_device and delete_device IPC operations."""
        with patch("bridge.hub_core.IPC_SOCKET_PATH", self.sock_path):
            coord = HubCoreCoordinator(config_path=self.config_path)

            server = await asyncio.start_unix_server(coord.handle_ipc_client, path=self.sock_path)
            try:
                # Add a new device
                new_device = {
                    "name": "Porch Light",
                    "ieee": "00:15:8d:00:99:88:77:66",
                    "protocol": "zigbee",
                    "type": "light",
                }
                reader, writer = await asyncio.open_unix_connection(self.sock_path)
                writer.write(json.dumps({"cmd": "save_device", "device": new_device}).encode("utf-8") + b"\n")
                await writer.drain()
                resp = json.loads((await reader.readline()).decode("utf-8"))
                writer.close()
                await writer.wait_closed()

                self.assertTrue(resp.get("success"))
                self.assertEqual(len(coord.devices), 3)

                # Delete device
                reader, writer = await asyncio.open_unix_connection(self.sock_path)
                writer.write(json.dumps({"cmd": "delete_device", "id": "00:15:8d:00:99:88:77:66"}).encode("utf-8") + b"\n")
                await writer.drain()
                resp = json.loads((await reader.readline()).decode("utf-8"))
                writer.close()
                await writer.wait_closed()

                self.assertTrue(resp.get("success"))
                self.assertEqual(len(coord.devices), 2)

            finally:
                server.close()
                await server.wait_closed()


if __name__ == "__main__":
    unittest.main()
