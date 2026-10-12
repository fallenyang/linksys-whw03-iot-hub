#!/usr/bin/env python3
"""
Sinric Pro Client Daemon for Linksys WHW03 IoT Hub
Connects to Sinric Pro WebSocket (ws.sinric.pro), manages virtual devices,
and bridges incoming Alexa/Google Home commands to local BLE/Zigbee devices.
Includes continuous BLE passive scanner for SwitchBot Motion/Contact sensors.
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import socket
import ssl
import struct
import sys
import time
import uuid

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("SinricBridge")

CONFIG_PATH = os.environ.get("SINRIC_CONFIG", "/etc/sinric_config.json")
SENSOR_STATE_FILE = "/tmp/sensor_state.json"

def load_config():
    if not os.path.exists(CONFIG_PATH):
        logger.error(f"Config file not found at {CONFIG_PATH}")
        return None
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)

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

    def save_sensor_state(self, mac, is_motion, battery, light):
        try:
            cur = {}
            if os.path.exists(SENSOR_STATE_FILE):
                try:
                    with open(SENSOR_STATE_FILE, "r") as f:
                        cur = json.load(f)
                except Exception:
                    pass
            cur[mac.upper()] = {
                "motion": is_motion,
                "battery": battery,
                "light": light,
                "timestamp": int(time.time()),
                "time_str": time.strftime("%Y-%m-%d %H:%M:%S")
            }
            with open(SENSOR_STATE_FILE + ".tmp", "w") as f:
                json.dump(cur, f)
            os.replace(SENSOR_STATE_FILE + ".tmp", SENSOR_STATE_FILE)
        except Exception as e:
            logger.warning(f"Failed to save sensor state: {e}")

    async def trigger_ble_bot(self, mac, state):
        logger.info(f"[Bot] Executing BLE trigger for {mac} (State: {state})")
        action = "on" if state else "off"
        cmd = f"/usr/sbin/switchbot_ctl {mac} {action}"
        proc = await asyncio.create_subprocess_shell(cmd)
        await proc.communicate()
        logger.info(f"[Bot] BLE command dispatched for {mac} (Action: {action}, Exit: {proc.returncode})")

    async def send_motion_event(self, device_id, is_motion):
        if not self.ws:
            logger.warning("Cannot send motion event: WebSocket is offline")
            return

        payload = {
            "action": "setMotionState",
            "cause": {"type": "PHYSICAL_INTERACTION"},
            "createdAt": int(time.time()),
            "deviceId": device_id,
            "replyToken": str(uuid.uuid4()),
            "type": "event",
            "value": {
                "state": "detected" if is_motion else "notDetected"
            }
        }
        payload_str = json.dumps(payload, separators=(",", ":"))
        sig = base64.b64encode(hmac.new(self.app_secret.encode("utf-8"), payload_str.encode("utf-8"), hashlib.sha256).digest()).decode()

        msg = {
            "header": {
                "payloadVersion": 2,
                "signatureVersion": 1
            },
            "payload": payload,
            "signature": {
                "HMAC": sig
            }
        }
        logger.info(f"[SinricPro] 🚨 Dispatching motion event for {device_id}: {payload['value']['state']}")
        try:
            await self.ws.send(json.dumps(msg))
        except Exception as e:
            logger.error(f"[SinricPro] Failed to send motion event: {e}")

    async def handle_message(self, ws, message_str):
        try:
            msg = json.loads(message_str)
            action = msg.get("action")
            device_id = msg.get("payload", {}).get("deviceId")
            value = msg.get("payload", {}).get("value", {})

            if not action and not device_id:
                return

            logger.info(f"[SinricPro] Incoming action: {action} for Device: {device_id}")

            if action == "setPowerState":
                state = value.get("state") == "On"
                for dev in self.devices:
                    if dev.get("sinric_id") == device_id and dev.get("type") == "switch":
                        await self.trigger_ble_bot(dev.get("mac"), state)
                        break

                response = {
                    "header": {
                        "responseFor": "setPowerState",
                        "responseVersion": 2
                    },
                    "payload": {
                        "deviceId": device_id,
                        "value": { "state": "On" if state else "Off" },
                        "success": True
                    },
                    "timestamp": int(time.time())
                }
                await ws.send(json.dumps(response))
        except Exception as e:
            logger.error(f"Error handling message: {e}")

    def decode_motion_payload(self, payload_bytes):
        """
        Extracts (is_motion, battery, light) from SwitchBot Motion Sensor:
        Supports either:
        1. SCAN_RSP ServiceData (0xFD3D): model 's', status byte 1 & 0x40
        2. ADV_IND MfrData (0x0969): offset 12 bit 6 (0x40) or burst sequence
        """
        hex_p = payload_bytes.hex()
        # 1. Check Service Data (0xFD3D)
        if "3dfd" in hex_p:
            pos = hex_p.find("3dfd")
            sd = bytes.fromhex(hex_p[pos+4:])
            if len(sd) >= 6 and (sd[0] in [0x73, 0x53]): # 's' or 'S'
                is_motion = bool(sd[1] & 0x40)
                battery = sd[2] & 0x7F
                light_code = sd[5] & 0x03
                light = "bright" if light_code == 2 else ("dark" if light_code == 1 else "ambient")
                return is_motion, battery, light

        # 2. Check Manufacturer Data (0x0969)
        # Format: 020106 0dff6909 <MAC:6b> <Status:1b> <Battery:1b> <Light:1b> <Seq:1b>
        if "6909" in hex_p:
            pos = hex_p.find("6909")
            mfr = bytes.fromhex(hex_p[pos+4:])
            if len(mfr) >= 10:
                # mfr[0:6] is reversed mac
                status_byte = mfr[6]
                battery_byte = mfr[7] & 0x7F
                light_byte = mfr[8]
                is_motion = bool(status_byte & 0x40)
                light = "bright" if (light_byte & 0x02) else "dark"
                return is_motion, battery_byte, light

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
                sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
                sock.bind((0,))
                fb = struct.pack("<IIIHxx", 0xffffffff, 0xffffffff, 0xffffffff, 0)
                sock.setsockopt(0, 2, fb)

                # Active scan to prompt Scan Responses (SCAN_RSP)
                scan_param = struct.pack("<BHHBB", 0x01, 0x0010, 0x0010, 0x00, 0x00)
                sock.send(bytes([0x01]) + struct.pack("<HB", 0x200b, len(scan_param)) + scan_param)
                await asyncio.sleep(0.05)
                sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200c, 2, 1, 0))

                sock.setblocking(False)
                loop = asyncio.get_running_loop()

                while self.running:
                    pkt = await loop.sock_recv(sock, 1024)
                    if not pkt or pkt[0] != 0x04: continue
                    if pkt[1] == 0x3e and len(pkt) > 4 and pkt[3] == 0x02:
                        num = pkt[4]
                        idx = 5
                        for _ in range(num):
                            if idx + 8 > len(pkt): break
                            evt_type, addr_type = pkt[idx], pkt[idx+1]
                            addr_bytes = pkt[idx+2:idx+8]
                            mac = ":".join("%02X" % b for b in reversed(addr_bytes))
                            idx += 8
                            dlen = pkt[idx]
                            idx += 1
                            payload = pkt[idx:idx+dlen]
                            idx += dlen
                            rssi = struct.unpack("<b", pkt[idx:idx+1])[0] if idx < len(pkt) else 0
                            idx += 1

                            if mac in motion_map:
                                is_motion, battery, light = self.decode_motion_payload(payload)
                                if is_motion is not None:
                                    self.save_sensor_state(mac, is_motion, battery, light)
                                    last_st = self.last_motion_state.get(mac)
                                    now = time.time()
                                    last_time = self.last_motion_time.get(mac, 0)

                                    if is_motion != last_st or (now - last_time > 60):
                                        self.last_motion_state[mac] = is_motion
                                        self.last_motion_time[mac] = now
                                        st_str = "MOTION DETECTED" if is_motion else "IDLE / CLEAR"
                                        logger.info(f"[Sensor] {mac}: {st_str} (Battery: {battery}%, Light: {light}, RSSI: {rssi}dBm)")
                                        await self.send_motion_event(motion_map[mac], is_motion)

            except Exception as e:
                logger.warning(f"[BLE Monitor] Scan exception: {e}. Restarting in 5s...")
                await asyncio.sleep(5)
            finally:
                if sock:
                    try:
                        sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200c, 2, 0, 0))
                        sock.close()
                    except Exception:
                        pass

    async def run(self):
        import websockets
        headers = {
            "appkey": self.app_key,
            "deviceids": ";".join([d["sinric_id"] for d in self.devices]),
            "platform": "OpenWrt-IPQ4019"
        }

        ssl_ctx = ssl.create_default_context()
        ssl_ctx.check_hostname = False
        ssl_ctx.verify_mode = ssl.CERT_NONE

        asyncio.create_task(self.ble_monitor_loop())

        while self.running:
            try:
                logger.info(f"Connecting to Sinric Pro Cloud ({self.ws_url})...")
                async with websockets.connect(self.ws_url, extra_headers=headers, ssl=ssl_ctx) as ws:
                    self.ws = ws
                    logger.info("Connected to Sinric Pro Cloud!")
                    while self.running:
                        msg = await ws.recv()
                        await self.handle_message(ws, msg)
            except Exception as e:
                self.ws = None
                logger.warning(f"Connection lost: {e}. Retrying in 10 seconds...")
                await asyncio.sleep(10)

def main():
    config = load_config()
    if not config:
        sys.exit(1)
    bridge = SinricHubBridge(config)
    asyncio.run(bridge.run())

if __name__ == "__main__":
    main()
