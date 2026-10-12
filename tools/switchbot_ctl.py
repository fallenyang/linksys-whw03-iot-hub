#!/usr/bin/env python3
"""
SwitchBot Bot Controller for Linksys Velop WHW03.

Direct HCI-socket driver for the onboard Qualcomm CSR8811 Bluetooth radio.
Supports press / on / off (and raw payloads).

The controller is reached through a raw AF_BLUETOOTH/HCI socket. The HCI device
index is NOT assumed to be 0: on this platform the CSR8811 UART is re-attached
after RF calibration and the kernel may hand out hci1 (or higher). We therefore
auto-detect the lowest present /sys/class/bluetooth/hciN.
"""

import argparse
import glob
import os
import socket
import struct
import sys
import time

COMMANDS = {
    "press": bytes([0x57, 0x01, 0x00]),
    "on": bytes([0x57, 0x01, 0x01]),
    "off": bytes([0x57, 0x01, 0x02]),
    "down": bytes([0x57, 0x01, 0x03]),
    "up": bytes([0x57, 0x01, 0x04]),
}

# SwitchBot Bot GATT: declaration 0x0012, CCCD 0x0011, value handle 0x0013.
VALUE_HANDLE = 0x0013
CCCD_HANDLE = 0x0011


def hci_index() -> int:
    """Return the numeric index of the first available HCI controller."""
    devs = sorted(glob.glob("/sys/class/bluetooth/hci*"))
    for dev in devs:
        name = os.path.basename(dev)
        try:
            return int(name[3:])
        except ValueError:
            continue
    return 0


def control_bot(
    mac: str, action: str = "press", raw_payload: bytes | None = None
) -> bool:
    cmd = raw_payload if raw_payload else COMMANDS.get(action, COMMANDS["press"])
    mac = mac.strip().upper()
    mac_rev = bytes([int(x, 16) for x in reversed(mac.split(":"))])
    dev_id = hci_index()
    print(f"[ctl] using hci{dev_id} for {mac} ({action})", file=sys.stderr)

    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    try:
        sock.bind((dev_id,))
    except OSError as e:
        print(f'{{"success": false, "error": "Failed to bind to hci{dev_id}: {e}"}}')
        return False

    fb = struct.pack("<IIIHxx", 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
    sock.setsockopt(0, 2, fb)

    # 1. Active LE scan to synchronize with the Bot's advertisement window.
    scan_param = struct.pack("<BHHBB", 0x01, 0x0010, 0x0010, 0x00, 0x00)
    sock.send(bytes([0x01]) + struct.pack("<HB", 0x200B, len(scan_param)) + scan_param)
    time.sleep(0.05)
    sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200C, 2, 1, 0))

    adv_addr_type = None
    sock.settimeout(15.0)
    t0 = time.time()
    while time.time() - t0 < 15.0:
        try:
            pkt = sock.recv(1024)
            if not pkt or pkt[0] != 0x04:
                continue
            if pkt[1] == 0x3E and len(pkt) > 4 and pkt[3] == 0x02:
                num = pkt[4]
                idx = 5
                for _ in range(num):
                    if idx + 8 > len(pkt):
                        break
                    addr_type = pkt[idx + 1]
                    addr_bytes = pkt[idx + 2 : idx + 8]
                    seen_mac = ":".join(f"{b:02X}" for b in reversed(addr_bytes))
                    idx += 8
                    dlen = pkt[idx]
                    idx += 1 + dlen + 1
                    if seen_mac == mac:
                        adv_addr_type = addr_type
                        break
            if adv_addr_type is not None:
                break
        except TimeoutError:
            break

    # Stop scan.
    sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200C, 2, 0, 0))
    time.sleep(0.05)

    if adv_addr_type is None:
        sock.close()
        print(
            f'{{"success": false, "error": "SwitchBot {mac} did not advertise within 15s"}}'
        )
        return False

    # 2. Direct LE connection to the Bot.
    params = struct.pack(
        "<HHBB6sBHHHHHH",
        0x0010,
        0x0010,
        0x00,
        adv_addr_type,
        mac_rev,
        0x00,
        0x0010,
        0x0010,
        0x0000,
        0x01F4,
        0x0000,
        0x0000,
    )
    sock.send(bytes([0x01, 0x0D, 0x20, len(params)]) + params)

    sock.settimeout(5.0)
    t0 = time.time()
    handle = None
    while time.time() - t0 < 5.0:
        try:
            pkt = sock.recv(1024)
            if not pkt or pkt[0] != 0x04:
                continue
            if pkt[1] == 0x3E and len(pkt) > 4 and pkt[3] == 0x01:
                status = pkt[4]
                conn_handle = struct.unpack("<H", pkt[5:7])[0]
                if status == 0:
                    handle = conn_handle
                    break
        except TimeoutError:
            break

    if handle is None:
        sock.send(bytes([0x01, 0x0E, 0x20, 0x00]))  # LE Create Connection Cancel
        sock.close()
        print(f'{{"success": false, "error": "Connection to {mac} timed out"}}')
        return False

    time.sleep(0.1)

    # 3. Enable notifications on the CCCD (declaration handle 0x0011).
    cccd_pdu = bytes([0x12, CCCD_HANDLE & 0xFF, CCCD_HANDLE >> 8, 0x01, 0x00])
    l2cap_cccd = struct.pack("<HH", len(cccd_pdu), 0x0004) + cccd_pdu
    sock.send(bytes([0x02]) + struct.pack("<HH", handle, len(l2cap_cccd)) + l2cap_cccd)
    time.sleep(0.15)

    # 4. Write the command to the value handle (Write Command + Write Request).
    pdu_cmd = bytes([0x52, VALUE_HANDLE & 0xFF, VALUE_HANDLE >> 8]) + cmd
    l2cap_cmd = struct.pack("<HH", len(pdu_cmd), 0x0004) + pdu_cmd
    sock.send(bytes([0x02]) + struct.pack("<HH", handle, len(l2cap_cmd)) + l2cap_cmd)

    pdu_req = bytes([0x12, VALUE_HANDLE & 0xFF, VALUE_HANDLE >> 8]) + cmd
    l2cap_req = struct.pack("<HH", len(pdu_req), 0x0004) + pdu_req
    sock.send(bytes([0x02]) + struct.pack("<HH", handle, len(l2cap_req)) + l2cap_req)

    time.sleep(0.3)

    # 5. Graceful disconnect.
    sock.send(bytes([0x01, 0x06, 0x04, 0x03]) + struct.pack("<HB", handle, 0x13))
    sock.close()
    print(
        f'{{"success": true, "mac": "{mac}", "action": "{action}", '
        f'"message": "SwitchBot Bot {action.upper()} executed successfully"}}'
    )
    return True


def main():
    parser = argparse.ArgumentParser(description="SwitchBot Bot Controller")
    # Support both `switchbot_ctl <mac> <action>` (positional, used by api.cgi)
    # and `switchbot_ctl --mac <mac> --action <action> [--raw <hex>]`.
    parser.add_argument("pos_mac", nargs="?", help="SwitchBot MAC address")
    parser.add_argument("pos_action", nargs="?", help="press|on|off")
    parser.add_argument("--mac", help="SwitchBot MAC address")
    parser.add_argument("--action", choices=["press", "on", "off"], default=None)
    parser.add_argument("--raw", help="Raw hex payload")
    args = parser.parse_args()

    mac = args.mac or args.pos_mac
    action = args.action or args.pos_action or "press"
    if not mac:
        parser.error("MAC address is required (positional or --mac)")

    raw_payload = bytes.fromhex(args.raw) if args.raw else None
    ok = control_bot(mac, action, raw_payload)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
