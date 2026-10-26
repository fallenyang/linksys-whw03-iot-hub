#!/usr/bin/env python3
"""
Hub Core Middleware for Linksys Velop WHW03 IoT Hub.

Autonomous local daemon providing:
  - Persistent SQLite & in-memory event logging (/data/iot-hub/data/events.sqlite)
  - Local rule-based automation engine (/data/iot-hub/data/automations.json)
  - Mosquitto MQTT message coordination (127.0.0.1:1883)
  - Physical LED state machine & WPS pairing button coordinator
  - Home Assistant MQTT auto-discovery publishing

Zero cloud required: runs 100% locally with or without external cloud services.
"""

from __future__ import annotations

import asyncio
import glob
import json
import logging
import os
import sqlite3
import struct
import sys
import threading
import time
from typing import Any

# Optional import of paho-mqtt
try:
    if os.path.exists("/data/iot-hub/site-packages") and "/data/iot-hub/site-packages" not in sys.path:
        sys.path.insert(0, "/data/iot-hub/site-packages")
    import paho.mqtt.client as mqtt

    MQTT_AVAILABLE = True
except ImportError:
    MQTT_AVAILABLE = False

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("HubCore")

EVENTS_FILE = "/tmp/device_events.json"
SQLITE_DB_PATH = "/data/iot-hub/data/events.sqlite"
AUTOMATIONS_FILE = "/data/iot-hub/data/automations.json"
CONFIG_PATH = "/data/iot-hub/data/config.json"
IPC_SOCKET_PATH = os.environ.get("HUB_IPC_SOCKET", "/tmp/sinric_hub.sock")


def set_led(color: str, enable: bool, blink: bool = False, delay_ms: int = 500) -> None:
    """Set physical LED state via OpenWrt sysfs LED interface."""
    led_path = f"/sys/class/leds/{color}"
    if not os.path.exists(led_path):
        matches = glob.glob(f"/sys/class/leds/*{color}*")
        if matches:
            led_path = matches[0]
        else:
            return

    try:
        trig_file = os.path.join(led_path, "trigger")
        bright_file = os.path.join(led_path, "brightness")

        if blink and enable:
            if os.path.exists(trig_file):
                with open(trig_file, "w") as f:
                    f.write("timer")
            delay_on = os.path.join(led_path, "delay_on")
            delay_off = os.path.join(led_path, "delay_off")
            if os.path.exists(delay_on):
                with open(delay_on, "w") as f:
                    f.write(str(delay_ms))
            if os.path.exists(delay_off):
                with open(delay_off, "w") as f:
                    f.write(str(delay_ms))
        else:
            if os.path.exists(trig_file):
                with open(trig_file, "w") as f:
                    f.write("none")
            if os.path.exists(bright_file):
                with open(bright_file, "w") as f:
                    f.write("255" if enable else "0")
    except OSError:
        pass


def hci_index() -> int:
    """Resolve the numeric index of the first available HCI controller."""
    devs = sorted(glob.glob("/sys/class/bluetooth/hci*"))
    for dev in devs:
        name = os.path.basename(dev)
        try:
            return int(name[3:])
        except ValueError:
            continue
    return 0


class DeviceEventLogger:
    """Persistent structured event store using SQLite on eMMC with JSON mirror."""

    MAX_EVENTS = 200
    MAX_SQLITE_EVENTS = 10000

    def __init__(self, storage_path: str = EVENTS_FILE, db_path: str | None = None):
        self.storage_path = storage_path
        self.events: list[dict[str, Any]] = []
        self._mqtt_client: Any = None
        self._lock = threading.Lock()
        self._event_count = 0

        if db_path:
            self.db_path = db_path
        elif os.path.exists("/data"):
            os.makedirs("/data/iot-hub/data", exist_ok=True)
            self.db_path = SQLITE_DB_PATH
        else:
            self.db_path = "/tmp/events.sqlite"

        self._init_sqlite()
        self._load_initial_events()

    def set_mqtt_client(self, client: Any) -> None:
        self._mqtt_client = client

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_sqlite(self) -> None:
        try:
            with self._get_connection() as conn:
                conn.execute(
                    """CREATE TABLE IF NOT EXISTS events (
                        id TEXT PRIMARY KEY,
                        timestamp INTEGER,
                        time_epoch INTEGER,
                        time_str TEXT,
                        date TEXT,
                        device_name TEXT,
                        device_id TEXT,
                        protocol TEXT,
                        event_type TEXT,
                        title TEXT,
                        detail TEXT,
                        icon TEXT,
                        status TEXT,
                        metadata TEXT
                    )"""
                )
                cur = conn.cursor()
                cur.execute("PRAGMA table_info(events)")
                existing_cols = {row["name"] for row in cur.fetchall()}
                for col, col_type in [
                    ("time_epoch", "INTEGER"),
                    ("time_str", "TEXT"),
                    ("date", "TEXT"),
                    ("status", "TEXT"),
                ]:
                    if col not in existing_cols:
                        try:
                            conn.execute(f"ALTER TABLE events ADD COLUMN {col} {col_type}")
                        except Exception:
                            pass
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp DESC)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_events_epoch ON events(time_epoch DESC)"
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_events_dev ON events(device_id)"
                )
        except Exception as e:
            logger.warning(f"Failed to initialize SQLite events table at {self.db_path}: {e}")

    def _load_initial_events(self) -> None:
        loaded = False
        if os.path.exists(self.db_path):
            try:
                with self._get_connection() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT * FROM events ORDER BY timestamp DESC LIMIT ?",
                        (self.MAX_EVENTS,),
                    )
                    rows = cur.fetchall()
                    self.events = [self._row_to_dict(r) for r in rows]
                    loaded = True
            except Exception as e:
                logger.debug(f"SQLite load events fallback: {e}")

        if not loaded and os.path.exists(self.storage_path):
            try:
                with open(self.storage_path, "r") as f:
                    data = json.load(f)
                    self.events = data.get("events", []) if isinstance(data, dict) else []
            except (OSError, json.JSONDecodeError):
                self.events = []

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        # Normalize epoch seconds: prioritize time_epoch or integer timestamp
        epoch = None
        if isinstance(d.get("time_epoch"), int) and d["time_epoch"] > 1000000:
            epoch = d["time_epoch"]
        elif isinstance(d.get("timestamp"), int) and d["timestamp"] > 1000000:
            epoch = d["timestamp"]
        elif isinstance(d.get("timestamp"), str) and d.get("timestamp", "").isdigit() and int(d["timestamp"]) > 1000000:
            epoch = int(d["timestamp"])

        if epoch is not None:
            d["timestamp"] = epoch
            d["time_epoch"] = epoch
            if not d.get("time_str"):
                d["time_str"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))
            if not d.get("date"):
                d["date"] = time.strftime("%Y-%m-%d", time.localtime(epoch))

        if "metadata" in d and isinstance(d["metadata"], str):
            try:
                d["metadata"] = json.loads(d["metadata"])
            except (json.JSONDecodeError, TypeError):
                d["metadata"] = {}
        return d

    def log(
        self,
        device_name: str,
        device_id: str,
        protocol: str,
        event_type: str,
        title: str,
        detail: str,
        icon: str = "📡",
        status: str = "info",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Record an event to memory, SQLite, JSON mirror, and MQTT broadcast."""
        now = time.time()
        now_int = int(now)
        evt_id = f"evt_{now_int}_{self._event_count:04d}"
        self._event_count += 1
        time_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        date_str = time.strftime("%Y-%m-%d", time.localtime(now))

        evt = {
            "id": evt_id,
            "timestamp": now_int,
            "time_epoch": now_int,
            "time_str": time_str,
            "date": date_str,
            "device_name": device_name,
            "device_id": str(device_id),
            "protocol": protocol,
            "event_type": event_type,
            "title": title,
            "detail": detail,
            "icon": icon,
            "status": status,
            "metadata": metadata or {},
        }

        with self._lock:
            self.events.insert(0, evt)
            if len(self.events) > self.MAX_EVENTS:
                self.events = self.events[: self.MAX_EVENTS]

            try:
                with self._get_connection() as conn:
                    conn.execute(
                        """INSERT OR REPLACE INTO events
                        (id, timestamp, time_epoch, time_str, date, device_name, device_id, protocol, event_type, title, detail, icon, status, metadata)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            evt["id"],
                            evt["timestamp"],
                            evt["time_epoch"],
                            evt["time_str"],
                            evt["date"],
                            evt["device_name"],
                            evt["device_id"],
                            evt["protocol"],
                            evt["event_type"],
                            evt["title"],
                            evt["detail"],
                            evt["icon"],
                            evt["status"],
                            json.dumps(evt["metadata"]),
                        ),
                    )
            except Exception as e:
                logger.warning(f"SQLite log persist failed: {e}")

        if self._mqtt_client and hasattr(self._mqtt_client, "publish_event"):
            try:
                self._mqtt_client.publish_event(evt)
            except Exception:
                pass

        logger.info(f"[{protocol.upper()}] {title} ({device_name}): {detail}")
        return evt

    def get_events(
        self,
        limit: int = 50,
        protocol: str | None = None,
        device_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve recent events from SQLite or memory."""
        with self._lock:
            try:
                with self._get_connection() as conn:
                    cur = conn.cursor()
                    q = "SELECT * FROM events"
                    params: list[Any] = []
                    clauses: list[str] = []
                    if protocol and protocol.lower() != "all":
                        clauses.append("protocol = ?")
                        params.append(protocol.lower())
                    if device_id:
                        clauses.append("device_id = ?")
                        params.append(str(device_id).lower())
                    if clauses:
                        q += " WHERE " + " AND ".join(clauses)
                    q += " ORDER BY timestamp DESC LIMIT ?"
                    params.append(limit)
                    cur.execute(q, params)
                    rows = cur.fetchall()
                    if rows:
                        return [self._row_to_dict(r) for r in rows]
            except Exception as e:
                logger.debug(f"SQLite get_events query error: {e}")

            filtered = self.events
            if protocol and protocol.lower() != "all":
                filtered = [e for e in filtered if e.get("protocol") == protocol.lower()]
            if device_id:
                filtered = [e for e in filtered if str(e.get("device_id", "")).lower() == str(device_id).lower()]
            return filtered[:limit]

    def get_stats(self) -> dict[str, Any]:
        """Return event telemetry stats by protocol and total count."""
        with self._lock:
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
                by_proto: dict[str, int] = {}
                for ev in self.events:
                    p = ev.get("protocol", "system")
                    by_proto[p] = by_proto.get(p, 0) + 1
                return {
                    "total_events": len(self.events),
                    "by_protocol": by_proto,
                    "error": str(e),
                }

    def clear(self) -> None:
        """Clear all events from SQLite and memory."""
        with self._lock:
            try:
                with self._get_connection() as conn:
                    conn.execute("DELETE FROM events")
            except Exception as e:
                logger.warning(f"SQLite clear failed: {e}")
            self.events = []
            self._save_events()


class LocalAutomationEngine:
    """Lightweight, offline rule-based automation engine with atomic persistence."""

    def __init__(self, hub: Any = None, storage_path: str | None = None):
        self.hub = hub
        self._lock = threading.Lock()
        if storage_path:
            self.storage_path = storage_path
        elif os.path.exists("/data"):
            os.makedirs("/data/iot-hub/data", exist_ok=True)
            self.storage_path = AUTOMATIONS_FILE
        else:
            self.storage_path = "/tmp/automations.json"

        self.rules: list[dict[str, Any]] = []
        self._load_rules()

    def _load_rules(self) -> None:
        with self._lock:
            if not os.path.exists(self.storage_path):
                self.rules = []
                return
            try:
                with open(self.storage_path, "r") as f:
                    data = json.load(f)
                    self.rules = data if isinstance(data, list) else []
            except (OSError, ValueError, json.JSONDecodeError) as e:
                logger.warning(f"Failed to load automations from {self.storage_path}: {e}")
                self.rules = []

    def _save_rules(self) -> None:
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

    def get_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self.rules)

    def get_rule(self, rule_id: str) -> dict[str, Any] | None:
        with self._lock:
            for r in self.rules:
                if str(r.get("id")) == str(rule_id):
                    return dict(r)
        return None

    def save_rule(self, rule: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            rule_id = str(rule.get("id") or f"auto_{int(time.time())}_{len(self.rules) + 1}")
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
            logger.info(f"[Automation] Saved rule '{rule.get('name', rule_id)}' ({rule_id})")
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

    def evaluate_and_execute(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        """Evaluate event context against all enabled rules and execute actions."""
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
            if not actions and "action" in rule:
                act = rule["action"]
                actions = [act] if isinstance(act, dict) else []
            self.execute_actions(actions, rule=rule, trigger_event=event)
            executed.append(rule)
        return executed

    def _matches(self, rule: dict[str, Any], event: dict[str, Any]) -> bool:
        trigger = rule.get("trigger", {})
        if not trigger:
            return False

        t_proto = str(trigger.get("protocol", "any")).lower()
        e_proto = str(event.get("protocol", "")).lower()
        if t_proto != "any" and t_proto != e_proto:
            return False

        t_dev = str(trigger.get("device_id") or trigger.get("target") or trigger.get("device") or "").lower()
        e_dev_id = str(event.get("device_id") or "").lower()
        e_dev_name = str(event.get("device_name") or "").lower()
        if t_dev and t_dev != "any":
            clean_t = t_dev.replace(":", "").replace("-", "")
            clean_eid = e_dev_id.replace(":", "").replace("-", "")
            if clean_t != clean_eid and t_dev != e_dev_name and t_dev != e_dev_id:
                return False

        t_prop = trigger.get("property")
        t_val = trigger.get("value")
        if not t_prop and "state" in trigger:
            t_prop = "motion" if trigger["state"] == "motion" else "action"
            t_val = trigger["state"]

        if t_prop and t_val not in (None, "any", "ANY"):
            e_val = event.get(t_prop)
            if e_val is None and t_prop == "action":
                e_val = event.get("value")
            if e_val is None and t_prop == "motion":
                e_val = event.get("occupancy") if event.get("occupancy") is not None else event.get("motion")
            if e_val is None and t_prop == "contact":
                e_val = event.get("contact")
            if str(e_val).lower() != str(t_val).lower():
                return False

        conditions = rule.get("conditions", [])
        for cond in conditions:
            c_prop = cond.get("property")
            c_op = cond.get("op", "==")
            c_val = cond.get("value")
            actual = event.get(c_prop)
            if actual is None:
                return False
            if (
                c_op == "==" and str(actual).lower() != str(c_val).lower()
                or c_op == "!=" and str(actual).lower() == str(c_val).lower()
            ):
                return False

        return True

    def execute_actions(
        self,
        actions: list[dict[str, Any]],
        rule: dict[str, Any] | None = None,
        trigger_event: dict[str, Any] | None = None,
    ) -> None:
        rule_name = (rule.get("name") if rule else "Manual Action") or "Unnamed Rule"
        rule_id = (rule.get("id") if rule else "manual") or "manual"
        t_name = trigger_event.get("device_name", "Device") if trigger_event else "Manual Trigger"

        for act in actions:
            act_type = str(act.get("type", "")).lower()
            target = act.get("target") or act.get("device", "")
            val = act.get("value") if act.get("value") is not None else act.get("state")
            try:
                if act_type in (
                    "ble_bot", "switchbot_bot", "switch", "ble_bulb", "ble_plug", "ble_actuator"
                ) or (not act_type and ":" in target):
                    action = act.get("command") or act.get("action")
                    if not action:
                        action = "on" if val in (True, "on", "true", 1, "ON") else ("off" if val in (False, "off", "false", 0, "OFF") else "press")

                    # Publish command to local BLE bridge topic
                    if self.hub and getattr(self.hub, "mqtt_client", None) and self.hub.mqtt_client.client:
                        cmd_topic = f"iot-hub/ble/{target}/set"
                        payload = json.dumps({"action": action, **act})
                        self.hub.mqtt_client.client.publish(cmd_topic, payload)
                        logger.info(f"[Automation] Dispatched BLE command {target} -> {action}")

                elif act_type in ("zigbee_set", "zigbee_switch", "light") or not act_type:
                    if str(val).upper() in ("TOGGLE", "PRESS"):
                        st_cmd = "TOGGLE"
                    else:
                        st = val in (True, "on", "true", 1, "ON")
                        st_cmd = "ON" if st else "OFF"
                    if self.hub and getattr(self.hub, "mqtt_client", None) and self.hub.mqtt_client.client:
                        topic = f"zigbee2mqtt/{target}/set"
                        payload = json.dumps({"state": st_cmd})
                        self.hub.mqtt_client.client.publish(topic, payload)
                        logger.info(f"[Automation] Dispatched Zigbee set {target} -> state={st_cmd}")

                elif act_type == "mqtt_publish":
                    topic = act.get("topic", "iot-hub/custom")
                    payload = json.dumps(val) if isinstance(val, (dict, list)) else str(val or "")
                    if self.hub and getattr(self.hub, "mqtt_client", None) and self.hub.mqtt_client.client:
                        self.hub.mqtt_client.client.publish(topic, payload)
                        logger.info(f"[Automation] Published MQTT {topic} -> {payload}")

                elif act_type == "led_flash":
                    if self.hub and hasattr(self.hub, "flash_led_success"):
                        loop = getattr(self.hub, "loop", None)
                        if loop and loop.is_running():
                            asyncio.run_coroutine_threadsafe(self.hub.flash_led_success(), loop)

            except Exception as e:
                logger.warning(f"[Automation] Action {act_type} failed: {e}")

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
    """Local Mosquitto MQTT message coordinator for Zigbee & BLE topologies."""

    def __init__(self, hub: Any = None, broker_host: str = "127.0.0.1", broker_port: int = 1883):
        self.hub = hub
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.client: Any = None
        self.connected = False

    def start(self) -> None:
        if not MQTT_AVAILABLE:
            logger.warning("paho-mqtt library not installed; local MQTT coordination disabled.")
            return

        try:
            client_id = f"linksys_hub_core_{os.getpid()}"
            self.client = mqtt.Client(
                client_id=client_id,
                protocol=mqtt.MQTTv311,
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            )
            self.client.on_connect = self._on_connect
            self.client.on_message = self._on_message
            self.client.connect_async(self.broker_host, self.broker_port, 60)
            self.client.loop_start()
            logger.info(f"Local MQTT coordinator connecting to {self.broker_host}:{self.broker_port}...")
        except Exception as e:
            logger.warning(f"Failed to start local MQTT client: {e}")
            self.client = None

    def stop(self) -> None:
        if self.client:
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass
            self.connected = False

    def _on_connect(self, client: Any, userdata: Any, flags: Any, rc: Any, properties: Any = None) -> None:
        code = rc if isinstance(rc, int) else getattr(rc, "value", rc)
        if code == 0:
            self.connected = True
            logger.info("Connected to local Mosquitto MQTT broker (127.0.0.1:1883)")
            try:
                client.subscribe([
                    ("iot-hub/+/+/set", 0),
                    ("iot-hub/permit_join", 0),
                    ("iot-hub/restart", 0),
                    ("zigbee2mqtt/#", 0),
                    ("iot-hub/ble/#", 0),
                ])
                self.client.publish(
                    "iot-hub/status",
                    json.dumps({
                        "state": "online",
                        "model": "Linksys WHW03",
                        "time": int(time.time()),
                    }),
                    retain=True,
                )
                self.publish_all_discovery()
            except Exception as e:
                logger.warning(f"Error in MQTT post-connect: {e}")

    def _on_message(self, client: Any, userdata: Any, msg: Any) -> None:
        try:
            topic = msg.topic
            payload_str = msg.payload.decode("utf-8")
            if not payload_str:
                return

            try:
                data = json.loads(payload_str)
            except Exception:
                data = {"raw": payload_str}

            hub = self.hub
            if not hub:
                return

            parts = topic.split("/")

            # 1. Zigbee2MQTT device events: zigbee2mqtt/<device_name>
            if parts[0] == "zigbee2mqtt" and len(parts) >= 2 and parts[1] != "bridge" and not topic.endswith("/set"):
                dev_name = parts[1]
                clean_id = dev_name.lower().replace("0x", "").replace(":", "")

                raw_action = data.get("action")
                if raw_action:
                    act_str = str(raw_action).strip()
                    logger.info(f"[Zigbee2MQTT] Button action on {dev_name}: {act_str}")
                    if hasattr(hub, "event_logger") and hub.event_logger:
                        hub.event_logger.log(
                            device_name=dev_name,
                            device_id=clean_id,
                            protocol="zigbee",
                            event_type="button_action",
                            title=f"Smart Button ({act_str})",
                            detail=f"Action '{act_str}' from Zigbee device {dev_name}",
                            icon="🔘",
                            status="info",
                            metadata=data,
                        )

                evt_ctx = {
                    "protocol": "zigbee",
                    "device_id": clean_id,
                    "device_name": dev_name,
                    "action": raw_action,
                    "state": data.get("state"),
                    "motion": data.get("occupancy") if "occupancy" in data else data.get("motion"),
                    "occupancy": data.get("occupancy"),
                    "contact": data.get("contact"),
                    **data,
                    "raw_data": data,
                }
                if hasattr(hub, "automation_engine") and hub.automation_engine:
                    hub.automation_engine.evaluate_and_execute(evt_ctx)

            # 2. BLE state updates: iot-hub/ble/<MAC>/state
            elif parts[0] == "iot-hub" and len(parts) >= 4 and parts[1] == "ble" and parts[3] == "state":
                mac = parts[2].upper()
                evt_ctx = {
                    "protocol": "ble",
                    "device_id": mac,
                    "device_name": data.get("name") or data.get("model") or f"BLE {mac}",
                    "event_type": "telemetry",
                    **data,
                }
                if hasattr(hub, "automation_engine") and hub.automation_engine:
                    hub.automation_engine.evaluate_and_execute(evt_ctx)

            # 3. Zigbee2MQTT join responses
            elif topic == "zigbee2mqtt/bridge/response/permit_join":
                val = data.get("data", {}).get("value")
                if val is True and hasattr(hub, "set_led_pairing"):
                    hub.set_led_pairing()
                elif val is False and hasattr(hub, "set_led_normal"):
                    hub.set_led_normal()

        except Exception as e:
            logger.debug(f"MQTT message handler exception: {e}")

    def publish_state(self, protocol: str, device_id: str, state_dict: dict[str, Any], retain: bool = True) -> None:
        if not self.client or not self.connected:
            return
        try:
            topic = f"iot-hub/{protocol.lower()}/{device_id}/state"
            payload = json.dumps(state_dict)
            self.client.publish(topic, payload, retain=retain)
        except Exception as e:
            logger.debug(f"MQTT publish_state failed: {e}")

    def publish_event(self, event_dict: dict[str, Any]) -> None:
        if not self.client or not self.connected:
            return
        try:
            topic = "iot-hub/events"
            payload = json.dumps(event_dict)
            self.client.publish(topic, payload, retain=False)
        except Exception as e:
            logger.debug(f"MQTT publish_event failed: {e}")

    def publish_all_discovery(self) -> None:
        """Publish Home Assistant discovery manifests."""
        if not self.client or not self.connected or not self.hub:
            return
        devices = getattr(self.hub, "devices", [])
        for dev in devices:
            self.publish_ha_discovery(dev)

    def publish_ha_discovery(self, dev: dict[str, Any]) -> None:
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
            "sw_version": "1.0.0",
        }

        if dev_type in ("switch", "plug"):
            topic = f"homeassistant/switch/iot_hub/{clean_id}/config"
            payload = {
                "name": name,
                "unique_id": f"iot_hub_{clean_id}_switch",
                "device": ha_device,
                "command_topic": f"iot-hub/{proto}/{clean_id}/set",
                "state_topic": f"iot-hub/{proto}/{clean_id}/state",
                "payload_on": json.dumps({"state": True}),
                "payload_off": json.dumps({"state": False}),
                "value_template": "{{ value_json.state }}",
            }
            self.client.publish(topic, json.dumps(payload), retain=True)

        elif dev_type in ("button", "smart_button"):
            topic = f"homeassistant/sensor/iot_hub/{clean_id}_action/config"
            payload = {
                "name": f"{name} Action",
                "unique_id": f"iot_hub_{clean_id}_action",
                "device": ha_device,
                "state_topic": f"iot-hub/{proto}/{clean_id}/state",
                "value_template": "{{ value_json.action }}",
                "icon": "mdi:gesture-tap-button",
            }
            self.client.publish(topic, json.dumps(payload), retain=True)


class HubCoreCoordinator:
    """Master local coordinator uniting SQLite, Automations, LED, MQTT, and CLI/IPC."""

    def __init__(self, config_path: str = CONFIG_PATH):
        self.config_path = config_path
        self.running = True
        self.devices: list[dict[str, Any]] = []
        self._load_config()

        self.event_logger = DeviceEventLogger()
        self.automation_engine = LocalAutomationEngine(hub=self)
        self.mqtt_client = LocalMQTTClient(hub=self)
        self.event_logger.set_mqtt_client(self.mqtt_client)
        self.loop: asyncio.AbstractEventLoop | None = None

        self.z2m_permit_active: bool = False
        self.z2m_permit_until: float = 0.0
        self._ipc_server: Any = None

    def _load_config(self) -> None:
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r") as f:
                    cfg = json.load(f)
                    self.devices = cfg.get("devices", [])
            except Exception as e:
                logger.warning(f"Failed to load config: {e}")

    def find_device_name(self, device_id_or_addr: str) -> tuple[str, str]:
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

    def persist_devices(self) -> bool:
        """Save devices to CONFIG_PATH."""
        try:
            cfg: dict[str, Any] = {}
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r") as f:
                        cfg = json.load(f)
                except Exception:
                    cfg = {}
            cfg["devices"] = self.devices
            tmp_path = self.config_path + ".tmp"
            with open(tmp_path, "w") as f:
                json.dump(cfg, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.config_path)
            return True
        except Exception as e:
            logger.warning(f"Failed to persist devices: {e}")
            return False

    def persist_credentials(self, key: str, sec: str) -> bool:
        """Save cloud credentials to CONFIG_PATH."""
        try:
            cfg: dict[str, Any] = {}
            if os.path.exists(self.config_path):
                try:
                    with open(self.config_path, "r") as f:
                        cfg = json.load(f)
                except Exception:
                    cfg = {}
            cfg["sinricpro"] = {"app_key": key, "app_secret": sec}
            tmp_path = self.config_path + ".tmp"
            with open(tmp_path, "w") as f:
                json.dump(cfg, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.config_path)
            return True
        except Exception as e:
            logger.warning(f"Failed to persist credentials: {e}")
            return False

    def get_credentials(self) -> dict[str, str]:
        """Get cloud credentials from CONFIG_PATH."""
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r") as f:
                    cfg = json.load(f)
                    sp = cfg.get("sinricpro", {})
                    return {
                        "app_key": sp.get("app_key", ""),
                        "app_secret": sp.get("app_secret", ""),
                    }
            except Exception:
                pass
        return {"app_key": "", "app_secret": ""}

    def set_led_normal(self) -> None:
        """Solid Blue = normal operational state."""
        set_led("green", False)
        set_led("red", False)
        set_led("blue", True)

    def set_led_pairing(self) -> None:
        """Blinking Blue = pairing mode active."""
        set_led("green", False)
        set_led("red", False)
        set_led("blue", True, blink=True, delay_ms=500)

    async def flash_led_success(self) -> None:
        """Solid Green flash for 2 seconds on successful device join."""
        set_led("blue", False)
        set_led("green", True)
        await asyncio.sleep(2.0)
        if self.z2m_permit_active:
            self.set_led_pairing()
        else:
            self.set_led_normal()

    async def handle_ipc_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Handle incoming commands from Unix domain socket (hub_ctl, api.cgi, WPS button)."""
        try:
            line = await reader.readline()
            if not line:
                writer.close()
                return
            data = json.loads(line.decode("utf-8"))
            cmd = data.get("cmd", "")
            resp: dict[str, Any] = {"success": True}

            if cmd == "permit_join":
                duration = int(data.get("duration", 180))
                self.z2m_permit_active = True
                self.z2m_permit_until = time.monotonic() + duration
                if self.mqtt_client and self.mqtt_client.client:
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
                if self.mqtt_client and self.mqtt_client.client:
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
                is_open = self.z2m_permit_active and (
                    self.z2m_permit_until > time.monotonic()
                )
                if is_open:
                    self.z2m_permit_active = False
                    self.z2m_permit_until = 0.0
                    if self.mqtt_client and self.mqtt_client.client:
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
                    if self.mqtt_client and self.mqtt_client.client:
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
                p_rem = (
                    max(0, int(self.z2m_permit_until - time.monotonic()))
                    if self.z2m_permit_active
                    else 0
                )
                resp["permit_remaining"] = p_rem
                resp["permit_active"] = p_rem > 0
                resp["zigbee_mode"] = "z2m"
                resp["discovered"] = []
                resp["children"] = []
                resp["counters"] = {}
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

                    if self.mqtt_client:
                        self.mqtt_client.publish_ha_discovery(new_dev)
                    self.persist_devices()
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
                    resp["devices"] = self.devices
                    resp["message"] = "Device removed successfully"
                else:
                    resp["success"] = False
                    resp["error"] = f"Device '{target_id}' not found"

            elif cmd == "get_credentials":
                resp["sinricpro"] = self.get_credentials()

            elif cmd == "save_credentials":
                creds = data.get("sinricpro", {})
                key = creds.get("app_key", "").strip()
                sec = creds.get("app_secret", "").strip()
                if key and sec and self.persist_credentials(key, sec):
                    resp["message"] = "Credentials saved"
                else:
                    resp["success"] = False
                    resp["error"] = "Failed to save credentials or missing keys"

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
            try:
                writer.write((json.dumps(err_resp) + "\n").encode("utf-8"))
                await writer.drain()
            except Exception:
                pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def _permit_watchdog_loop(self) -> None:
        """Watchdog to automatically clear pairing LED when permit-join expires."""
        while self.running:
            if self.z2m_permit_active:
                if time.monotonic() >= self.z2m_permit_until:
                    self.z2m_permit_active = False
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
            await asyncio.sleep(1)

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.set_led_normal()
        self.mqtt_client.start()

        # Start Unix socket IPC server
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

        # Maintain compatibility link for alternate socket paths
        alt_sock = "/tmp/hub_core.sock"
        if IPC_SOCKET_PATH != alt_sock:
            try:
                if os.path.islink(alt_sock) or os.path.exists(alt_sock):
                    os.unlink(alt_sock)
                os.symlink(IPC_SOCKET_PATH, alt_sock)
            except OSError:
                pass

        asyncio.create_task(self._permit_watchdog_loop())
        logger.info(
            f"Hub Core Coordinator started successfully (IPC socket: {IPC_SOCKET_PATH})."
        )

        try:
            while self.running:
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            pass
        finally:
            if self._ipc_server:
                self._ipc_server.close()
                await self._ipc_server.wait_closed()
            if os.path.exists(IPC_SOCKET_PATH):
                try:
                    os.unlink(IPC_SOCKET_PATH)
                except OSError:
                    pass
            self.mqtt_client.stop()
            logger.info("Hub Core Coordinator stopped.")


def main() -> None:
    coord = HubCoreCoordinator()
    try:
        asyncio.run(coord.run())
    except KeyboardInterrupt:
        coord.running = False


if __name__ == "__main__":
    main()
