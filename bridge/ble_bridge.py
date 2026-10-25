#!/usr/bin/env python3
"""
BLE Bridge Daemon for Linksys Velop WHW03 IoT Hub.

Autonomous local daemon providing:
  - Continuous BLE passive & active scanning on Qualcomm CSR8811 (hci0)
  - Multi-brand BLE advertisement decoding via Theengs Decoder (130+ brands)
  - SwitchBot motion, contact, and meter sensor parsing & debounce
  - Real-time telemetry publishing to Mosquitto MQTT (iot-hub/ble/<MAC>/state)
  - Instantaneous sensor state caching (/tmp/sensor_state.json)
  - Outgoing BLE actuation via ble_ctl on MQTT commands (iot-hub/ble/<MAC>/set)
  - Matterbridge integration: bridges decoded BLE devices into the local Matter fabric

Runs 100% locally with zero cloud dependencies.
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import signal
import socket
import struct
import sys
import time
from typing import Any

# Resolve local module imports
for p in ("/data/iot-hub/site-packages", "/data/iot-hub/app", "/data/iot-hub/src"):
    if os.path.exists(p) and p not in sys.path:
        sys.path.insert(0, p)

# Optional paho-mqtt
try:
    import paho.mqtt.client as mqtt

    MQTT_AVAILABLE = True
except ImportError:
    MQTT_AVAILABLE = False

try:
    from bridge.hub_core import SQLITE_DB_PATH, DeviceEventLogger
    from bridge.theengs_decoder import TheengsDecoderWrapper
except ModuleNotFoundError:
    from hub_core import SQLITE_DB_PATH, DeviceEventLogger
    from theengs_decoder import TheengsDecoderWrapper

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("BLEBridge")

SENSOR_STATE_FILE = "/tmp/sensor_state.json"
CONFIG_PATH = os.environ.get("HUB_CONFIG", "/data/iot-hub/data/config.json")
if not os.path.exists(CONFIG_PATH) and os.path.exists("/etc/sinric_config.json"):
    CONFIG_PATH = "/etc/sinric_config.json"

MOTION_DEBOUNCE_S = 3.0


def hci_index() -> int:
    """Return the integer index of the first available HCI controller."""
    for p in sorted(glob.glob("/sys/class/bluetooth/hci*")):
        base = os.path.basename(p)
        try:
            return int(base.replace("hci", ""))
        except ValueError:
            continue
    return 0


def find_ble_ctl() -> str:
    """Locate ble_ctl binary in standard paths."""
    for p in (
        "/usr/sbin/ble_ctl",
        "/usr/sbin/switchbot_ctl",
        os.path.join(os.path.dirname(__file__), "..", "tools", "ble_ctl.py"),
        os.path.join(os.path.dirname(__file__), "tools", "ble_ctl.py"),
    ):
        if os.path.exists(p):
            return p
    return "/usr/sbin/ble_ctl"


class BLEBridge:
    """Standalone Bluetooth Low Energy daemon for monitoring and actuation."""

    def __init__(self, config_path: str = CONFIG_PATH):
        self.config_path = config_path
        self.running = True
        self.devices: list[dict[str, Any]] = []
        self._load_config()

        self.theengs_decoder = TheengsDecoderWrapper()
        self.event_logger = DeviceEventLogger(db_path=SQLITE_DB_PATH)
        self.last_motion_state: dict[str, bool] = {}
        self.last_motion_time: dict[str, float] = {}

        self.mqtt_client: Any = None
        self.mqtt_connected = False
        self._syncing_devices = False
        self.loop: asyncio.AbstractEventLoop | None = None

    def _load_config(self) -> None:
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r") as f:
                    cfg = json.load(f)
                    self.devices = cfg.get("devices", [])
            except Exception as e:
                logger.warning(f"Failed to load config from {self.config_path}: {e}")

    def find_device_by_mac(self, mac: str) -> dict[str, Any] | None:
        mac_clean = mac.strip().upper()
        for d in self.devices:
            if (d.get("mac") or "").strip().upper() == mac_clean:
                return d
        return None

    def find_device_by_name_or_id(self, identifier: str) -> dict[str, Any] | None:
        ident_clean = identifier.strip().lower()
        for d in self.devices:
            if (
                d.get("name", "").strip().lower() == ident_clean
                or (d.get("mac") or "").strip().lower() == ident_clean
                or (d.get("sinric_id") or "").strip().lower() == ident_clean
            ):
                return d
        return None

    # -------------------------------------------------------------------------
    # MQTT Integration
    # -------------------------------------------------------------------------

    def start_mqtt(self) -> None:
        if not MQTT_AVAILABLE:
            logger.warning("paho-mqtt not available; BLE MQTT publishing disabled.")
            return

        try:
            client_id = f"linksys_ble_bridge_{os.getpid()}"
            self.mqtt_client = mqtt.Client(
                client_id=client_id,
                protocol=mqtt.MQTTv311,
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            )
            self.mqtt_client.on_connect = self._on_mqtt_connect
            self.mqtt_client.on_message = self._on_mqtt_message
            self.mqtt_client.connect_async("127.0.0.1", 1883, 60)
            self.mqtt_client.loop_start()
            logger.info("BLE Bridge MQTT client connecting to 127.0.0.1:1883...")
        except Exception as e:
            logger.warning(f"Failed to start BLE Bridge MQTT client: {e}")
            self.mqtt_client = None

    def stop_mqtt(self) -> None:
        if self.mqtt_client:
            try:
                self.mqtt_client.loop_stop()
                self.mqtt_client.disconnect()
            except Exception:
                pass
            self.mqtt_connected = False

    def generate_ble_matter_definition(self, dev: dict[str, Any]) -> dict[str, Any]:
        """Generate a Zigbee2MQTT device definition compatible with Matterbridge."""
        mac = dev.get("mac", "").upper()
        clean_ieee = "0x" + mac.replace(":", "").lower()
        name = dev.get("name") or f"BLE {mac}"
        dev_type = str(dev.get("type", "switch")).lower()

        exposes: list[dict[str, Any]] = []
        if dev_type in ("switch", "plug", "relay", "bot"):
            exposes.append({
                "type": "switch",
                "features": [
                    {
                        "type": "binary",
                        "name": "state",
                        "property": "state",
                        "value_on": "ON",
                        "value_off": "OFF",
                        "value_toggle": "TOGGLE",
                    }
                ],
            })
        elif dev_type in ("motion", "occupancy", "pir"):
            exposes.append({
                "type": "binary",
                "name": "occupancy",
                "property": "occupancy",
                "value_on": True,
                "value_off": False,
            })
        elif dev_type in ("contact", "door", "window"):
            exposes.append({
                "type": "binary",
                "name": "contact",
                "property": "contact",
                "value_on": False,
                "value_off": True,
            })
        elif dev_type in ("temp", "temperature", "climate", "meter"):
            exposes.extend([
                {"type": "numeric", "name": "temperature", "property": "temperature", "unit": "°C"},
                {"type": "numeric", "name": "humidity", "property": "humidity", "unit": "%"},
            ])

        exposes.append({"type": "numeric", "name": "battery", "property": "battery", "unit": "%"})

        return {
            "ieee_address": clean_ieee,
            "friendly_name": name,
            "type": "EndDevice",
            "supported": True,
            "definition": {
                "model": f"BLE {dev_type.capitalize()}",
                "vendor": "Linksys IoT Hub",
                "description": f"Bluetooth Low Energy {dev_type} bridged into Matter fabric",
                "exposes": exposes,
            },
        }

    def sync_matterbridge_devices(self, raw_z2m_devices: list[dict[str, Any]] | None = None) -> None:
        """Merge configured BLE devices into Matterbridge Z2M device bridge."""
        if not self.mqtt_client or not self.mqtt_connected:
            return

        devices_list = list(raw_z2m_devices) if raw_z2m_devices is not None else []
        existing_names = {d.get("friendly_name") for d in devices_list if isinstance(d, dict)}

        changed = False
        for dev in self.devices:
            if dev.get("protocol") == "ble" or dev.get("mac"):
                name = dev.get("name") or dev.get("mac")
                if name and name not in existing_names:
                    devices_list.append(self.generate_ble_matter_definition(dev))
                    existing_names.add(name)
                    changed = True

        if changed or raw_z2m_devices is None:
            self._syncing_devices = True
            try:
                self.mqtt_client.publish(
                    "zigbee2mqtt/bridge/devices",
                    json.dumps(devices_list),
                    retain=True,
                )
                logger.info(f"[Matterbridge] Synced {len(self.devices)} BLE device(s) to Matterbridge fabric.")
            finally:
                self._syncing_devices = False

    def _on_mqtt_connect(self, client: Any, userdata: Any, flags: Any, rc: Any, properties: Any = None) -> None:
        code = rc if isinstance(rc, int) else getattr(rc, "value", rc)
        if code == 0:
            self.mqtt_connected = True
            logger.info("BLE Bridge connected to local Mosquitto MQTT broker.")
            try:
                # Subscribe to actuation commands and device topology
                client.subscribe([
                    ("iot-hub/ble/+/set", 0),
                    ("iot-hub/ble/+/action", 0),
                    ("zigbee2mqtt/+/set", 0),
                    ("zigbee2mqtt/bridge/devices", 0),
                ])
                client.publish(
                    "iot-hub/ble/status",
                    json.dumps({"state": "online", "time": int(time.time())}),
                    retain=True,
                )
                self.sync_matterbridge_devices()
            except Exception as e:
                logger.warning(f"Error subscribing to MQTT topics: {e}")

    def _on_mqtt_message(self, client: Any, userdata: Any, msg: Any) -> None:
        try:
            topic = msg.topic
            payload_str = msg.payload.decode("utf-8")
            if not payload_str:
                return

            try:
                data = json.loads(payload_str)
            except Exception:
                data = {"state": payload_str.strip()}

            # Synchronize devices with Matterbridge when Z2M devices list arrives
            if topic == "zigbee2mqtt/bridge/devices" and not getattr(self, "_syncing_devices", False):
                if isinstance(data, list):
                    self.sync_matterbridge_devices(data)
                return

            parts = topic.split("/")

            # 1. Direct BLE actuation topic: iot-hub/ble/<MAC>/set
            if parts[0] == "iot-hub" and len(parts) >= 4 and parts[1] == "ble" and parts[3] in ("set", "action"):
                mac = parts[2].upper()
                if self.loop:
                    asyncio.run_coroutine_threadsafe(self.handle_actuator_command(mac, data), self.loop)

            # 2. Matterbridge / Z2M set topic compatibility: zigbee2mqtt/<device_name>/set
            elif parts[0] == "zigbee2mqtt" and len(parts) >= 3 and parts[2] == "set":
                target_name = parts[1]
                dev = self.find_device_by_name_or_id(target_name)
                if dev and (dev.get("protocol") == "ble" or dev.get("mac")):
                    mac = dev.get("mac", "").upper()
                    if mac and self.loop:
                        asyncio.run_coroutine_threadsafe(self.handle_actuator_command(mac, data, dev=dev), self.loop)

        except Exception as e:
            logger.debug(f"BLE MQTT message handling error: {e}")

    def publish_telemetry(self, mac: str, telemetry: dict[str, Any]) -> None:
        """Publish decoded BLE telemetry to MQTT and cache to /tmp/sensor_state.json."""
        mac_clean = mac.upper()

        # Update /tmp/sensor_state.json cache
        try:
            cur: dict[str, Any] = {}
            if os.path.exists(SENSOR_STATE_FILE):
                try:
                    with open(SENSOR_STATE_FILE, "r") as f:
                        cur = json.load(f)
                except Exception:
                    cur = {}
            existing = cur.get(mac_clean, {})
            merged = {**existing, **telemetry}
            merged["timestamp"] = int(time.time())
            merged["time_str"] = time.strftime("%Y-%m-%d %H:%M:%S")
            cur[mac_clean] = merged
            tmp_f = SENSOR_STATE_FILE + ".tmp"
            with open(tmp_f, "w") as f:
                json.dump(cur, f)
            os.replace(tmp_f, SENSOR_STATE_FILE)
        except Exception as e:
            logger.debug(f"Failed to update sensor cache: {e}")

        # Publish to local Mosquitto MQTT
        if self.mqtt_client and self.mqtt_connected:
            try:
                topic = f"iot-hub/ble/{mac_clean}/state"
                payload = json.dumps({**telemetry, "timestamp": int(time.time())})
                self.mqtt_client.publish(topic, payload, retain=True)

                # Bridge to Matterbridge if device is recognized in config
                dev = self.find_device_by_mac(mac_clean)
                if dev:
                    name = dev.get("name") or mac_clean
                    # Publish to zigbee2mqtt/<name> topic so Matterbridge exposes it to Matter fabric
                    mb_payload: dict[str, Any] = {}
                    if "motion" in telemetry:
                        mb_payload["occupancy"] = bool(telemetry["motion"])
                    if "contact" in telemetry:
                        mb_payload["contact"] = bool(telemetry["contact"])
                    if "tempc" in telemetry:
                        mb_payload["temperature"] = telemetry["tempc"]
                    if "hum" in telemetry:
                        mb_payload["humidity"] = telemetry["hum"]
                    if "batt" in telemetry:
                        mb_payload["battery"] = telemetry["batt"]
                    if "battery" in telemetry:
                        mb_payload["battery"] = telemetry["battery"]
                    if "state" in telemetry:
                        mb_payload["state"] = str(telemetry["state"]).upper()

                    if mb_payload:
                        self.mqtt_client.publish(f"zigbee2mqtt/{name}", json.dumps(mb_payload), retain=True)

            except Exception as e:
                logger.debug(f"Failed to publish BLE telemetry: {e}")

    # -------------------------------------------------------------------------
    # Actuator Control (ble_ctl)
    # -------------------------------------------------------------------------

    async def handle_actuator_command(
        self, mac: str, cmd_data: dict[str, Any], dev: dict[str, Any] | None = None
    ) -> bool:
        """Execute outgoing BLE actuator command via ble_ctl."""
        dev = dev or self.find_device_by_mac(mac)
        profile = cmd_data.get("profile") or (dev.get("profile") if dev else None) or "switchbot"

        action = cmd_data.get("action")
        if not action:
            st = str(cmd_data.get("state", "")).upper()
            if st in ("ON", "1", "TRUE", "OPEN"):
                action = "on"
            elif st in ("OFF", "0", "FALSE", "CLOSE"):
                action = "off"
            elif st in ("TOGGLE", "PRESS"):
                action = "press"
            else:
                action = "press"

        ctl_bin = find_ble_ctl()
        cmd_parts = [ctl_bin, "--mac", mac, "--action", str(action), "--profile", profile]

        if "brightness" in cmd_data and cmd_data["brightness"] is not None:
            cmd_parts.extend(["--brightness", str(cmd_data["brightness"])])
        if cmd_data.get("rgb"):
            rgb = cmd_data["rgb"]
            if isinstance(rgb, (tuple, list)):
                cmd_parts.extend(["--rgb", f"{rgb[0]},{rgb[1]},{rgb[2]}"])
            else:
                cmd_parts.extend(["--rgb", str(rgb)])
        if cmd_data.get("raw"):
            cmd_parts.extend(["--raw", str(cmd_data["raw"])])
        if cmd_data.get("handle"):
            cmd_parts.extend(["--handle", str(cmd_data["handle"])])

        logger.info(f"[Actuator] Executing: {' '.join(cmd_parts)}")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd_parts,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            success = proc.returncode == 0
            if not success and stderr:
                logger.warning(f"[Actuator] ble_ctl failed ({proc.returncode}): {stderr.decode(errors='ignore').strip()}")
        except Exception as e:
            logger.error(f"[Actuator] Failed to spawn ble_ctl: {e}")
            return False

        dev_name = dev.get("name") if dev else f"BLE Device ({mac})"
        icon = "💡" if "bulb" in profile else ("🔌" if "plug" in profile else "🤖")
        self.event_logger.log(
            device_name=dev_name,
            device_id=mac,
            protocol="ble",
            event_type="actuator_action",
            title=f"BLE Actuator ({action.upper()})",
            detail=f"Dispatched {profile} command to {mac} (Exit: {proc.returncode})",
            icon=icon,
            status="success" if success else "error",
        )

        if success:
            # Publish state confirmation
            state_val = "ON" if action in ("on", "press") else "OFF"
            self.publish_telemetry(mac, {"state": state_val, "action": action, "profile": profile})

        return success

    # -------------------------------------------------------------------------
    # Decoding & Monitoring Loop
    # -------------------------------------------------------------------------

    def decode_motion_payload(self, payload_bytes: bytes) -> tuple[bool | None, int | None, str | None]:
        """Extract (is_motion, battery, light) from SwitchBot Motion Sensor telemetry."""
        hex_p = payload_bytes.hex()
        if "3dfd" in hex_p:
            pos = hex_p.find("3dfd")
            sd = bytes.fromhex(hex_p[pos + 4 :])
            if len(sd) >= 6 and (sd[0] in [0x73, 0x53]):  # 's' or 'S'
                is_motion = bool(sd[1] & 0x40)
                battery = sd[2] & 0x7F
                light_code = sd[5] & 0x03
                light = "bright" if light_code == 2 else ("dark" if light_code == 1 else "ambient")
                return is_motion, battery, light
        return None, None, None

    async def run(self) -> None:
        """Main BLE scan & monitor loop."""
        self.loop = asyncio.get_running_loop()
        self.start_mqtt()
        logger.info("BLE Bridge started. Listening on HCI interface...")

        while self.running:
            sock: socket.socket | None = None
            try:
                idx = hci_index()
                sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
                sock.bind((idx,))

                # Set HCI filter to accept LE meta events
                fb = struct.pack("<IIIHxx", 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
                sock.setsockopt(0, 2, fb)

                # Set LE scan parameters (active scanning: 0x01, interval: 0x0010, window: 0x0010)
                scan_param = struct.pack("<BHHBB", 0x01, 0x0010, 0x0010, 0x00, 0x00)
                sock.send(bytes([0x01]) + struct.pack("<HB", 0x200B, len(scan_param)) + scan_param)
                await asyncio.sleep(0.05)
                # Enable LE scanning
                sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200C, 2, 1, 0))

                sock.setblocking(False)

                while self.running:
                    pkt = await self.loop.sock_recv(sock, 1024)
                    if not pkt or pkt[0] != 0x04:
                        continue

                    # HCI LE Meta Event (0x3E) -> LE Advertising Report (0x02)
                    if len(pkt) > 4 and pkt[1] == 0x3E and pkt[3] == 0x02:
                        num = pkt[4]
                        pos = 5
                        for _ in range(num):
                            if pos + 9 > len(pkt):
                                break
                            _evt_type, _addr_type = pkt[pos], pkt[pos + 1]
                            addr_bytes = pkt[pos + 2 : pos + 8]
                            mac = ":".join("%02X" % b for b in reversed(addr_bytes))
                            pos += 8
                            dlen = pkt[pos]
                            pos += 1
                            if pos + dlen > len(pkt):
                                break
                            payload = pkt[pos : pos + dlen]
                            pos += dlen
                            rssi = struct.unpack("<b", pkt[pos : pos + 1])[0] if pos < len(pkt) else 0
                            pos += 1

                            # 1. Multi-brand BLE telemetry decoding via Theengs Decoder (130+ brands)
                            try:
                                decoded_data = self.theengs_decoder.decode_advertisement(mac, rssi, payload)
                                if decoded_data:
                                    self.publish_telemetry(mac, decoded_data)
                            except Exception as dec_err:
                                logger.debug(f"Theengs decoding error for {mac}: {dec_err}")

                            # 2. SwitchBot PIR Motion sensor specialized handler
                            is_motion, battery, light = self.decode_motion_payload(payload)
                            if is_motion is not None:
                                last_st = self.last_motion_state.get(mac)
                                now = time.time()
                                last_time = self.last_motion_time.get(mac, 0.0)

                                if is_motion != last_st and (last_st is None or (now - last_time) >= MOTION_DEBOUNCE_S):
                                    self.last_motion_state[mac] = is_motion
                                    self.last_motion_time[mac] = now
                                    motion_telemetry = {
                                        "motion": is_motion,
                                        "battery": battery,
                                        "light": light,
                                        "rssi": rssi,
                                    }
                                    self.publish_telemetry(mac, motion_telemetry)
                                    dev = self.find_device_by_mac(mac)
                                    dev_name = dev.get("name") if dev else f"Motion Sensor ({mac})"
                                    self.event_logger.log(
                                        device_name=dev_name,
                                        device_id=mac,
                                        protocol="ble",
                                        event_type="motion_detected" if is_motion else "motion_cleared",
                                        title="Motion Detected" if is_motion else "Motion Cleared / Idle",
                                        detail=f"PIR status: {'Active' if is_motion else 'Clear'} (Battery: {battery}%, Light: {light})",
                                        icon="🚨" if is_motion else "💤",
                                        status="warning" if is_motion else "info",
                                    )

            except Exception as e:
                logger.warning(f"BLE Monitor exception: {e}. Retrying in 5 seconds...")
                await asyncio.sleep(5)
            finally:
                if sock:
                    try:
                        # Disable LE scanning
                        sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200C, 2, 0, 0))
                        sock.close()
                    except Exception:
                        pass

        self.stop_mqtt()
        logger.info("BLE Bridge stopped.")


def main() -> None:
    bridge = BLEBridge()

    def handle_signal(*_args: Any) -> None:
        logger.info("Shutdown signal received.")
        bridge.running = False

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        asyncio.run(bridge.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
