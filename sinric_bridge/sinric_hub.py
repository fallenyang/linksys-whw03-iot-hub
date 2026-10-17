#!/usr/bin/env python3
"""
Sinric Pro Client Daemon for Linksys WHW03 IoT Hub
Connects to Sinric Pro WebSocket (ws.sinric.pro), manages virtual devices,
and bridges incoming Alexa/Google Home commands to local BLE/Zigbee devices.
Includes continuous BLE passive scanner for SwitchBot Motion/Contact sensors.
"""

import asyncio
import base64
import glob
import hashlib
import hmac
import json
import logging
import os
import socket
import sqlite3
import ssl
import struct
import sys
import threading
import time

try:
    if (
        os.path.exists("/data/iot-hub/site-packages")
        and "/data/iot-hub/site-packages" not in sys.path
    ):
        sys.path.insert(0, "/data/iot-hub/site-packages")
    import paho.mqtt.client as mqtt

    MQTT_AVAILABLE = True
except ImportError:
    MQTT_AVAILABLE = False

try:
    from bleparser import BleParser

    BLEPARSER_AVAILABLE = True
except ImportError:
    BleParser = None
    BLEPARSER_AVAILABLE = False

ZigbeeBridge = None

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
)
logger = logging.getLogger("SinricBridge")

CONFIG_PATH = os.environ.get("SINRIC_CONFIG", "/etc/sinric_config.json")
SENSOR_STATE_FILE = "/tmp/sensor_state.json"
IPC_SOCKET_PATH = "/tmp/sinric_hub.sock"
DEVICES_PATH = os.environ.get("SINRIC_DEVICES", "/etc/sinric_devices.json")
EVENTS_FILE = "/tmp/device_events.json"

# Minimum seconds between motion events for one device. Sinric Pro rate-limits
# sensor events (documented as 1 per 60 s) and explicitly warns against spamming;
# this only guards against rapid flaps -- steady state changes still send.
MOTION_DEBOUNCE_S = 2.0


def set_led(color, state, blink=False, delay_ms=500):
    """Control RGB indicator LED (blue, green, red) via sysfs."""
    base = f"/sys/class/leds/{color}:indicator"
    if not os.path.exists(base):
        return
    trig_path = f"{base}/trigger"
    bright_path = f"{base}/brightness"
    try:
        if blink:
            with open(trig_path, "w") as f:
                f.write("timer\n")
            with open(f"{base}/delay_on", "w") as f:
                f.write(f"{delay_ms}\n")
            with open(f"{base}/delay_off", "w") as f:
                f.write(f"{delay_ms}\n")
        else:
            with open(trig_path, "w") as f:
                f.write("none\n")
            with open(bright_path, "w") as f:
                f.write("255\n" if state else "0\n")
    except OSError:
        pass


def hci_index():
    """Resolve the HCI controller index dynamically.

    The kernel may register the CSR8811 as hci1+ after a re-attach, so we must
    not assume hci0 (see init.d/csr8811 and tools/switchbot_ctl.py).
    """
    devs = sorted(glob.glob("/sys/class/bluetooth/hci*"))
    for dev in devs:
        name = os.path.basename(dev)
        try:
            return int(name[3:])
        except ValueError:
            continue
    return 0


def load_config():
    config_path = os.environ.get("SINRIC_CONFIG", CONFIG_PATH)
    devices_path = os.environ.get("SINRIC_DEVICES", DEVICES_PATH)
    if not os.path.exists(config_path):
        logger.error(f"Config file not found at {config_path}")
        return None
    with open(config_path, "r") as f:
        cfg = json.load(f)

    # Prefer dedicated /etc/sinric_devices.json if present
    if os.path.exists(devices_path):
        try:
            with open(devices_path, "r") as f:
                devs = json.load(f)
                if isinstance(devs, list):
                    cfg["devices"] = devs
                elif isinstance(devs, dict) and "devices" in devs:
                    cfg["devices"] = devs["devices"]
        except (OSError, ValueError, json.JSONDecodeError) as e:
            logger.warning(f"Failed to load {devices_path}: {e}")

    return cfg


class DeviceEventLogger:
    """Logger for structured device events, persisted to SQLite on eMMC (/data/iot-hub/data/events.sqlite)
    with JSON mirror (/tmp/device_events.json) for backward compatibility."""

    MAX_EVENTS = 200
    MAX_SQLITE_EVENTS = 10000

    def __init__(self, storage_path=EVENTS_FILE, db_path=None):
        self.storage_path = storage_path
        self.events = []
        self._mqtt_client = None
        self._lock = threading.Lock()
        self._event_count = 0

        if db_path:
            self.db_path = db_path
        elif os.path.exists("/data"):
            os.makedirs("/data/iot-hub/data", exist_ok=True)
            self.db_path = "/data/iot-hub/data/events.sqlite"
        elif storage_path != EVENTS_FILE:
            # For isolated unit tests with custom storage_path
            self.db_path = storage_path.replace(".json", ".sqlite")
        else:
            self.db_path = "/tmp/events.sqlite"

        self._init_db()
        self._load_events()
        self._event_count = len(self.events)

    def set_mqtt_client(self, mqtt_client):
        self._mqtt_client = mqtt_client

    def _get_connection(self):
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        try:
            with self._get_connection() as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS events (
                        id TEXT PRIMARY KEY,
                        timestamp TEXT,
                        date TEXT,
                        time_epoch INTEGER,
                        device_name TEXT,
                        device_id TEXT,
                        protocol TEXT,
                        event_type TEXT,
                        icon TEXT,
                        title TEXT,
                        detail TEXT,
                        status TEXT,
                        metadata TEXT
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_events_epoch ON events(time_epoch)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_events_proto ON events(protocol)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_events_dev ON events(device_id)"
                )
        except Exception as e:
            logger.warning(
                f"Failed to initialize SQLite events table at {self.db_path}: {e}"
            )

    def _load_events(self):
        loaded = False
        try:
            with self._get_connection() as conn:
                cur = conn.execute(
                    "SELECT * FROM events ORDER BY rowid DESC LIMIT ?",
                    (self.MAX_EVENTS,),
                )
                rows = cur.fetchall()
                if rows:
                    self.events = [self._row_to_dict(r) for r in rows]
                    loaded = True
        except Exception as e:
            logger.debug(f"SQLite load events fallback: {e}")

        if not loaded and os.path.exists(self.storage_path):
            try:
                with open(self.storage_path, "r") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        self.events = data[: self.MAX_EVENTS]
                        with self._get_connection() as conn:
                            for evt in self.events:
                                conn.execute(
                                    """
                                    INSERT OR IGNORE INTO events
                                    (id, timestamp, date, time_epoch, device_name, device_id, protocol, event_type, icon, title, detail, status, metadata)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                    """,
                                    (
                                        evt.get("id"),
                                        evt.get("timestamp"),
                                        evt.get("date"),
                                        evt.get("time_epoch", int(time.time())),
                                        evt.get("device_name", ""),
                                        evt.get("device_id", ""),
                                        evt.get("protocol", "iot"),
                                        evt.get("event_type", "info"),
                                        evt.get("icon", "📝"),
                                        evt.get("title", ""),
                                        evt.get("detail", ""),
                                        evt.get("status", "info"),
                                        json.dumps(evt.get("metadata", {})),
                                    ),
                                )
            except (OSError, ValueError, json.JSONDecodeError):
                self.events = []

    def _row_to_dict(self, row):
        meta = {}
        if row["metadata"]:
            try:
                meta = json.loads(row["metadata"])
            except (ValueError, json.JSONDecodeError):
                meta = {}
        return {
            "id": row["id"],
            "timestamp": row["timestamp"],
            "date": row["date"],
            "time_epoch": row["time_epoch"],
            "device_name": row["device_name"],
            "device_id": row["device_id"],
            "protocol": row["protocol"],
            "event_type": row["event_type"],
            "icon": row["icon"],
            "title": row["title"],
            "detail": row["detail"],
            "status": row["status"],
            "metadata": meta,
        }

    def _save_events(self):
        try:
            tmp = self.storage_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.events, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.storage_path)
        except OSError as e:
            logger.warning(f"Failed to save device events: {e}")

    def log(
        self,
        device_name: str,
        device_id: str,
        protocol: str,
        event_type: str,
        title: str,
        detail: str = "",
        status: str = "info",
        icon: str = "📝",
        metadata: dict | None = None,
    ):
        now = time.time()
        with self._lock:
            self._event_count += 1
            evt_id = f"evt_{int(now)}_{self._event_count}"
            evt = {
                "id": evt_id,
                "timestamp": time.strftime("%H:%M:%S", time.localtime(now)),
                "date": time.strftime("%Y-%m-%d", time.localtime(now)),
                "time_epoch": int(now),
                "device_name": device_name,
                "device_id": device_id,
                "protocol": protocol,
                "event_type": event_type,
                "icon": icon,
                "title": title,
                "detail": detail,
                "status": status,
                "metadata": metadata or {},
            }
            try:
                with self._get_connection() as conn:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO events
                        (id, timestamp, date, time_epoch, device_name, device_id, protocol, event_type, icon, title, detail, status, metadata)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            evt["id"],
                            evt["timestamp"],
                            evt["date"],
                            evt["time_epoch"],
                            evt["device_name"],
                            evt["device_id"],
                            evt["protocol"],
                            evt["event_type"],
                            evt["icon"],
                            evt["title"],
                            evt["detail"],
                            evt["status"],
                            json.dumps(evt["metadata"]),
                        ),
                    )
                    cur = conn.execute("SELECT COUNT(*) FROM events")
                    cnt = cur.fetchone()[0]
                    if cnt > self.MAX_SQLITE_EVENTS:
                        excess = cnt - self.MAX_SQLITE_EVENTS
                        conn.execute(
                            "DELETE FROM events WHERE rowid IN (SELECT rowid FROM events ORDER BY rowid ASC LIMIT ?)",
                            (excess,),
                        )
            except Exception as e:
                logger.warning(f"SQLite log persist failed: {e}")

            self.events.insert(0, evt)
            if len(self.events) > self.MAX_EVENTS:
                self.events = self.events[: self.MAX_EVENTS]
            self._save_events()

        if self._mqtt_client:
            try:
                self._mqtt_client.publish_event(evt)
            except Exception:
                pass

        logger.info(f"[{protocol.upper()}] {title} ({device_name}): {detail}")
        return evt

    def get_events(
        self,
        limit: int = 200,
        protocol: str | None = None,
        device_id: str | None = None,
    ):
        try:
            with self._get_connection() as conn:
                query = "SELECT * FROM events WHERE 1=1"
                params = []
                if protocol:
                    query += " AND protocol = ?"
                    params.append(protocol)
                if device_id:
                    query += " AND device_id = ?"
                    params.append(device_id)
                query += " ORDER BY rowid DESC LIMIT ?"
                params.append(limit)

                cur = conn.execute(query, params)
                rows = cur.fetchall()
                if rows:
                    return [self._row_to_dict(r) for r in rows]
        except Exception as e:
            logger.debug(f"SQLite get_events query error: {e}")

        with self._lock:
            evts = list(self.events)
        if protocol:
            evts = [e for e in evts if e.get("protocol") == protocol]
        if device_id:
            evts = [e for e in evts if e.get("device_id") == device_id]
        return evts[:limit]

    def get_stats(self):
        try:
            with self._get_connection() as conn:
                cur = conn.execute("SELECT COUNT(*) FROM events")
                total = cur.fetchone()[0]
                cur = conn.execute(
                    "SELECT protocol, COUNT(*) FROM events GROUP BY protocol"
                )
                proto_counts = dict(cur.fetchall())
                cur = conn.execute(
                    "SELECT status, COUNT(*) FROM events GROUP BY status"
                )
                status_counts = dict(cur.fetchall())
                return {
                    "total_events": total,
                    "by_protocol": proto_counts,
                    "by_status": status_counts,
                    "db_path": self.db_path,
                }
        except Exception as e:
            return {"total_events": len(self.events), "error": str(e)}

    def clear(self):
        with self._lock:
            try:
                with self._get_connection() as conn:
                    conn.execute("DELETE FROM events")
            except Exception as e:
                logger.warning(f"SQLite clear failed: {e}")
            self.events = []
            self._save_events()


AUTOMATIONS_FILE = os.environ.get(
    "AUTOMATIONS_FILE",
    "/data/iot-hub/data/automations.json"
    if os.path.exists("/data")
    else "/tmp/automations.json",
)


class LocalAutomationEngine:
    """Lightweight, offline event-driven automation engine for Linksys IoT Hub.

    Evaluates rules against incoming MQTT/BLE/Zigbee events and triggers
    cross-protocol actions (e.g. Zigbee button click -> BLE SwitchBot press).
    Stores rules in automations.json with atomic writes.
    """

    def __init__(self, hub=None, storage_path=None):
        self.hub = hub
        self._lock = threading.Lock()
        if storage_path:
            self.storage_path = storage_path
        elif os.path.exists("/data"):
            os.makedirs("/data/iot-hub/data", exist_ok=True)
            self.storage_path = "/data/iot-hub/data/automations.json"
        else:
            self.storage_path = os.environ.get(
                "AUTOMATIONS_FILE", "/tmp/automations.json"
            )

        self.rules = []
        self._load_rules()

    def _load_rules(self):
        with self._lock:
            if not os.path.exists(self.storage_path):
                self.rules = []
                return
            try:
                with open(self.storage_path, "r") as f:
                    data = json.load(f)
                    self.rules = data if isinstance(data, list) else []
            except (OSError, ValueError, json.JSONDecodeError) as e:
                logger.warning(
                    f"Failed to load automations from {self.storage_path}: {e}"
                )
                self.rules = []

    def _save_rules(self):
        tmp = self.storage_path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(self.rules, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.storage_path)
        except OSError as e:
            logger.warning(f"Failed to save automations: {e}")
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def get_rules(self) -> list[dict]:
        with self._lock:
            return list(self.rules)

    def get_rule(self, rule_id: str) -> dict | None:
        with self._lock:
            for r in self.rules:
                if str(r.get("id")) == str(rule_id):
                    return dict(r)
        return None

    def save_rule(self, rule: dict) -> dict:
        with self._lock:
            rule_id = str(
                rule.get("id") or f"auto_{int(time.time())}_{len(self.rules) + 1}"
            )
            rule["id"] = rule_id
            if "enabled" not in rule:
                rule["enabled"] = True

            idx = None
            for i, r in enumerate(self.rules):
                if str(r.get("id")) == rule_id:
                    idx = i
                    break
            if idx is not None:
                self.rules[idx] = rule
            else:
                self.rules.append(rule)
            self._save_rules()
            logger.info(
                f"[Automation] Saved rule '{rule.get('name', rule_id)}' ({rule_id})"
            )
            return rule

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            before_len = len(self.rules)
            self.rules = [r for r in self.rules if str(r.get("id")) != str(rule_id)]
            if len(self.rules) < before_len:
                self._save_rules()
                logger.info(f"[Automation] Deleted rule {rule_id}")
                return True
            return False

    def toggle_rule(self, rule_id: str, enabled: bool) -> bool:
        with self._lock:
            for r in self.rules:
                if str(r.get("id")) == str(rule_id):
                    r["enabled"] = bool(enabled)
                    self._save_rules()
                    logger.info(
                        f"[Automation] Rule '{r.get('name')}' toggled to {'enabled' if enabled else 'disabled'}"
                    )
                    return True
            return False

    def evaluate_and_execute(self, event: dict) -> list[dict]:
        """Evaluate event context against all enabled rules and execute matching actions."""
        matching_rules = []
        with self._lock:
            for rule in self.rules:
                if not rule.get("enabled", True):
                    continue
                if self._matches(rule, event):
                    matching_rules.append(dict(rule))

        executed = []
        for rule in matching_rules:
            actions = rule.get("actions", [])
            self.execute_actions(actions, rule=rule, trigger_event=event)
            executed.append(rule)
        return executed

    def _matches(self, rule: dict, event: dict) -> bool:
        trigger = rule.get("trigger", {})
        if not trigger:
            return False

        # Protocol check ('any', 'zigbee', 'ble')
        t_proto = str(trigger.get("protocol", "any")).lower()
        e_proto = str(event.get("protocol", "")).lower()
        if t_proto != "any" and t_proto != e_proto:
            return False

        # Device ID or Device Name check
        t_dev = str(trigger.get("device_id") or trigger.get("target") or "").lower()
        e_dev_id = str(event.get("device_id") or "").lower()
        e_dev_name = str(event.get("device_name") or "").lower()
        if t_dev and t_dev != "any":
            clean_t = t_dev.replace(":", "").replace("-", "")
            clean_eid = e_dev_id.replace(":", "").replace("-", "")
            if clean_t != clean_eid and t_dev != e_dev_name and t_dev != e_dev_id:
                return False

        # Property / Action match
        t_prop = trigger.get("property")
        t_val = trigger.get("value")
        if t_prop:
            e_val = event.get(t_prop)
            if e_val is None and t_prop == "action":
                e_val = event.get("value")
            if t_val is not None:
                if str(e_val).lower() != str(t_val).lower():
                    return False

        # Additional conditions
        conditions = rule.get("conditions", [])
        for cond in conditions:
            c_prop = cond.get("property")
            c_op = cond.get("op", "==")
            c_val = cond.get("value")
            actual = event.get(c_prop)
            if actual is None:
                return False
            if (
                c_op == "=="
                and str(actual).lower() != str(c_val).lower()
                or c_op == "!="
                and str(actual).lower() == str(c_val).lower()
            ):
                return False

        return True

    def execute_actions(
        self,
        actions: list[dict],
        rule: dict | None = None,
        trigger_event: dict | None = None,
    ):
        """Execute action list with safe error boundaries and logging."""
        rule_name = (rule.get("name") if rule else "Manual Action") or "Unnamed Rule"
        rule_id = (rule.get("id") if rule else "manual") or "manual"
        t_name = (
            trigger_event.get("device_name", "Device")
            if trigger_event
            else "Manual Trigger"
        )

        for act in actions:
            act_type = str(act.get("type", "")).lower()
            target = act.get("target", "")
            val = act.get("value")
            try:
                if act_type in (
                    "ble_bot",
                    "switchbot_bot",
                    "switch",
                    "ble_bulb",
                    "ble_plug",
                    "ble_actuator",
                ):
                    prof = act.get("profile", "auto")
                    if act_type == "ble_bulb":
                        prof = act.get("profile", "bulb_triones")
                    elif act_type == "ble_plug":
                        prof = act.get("profile", "tuya_ble")
                    elif act_type in ("ble_bot", "switchbot_bot"):
                        prof = "switchbot"

                    action = act.get("command") or act.get("action")
                    if not action:
                        if val in (True, "on", "true", 1):
                            action = "on"
                        elif val in (False, "off", "false", 0):
                            action = "off"
                        else:
                            action = "press"

                    kwargs = {}
                    if "brightness" in act:
                        kwargs["brightness"] = act["brightness"]
                    if "rgb" in act:
                        kwargs["rgb"] = act["rgb"]

                    if self.hub:
                        loop = getattr(self.hub, "loop", None)
                        if hasattr(self.hub, "trigger_ble_device"):
                            coro = self.hub.trigger_ble_device(
                                target, action=action, profile=prof, **kwargs
                            )
                        else:
                            st = action in ("on", "press")
                            coro = self.hub.trigger_ble_bot(target, st)

                        if loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(coro, loop)
                        else:
                            asyncio.create_task(coro)
                    logger.info(
                        f"[Automation] Executed BLE actuator {target} -> action={action}, profile={prof}"
                    )

                elif act_type in ("zigbee_set", "zigbee_switch", "light"):
                    st = val in (True, "on", "true", 1)
                    # 1. Try local zigbee coordinator if available
                    if self.hub and getattr(self.hub, "zigbee", None):
                        loop = getattr(self.hub, "loop", None)
                        if loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(
                                self.hub.zigbee.send_command(
                                    target,
                                    "setPowerState",
                                    {"state": "On" if st else "Off"},
                                ),
                                loop,
                            )
                    # 2. Also publish to Zigbee2MQTT topic for seamless Z2M control
                    if (
                        self.hub
                        and getattr(self.hub, "mqtt_client", None)
                        and self.hub.mqtt_client.client
                    ):
                        topic = f"zigbee2mqtt/{target}/set"
                        payload = json.dumps({"state": "ON" if st else "OFF"})
                        self.hub.mqtt_client.client.publish(topic, payload)
                    logger.info(
                        f"[Automation] Executed Zigbee set {target} -> state={st}"
                    )

                elif act_type in ("doorbell_chime", "doorbell", "chime"):
                    if self.hub:
                        loop = getattr(self.hub, "loop", None)
                        if loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(
                                self.hub.send_sensor_event(
                                    target, "DoorbellPress", {"state": "pressed"}
                                ),
                                loop,
                            )
                    logger.info(
                        f"[Automation] Dispatched Alexa Doorbell chime for {target}"
                    )

                elif act_type == "mqtt_publish":
                    topic = act.get("topic", "iot-hub/custom")
                    payload = (
                        json.dumps(val)
                        if isinstance(val, (dict, list))
                        else str(val or "")
                    )
                    if (
                        self.hub
                        and getattr(self.hub, "mqtt_client", None)
                        and self.hub.mqtt_client.client
                    ):
                        self.hub.mqtt_client.client.publish(topic, payload)
                    logger.info(f"[Automation] Published MQTT {topic} -> {payload}")

                elif act_type == "led_flash":
                    if self.hub and hasattr(self.hub, "flash_led_success"):
                        loop = getattr(self.hub, "loop", None)
                        if loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(
                                self.hub.flash_led_success(), loop
                            )

            except Exception as e:
                logger.warning(f"[Automation] Action {act_type} failed: {e}")

        # Audit log to SQLite on eMMC & broadcast to MQTT
        if self.hub and hasattr(self.hub, "event_logger") and self.hub.event_logger:
            self.hub.event_logger.log(
                device_name=rule_name,
                device_id=rule_id,
                protocol="automation",
                event_type="rule_executed",
                title=f"⚡ Automation ({rule_name})",
                detail=f"Rule triggered by {t_name}. Executed {len(actions)} action(s).",
                icon="⚡",
                status="success",
                metadata={"actions": actions, "trigger": trigger_event},
            )


class LocalMQTTClient:
    """Embedded Mosquitto MQTT Client for telemetry, device control, and HA Discovery."""

    def __init__(self, hub=None, broker_host="127.0.0.1", broker_port=1883):
        self.hub = hub
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.client = None
        self.connected = False

        if not MQTT_AVAILABLE:
            logger.info("paho-mqtt not available; MQTT bridge disabled.")
            return

        try:
            try:
                self.client = mqtt.Client(
                    callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                    client_id="linksys_iot_hub",
                )
            except (AttributeError, TypeError):
                self.client = mqtt.Client(client_id="linksys_iot_hub")

            self.client.on_connect = self._on_connect
            self.client.on_disconnect = self._on_disconnect
            self.client.on_message = self._on_message
            self.client.will_set(
                "iot-hub/status",
                json.dumps({"state": "offline", "hub": "linksys_whw03"}),
                retain=True,
            )
            self.client.connect_async(self.broker_host, self.broker_port, keepalive=60)
            self.client.loop_start()
            logger.info(
                f"Local MQTT client connecting to {self.broker_host}:{self.broker_port}..."
            )
        except Exception as e:
            logger.warning(f"Failed to start local MQTT client: {e}")
            self.client = None

    def _on_connect(self, client, userdata, flags, rc, *args):
        code = rc if isinstance(rc, int) else getattr(rc, "value", rc)
        if code == 0:
            self.connected = True
            logger.info("Connected to local Mosquitto MQTT broker (127.0.0.1:1883)")
            try:
                client.subscribe(
                    [
                        ("iot-hub/+/+/set", 0),
                        ("iot-hub/permit_join", 0),
                        ("iot-hub/restart", 0),
                        ("zigbee2mqtt/#", 0),
                        ("iot/ble/#", 0),
                        ("iot/automation/#", 0),
                    ]
                )
                self.client.publish(
                    "iot-hub/status",
                    json.dumps(
                        {
                            "state": "online",
                            "model": "Linksys WHW03",
                            "services": [
                                "ezsp_zigbee",
                                "switchbot_ble",
                                "sinric_cloud",
                            ],
                        }
                    ),
                    retain=True,
                )
                self.publish_all_discovery()
            except Exception as e:
                logger.warning(f"Error in MQTT post-connect: {e}")
        else:
            self.connected = False
            logger.warning(f"MQTT connection failed with code {code}")

    def _on_disconnect(self, client, userdata, rc, *args):
        self.connected = False
        logger.info("Disconnected from local MQTT broker")

    def _on_message(self, client, userdata, msg):
        try:
            topic = msg.topic
            payload_str = msg.payload.decode("utf-8", errors="ignore").strip()
            data = {}
            if payload_str.startswith(("{", "[")):
                try:
                    data = json.loads(payload_str)
                except Exception:
                    data = {"raw": payload_str}
            else:
                data = {"raw": payload_str}

            logger.info(f"[MQTT Recv] {topic} -> {data}")
            if not self.hub:
                return

            loop = None
            try:
                loop = self.hub.loop
            except AttributeError:
                pass

            parts = topic.split("/")
            # Topic format: iot-hub/<protocol>/<device_id>/set
            if len(parts) >= 4 and parts[0] == "iot-hub" and parts[3] == "set":
                proto = parts[1].lower()
                dev_id = parts[2]
                state = data.get("state")
                if state is None:
                    act = str(data.get("action", data.get("raw", ""))).lower()
                    state = act in ("on", "true", "1", "press")
                if proto == "ble":
                    action_cmd = data.get("action")
                    if not action_cmd:
                        action_cmd = "on" if state else "off"
                    prof = data.get("profile", "auto")
                    kw = {}
                    if "brightness" in data:
                        kw["brightness"] = data["brightness"]
                    if "rgb" in data:
                        kw["rgb"] = data["rgb"]
                    if "raw" in data:
                        kw["raw"] = data["raw"]
                    if "handle" in data:
                        kw["handle"] = data["handle"]

                    if hasattr(self.hub, "trigger_ble_device"):
                        coro = self.hub.trigger_ble_device(
                            dev_id, action=action_cmd, profile=prof, **kw
                        )
                    else:
                        coro = self.hub.trigger_ble_bot(dev_id, bool(state))

                    if loop and loop.is_running():
                        asyncio.run_coroutine_threadsafe(coro, loop)
                    else:
                        asyncio.create_task(coro)
                elif proto == "zigbee":
                    logger.info(f"MQTT Zigbee command for {dev_id}: {data}")
                    hub = self.hub
                    zigbee = hub.zigbee if hub else None
                    if zigbee:
                        action = data.get("action", "setPowerState")
                        val = data.get("value", {"state": "On" if state else "Off"})
                        if loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(
                                zigbee.send_command(dev_id, action, val), loop
                            )
                        else:
                            asyncio.create_task(
                                zigbee.send_command(dev_id, action, val)
                            )

            elif topic == "iot-hub/permit_join":
                dur = int(data.get("duration", 180))
                hub = self.hub
                zigbee = hub.zigbee if hub else None
                if hub and zigbee:
                    if dur > 0:
                        if loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(
                                zigbee.open_permit_join(dur), loop
                            )
                        else:
                            zigbee.permit_join(dur)
                        hub.set_led_pairing()
                        hub.event_logger.log(
                            device_name="Zigbee Coordinator",
                            device_id="coordinator",
                            protocol="zigbee",
                            event_type="pairing_mode",
                            title=f"Zigbee Pairing Mode ({dur}s)",
                            detail=f"Pairing window opened via MQTT command for {dur} seconds.",
                            icon="📡",
                            status="info",
                        )
                    else:
                        if loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(
                                zigbee.close_permit_join(), loop
                            )
                        else:
                            zigbee.permit_join(0)
                        hub.set_led_normal()
                        hub.event_logger.log(
                            device_name="Zigbee Coordinator",
                            device_id="coordinator",
                            protocol="zigbee",
                            event_type="pairing_closed",
                            title="Zigbee Pairing Closed",
                            detail="Pairing mode closed via MQTT command.",
                            icon="🔒",
                            status="info",
                        )

            # Evaluate local automations on any inbound MQTT message
            hub = self.hub
            if hub and getattr(hub, "automation_engine", None):
                parts = topic.split("/")
                # Handle zigbee2mqtt topics: zigbee2mqtt/<device_name>
                if (
                    parts[0] == "zigbee2mqtt"
                    and len(parts) >= 2
                    and parts[1] != "bridge"
                    and not topic.endswith("/set")
                ):
                    dev_name = parts[1]
                    clean_id = dev_name.lower().replace("0x", "").replace(":", "")

                    # 1. Check for button action in payload
                    raw_action = data.get("action")
                    if raw_action:
                        act = str(raw_action).lower().strip()
                        click_map = {
                            "single": ("singlePress", "Single Click"),
                            "1": ("singlePress", "Single Click"),
                            "double": ("doublePress", "Double Click"),
                            "2": ("doublePress", "Double Click"),
                            "hold": ("longPress", "Long Press"),
                            "long": ("longPress", "Long Press"),
                            "release": ("longPress", "Long Press"),
                            "3": ("longPress", "Long Press"),
                        }
                        click_val, click_label = click_map.get(
                            act, ("singlePress", "Single Click")
                        )

                        # Match friendly name from devices if registered
                        display_name = dev_name
                        target_sinric_id = None
                        for dev in self.hub.devices or []:
                            dev_n = str(dev.get("name", "")).lower()
                            dev_ieee = (
                                str(dev.get("ieee", dev.get("mac", "")))
                                .lower()
                                .replace(":", "")
                                .replace("0x", "")
                            )
                            if (
                                dev_name.lower() in (dev_n, dev_ieee)
                                or clean_id == dev_ieee
                            ):
                                display_name = dev.get("name", dev_name)
                                target_sinric_id = dev.get("sinric_id")
                                break

                        # Always log button events to hub event logger (WebUI / SQLite)
                        if getattr(self.hub, "event_logger", None):
                            self.hub.event_logger.log(
                                device_name=display_name,
                                device_id=clean_id,
                                protocol="zigbee",
                                event_type="smart_button",
                                title=f"Smart Button ({click_label})",
                                detail=f"Physical {click_label.lower()} detected on '{display_name}' ({dev_name}).",
                                icon="🔘",
                                status="success",
                                metadata={
                                    "click_type": click_val,
                                    "action": act,
                                    "raw_data": data,
                                },
                            )

                        # Forward to Sinric Pro cloud if mapped
                        if target_sinric_id and loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(
                                    self.hub.send_sensor_event(
                                        target_sinric_id,
                                        "setSmartButtonState",
                                        {"state": click_val},
                                        device_name=display_name,
                                        protocol="zigbee",
                                    ),
                                    loop,
                                )

                    # 2. Forward sensor telemetry to matching Sinric Pro virtual devices
                    for dev in self.hub.devices or []:
                        dev_n = str(dev.get("name", "")).lower()
                        dev_ieee = (
                            str(dev.get("ieee", dev.get("mac", "")))
                            .lower()
                            .replace(":", "")
                            .replace("0x", "")
                        )
                        if (
                            dev_name.lower() in (dev_n, dev_ieee)
                            or clean_id == dev_ieee
                        ):
                            sinric_id = dev.get("sinric_id")
                            if not sinric_id:
                                continue

                            # Handle motion / occupancy
                            if "occupancy" in data:
                                occ = bool(data["occupancy"])
                                if loop and loop.is_running():
                                    asyncio.run_coroutine_threadsafe(
                                        self.hub.send_sensor_event(
                                            sinric_id,
                                            "setMotionState",
                                            {"state": "motion" if occ else "clear"},
                                            device_name=dev.get("name", dev_name),
                                            protocol="zigbee",
                                        ),
                                        loop,
                                    )

                            # Handle contact sensor
                            if "contact" in data:
                                closed = bool(data["contact"])
                                if loop and loop.is_running():
                                    asyncio.run_coroutine_threadsafe(
                                        self.hub.send_sensor_event(
                                            sinric_id,
                                            "setContactState",
                                            {"state": "closed" if closed else "open"},
                                            device_name=dev.get("name", dev_name),
                                            protocol="zigbee",
                                        ),
                                        loop,
                                    )

                            # Handle power state report
                            if "state" in data and not raw_action:
                                st = str(data["state"]).upper() == "ON"
                                if loop and loop.is_running():
                                    asyncio.run_coroutine_threadsafe(
                                        self.hub.send_sensor_event(
                                            sinric_id,
                                            "setPowerState",
                                            {"state": "On" if st else "Off"},
                                            device_name=dev.get("name", dev_name),
                                            protocol="zigbee",
                                        ),
                                        loop,
                                    )

                    # 3. Evaluate local automations
                    evt_ctx = {
                        "protocol": "zigbee",
                        "device_id": dev_name,
                        "device_name": dev_name,
                        "event_type": "smart_button" if raw_action else "zigbee2mqtt",
                        "property": "action" if raw_action else ("state" if "state" in data else "telemetry"),
                        "value": raw_action or data.get("state"),
                        "action": raw_action,
                        "state": data.get("state"),
                        "raw_data": data,
                    }
                    hub.automation_engine.evaluate_and_execute(evt_ctx)
                elif (
                    parts[0] == "zigbee2mqtt"
                    and len(parts) >= 2
                    and parts[1] == "bridge"
                ):
                    if topic == "zigbee2mqtt/bridge/response/permit_join":
                        val = data.get("data", {}).get("value")
                        if val is True:
                            hub.z2m_permit_active = True
                            raw_t = data.get("data", {}).get("time", 180)
                            try:
                                t_val = max(1, int(raw_t))
                            except (ValueError, TypeError):
                                t_val = 180
                            hub.z2m_permit_until = time.monotonic() + t_val
                            try:
                                hub.set_led_pairing()
                            except Exception as led_err:
                                logger.debug(f"LED pairing call error: {led_err}")
                        elif val is False:
                            hub.z2m_permit_active = False
                            hub.z2m_permit_until = 0.0
                            try:
                                hub.set_led_normal()
                            except Exception as led_err:
                                logger.debug(f"LED normal call error: {led_err}")
                    elif topic == "zigbee2mqtt/bridge/event":
                        evt_type = data.get("type")
                        if evt_type == "device_joined":
                            d_info = data.get("data", {})
                            ieee = d_info.get("ieee_address", "")
                            friendly = (
                                d_info.get("friendly_name")
                                or ieee
                                or "Unknown Zigbee Device"
                            )
                            hub.event_logger.log(
                                device_name=friendly,
                                device_id=ieee or "unknown",
                                protocol="zigbee",
                                event_type="device_joined",
                                title="Zigbee Device Joined",
                                detail=f"New device joined mesh: {friendly} ({ieee})",
                                icon="🎉",
                                status="success",
                            )
        except Exception as e:
            logger.warning(f"Error handling MQTT message on {msg.topic}: {e}")

    def publish_state(
        self, protocol: str, device_id: str, state_dict: dict, retain: bool = True
    ):
        if not self.client or not self.connected:
            return
        try:
            topic = f"iot-hub/{protocol.lower()}/{device_id}/state"
            payload = json.dumps(state_dict)
            self.client.publish(topic, payload, retain=retain)
        except Exception as e:
            logger.debug(f"MQTT publish_state failed: {e}")

    def publish_event(self, event_dict: dict):
        if not self.client or not self.connected:
            return
        try:
            topic = "iot-hub/events"
            payload = json.dumps(event_dict)
            self.client.publish(topic, payload, retain=False)
        except Exception as e:
            logger.debug(f"MQTT publish_event failed: {e}")

    def publish_all_discovery(self):
        """Publish Home Assistant MQTT Discovery topics for all configured devices."""
        if not self.client or not self.connected or not self.hub:
            return
        try:
            for dev in self.hub.devices:
                self.publish_ha_discovery(dev)
        except Exception as e:
            logger.debug(f"MQTT publish_all_discovery failed: {e}")

    def publish_ha_discovery(self, dev: dict):
        if not self.client or not self.connected:
            return
        proto = dev.get("protocol", "iot").lower()
        dev_id = dev.get("ieee") or dev.get("mac") or dev.get("sinric_id")
        if not dev_id:
            return
        clean_id = dev_id.replace(":", "").replace("-", "").lower()
        name = dev.get("name", f"Device {dev_id}")
        dev_type = dev.get("type", "").lower()

        ha_device = {
            "identifiers": [f"linksys_iot_{clean_id}"],
            "name": name,
            "model": f"{proto.upper()} {dev_type.capitalize()}",
            "manufacturer": "Linksys IoT Hub",
            "via_device": "linksys_whw03_hub",
        }

        state_topic = f"iot-hub/{proto}/{dev_id}/state"
        set_topic = f"iot-hub/{proto}/{dev_id}/set"

        if proto == "ble" and dev_type == "switch":
            config_topic = f"homeassistant/switch/iot_hub/{clean_id}/config"
            payload = {
                "name": name,
                "unique_id": f"linksys_iot_{clean_id}",
                "state_topic": state_topic,
                "command_topic": set_topic,
                "value_template": "{{ value_json.state }}",
                "payload_on": json.dumps({"state": True}),
                "payload_off": json.dumps({"state": False}),
                "state_on": "true",
                "state_off": "false",
                "device": ha_device,
            }
            self.client.publish(config_topic, json.dumps(payload), retain=True)

        elif "motion" in dev_type:
            config_topic = (
                f"homeassistant/binary_sensor/iot_hub/{clean_id}_motion/config"
            )
            payload = {
                "name": f"{name} Motion",
                "unique_id": f"linksys_iot_{clean_id}_motion",
                "state_topic": state_topic,
                "value_template": "{{ 'ON' if value_json.motion else 'OFF' }}",
                "device_class": "motion",
                "device": ha_device,
            }
            self.client.publish(config_topic, json.dumps(payload), retain=True)

        elif "button" in dev_type or "doorbell" in dev_type:
            config_topic = f"homeassistant/sensor/iot_hub/{clean_id}_action/config"
            payload = {
                "name": f"{name} Action",
                "unique_id": f"linksys_iot_{clean_id}_action",
                "state_topic": state_topic,
                "value_template": "{{ value_json.action }}",
                "icon": "mdi:gesture-tap-button",
                "device": ha_device,
            }
            self.client.publish(config_topic, json.dumps(payload), retain=True)


class SinricHubBridge:
    def __init__(self, config):
        self.config = config
        self.app_key = config["sinricpro"]["app_key"]
        self.app_secret = config["sinricpro"]["app_secret"]
        self.devices = config.get("devices", [])
        self.ws_url = "wss://ws.sinric.pro"
        self.running = True
        self.ws = None
        self.last_motion_state = {}
        self.last_motion_time = {}
        self._last_button_event_time = {}
        self.event_logger = DeviceEventLogger()
        self.mqtt_client = LocalMQTTClient(hub=self)
        self.event_logger.set_mqtt_client(self.mqtt_client)
        self.automation_engine = LocalAutomationEngine(hub=self)
        self.ble_parser = BleParser() if BLEPARSER_AVAILABLE else None
        self.loop = None
        self.z2m_permit_active: bool = False
        self.z2m_permit_until: float = 0.0
        self.zigbee_mode: str = str(config.get("zigbee_mode", "z2m")).strip().lower()
        if self.zigbee_mode not in ("z2m", "native"):
            self.zigbee_mode = "z2m"
        self.zigbee = None

    def find_device_name(self, device_id_or_addr):
        """Lookup friendly name and protocol from configured devices."""
        key = str(device_id_or_addr).strip().lower()
        for d in self.devices:
            if (
                d.get("sinric_id", "").strip().lower() == key
                or (d.get("ieee") or "").strip().lower() == key
                or (d.get("mac") or "").strip().lower() == key
            ):
                return d.get("name", "Device"), d.get("protocol", "iot")
        return device_id_or_addr, "iot"

    def save_sensor_telemetry(self, mac, telemetry):
        """Save telemetry dictionary (motion, battery, light, temperature, humidity, etc.) to file and MQTT."""
        try:
            cur = {}
            if os.path.exists(SENSOR_STATE_FILE):
                try:
                    with open(SENSOR_STATE_FILE, "r") as f:
                        cur = json.load(f)
                except (OSError, json.JSONDecodeError):
                    pass
            mac_clean = mac.upper()
            existing = cur.get(mac_clean, {})
            merged = {**existing, **telemetry}
            merged["timestamp"] = int(time.time())
            merged["time_str"] = time.strftime("%Y-%m-%d %H:%M:%S")
            cur[mac_clean] = merged
            with open(SENSOR_STATE_FILE + ".tmp", "w") as f:
                json.dump(cur, f)
            os.replace(SENSOR_STATE_FILE + ".tmp", SENSOR_STATE_FILE)
        except OSError as e:
            logger.warning(f"Failed to save sensor telemetry: {e}")

        if getattr(self, "mqtt_client", None):
            self.mqtt_client.publish_state(
                "ble", mac.upper(), {**telemetry, "timestamp": int(time.time())}
            )

        if getattr(self, "automation_engine", None):
            dev_name, _ = self.find_device_name(mac)
            self.automation_engine.evaluate_and_execute(
                {
                    "protocol": "ble",
                    "device_id": mac.upper(),
                    "device_name": dev_name,
                    "event_type": "telemetry",
                    **telemetry,
                }
            )

    def save_sensor_state(self, mac, is_motion, battery, light):
        self.save_sensor_telemetry(
            mac,
            {
                "motion": bool(is_motion),
                "battery": battery,
                "light": light,
                "property": "motion",
                "value": bool(is_motion),
            },
        )

    async def trigger_ble_device(self, mac, action="press", profile="auto", **kwargs):
        logger.info(
            f"[BLE] Executing command for {mac} (Action: {action}, Profile: {profile})"
        )
        ctl_bin = (
            "/usr/sbin/ble_ctl"
            if os.path.exists("/usr/sbin/ble_ctl")
            else "/usr/sbin/switchbot_ctl"
        )
        cmd_parts = [
            ctl_bin,
            "--mac",
            mac,
            "--action",
            str(action),
            "--profile",
            profile,
        ]
        if "brightness" in kwargs and kwargs["brightness"] is not None:
            cmd_parts.extend(["--brightness", str(kwargs["brightness"])])
        if kwargs.get("rgb"):
            rgb = kwargs["rgb"]
            if isinstance(rgb, (tuple, list)):
                cmd_parts.extend(["--rgb", f"{rgb[0]},{rgb[1]},{rgb[2]}"])
            else:
                cmd_parts.extend(["--rgb", str(rgb)])
        if kwargs.get("raw"):
            cmd_parts.extend(["--raw", str(kwargs["raw"])])
        if kwargs.get("handle"):
            cmd_parts.extend(["--handle", str(kwargs["handle"])])

        cmd = " ".join(cmd_parts)
        try:
            proc = await asyncio.create_subprocess_shell(
                cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()
            if proc.returncode != 0 and stderr:
                logger.warning(
                    f"[BLE] Command returned {proc.returncode} for {mac}: {stderr.decode(errors='ignore').strip()}"
                )
        except OSError as e:
            logger.error(f"[BLE] Execution error for {cmd}: {e}")
            return False

        logger.info(
            f"[BLE] BLE command dispatched for {mac} (Profile: {profile}, Action: {action}, Exit: {proc.returncode})"
        )
        dev_name, _ = self.find_device_name(mac)
        icon = "💡" if "bulb" in profile else ("🔌" if "plug" in profile else "🤖")
        self.event_logger.log(
            device_name=dev_name,
            device_id=mac,
            protocol="ble",
            event_type="actuator_action",
            title=f"BLE Actuator ({action.upper()})",
            detail=f"Dispatched {profile} command to {mac} (Exit code: {proc.returncode})",
            icon=icon,
            status="success" if proc.returncode == 0 else "error",
        )
        if getattr(self, "mqtt_client", None):
            self.mqtt_client.publish_state(
                "ble",
                mac.upper(),
                {
                    "action": action,
                    "profile": profile,
                    "timestamp": int(time.time()),
                    **kwargs,
                },
            )
        return proc.returncode == 0

    async def trigger_ble_bot(self, mac, state):
        action = "on" if state else "off"
        return await self.trigger_ble_device(mac, action=action, profile="switchbot")

    def sign_message(self, payload):
        """Serialize the payload ONCE, HMAC those exact bytes, and splice them
        into the envelope.

        Sinric Pro verifies the signature against the raw payload slice on the
        wire, not a server-side re-serialization. Re-serializing the whole
        envelope (e.g. json.dumps(msg)) inserts different whitespace than the
        bytes that were signed, which silently breaks verification and the
        event is dropped with no error.
        """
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

    async def send_sensor_event(self, device_id, action, value):
        """Send an arbitrary Sinric Pro sensor event (device -> cloud)."""
        dev_name, proto = self.find_device_name(device_id)
        if action == "setSmartButtonState":
            st = value.get("state", "singlePress")
            label_map = {
                "singlePress": "Single Click",
                "doublePress": "Double Click",
                "longPress": "Long Press",
            }
            label = label_map.get(st, "Click")
            self._last_button_event_time[device_id] = time.monotonic()
            self.event_logger.log(
                device_name=dev_name,
                device_id=device_id,
                protocol="zigbee",
                event_type="button_click",
                title=f"Smart Button ({label})",
                detail=f"Physical {label.lower()} detected on '{dev_name}'. Dispatched to Sinric Pro.",
                icon="🔘",
                status="success",
                metadata={"click_type": st, "value": value},
            )
        elif action == "DoorbellPress":
            now = time.monotonic()
            # If setSmartButtonState was just logged for this device, skip duplicate log entry
            if now - self._last_button_event_time.get(device_id, 0.0) > 1.0:
                self.event_logger.log(
                    device_name=dev_name,
                    device_id=device_id,
                    protocol="zigbee",
                    event_type="button_press",
                    title="Doorbell Button Pressed",
                    detail=f"Doorbell press detected on '{dev_name}'. Dispatched to Alexa / Google Home.",
                    icon="🔔",
                    status="success",
                )
        elif action == "motion":
            is_motion = value.get("state") == "detected"
            if is_motion:
                self.event_logger.log(
                    device_name=dev_name,
                    device_id=device_id,
                    protocol=proto,
                    event_type="motion_detected",
                    title="Motion Detected",
                    detail="PIR motion sensed. Dispatched motion event to Alexa & Google Home.",
                    icon="🚨",
                    status="warning",
                )
            else:
                self.event_logger.log(
                    device_name=dev_name,
                    device_id=device_id,
                    protocol=proto,
                    event_type="motion_cleared",
                    title="Motion Cleared / Idle",
                    detail="Sensor area clear. Idle state synced to cloud.",
                    icon="💤",
                    status="info",
                )
        else:
            self.event_logger.log(
                device_name=dev_name,
                device_id=device_id,
                protocol=proto,
                event_type="sensor_update",
                title=f"Sensor Report ({action})",
                detail=f"Reported telemetry: {value}",
                icon="📊",
                status="info",
            )

        if getattr(self, "mqtt_client", None):
            self.mqtt_client.publish_state(
                proto,
                device_id,
                {
                    "action": action,
                    "value": value,
                    "timestamp": int(time.time()),
                },
            )

        if getattr(self, "automation_engine", None):
            val_str = value.get("state") if isinstance(value, dict) else str(value)
            self.automation_engine.evaluate_and_execute(
                {
                    "protocol": proto,
                    "device_id": device_id,
                    "device_name": dev_name,
                    "event_type": (
                        "button_click"
                        if "button" in action.lower() or "doorbell" in action.lower()
                        else "sensor"
                    ),
                    "property": "action",
                    "action": val_str,
                    "value": val_str,
                }
            )

        if not self.ws:
            logger.warning(f"Cannot send {action} event: WebSocket is offline")
            return
        payload = {
            "action": action,
            "cause": {"type": "PHYSICAL_INTERACTION"},
            "createdAt": int(time.time()),
            "deviceId": device_id,
            "type": "event",
            "value": value,
        }
        try:
            await self.ws.send(self.sign_message(payload))
            logger.info(f"[SinricPro] event {action} -> {device_id}: {value}")
        except Exception as e:
            logger.error(f"[SinricPro] Failed to send {action} event: {e}")

    async def send_motion_event(self, device_id, is_motion):
        # NOTE: the Sinric Pro action for a Motion Sensor is the literal
        # "motion" (NOT "setMotionState"); the value is a case-sensitive
        # "detected"/"notDetected" string.
        await self.send_sensor_event(
            device_id,
            "motion",
            {"state": "detected" if is_motion else "notDetected"},
        )

    async def handle_message(self, ws, message_str):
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
                logger.info(
                    f"[SinricPro] Response for {resp_for}: success={success} {msg_txt}"
                )
                return

            action = msg.get("action")
            device_id = msg.get("payload", {}).get("deviceId")
            value = msg.get("payload", {}).get("value", {})

            if not action and not device_id:
                logger.debug(f"[SinricPro] Unhandled message from cloud: {message_str}")
                return

            logger.info(
                f"[SinricPro] Incoming action: {action} for Device: {device_id}"
            )

            if action == "setPowerState":
                state = value.get("state") == "On"
                dev_name, _ = self.find_device_name(device_id)
                state_str = "Turn ON" if state else "Turn OFF"
                self.event_logger.log(
                    device_name=dev_name,
                    device_id=device_id,
                    protocol="cloud",
                    event_type="voice_command",
                    title=f"Voice Assistant ({state_str})",
                    detail=f"Received setPowerState ({'On' if state else 'Off'}) from Alexa/Google Home.",
                    icon="🗣️",
                    status="success",
                )
                for dev in self.devices:
                    if dev.get("sinric_id") == device_id:
                        proto = dev.get("protocol", "ble")
                        if proto == "ble" or dev.get("mac"):
                            await self.trigger_ble_bot(dev.get("mac"), state)
                        elif proto == "zigbee":
                            # 1. Dispatch via native Zigbee bridge if running
                            if getattr(self, "zigbee", None):
                                await self.zigbee.send_command(
                                    dev.get("ieee", dev.get("mac", "")),
                                    "setPowerState",
                                    {"state": "On" if state else "Off"},
                                )
                            # 2. Dispatch via Zigbee2MQTT if connected
                            if getattr(self, "mqtt_client", None) and getattr(
                                self.mqtt_client, "client", None
                            ):
                                target = (
                                    dev.get("name") or dev.get("ieee") or dev.get("mac")
                                )
                                self.mqtt_client.client.publish(
                                    f"zigbee2mqtt/{target}/set",
                                    json.dumps({"state": "ON" if state else "OFF"}),
                                )
                        break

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
            logger.error(f"Error handling message: {e}")

    def decode_motion_payload(self, payload_bytes):
        """Extract (is_motion, battery, light) from SwitchBot Motion Sensor telemetry.

        Per the SwitchBot Open API BLE specification, sensor telemetry is
        broadcast in the SCAN_RSP Service Data (UUID 0xFD3D) under model 's'
        (0x73) or 'S' (0x53):
          - Byte 0: Model 's' (0x73) or 'S' (0x53)
          - Byte 1: Status (Bit 6 is PIR State: 1 = motion, 0 = clear)
          - Byte 2: Battery capacity (0 - 100%)
          - Byte 5: Light intensity (Bit 1:0 -> 1 = dark, 2 = bright)

        Note: ADV_IND Manufacturer Data (Company ID 0x0969) does NOT encode
        PIR state; its status byte (0xD5) has bit 6 permanently set, which
        previously caused false alternating motion flapping against SCAN_RSP.
        """
        hex_p = payload_bytes.hex()
        if "3dfd" in hex_p:
            pos = hex_p.find("3dfd")
            sd = bytes.fromhex(hex_p[pos + 4 :])
            if len(sd) >= 6 and (sd[0] in [0x73, 0x53]):  # 's' or 'S'
                is_motion = bool(sd[1] & 0x40)
                battery = sd[2] & 0x7F
                light_code = sd[5] & 0x03
                light = (
                    "bright"
                    if light_code == 2
                    else ("dark" if light_code == 1 else "ambient")
                )
                return is_motion, battery, light

        return None, None, None

    async def ble_monitor_loop(self):
        """Continuously listens to BLE broadcast beacons and extracts sensor telemetry."""
        logger.info("[BLE Monitor] Starting background BLE sensor listener...")

        motion_map = {}
        for dev in self.devices:
            if dev.get("type") == "motion" and "mac" in dev:
                motion_map[dev["mac"].upper()] = dev.get("sinric_id")

        while self.running:
            sock = None
            try:
                sock = socket.socket(
                    socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI
                )
                sock.bind((hci_index(),))
                fb = struct.pack("<IIIHxx", 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
                sock.setsockopt(0, 2, fb)

                # Active scan to prompt Scan Responses (SCAN_RSP)
                scan_param = struct.pack("<BHHBB", 0x01, 0x0010, 0x0010, 0x00, 0x00)
                sock.send(
                    bytes([0x01])
                    + struct.pack("<HB", 0x200B, len(scan_param))
                    + scan_param
                )
                await asyncio.sleep(0.05)
                sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200C, 2, 1, 0))

                sock.setblocking(False)
                loop = asyncio.get_running_loop()

                while self.running:
                    pkt = await loop.sock_recv(sock, 1024)
                    if not pkt or pkt[0] != 0x04:
                        continue

                    # 1. Multi-brand BLE sensor telemetry decoding via bleparser
                    if self.ble_parser:
                        try:
                            sensor_msg, _ = self.ble_parser.parse_raw_data(pkt)
                            if sensor_msg and sensor_msg.get("data"):
                                raw_mac = str(sensor_msg.get("mac", "")).upper()
                                dev_mac = (
                                    ":".join(
                                        raw_mac[i : i + 2]
                                        for i in range(0, len(raw_mac), 2)
                                    )
                                    if ":" not in raw_mac and len(raw_mac) == 12
                                    else raw_mac
                                )
                                self.save_sensor_telemetry(dev_mac, sensor_msg)
                        except (
                            ValueError,
                            TypeError,
                            KeyError,
                            AttributeError,
                            IndexError,
                        ) as bp_err:
                            logger.debug(f"[BLE Monitor] BleParser exception: {bp_err}")

                    if len(pkt) > 4 and pkt[1] == 0x3E and pkt[3] == 0x02:
                        num = pkt[4]
                        idx = 5
                        for _ in range(num):
                            if idx + 9 > len(pkt):
                                break
                            _evt_type, _addr_type = pkt[idx], pkt[idx + 1]
                            addr_bytes = pkt[idx + 2 : idx + 8]
                            mac = ":".join("%02X" % b for b in reversed(addr_bytes))
                            idx += 8
                            dlen = pkt[idx]
                            idx += 1
                            if idx + dlen > len(pkt):
                                break
                            payload = pkt[idx : idx + dlen]
                            idx += dlen
                            rssi = (
                                struct.unpack("<b", pkt[idx : idx + 1])[0]
                                if idx < len(pkt)
                                else 0
                            )
                            idx += 1

                            if mac in motion_map:
                                is_motion, battery, light = self.decode_motion_payload(
                                    payload
                                )
                                if is_motion is not None:
                                    self.save_sensor_state(
                                        mac, is_motion, battery, light
                                    )
                                    last_st = self.last_motion_state.get(mac)
                                    now = time.time()
                                    last_time = self.last_motion_time.get(mac, 0)

                                    # Sinric Pro guidance: send a sensor event ONLY on
                                    # a real state change -- never periodically ("don't
                                    # spam events"; sensor events are capped at 1/60 s).
                                    # A short debounce absorbs rapid flaps from the
                                    # sensor's own advertisement bursts; the first
                                    # observation always sends to establish baseline.
                                    if is_motion != last_st and (
                                        last_st is None
                                        or (now - last_time) >= MOTION_DEBOUNCE_S
                                    ):
                                        self.last_motion_state[mac] = is_motion
                                        self.last_motion_time[mac] = now
                                        st_str = (
                                            "MOTION DETECTED"
                                            if is_motion
                                            else "IDLE / CLEAR"
                                        )
                                        logger.info(
                                            f"[Sensor] {mac}: {st_str} (Battery: {battery}%, Light: {light}, RSSI: {rssi}dBm)"
                                        )
                                        await self.send_motion_event(
                                            motion_map[mac], is_motion
                                        )

            except Exception as e:
                logger.warning(
                    f"[BLE Monitor] Scan exception: {e}. Restarting in 5s..."
                )
                await asyncio.sleep(5)
            finally:
                if sock:
                    try:
                        sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200C, 2, 0, 0))
                        sock.close()
                    except Exception:
                        pass

    async def _zigbee_loop(self):
        """Run the Zigbee bridge, retrying on EZSP disconnects.

        NOTE: the EZSP SPI bridge accepts a single TCP client, so the standalone
        zigbee_coordinator.py must NOT run at the same time as this daemon.
        """
        while self.running:
            try:
                await self.zigbee.run()
                # run() returns when there is no joined network; retry later.
                # Keep this interval generous: each retry re-handshakes the
                # single-client EZSP bridge, so avoid needless NCP churn.
                await asyncio.sleep(600)
            except (TimeoutError, OSError, RuntimeError) as e:
                logger.warning(f"[Zigbee] bridge error: {e}. Retrying in 15s...")
                await asyncio.sleep(15)
            except asyncio.CancelledError:
                return

    def set_led_normal(self):
        """Solid Blue = normal operational state."""
        set_led("green", False)
        set_led("red", False)
        set_led("blue", True)

    def set_led_pairing(self):
        """Blinking Blue = pairing mode active."""
        set_led("green", False)
        set_led("red", False)
        set_led("blue", True, blink=True, delay_ms=500)

    async def flash_led_success(self):
        """Solid Green flash for 2 seconds on successful device join."""
        set_led("blue", False)
        set_led("green", True)
        await asyncio.sleep(2.0)
        is_pairing = (self.zigbee and self.zigbee.permit_remaining > 0) or (
            getattr(self, "z2m_permit_until", 0.0) > time.monotonic()
        )
        if is_pairing:
            self.set_led_pairing()
        else:
            self.set_led_normal()

    def _on_device_joined(self, dev_info):
        logger.info(f"[Pairing] New device joined! Triggering success LED: {dev_info}")
        asyncio.create_task(self.flash_led_success())
        ieee = dev_info.get("ieee", "unknown")
        dev_name, _ = self.find_device_name(ieee)
        if dev_name == ieee:
            dev_name = f"Zigbee Device ({ieee})"
        node_id_str = f"0x{dev_info.get('node_id', 0):04X}"
        self.event_logger.log(
            device_name=dev_name,
            device_id=ieee,
            protocol="zigbee",
            event_type="device_joined",
            title="Zigbee Device Joined",
            detail=f"Device {ieee} (NodeId {node_id_str}) joined network.",
            icon="🎉",
            status="success",
            metadata=dev_info,
        )

    def _on_permit_expired(self):
        logger.info("[Pairing] Permit window expired. Restoring normal LED.")
        self.set_led_normal()
        self.event_logger.log(
            device_name="Hub Coordinator",
            device_id="coordinator",
            protocol="zigbee",
            event_type="pairing_expired",
            title="Zigbee Pairing Window Closed",
            detail="Permit-join window expired. Network closed to new joining devices.",
            icon="🔒",
            status="info",
        )

    @staticmethod
    def _atomic_json_dump(path: str, data: object):
        """Atomically dump data to path using temporary file and atomic rename."""
        tmp_path = path + ".tmp"
        with open(tmp_path, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)

    def persist_devices(self):
        """Save devices to dedicated /etc/sinric_devices.json and sync CONFIG_PATH."""
        devices_path = os.environ.get("SINRIC_DEVICES", DEVICES_PATH)
        config_path = os.environ.get("SINRIC_CONFIG", CONFIG_PATH)
        try:
            self._atomic_json_dump(devices_path, self.devices)
        except OSError as e:
            logger.warning(f"Failed to save {devices_path}: {e}")

        try:
            cfg = {}
            if os.path.exists(config_path):
                try:
                    with open(config_path, "r") as f:
                        cfg = json.load(f)
                except (OSError, ValueError, json.JSONDecodeError):
                    cfg = {}
            cfg["devices"] = self.devices
            self._atomic_json_dump(config_path, cfg)
        except OSError as e:
            logger.warning(f"Failed to sync {config_path}: {e}")

    def persist_credentials(self, key, sec):
        """Save cloud credentials to CONFIG_PATH."""
        config_path = os.environ.get("SINRIC_CONFIG", CONFIG_PATH)
        self.app_key = key
        self.app_secret = sec
        try:
            cfg = {}
            if os.path.exists(config_path):
                try:
                    with open(config_path, "r") as f:
                        cfg = json.load(f)
                except (OSError, ValueError, json.JSONDecodeError):
                    cfg = {}
            cfg["sinricpro"] = {"app_key": key, "app_secret": sec}
            self._atomic_json_dump(config_path, cfg)
            return True
        except OSError as e:
            logger.warning(f"Failed to save credentials: {e}")
            return False

    async def handle_ipc_client(self, reader, writer):
        try:
            line = await reader.readline()
            if not line:
                writer.close()
                return
            data = json.loads(line.decode("utf-8"))
            cmd = data.get("cmd", "")
            resp = {"success": True}

            if cmd == "permit_join":
                duration = int(data.get("duration", 180))
                self.z2m_permit_active = True
                self.z2m_permit_until = time.monotonic() + duration
                if self.zigbee:
                    await self.zigbee.open_permit_join(duration)
                if getattr(self, "mqtt_client", None) and getattr(
                    self.mqtt_client, "client", None
                ):
                    self.mqtt_client.client.publish(
                        "zigbee2mqtt/bridge/request/permit_join",
                        json.dumps({"value": True, "time": duration}),
                    )
                self.set_led_pairing()
                self.event_logger.log(
                    device_name="Hub Coordinator",
                    device_id="coordinator",
                    protocol="zigbee",
                    event_type="pairing_opened",
                    title="Zigbee Pairing Window Opened",
                    detail=f"Permit-join mode enabled for {duration} seconds.",
                    icon="📡",
                    status="info",
                )
                resp["permit_remaining"] = duration
                resp["message"] = f"Pairing mode active for {duration}s"

            elif cmd == "permit_stop":
                self.z2m_permit_active = False
                self.z2m_permit_until = 0.0
                if self.zigbee:
                    await self.zigbee.close_permit_join()
                if getattr(self, "mqtt_client", None) and getattr(
                    self.mqtt_client, "client", None
                ):
                    self.mqtt_client.client.publish(
                        "zigbee2mqtt/bridge/request/permit_join",
                        json.dumps({"value": False}),
                    )
                self.set_led_normal()
                self.event_logger.log(
                    device_name="Hub Coordinator",
                    device_id="coordinator",
                    protocol="zigbee",
                    event_type="pairing_closed",
                    title="Zigbee Pairing Closed",
                    detail="Pairing mode manually closed.",
                    icon="🔒",
                    status="info",
                )
                resp["permit_remaining"] = 0
                resp["message"] = "Pairing mode closed"

            elif cmd == "toggle_pair":
                duration = int(data.get("duration", 180))
                is_open = (self.zigbee and self.zigbee.permit_remaining > 0) or (
                    getattr(self, "z2m_permit_until", 0.0) > time.monotonic()
                )
                if is_open:
                    self.z2m_permit_active = False
                    self.z2m_permit_until = 0.0
                    if self.zigbee:
                        await self.zigbee.close_permit_join()
                    if getattr(self, "mqtt_client", None) and getattr(
                        self.mqtt_client, "client", None
                    ):
                        self.mqtt_client.client.publish(
                            "zigbee2mqtt/bridge/request/permit_join",
                            json.dumps({"value": False}),
                        )
                    self.set_led_normal()
                    self.event_logger.log(
                        device_name="Hub Coordinator",
                        device_id="coordinator",
                        protocol="zigbee",
                        event_type="pairing_closed",
                        title="Zigbee Pairing Closed",
                        detail="Pairing mode manually closed via button toggle.",
                        icon="🔒",
                        status="info",
                    )
                    resp["permit_remaining"] = 0
                    resp["message"] = "Pairing mode closed"
                else:
                    self.z2m_permit_active = True
                    self.z2m_permit_until = time.monotonic() + duration
                    if self.zigbee:
                        await self.zigbee.open_permit_join(duration)
                    if getattr(self, "mqtt_client", None) and getattr(
                        self.mqtt_client, "client", None
                    ):
                        self.mqtt_client.client.publish(
                            "zigbee2mqtt/bridge/request/permit_join",
                            json.dumps({"value": True, "time": duration}),
                        )
                    self.set_led_pairing()
                    self.event_logger.log(
                        device_name="Hub Coordinator",
                        device_id="coordinator",
                        protocol="zigbee",
                        event_type="pairing_opened",
                        title="Zigbee Pairing Window Opened",
                        detail=f"Permit-join mode toggled for {duration} seconds.",
                        icon="📡",
                        status="info",
                    )
                    resp["permit_remaining"] = duration
                    resp["message"] = f"Pairing mode active for {duration}s"

            elif cmd == "status":
                if self.zigbee:
                    p_rem = self.zigbee.permit_remaining
                    p_act = self.zigbee.permit_remaining > 0
                else:
                    p_rem = max(
                        0,
                        int(
                            getattr(self, "z2m_permit_until", 0.0) - time.monotonic()
                        ),
                    )
                    p_act = p_rem > 0
                resp["permit_remaining"] = p_rem
                resp["permit_active"] = p_act
                resp["zigbee_mode"] = getattr(self, "zigbee_mode", "z2m")
                resp["discovered"] = (
                    self.zigbee.discovered_devices if self.zigbee else []
                )
                resp["children"] = self.zigbee.last_children if self.zigbee else []
                resp["counters"] = self.zigbee.last_counters if self.zigbee else {}
                resp["devices"] = self.devices
                resp["mqtt"] = {
                    "enabled": bool(self.mqtt_client and self.mqtt_client.client),
                    "connected": bool(self.mqtt_client and self.mqtt_client.connected),
                    "broker": f"{getattr(self.mqtt_client, 'broker_host', '127.0.0.1')}:{getattr(self.mqtt_client, 'broker_port', 1883)}",
                }

            elif cmd in ("list_devices", "get_devices"):
                resp["devices"] = self.devices

            elif cmd in ("save_device", "add_device"):
                new_dev = data.get("device", {})
                if new_dev:
                    name = new_dev.get("name", "Device")
                    sid = new_dev.get("sinric_id", "").strip()
                    ieee = (new_dev.get("ieee") or "").strip().lower()
                    mac = (new_dev.get("mac") or "").strip().lower()
                    proto = new_dev.get("protocol", "zigbee" if ieee else "ble")
                    new_dev["protocol"] = proto

                    updated = False
                    for i, d in enumerate(self.devices):
                        d_sid = d.get("sinric_id", "").strip()
                        d_ieee = (d.get("ieee") or "").strip().lower()
                        d_mac = (d.get("mac") or "").strip().lower()
                        if (
                            (sid and d_sid and d_sid == sid)
                            or (ieee and d_ieee and d_ieee == ieee)
                            or (mac and d_mac and d_mac == mac)
                        ):
                            self.devices[i] = new_dev
                            updated = True
                            break
                    if not updated:
                        self.devices.append(new_dev)

                    if proto == "zigbee" and self.zigbee:
                        self.zigbee.add_device_mapping(new_dev)
                    if self.mqtt_client:
                        self.mqtt_client.publish_ha_discovery(new_dev)
                    self.persist_devices()
                    asyncio.create_task(self.reconnect_cloud())
                    resp["devices"] = self.devices
                    resp["message"] = f"Device '{name}' saved successfully"
                else:
                    resp["success"] = False
                    resp["error"] = "No device provided"

            elif cmd in ("delete_device", "remove_device"):
                target_id = str(data.get("id", "")).strip().lower()
                before_len = len(self.devices)
                self.devices = [
                    d
                    for d in self.devices
                    if d.get("sinric_id", "").strip().lower() != target_id
                    and (d.get("ieee") or "").strip().lower() != target_id
                    and (d.get("mac") or "").strip().lower() != target_id
                ]
                if len(self.devices) < before_len:
                    self.persist_devices()
                    asyncio.create_task(self.reconnect_cloud())
                    resp["devices"] = self.devices
                    resp["message"] = "Device removed successfully"
                else:
                    resp["success"] = False
                    resp["error"] = f"Device '{target_id}' not found"

            elif cmd == "get_credentials":
                resp["sinricpro"] = {
                    "app_key": self.app_key,
                    "app_secret": self.app_secret,
                }

            elif cmd == "save_credentials":
                creds = data.get("sinricpro", {})
                key = creds.get("app_key", "").strip()
                sec = creds.get("app_secret", "").strip()
                if key and sec and self.persist_credentials(key, sec):
                    asyncio.create_task(self.reconnect_cloud())
                    resp["message"] = "Credentials saved"
                else:
                    resp["success"] = False
                    resp["error"] = "Failed to save credentials or missing keys"

            elif cmd == "clear_discovered":
                if self.zigbee:
                    self.zigbee.discovered_devices.clear()
                resp["message"] = "Discovered devices cleared"

            elif cmd in ("get_events", "get_device_events", "events"):
                limit = int(data.get("limit", 200))
                proto = data.get("protocol")
                dev_id = data.get("device_id")
                resp["events"] = self.event_logger.get_events(
                    limit=limit, protocol=proto, device_id=dev_id
                )
                resp["stats"] = self.event_logger.get_stats()

            elif cmd in ("get_event_stats", "event_stats"):
                resp["stats"] = self.event_logger.get_stats()

            elif cmd in ("clear_events", "clear_device_events"):
                self.event_logger.clear()
                resp["events"] = []
                resp["message"] = "Device events cleared"

            elif cmd in ("mqtt_status", "get_mqtt"):
                resp["mqtt"] = {
                    "enabled": bool(self.mqtt_client and self.mqtt_client.client),
                    "connected": bool(self.mqtt_client and self.mqtt_client.connected),
                    "broker": f"{getattr(self.mqtt_client, 'broker_host', '127.0.0.1')}:{getattr(self.mqtt_client, 'broker_port', 1883)}",
                }

            elif cmd in ("list_automations", "get_automations", "automations"):
                resp["automations"] = (
                    self.automation_engine.get_rules() if self.automation_engine else []
                )

            elif cmd in ("save_automation", "add_automation"):
                rule = data.get("rule", {})
                if rule and self.automation_engine:
                    saved = self.automation_engine.save_rule(rule)
                    resp["rule"] = saved
                    resp["message"] = (
                        f"Automation '{saved.get('name')}' saved successfully"
                    )
                else:
                    resp["success"] = False
                    resp["error"] = "Invalid automation rule data"

            elif cmd in ("delete_automation", "remove_automation"):
                rule_id = str(data.get("id", "")).strip()
                if rule_id and self.automation_engine:
                    ok = self.automation_engine.delete_rule(rule_id)
                    resp["success"] = ok
                    resp["message"] = "Automation deleted" if ok else "Rule not found"
                else:
                    resp["success"] = False
                    resp["error"] = "No rule id provided"

            elif cmd == "toggle_automation":
                rule_id = str(data.get("id", "")).strip()
                enabled = bool(data.get("enabled", True))
                if rule_id and self.automation_engine:
                    ok = self.automation_engine.toggle_rule(rule_id, enabled)
                    resp["success"] = ok
                    resp["message"] = (
                        f"Automation {'enabled' if enabled else 'disabled'}"
                    )
                else:
                    resp["success"] = False
                    resp["error"] = "No rule id provided"

            elif cmd == "test_automation":
                rule_id = str(data.get("id", "")).strip()
                if rule_id and self.automation_engine:
                    rule = self.automation_engine.get_rule(rule_id)
                    if rule:
                        actions = rule.get("actions", [])
                        self.automation_engine.execute_actions(
                            actions,
                            rule=rule,
                            trigger_event={
                                "device_name": "Manual Test",
                                "action": "test",
                            },
                        )
                        resp["message"] = (
                            f"Tested {len(actions)} action(s) for '{rule.get('name')}'"
                        )
                    else:
                        resp["success"] = False
                        resp["error"] = f"Rule '{rule_id}' not found"
                else:
                    resp["success"] = False
                    resp["error"] = "No rule id provided"

            else:
                resp = {"success": False, "error": f"Unknown command: {cmd}"}

            writer.write((json.dumps(resp) + "\n").encode("utf-8"))
            await writer.drain()
        except (json.JSONDecodeError, OSError, ValueError) as e:
            err_resp = {"success": False, "error": str(e)}
            writer.write((json.dumps(err_resp) + "\n").encode("utf-8"))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def reconnect_cloud(self):
        """Signal WebSocket connection to close and reconnect with updated deviceids."""
        if self.ws:
            try:
                logger.info(
                    "[SinricPro] Reconnecting cloud to apply device/credential updates..."
                )
                await self.ws.close()
            except (OSError, RuntimeError) as e:
                logger.debug(f"[SinricPro] WS close during reconnect: {e}")

    async def run(self):
        import websockets

        self.loop = asyncio.get_running_loop()

        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        asyncio.create_task(self.ble_monitor_loop())

        # Zigbee operating mode: 'z2m' (default, Zigbee2MQTT) or 'native' (legacy bellows)
        self.zigbee_mode = self.config.get("zigbee_mode", "z2m")
        if self.zigbee_mode == "z2m":
            logger.info(
                "Zigbee mode: 'z2m' active (default). Socket 8888 reserved for Zigbee2MQTT, bridging via Mosquitto."
            )
            self.zigbee = None
        else:
            global ZigbeeBridge
            if ZigbeeBridge is None:
                try:
                    from zigbee_bridge import ZigbeeBridge
                except ImportError:
                    sys.path.insert(0, os.path.join(os.path.dirname(__file__)))
                    try:
                        from zigbee_bridge import ZigbeeBridge
                    except Exception as err:
                        logger.warning(f"Could not load native ZigbeeBridge: {err}")
            if ZigbeeBridge:
                self.zigbee = ZigbeeBridge(
                    self.devices,
                    self.send_sensor_event,
                    loop=self.loop,
                )
                self.zigbee.on_device_joined = self._on_device_joined
                self.zigbee.on_permit_expired = self._on_permit_expired
                asyncio.create_task(self._zigbee_loop())
            else:
                self.zigbee = None

        # Start local Unix socket for Web GUI and physical WPS button
        if os.path.exists(IPC_SOCKET_PATH):
            try:
                os.unlink(IPC_SOCKET_PATH)
            except OSError:
                pass
        self._ipc_server = await asyncio.start_unix_server(
            self.handle_ipc_client, path=IPC_SOCKET_PATH
        )
        try:
            os.chmod(IPC_SOCKET_PATH, 0o666)
        except OSError:
            pass

        self.set_led_normal()

        while self.running:
            try:
                device_ids = [
                    d["sinric_id"].strip()
                    for d in self.devices
                    if d.get("sinric_id") and d["sinric_id"].strip()
                ]
                headers = {
                    "appkey": self.app_key,
                    "deviceids": ";".join(device_ids),
                    "platform": "OpenWrt-IPQ4019",
                }
                logger.info(
                    f"Connecting to Sinric Pro Cloud ({self.ws_url}) with {len(device_ids)} devices..."
                )
                async with websockets.connect(
                    self.ws_url, extra_headers=headers, ssl=ssl_ctx
                ) as ws:
                    self.ws = ws
                    logger.info(
                        f"Connected to Sinric Pro Cloud! ({len(device_ids)} devices registered)"
                    )
                    self.event_logger.log(
                        device_name="Sinric Pro Bridge",
                        device_id="cloud",
                        protocol="cloud",
                        event_type="cloud_connected",
                        title="Sinric Pro Cloud Connected",
                        detail=f"Connected to Sinric Pro WebSocket gateway ({len(device_ids)} devices registered).",
                        icon="☁️",
                        status="success",
                    )
                    while self.running:
                        msg = await ws.recv()
                        await self.handle_message(ws, msg)
            except Exception as e:
                self.ws = None
                logger.warning(f"Connection lost: {e}. Retrying in 5 seconds...")
                self.event_logger.log(
                    device_name="Sinric Pro Bridge",
                    device_id="cloud",
                    protocol="cloud",
                    event_type="cloud_disconnected",
                    title="Sinric Pro Cloud Disconnected",
                    detail=f"Connection lost: {e}. Retrying in 5s...",
                    icon="⚠️",
                    status="warning",
                )
                await asyncio.sleep(5)


def main():
    config = load_config()
    if not config:
        sys.exit(1)
    bridge = SinricHubBridge(config)
    asyncio.run(bridge.run())


if __name__ == "__main__":
    main()
