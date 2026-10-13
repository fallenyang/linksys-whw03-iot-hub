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
import ssl
import struct
import sys
import time
import uuid

try:
    from zigbee_bridge import ZigbeeBridge
except ImportError:  # running from the repo tree rather than /root
    sys.path.insert(0, os.path.join(os.path.dirname(__file__)))
    from zigbee_bridge import ZigbeeBridge

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("SinricBridge")

CONFIG_PATH = os.environ.get("SINRIC_CONFIG", "/etc/sinric_config.json")
SENSOR_STATE_FILE = "/tmp/sensor_state.json"

# Minimum seconds between motion events for one device. Sinric Pro rate-limits
# sensor events (documented as 1 per 60 s) and explicitly warns against spamming;
# this only guards against rapid flaps -- steady state changes still send.
MOTION_DEBOUNCE_S = 2.0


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
        if not self.ws:
            logger.warning(f"Cannot send {action} event: WebSocket is offline")
            return
        payload = {
            "action": action,
            "cause": {"type": "PHYSICAL_INTERACTION"},
            "createdAt": int(time.time()),
            "deviceId": device_id,
            "replyToken": str(uuid.uuid4()),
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
            device_id, "motion",
            {"state": "detected" if is_motion else "notDetected"},
        )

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
                sock.bind((hci_index(),))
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

        # Zigbee -> Sinric bridge (owns the single-client EZSP TCP bridge).
        # Runs in-process so both the EZSP bridge and the Sinric WebSocket have
        # exactly one owner.
        self.zigbee = ZigbeeBridge(
            self.devices, self.send_sensor_event,
        )
        asyncio.create_task(self._zigbee_loop())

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
