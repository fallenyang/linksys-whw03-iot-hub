"""Unit tests for web/cgi-bin/api.cgi execution and responses."""

import json
import os
import shutil
import subprocess
import sys
import tempfile


class TestApiCgi:
    """Test suite for api.cgi action dispatch and JSON responses."""

    def setup_method(self):
        self.temp_dir = tempfile.mkdtemp()
        self.config_path = os.path.join(self.temp_dir, "config.json")
        self.script_path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "web",
            "cgi-bin",
            "api.cgi",
        )

    def teardown_method(self):
        if os.path.exists(self.temp_dir):
            shutil.rmtree(self.temp_dir)

    def run_cgi(
        self, action: str, method: str = "GET", body: dict | None = None
    ) -> tuple[int, dict]:
        """Execute api.cgi with simulated CGI environment."""
        env = dict(os.environ)
        env["REQUEST_METHOD"] = method
        env["QUERY_STRING"] = f"action={action}"
        env["IOT_HUB_CONFIG_PATH"] = self.config_path

        body_bytes = json.dumps(body).encode("utf-8") if body else b""
        p = subprocess.run(
            [sys.executable, self.script_path],
            input=body_bytes,
            capture_output=True,
            env=env,
            check=False,
        )

        stdout = p.stdout.decode("utf-8")
        parts = stdout.split("\r\n\r\n", 1)
        json_str = parts[1] if len(parts) > 1 else stdout
        return p.returncode, json.loads(json_str)

    def test_status_action(self):
        """Test action=status returns system and radio metrics."""
        code, data = self.run_cgi("status")
        assert code == 0
        assert "system" in data
        assert "storage" in data
        assert "zigbee" in data
        assert "matter" in data

    def test_matter_info_action(self):
        """Test action=matter_info returns valid matter credentials."""
        code, data = self.run_cgi("matter_info")
        assert code == 0
        assert data["success"] is True
        assert "matter" in data
        assert "MT:" in data["matter"]["qr_code"]
        assert data["matter"]["port"] == 5540

    def test_devices_empty_action(self):
        """Test action=devices returns empty list with zero hardcoded devices."""
        code, data = self.run_cgi("devices")
        assert code == 0
        assert data["success"] is True
        assert data["devices"] == []

    def test_save_and_get_device(self):
        """Test saving a device through CGI POST."""
        dev = {
            "id": "0x11223344",
            "protocol": "zigbee",
            "name": "Desk Lamp",
            "type": "light",
        }
        code, save_res = self.run_cgi("save_device", method="POST", body=dev)
        assert code == 0
        assert save_res["success"] is True

        code, get_res = self.run_cgi("devices")
        assert len(get_res["devices"]) == 1
        assert get_res["devices"][0]["name"] == "Desk Lamp"

    def test_get_network_action(self):
        """Test action=get_network returns valid network structure."""
        code, data = self.run_cgi("get_network")
        assert code == 0
        assert data["success"] is True
        assert "network" in data
        assert "wwan" in data["network"]
        assert "wan" in data["network"]

    def test_set_network_action(self):
        """Test action=set_network accepts dhcp/static configuration."""
        payload = {
            "interface": "wwan",
            "proto": "static",
            "ipaddr": "192.168.1.250",
            "netmask": "255.255.255.0",
            "gateway": "192.168.1.1",
            "dns": "1.1.1.1",
        }
        code, data = self.run_cgi("set_network", method="POST", body=payload)
        assert code == 0
        assert data["success"] is True
        assert data["interface"] == "wwan"
        assert data["proto"] == "static"

    def test_get_services_action(self):
        """Test action=get_services returns external platforms and statuses."""
        code, data = self.run_cgi("get_services")
        assert code == 0
        assert data["success"] is True
        assert "services" in data
        assert "sinricpro" in data["services"]
        assert "matter" in data["services"]
        assert "home_assistant" in data["services"]

    def test_save_services_action(self):
        """Test action=save_services persists sinric and ha settings."""
        payload = {
            "sinric_key": "sample-key-123",
            "sinric_secret": "sample-secret-456",
            "sinric_enabled": True,
            "ha_discovery": True,
        }
        code, data = self.run_cgi("save_services", method="POST", body=payload)
        assert code == 0
        assert data["success"] is True

    def test_wifi_scan_action(self):
        """Test action=wifi_scan returns network list and coexistence note."""
        code, data = self.run_cgi("wifi_scan")
        assert code == 0
        assert data["success"] is True
        assert "networks" in data
        assert "coexistence_note" in data
        assert "2.4GHz" in data["coexistence_note"]

    def test_wifi_connect_high_5g(self):
        """Test action=wifi_connect routes High 5GHz channel to radio0."""
        payload = {
            "ssid": "Test-Eero-High",
            "key": "secretpassword",
            "channel": 149,
        }
        code, data = self.run_cgi("wifi_connect", method="POST", body=payload)
        assert code == 0
        assert data["success"] is True
        assert data["radio"] == "radio0"
        assert data["device"] == "wlan-5gh"
        assert "5GHz High" in data["band"]

    def test_wifi_connect_low_5g(self):
        """Test action=wifi_connect routes Low 5GHz channel to radio2."""
        payload = {
            "ssid": "Test-Eero-Low",
            "key": "secretpassword",
            "channel": 36,
        }
        code, data = self.run_cgi("wifi_connect", method="POST", body=payload)
        assert code == 0
        assert data["success"] is True
        assert data["radio"] == "radio2"
        assert data["device"] == "wlan-5gl"
        assert "5GHz Low" in data["band"]

    def test_wifi_connect_missing_ssid(self):
        """Test action=wifi_connect returns 400 when SSID is missing."""
        payload = {"key": "secretpassword"}
        _code, data = self.run_cgi("wifi_connect", method="POST", body=payload)
        assert data["success"] is False
        assert "Missing SSID" in data["error"]

    def test_wifi_forget_action(self):
        """Test action=wifi_forget clears wireless credentials."""
        code, data = self.run_cgi("wifi_forget")
        assert code == 0
        assert data["success"] is True
        assert "forgotten" in data["message"].lower()

    def test_events_action(self):
        """Test action=events returns events list structure."""
        code, data = self.run_cgi("events")
        assert code == 0
        assert data["success"] is True
        assert "events" in data
        assert isinstance(data["events"], list)

    def test_sensor_state_action(self):
        """Test action=sensor_state returns sensor_states dictionary."""
        code, data = self.run_cgi("sensor_state")
        assert code == 0
        assert data["success"] is True
        assert "sensor_states" in data
        assert isinstance(data["sensor_states"], dict)

    def test_set_device_state_action(self):
        """Test action=set_device_state toggles device state."""
        dev = {
            "id": "AA:BB:CC:DD:EE:11",
            "protocol": "ble",
            "name": "Test Bot",
            "type": "switch",
        }
        self.run_cgi("save_device", method="POST", body=dev)
        code, data = self.run_cgi("set_device_state", method="POST", body={"id": "AA:BB:CC:DD:EE:11", "state": "ON"})
        assert code == 0
        assert data["success"] is True
        assert data["state"] == "ON"
