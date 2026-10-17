#!/usr/bin/env python3
"""Unified Configuration Manager for Linksys WHW03 IoT Hub.

Provides thread-safe, atomic read/write operations for hub settings,
paired devices, security keys, automations, and Matter bridge metadata.
"""

import json
import os
import tempfile
import threading
from datetime import UTC, datetime
from typing import Any


class ConfigManager:
    """Thread-safe and atomic configuration manager for IoT Hub."""

    DEFAULT_PRIMARY_PATH = "/data/iot-hub/data/config.json"
    DEFAULT_FALLBACK_PATH = "/tmp/config.json"

    def __init__(self, config_path: str | None = None):
        self._lock = threading.RLock()
        self.config_path = config_path or os.environ.get(
            "IOT_HUB_CONFIG_PATH",
            self.DEFAULT_PRIMARY_PATH
            if os.path.exists("/data")
            else self.DEFAULT_FALLBACK_PATH,
        )
        self._config: dict[str, Any] = {}
        self._load_config()

    def _default_config(self) -> dict[str, Any]:
        """Generate clean, default configuration template with zero hardcoded devices."""
        return {
            "version": 1,
            "hub": {
                "name": "Linksys IoT Hub",
                "model": "Linksys WHW03 V1",
                "matter": {
                    "port": 5540,
                    "passcode": "48022044",
                    "discriminator": "1096",
                    "qr_payload": "MT:Y.K90AFN009WY54L010",
                    "manual_code": "1005-402-9318",
                },
            },
            "devices": [],
            "automations": [],
            "services": {
                "sinricpro": {
                    "enabled": True,
                    "app_key": "",
                    "app_secret": "",
                },
                "home_assistant": {
                    "discovery": True,
                },
            },
            "network": {
                "wwan": {
                    "proto": "dhcp",
                    "ipaddr": "",
                    "netmask": "",
                    "gateway": "",
                    "dns": "",
                },
                "wan": {
                    "proto": "dhcp",
                    "ipaddr": "",
                    "netmask": "",
                    "gateway": "",
                    "dns": "",
                },
            },
            "settings": {
                "zigbee": {
                    "channel": 15,
                    "pan_id": 6699,
                    "permit_join_default_time": 120,
                },
                "ble": {
                    "adapter": "hci0",
                    "scan_timeout": 10,
                },
            },
        }

    def _load_config(self) -> None:
        """Load configuration from disk or initialize default."""
        target_path = self.config_path
        if os.path.exists(target_path):
            try:
                with open(target_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and "version" in data:
                        self._config = data
                        return
            except (json.JSONDecodeError, OSError):
                pass

        # Fallback to tmp if primary fails
        if target_path != self.DEFAULT_FALLBACK_PATH and os.path.exists(
            self.DEFAULT_FALLBACK_PATH
        ):
            try:
                with open(self.DEFAULT_FALLBACK_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and "version" in data:
                        self._config = data
                        return
            except (json.JSONDecodeError, OSError):
                pass

        self._config = self._default_config()

    def _atomic_write(self, data: dict[str, Any]) -> None:
        """Atomically write JSON data to disk via tempfile and replace."""
        target_dir = os.path.dirname(os.path.abspath(self.config_path))
        try:
            os.makedirs(target_dir, exist_ok=True)
        except OSError:
            # If target_dir is read-only or fails, fallback to /tmp
            self.config_path = self.DEFAULT_FALLBACK_PATH
            target_dir = os.path.dirname(os.path.abspath(self.config_path))
            os.makedirs(target_dir, exist_ok=True)

        fd, tmp_file = tempfile.mkstemp(prefix="config_", suffix=".tmp", dir=target_dir)
        try:
            with open(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_file, self.config_path)
        except Exception:
            if os.path.exists(tmp_file):
                os.unlink(tmp_file)
            raise

    def load_config(self) -> dict[str, Any]:
        """Reload and return the current configuration."""
        with self._lock:
            self._load_config()
            return dict(self._config)

    def save_config(self, new_config: dict[str, Any] | None = None) -> bool:
        """Save configuration atomically."""
        with self._lock:
            if new_config is not None:
                self._config = new_config
            self._atomic_write(self._config)
            return True

    def get_devices(self) -> list[dict[str, Any]]:
        """Return list of configured paired devices."""
        with self._lock:
            self._load_config()
            return list(self._config.get("devices", []))

    def get_device(self, device_id: str) -> dict[str, Any] | None:
        """Retrieve a device by id, ieee, or mac."""
        with self._lock:
            self._load_config()
            for dev in self._config.get("devices", []):
                if (
                    dev.get("id") == device_id
                    or dev.get("ieee") == device_id
                    or dev.get("mac") == device_id
                ):
                    return dict(dev)
            return None

    def save_device(self, device: dict[str, Any]) -> dict[str, Any]:
        """Add or update a device record in unified config."""
        with self._lock:
            self._load_config()
            devices = self._config.setdefault("devices", [])
            dev_id = device.get("id") or device.get("ieee") or device.get("mac")
            if not dev_id:
                raise ValueError("Device missing identifier (id, ieee, or mac)")

            device["id"] = dev_id
            now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")

            updated = False
            for i, existing in enumerate(devices):
                if (
                    existing.get("id") == dev_id
                    or existing.get("ieee") == dev_id
                    or existing.get("mac") == dev_id
                ):
                    # Preserve original paired_at timestamp if present
                    if "paired_at" in existing and "paired_at" not in device:
                        device["paired_at"] = existing["paired_at"]
                    # Merge keys and attributes
                    if "keys" in existing and "keys" in device:
                        merged_keys = dict(existing["keys"])
                        merged_keys.update(device["keys"])
                        device["keys"] = merged_keys
                    devices[i] = device
                    updated = True
                    break

            if not updated:
                if "paired_at" not in device:
                    device["paired_at"] = now_iso
                device.setdefault("keys", {})
                device.setdefault("attributes", {})
                devices.append(device)

            self._atomic_write(self._config)
            return device

    def delete_device(self, device_id: str) -> bool:
        """Remove a device by id, ieee, or mac."""
        with self._lock:
            self._load_config()
            devices = self._config.setdefault("devices", [])
            initial_count = len(devices)
            self._config["devices"] = [
                d
                for d in devices
                if d.get("id") != device_id
                and d.get("ieee") != device_id
                and d.get("mac") != device_id
            ]
            if len(self._config["devices"]) < initial_count:
                self._atomic_write(self._config)
                return True
            return False

    def update_device_attribute(
        self, device_id: str, attribute: str, value: Any
    ) -> bool:
        """Update a specific attribute (e.g. state, battery, linkquality)."""
        with self._lock:
            self._load_config()
            for dev in self._config.setdefault("devices", []):
                if (
                    dev.get("id") == device_id
                    or dev.get("ieee") == device_id
                    or dev.get("mac") == device_id
                ):
                    attrs = dev.setdefault("attributes", {})
                    attrs[attribute] = value
                    self._atomic_write(self._config)
                    return True
            return False

    def get_automations(self) -> list[dict[str, Any]]:
        """Return list of all automation rules."""
        with self._lock:
            self._load_config()
            return list(self._config.get("automations", []))

    def save_automation(self, rule: dict[str, Any]) -> dict[str, Any]:
        """Add or update an automation rule."""
        with self._lock:
            self._load_config()
            rules = self._config.setdefault("automations", [])
            rule_id = rule.get("id")
            if not rule_id:
                rule_id = f"rule_{int(datetime.now().timestamp() * 1000)}"
                rule["id"] = rule_id

            updated = False
            for i, existing in enumerate(rules):
                if existing.get("id") == rule_id:
                    rules[i] = rule
                    updated = True
                    break

            if not updated:
                rules.append(rule)

            self._atomic_write(self._config)
            return rule

    def delete_automation(self, rule_id: str) -> bool:
        """Delete an automation rule by id."""
        with self._lock:
            self._load_config()
            rules = self._config.setdefault("automations", [])
            initial_count = len(rules)
            self._config["automations"] = [r for r in rules if r.get("id") != rule_id]
            if len(self._config["automations"]) < initial_count:
                self._atomic_write(self._config)
                return True
            return False

    def toggle_automation(self, rule_id: str, enabled: bool | None = None) -> bool:
        """Enable or disable an automation rule."""
        with self._lock:
            self._load_config()
            for r in self._config.setdefault("automations", []):
                if r.get("id") == rule_id:
                    if enabled is None:
                        r["enabled"] = not r.get("enabled", True)
                    else:
                        r["enabled"] = bool(enabled)
                    self._atomic_write(self._config)
                    return True
            return False

    def get_settings(self) -> dict[str, Any]:
        """Return hub settings."""
        with self._lock:
            self._load_config()
            return dict(self._config.get("settings", {}))

    def update_settings(self, settings_update: dict[str, Any]) -> dict[str, Any]:
        """Update hub settings."""
        with self._lock:
            self._load_config()
            settings = self._config.setdefault("settings", {})
            settings.update(settings_update)
            self._atomic_write(self._config)
            return settings

    def get_services(self) -> dict[str, Any]:
        """Return configured external services metadata."""
        with self._lock:
            self._load_config()
            return dict(self._config.get("services", {}))

    def update_services(self, services_update: dict[str, Any]) -> dict[str, Any]:
        """Update external services configuration."""
        with self._lock:
            self._load_config()
            services = self._config.setdefault("services", {})
            services.update(services_update)
            self._atomic_write(self._config)
            return dict(services)

    def get_network(self) -> dict[str, Any]:
        """Return persistent network settings."""
        with self._lock:
            self._load_config()
            return dict(self._config.get("network", {}))

    def update_network(self, network_update: dict[str, Any]) -> dict[str, Any]:
        """Update persistent network settings."""
        with self._lock:
            self._load_config()
            net = self._config.setdefault("network", {})
            net.update(network_update)
            self._atomic_write(self._config)
            return dict(net)

    def get_matter_info(self) -> dict[str, Any]:
        """Return Matter bridge commissioning credentials."""
        with self._lock:
            self._load_config()
            return dict(self._config.get("hub", {}).get("matter", {}))


# Singleton instance helper
_DEFAULT_MANAGER: ConfigManager | None = None
_INIT_LOCK = threading.Lock()


def get_config_manager(
    config_path: str | None = None,
) -> ConfigManager:
    """Return singleton ConfigManager instance."""
    global _DEFAULT_MANAGER
    if config_path is not None:
        return ConfigManager(config_path)
    if _DEFAULT_MANAGER is None:
        with _INIT_LOCK:
            if _DEFAULT_MANAGER is None:
                _DEFAULT_MANAGER = ConfigManager()
    return _DEFAULT_MANAGER
