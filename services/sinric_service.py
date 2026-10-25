#!/usr/bin/env python3
"""
Sinric Pro Cloud Service for Linksys Velop WHW03 IoT Hub.

Pure lightweight cloud upstream connector:
  - Connects to ws.sinric.pro via secure WebSocket using app_key & app_secret
  - Subscribes to local Mosquitto MQTT (zigbee2mqtt/#, iot-hub/ble/#)
  - Forwards local sensor & button events to Sinric Pro (Alexa & Google Home)
  - Translates cloud voice commands (setPowerState) into local MQTT set topics
  - Decoupled from core hardware: can be stopped, started, or disabled
    without affecting local Zigbee, BLE, or Matterbridge operations.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import signal
import ssl
import sys
import time
from typing import Any

# Ensure packages can be found
for p in ("/data/iot-hub/site-packages", "/data/iot-hub/app", "/data/iot-hub/src"):
    if os.path.exists(p) and p not in sys.path:
        sys.path.insert(0, p)

# Optional paho-mqtt
try:
    import paho.mqtt.client as mqtt

    MQTT_AVAILABLE = True
except ImportError:
    MQTT_AVAILABLE = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("SinricService")

CONFIG_PATH = os.environ.get("SINRIC_CONFIG", "/data/iot-hub/data/config.json")
if not os.path.exists(CONFIG_PATH) and os.path.exists("/etc/sinric_config.json"):
    CONFIG_PATH = "/etc/sinric_config.json"


class SinricService:
    """Lightweight Sinric Pro cloud bridge over local MQTT message bus."""

    def __init__(self, config_path: str = CONFIG_PATH):
        self.config_path = config_path
        self.running = True
        self.ws_url = "wss://ws.sinric.pro"
        self.app_key = ""
        self.app_secret = ""
        self.devices: list[dict[str, Any]] = []
        self._load_config()

        self.ws: Any = None
        self.mqtt_client: Any = None
        self.mqtt_connected = False
        self.loop: asyncio.AbstractEventLoop | None = None
        self._last_button_event_time: dict[str, float] = {}

    def _load_config(self) -> None:
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r") as f:
                    cfg = json.load(f)
                    sp = cfg.get("sinricpro", {})
                    self.app_key = sp.get("app_key", "").strip()
                    self.app_secret = sp.get("app_secret", "").strip()
                    self.devices = cfg.get("devices", [])
            except Exception as e:
                logger.warning(f"Failed to load config from {self.config_path}: {e}")

    def find_device_by_sinric_id(self, sid: str) -> dict[str, Any] | None:
        clean_sid = sid.strip().lower()
        for d in self.devices:
            if d.get("sinric_id", "").strip().lower() == clean_sid:
                return d
        return None

    def find_device_by_mac_or_ieee(self, identifier: str) -> dict[str, Any] | None:
        ident_clean = identifier.strip().lower()
        for d in self.devices:
            if (
                (d.get("ieee") or "").strip().lower() == ident_clean
                or (d.get("mac") or "").strip().lower() == ident_clean
                or d.get("name", "").strip().lower() == ident_clean
            ):
                return d
        return None

    # -------------------------------------------------------------------------
    # MQTT Integration
    # -------------------------------------------------------------------------

    def start_mqtt(self) -> None:
        if not MQTT_AVAILABLE:
            logger.warning("paho-mqtt not available; Sinric Pro MQTT coordination disabled.")
            return

        try:
            client_id = f"linksys_sinric_service_{os.getpid()}"
            self.mqtt_client = mqtt.Client(
                client_id=client_id,
                protocol=mqtt.MQTTv311,
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            )
            self.mqtt_client.on_connect = self._on_mqtt_connect
            self.mqtt_client.on_message = self._on_mqtt_message
            self.mqtt_client.connect_async("127.0.0.1", 1883, 60)
            self.mqtt_client.loop_start()
            logger.info("Sinric Pro service connected to local MQTT bus.")
        except Exception as e:
            logger.warning(f"Failed to start Sinric Pro MQTT client: {e}")
            self.mqtt_client = None

    def stop_mqtt(self) -> None:
        if self.mqtt_client:
            try:
                self.mqtt_client.loop_stop()
                self.mqtt_client.disconnect()
            except Exception:
                pass
            self.mqtt_connected = False

    def _on_mqtt_connect(self, client: Any, userdata: Any, flags: Any, rc: Any, properties: Any = None) -> None:
        code = rc if isinstance(rc, int) else getattr(rc, "value", rc)
        if code == 0:
            self.mqtt_connected = True
            logger.info("Connected to local Mosquitto MQTT broker.")
            try:
                client.subscribe([
                    ("zigbee2mqtt/#", 0),
                    ("iot-hub/ble/#", 0),
                ])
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
                data = {"raw": payload_str}

            parts = topic.split("/")

            # 1. Zigbee2MQTT device events: zigbee2mqtt/<device_name>
            if parts[0] == "zigbee2mqtt" and len(parts) >= 2 and parts[1] != "bridge" and not topic.endswith("/set"):
                dev_name = parts[1]
                dev = self.find_device_by_mac_or_ieee(dev_name)
                if not dev or not dev.get("sinric_id"):
                    return

                sid = dev["sinric_id"].strip()

                # Smart Button actions
                raw_action = data.get("action")
                if raw_action and self.loop:
                    act_str = str(raw_action).strip()
                    click_map = {
                        "single": "singlePress",
                        "double": "doublePress",
                        "hold": "longPress",
                        "release": "releasePress",
                        "press": "singlePress",
                        "1_single": "singlePress",
                        "1_double": "doublePress",
                        "1_hold": "longPress",
                    }
                    mapped_press = click_map.get(act_str.lower(), "singlePress")
                    asyncio.run_coroutine_threadsafe(
                        self.send_sensor_event(sid, "setSmartButtonState", {"state": mapped_press}),
                        self.loop,
                    )
                    # Doorbell press fallback for single click
                    if mapped_press == "singlePress":
                        asyncio.run_coroutine_threadsafe(
                            self.send_sensor_event(sid, "DoorbellPress", {"state": "pressed"}),
                            self.loop,
                        )

                # Motion detection
                if "occupancy" in data and self.loop:
                    is_motion = bool(data["occupancy"])
                    asyncio.run_coroutine_threadsafe(
                        self.send_sensor_event(sid, "motion", {"state": "detected" if is_motion else "notDetected"}),
                        self.loop,
                    )

                # Contact sensor
                if "contact" in data and self.loop:
                    is_closed = bool(data["contact"])
                    asyncio.run_coroutine_threadsafe(
                        self.send_sensor_event(sid, "setContactState", {"state": "closed" if is_closed else "open"}),
                        self.loop,
                    )

            # 2. BLE device events: iot-hub/ble/<MAC>/state
            elif parts[0] == "iot-hub" and len(parts) >= 4 and parts[1] == "ble" and parts[3] == "state":
                mac = parts[2].upper()
                dev = self.find_device_by_mac_or_ieee(mac)
                if not dev or not dev.get("sinric_id"):
                    return

                sid = dev["sinric_id"].strip()
                if "motion" in data and self.loop:
                    is_motion = bool(data["motion"])
                    asyncio.run_coroutine_threadsafe(
                        self.send_sensor_event(sid, "motion", {"state": "detected" if is_motion else "notDetected"}),
                        self.loop,
                    )

        except Exception as e:
            logger.debug(f"Error handling MQTT message for Sinric Pro: {e}")

    # -------------------------------------------------------------------------
    # Sinric Pro WebSocket & Cryptography
    # -------------------------------------------------------------------------

    def sign_message(self, payload: dict[str, Any]) -> str:
        """Serialize the payload ONCE, HMAC those exact bytes, and splice them into the envelope."""
        payload_str = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
        sig = base64.b64encode(
            hmac.new(
                self.app_secret.encode("utf-8"),
                payload_str.encode("utf-8"),
                hashlib.sha256,
            ).digest()
        ).decode()
        return (
            '{"header":{"payloadVersion":2,"signatureVersion":1},"payload":'
            + payload_str
            + ',"signature":{"HMAC":"'
            + sig
            + '"}}'
        )

    async def send_sensor_event(self, device_id: str, action: str, value: Any) -> bool:
        """Send an arbitrary Sinric Pro sensor event (device -> cloud)."""
        if not self.ws:
            logger.debug(f"Cannot send {action} to {device_id}: WebSocket is offline")
            return False

        payload = {
            "action": action,
            "cause": {"type": "PHYSICAL_INTERACTION"},
            "createdAt": int(time.time()),
            "deviceId": device_id,
            "type": "event",
            "value": value,
        }
        try:
            signed = self.sign_message(payload)
            await self.ws.send(signed)
            logger.info(f"[SinricPro] Sent {action} event -> {device_id}: {value}")
            return True
        except Exception as e:
            logger.error(f"[SinricPro] Failed to send {action} event: {e}")
            return False

    async def handle_cloud_message(self, ws: Any, message_str: str) -> None:
        """Handle incoming command from Sinric Pro cloud (voice assistants)."""
        try:
            msg = json.loads(message_str)
            if list(msg.keys()) == ["timestamp"]:
                return

            header = msg.get("header", {})
            if "responseFor" in header:
                resp_for = header.get("responseFor")
                payload = msg.get("payload", {})
                success = payload.get("success")
                msg_txt = payload.get("message", "")
                logger.info(f"[SinricPro] Cloud response for {resp_for}: success={success} {msg_txt}")
                return

            action = msg.get("action")
            device_id = msg.get("payload", {}).get("deviceId")
            value = msg.get("payload", {}).get("value", {})

            if not action and not device_id:
                return

            logger.info(f"[SinricPro] Incoming action: {action} for Device: {device_id}")

            if action == "setPowerState":
                state = value.get("state") == "On"
                state_str = "ON" if state else "OFF"
                target_dev = self.find_device_by_sinric_id(device_id)

                if target_dev and self.mqtt_client and self.mqtt_connected:
                    proto = target_dev.get("protocol", "zigbee" if target_dev.get("ieee") else "ble")
                    if proto == "zigbee":
                        target = target_dev.get("name") or target_dev.get("ieee") or target_dev.get("mac")
                        self.mqtt_client.publish(
                            f"zigbee2mqtt/{target}/set",
                            json.dumps({"state": state_str}),
                        )
                    elif proto == "ble":
                        mac = target_dev.get("mac", "").upper()
                        self.mqtt_client.publish(
                            f"iot-hub/ble/{mac}/set",
                            json.dumps({"state": state_str, "action": "on" if state else "off"}),
                        )

                # Return success response to cloud
                response = {
                    "header": {"responseFor": "setPowerState", "responseVersion": 2},
                    "payload": {
                        "deviceId": device_id,
                        "value": {"state": "On" if state else "Off"},
                        "success": True,
                    },
                    "timestamp": int(time.time()),
                }
                await ws.send(json.dumps(response))

        except Exception as e:
            logger.error(f"[SinricPro] Error handling cloud message: {e}")

    async def run(self) -> None:
        """Main service loop connecting to Sinric Pro WebSocket."""
        import websockets

        self.loop = asyncio.get_running_loop()
        self.start_mqtt()

        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        while self.running:
            self._load_config()
            if not self.app_key or not self.app_secret:
                logger.info("Sinric Pro app_key / app_secret not configured. Cloud bridge idling (checking every 30s)...")
                await asyncio.sleep(30)
                continue

            device_ids = [
                d["sinric_id"].strip()
                for d in self.devices
                if d.get("sinric_id") and d["sinric_id"].strip()
            ]

            headers = {
                "appkey": self.app_key,
                "deviceids": ";".join(device_ids),
                "platform": "Linksys-WHW03-IoT-Hub",
                "version": "1.0.0",
            }

            logger.info(f"Connecting to Sinric Pro ({self.ws_url}) with {len(device_ids)} device(s)...")

            try:
                async with websockets.connect(
                    self.ws_url,
                    additional_headers=headers,
                    ssl=ssl_ctx,
                    ping_interval=30,
                    ping_timeout=15,
                ) as ws:
                    self.ws = ws
                    logger.info("Connected to Sinric Pro cloud successfully.")

                    while self.running:
                        try:
                            msg = await asyncio.wait_for(ws.recv(), timeout=60)
                            await self.handle_cloud_message(ws, msg)
                        except TimeoutError:
                            # Periodic heartbeat check
                            continue

            except Exception as e:
                logger.warning(f"Sinric Pro WebSocket error: {e}. Reconnecting in 10s...")
                self.ws = None
                await asyncio.sleep(10)

        self.stop_mqtt()
        logger.info("Sinric Pro cloud service stopped.")


def main() -> None:
    svc = SinricService()

    def handle_signal(*_args: Any) -> None:
        logger.info("Shutdown signal received.")
        svc.running = False

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        asyncio.run(svc.run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
