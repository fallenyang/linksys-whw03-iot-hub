#!/usr/bin/env python3
"""
Sinric Pro Client Daemon for Linksys WHW03 IoT Hub
Connects to Sinric Pro WebSocket (ws.sinric.pro), manages virtual devices,
and bridges incoming Alexa/Google Home commands to local BLE/Zigbee devices.
"""

import asyncio
import json
import logging
import ssl
import sys
import time
import hmac
import hashlib
import os

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("SinricBridge")

CONFIG_PATH = os.environ.get("SINRIC_CONFIG", "/etc/sinric_config.json")

def load_config():
    if not os.path.exists(CONFIG_PATH):
        logger.error(f"Config file not found at {CONFIG_PATH}")
        return None
    with open(CONFIG_PATH, "r") as f:
        return json.load(f)

def create_signature(app_secret, payload_bytes):
    return hmac.new(app_secret.encode('utf-8'), payload_bytes, hashlib.sha256).hexdigest()

class SinricHubBridge:
    def __init__(self, config):
        self.config = config
        self.app_key = config["sinricpro"]["app_key"]
        self.app_secret = config["sinricpro"]["app_secret"]
        self.devices = config.get("devices", [])
        self.ws_url = "wss://ws.sinric.pro"
        self.running = True

    async def trigger_ble_bot(self, mac, state):
        logger.info(f"[Bot] Executing BLE trigger for {mac} (State: {state})")
        action = "on" if state else "off"
        cmd = f"python3 /usr/sbin/switchbot_ctl --mac {mac} --action {action}"
        proc = await asyncio.create_subprocess_shell(cmd)
        await proc.communicate()
        logger.info(f"[Bot] BLE command dispatched for {mac} (Action: {action}, Exit: {proc.returncode})")

    async def handle_message(self, ws, message_str):
        try:
            msg = json.loads(message_str)
            action = msg.get("action")
            device_id = msg.get("payload", {}).get("deviceId")
            value = msg.get("payload", {}).get("value", {})

            logger.info(f"[SinricPro] Incoming action: {action} for Device: {device_id}")

            if action == "setPowerState":
                state = value.get("state") == "On"
                for dev in self.devices:
                    if dev.get("sinric_id") == device_id and dev.get("type") == "switch":
                        await self.trigger_ble_bot(dev.get("mac"), state)
                        break

                # Send response back to SinricPro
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

        while self.running:
            try:
                logger.info(f"Connecting to Sinric Pro Cloud ({self.ws_url})...")
                async with websockets.connect(self.ws_url, extra_headers=headers, ssl=ssl_ctx) as ws:
                    logger.info("Connected to Sinric Pro Cloud!")
                    while self.running:
                        msg = await ws.recv()
                        await self.handle_message(ws, msg)
            except Exception as e:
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
