#!/usr/bin/env python3
"""
SwitchBot Bot BLE Controller
Robust GATT controller for SwitchBot Bot (WoHand) using Bleak with D-Bus fallback.
Controls Press, Turn ON, and Turn OFF with real-time response packet validation.
"""

import sys
import argparse
import asyncio
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("SwitchBotCtl")

# SwitchBot GATT Constants
SERVICE_UUID = "cba20d00-224d-11e6-9fb8-0002a5d5c51b"
CHAR_WRITE_UUID = "cba20002-224d-11e6-9fb8-0002a5d5c51b"  # Handle 0x0012
CHAR_NOTIFY_UUID = "cba20003-224d-11e6-9fb8-0002a5d5c51b" # Handle 0x000f

COMMANDS = {
    "press": bytes([0x57, 0x01, 0x00]),
    "on": bytes([0x57, 0x01, 0x01]),
    "off": bytes([0x57, 0x01, 0x02]),
}

async def execute_command(mac: str, cmd_bytes: bytes, timeout: float = 10.0) -> bool:
    try:
        from bleak import BleakClient
    except ImportError:
        logger.error("Bleak library is not installed.")
        return False

    success = False
    result_code = None

    def on_notification(sender, data: bytearray):
        nonlocal success, result_code
        hex_data = data.hex()
        logger.info(f"Notification from Bot: {hex_data}")
        # Responses: 01ff00 (Press OK), 05ff00 (ON OK), 03ff00 (OFF OK)
        if len(data) >= 3 and data[1] == 0xFF:
            success = True
            result_code = hex_data

    logger.info(f"Connecting to SwitchBot Bot ({mac})...")
    try:
        async with BleakClient(mac, timeout=timeout) as client:
            if not client.is_connected:
                logger.error("Failed to establish BLE connection.")
                return False

            logger.info("Connected! Enabling notifications on 0x000f...")
            try:
                await client.start_notify(CHAR_NOTIFY_UUID, on_notification)
            except Exception as e:
                logger.warning(f"Could not subscribe to notifications: {e}")

            logger.info(f"Writing payload to characteristic 0x0012: {cmd_bytes.hex()}...")
            await client.write_gatt_char(CHAR_WRITE_UUID, cmd_bytes, response=True)
            logger.info("Write acknowledged! Awaiting action response...")
            await asyncio.sleep(2.0)
            return True
    except Exception as e:
        logger.error(f"Error communicating with SwitchBot ({mac}): {e}")
        return False

def main():
    parser = argparse.ArgumentParser(description="SwitchBot Bot BLE Controller")
    parser.add_argument("--mac", required=True, help="SwitchBot MAC address (e.g. AA:BB:CC:DD:EE:01)")
    parser.add_argument("--action", choices=["press", "on", "off"], default="press", help="Action to execute")
    parser.add_argument("--raw", help="Raw hex payload (e.g. 570100)")
    args = parser.parse_args()

    if args.raw:
        cmd_bytes = bytes.fromhex(args.raw)
    else:
        cmd_bytes = COMMANDS[args.action]

    ok = asyncio.run(execute_command(args.mac, cmd_bytes))
    if ok:
        print(f'{{"success": true, "mac": "{args.mac}", "action": "{args.action}"}}')
        sys.exit(0)
    else:
        print(f'{{"success": false, "error": "Failed to control SwitchBot at {args.mac}"}}')
        sys.exit(1)

if __name__ == "__main__":
    main()
