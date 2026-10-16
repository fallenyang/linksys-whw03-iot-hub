#!/usr/bin/env python3
"""
Modular Bluetooth Low Energy (BLE) Actuator Driver for Linksys Velop WHW03.

Direct HCI-socket driver for Qualcomm CSR8811 Bluetooth radio on OpenWrt.
Expands on switchbot_ctl to support:
  - SwitchBot (Bot, Curtain, Plug)
  - BLE Smart Bulbs (Triones / Magic Home / ELK-BLEDOM 9-byte GATT protocol)
  - Govee BLE Bulbs / Strips (20-byte GATT protocol with XOR checksum)
  - Tuya BLE Smart Plugs / Switches (DP1 power frames)
  - Generic GATT writes (arbitrary handle and hex payload)

Maintains full backward-compatible CLI arguments with switchbot_ctl.py:
  ble_ctl <mac> <action>
  ble_ctl --mac <mac> --action <action> [--profile <profile>] [--raw <hex>]
"""

import argparse
import glob
import json
import os
import socket
import struct
import sys
import time

# SwitchBot GATT defaults
SWITCHBOT_VALUE_HANDLE = 0x0013
SWITCHBOT_CCCD_HANDLE = 0x0011

# Triones / ELK-BLEDOM defaults (FFF0 service, FFF3 characteristic)
TRIONES_VALUE_HANDLE = 0x000B

# Govee defaults (00010203... characteristic)
GOVEE_VALUE_HANDLE = 0x0015

# Tuya BLE defaults
TUYA_VALUE_HANDLE = 0x0002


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


def build_switchbot_payload(action: str, raw_payload: bytes | None = None) -> bytes:
    if raw_payload:
        return raw_payload

    action = action.lower()
    commands = {
        "press": bytes([0x57, 0x01, 0x00]),
        "on": bytes([0x57, 0x01, 0x01]),
        "off": bytes([0x57, 0x01, 0x02]),
        "down": bytes([0x57, 0x01, 0x03]),
        "up": bytes([0x57, 0x01, 0x04]),
        "open": bytes([0x57, 0x0F, 0x45, 0x01, 0x05, 0xFF, 0x00]),
        "close": bytes([0x57, 0x0F, 0x45, 0x01, 0x05, 0xFF, 0x64]),
        "pause": bytes([0x57, 0x0F, 0x45, 0x01, 0x00, 0xFF]),
        "plug_on": bytes([0x57, 0x0F, 0x50, 0x01, 0x01, 0x80]),
        "plug_off": bytes([0x57, 0x0F, 0x50, 0x01, 0x01, 0x00]),
    }
    return commands.get(action, commands["press"])


def build_triones_payload(
    action: str,
    brightness: int | None = None,
    rgb: tuple[int, int, int] | None = None,
    raw_payload: bytes | None = None,
) -> bytes:
    """Build 9-byte packet for Triones / Magic Home / ELK-BLEDOM."""
    if raw_payload:
        return raw_payload

    action = action.lower()
    if action in ("on", "true", "1"):
        return bytes([0x7E, 0x00, 0x04, 0xF0, 0x00, 0x01, 0xFF, 0x00, 0xEF])
    elif action in ("off", "false", "0"):
        return bytes([0x7E, 0x00, 0x04, 0x00, 0x00, 0x00, 0xFF, 0x00, 0xEF])
    elif action == "rgb" or rgb is not None:
        r, g, b = rgb if rgb else (255, 255, 255)
        return bytes([0x7E, 0x07, 0x05, 0x03, r & 0xFF, g & 0xFF, b & 0xFF, 0x00, 0xEF])
    elif action == "white":
        w_val = max(
            0, min(255, round((brightness if brightness is not None else 100) * 2.55))
        )
        return bytes([0x7E, 0x00, 0x05, 0x03, 0x00, 0x00, 0x00, w_val, 0xEF])
    elif action == "brightness" or brightness is not None:
        b_val = max(1, min(100, brightness if brightness is not None else 100))
        return bytes([0x7E, 0x04, 0x01, b_val, 0x00, 0x01, 0xFF, 0x00, 0xEF])

    return bytes([0x7E, 0x00, 0x04, 0xF0, 0x00, 0x01, 0xFF, 0x00, 0xEF])


def build_govee_payload(
    action: str,
    brightness: int | None = None,
    rgb: tuple[int, int, int] | None = None,
    raw_payload: bytes | None = None,
) -> bytes:
    """Build 20-byte packet with XOR checksum for Govee BLE."""
    if raw_payload:
        if len(raw_payload) == 20:
            return raw_payload
        buf = bytearray(raw_payload.ljust(20, b"\x00"))
        xor_sum = 0
        for b in buf[:19]:
            xor_sum ^= b
        buf[19] = xor_sum
        return bytes(buf)

    action = action.lower()
    frame = bytearray(20)
    if action in ("on", "true", "1"):
        frame[0] = 0x33
        frame[1] = 0x01
        frame[2] = 0x01
    elif action in ("off", "false", "0"):
        frame[0] = 0x33
        frame[1] = 0x01
        frame[2] = 0x00
    elif action == "brightness" or brightness is not None:
        b_val = max(0, min(100, brightness if brightness is not None else 100))
        frame[0] = 0x33
        frame[1] = 0x04
        frame[2] = round(b_val * 2.55)
    elif action == "rgb" or rgb is not None:
        r, g, b = rgb if rgb else (255, 255, 255)
        frame[0] = 0x33
        frame[1] = 0x05
        frame[2] = 0x02
        frame[3] = r & 0xFF
        frame[4] = g & 0xFF
        frame[5] = b & 0xFF
    else:
        frame[0] = 0x33
        frame[1] = 0x01
        frame[2] = 0x01

    xor_sum = 0
    for b in frame[:19]:
        xor_sum ^= b
    frame[19] = xor_sum
    return bytes(frame)


def build_tuya_payload(action: str, raw_payload: bytes | None = None) -> bytes:
    """Build DP1 boolean frame for Tuya BLE Plug."""
    if raw_payload:
        return raw_payload

    action = action.lower()
    val = 0x01 if action in ("on", "true", "1", "press") else 0x00
    # Header 55 AA, version 00, cmd 06 (DP write), len 00 05, DP 01, Type 01 (bool), Len 00 01, Value
    frame = bytearray([0x55, 0xAA, 0x00, 0x06, 0x00, 0x05, 0x01, 0x01, 0x00, 0x01, val])
    chk = sum(frame) & 0xFF
    frame.append(chk)
    return bytes(frame)


def parse_rgb_string(val: str) -> tuple[int, int, int] | None:
    val = val.strip().lstrip("#")
    if "," in val:
        parts = [int(p.strip()) for p in val.split(",")]
        if len(parts) == 3:
            return (parts[0], parts[1], parts[2])
    elif len(val) == 6:
        try:
            return (int(val[0:2], 16), int(val[2:4], 16), int(val[4:6], 16))
        except ValueError:
            pass
    return None


def execute_ble_command(
    mac: str,
    payload: bytes,
    value_handle: int,
    cccd_handle: int | None = None,
    timeout_scan: float = 15.0,
    timeout_conn: float = 5.0,
) -> tuple[bool, str]:
    """Execute GATT write to target peripheral over raw HCI socket."""
    mac = mac.strip().upper()
    try:
        mac_rev = bytes([int(x, 16) for x in reversed(mac.split(":"))])
        if len(mac_rev) != 6:
            return False, f"Invalid MAC address: {mac}"
    except (ValueError, TypeError) as e:
        return False, f"Invalid MAC format {mac}: {e}"

    dev_id = hci_index()
    print(
        f"[ble_ctl] using hci{dev_id} for {mac} (handle=0x{value_handle:04X})",
        file=sys.stderr,
    )

    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    try:
        sock.bind((dev_id,))
    except OSError as e:
        return False, f"Failed to bind to hci{dev_id}: {e}"

    fb = struct.pack("<IIIHxx", 0xFFFFFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
    sock.setsockopt(0, 2, fb)

    # 1. Active LE scan to synchronize with advertisement window & discover address type
    scan_param = struct.pack("<BHHBB", 0x01, 0x0010, 0x0010, 0x00, 0x00)
    sock.send(bytes([0x01]) + struct.pack("<HB", 0x200B, len(scan_param)) + scan_param)
    time.sleep(0.05)
    sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200C, 2, 1, 0))

    adv_addr_type = None
    sock.settimeout(timeout_scan)
    t0 = time.time()
    while time.time() - t0 < timeout_scan:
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

    # Stop scan
    sock.send(bytes([0x01]) + struct.pack("<HBBB", 0x200C, 2, 0, 0))
    time.sleep(0.05)

    if adv_addr_type is None:
        sock.close()
        return False, f"Device {mac} did not advertise within {timeout_scan:.0f}s"

    # 2. Direct LE connection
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

    sock.settimeout(timeout_conn)
    t0 = time.time()
    handle = None
    while time.time() - t0 < timeout_conn:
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
        return False, f"Connection to {mac} timed out ({timeout_conn:.0f}s)"

    time.sleep(0.1)

    # 3. Optional CCCD enable (required for SwitchBot notifications)
    if cccd_handle:
        cccd_pdu = bytes([0x12, cccd_handle & 0xFF, cccd_handle >> 8, 0x01, 0x00])
        l2cap_cccd = struct.pack("<HH", len(cccd_pdu), 0x0004) + cccd_pdu
        sock.send(
            bytes([0x02]) + struct.pack("<HH", handle, len(l2cap_cccd)) + l2cap_cccd
        )
        time.sleep(0.15)

    # 4. Write command (0x52 Write Command no response + 0x12 Write Request)
    pdu_cmd = bytes([0x52, value_handle & 0xFF, value_handle >> 8]) + payload
    l2cap_cmd = struct.pack("<HH", len(pdu_cmd), 0x0004) + pdu_cmd
    sock.send(bytes([0x02]) + struct.pack("<HH", handle, len(l2cap_cmd)) + l2cap_cmd)

    pdu_req = bytes([0x12, value_handle & 0xFF, value_handle >> 8]) + payload
    l2cap_req = struct.pack("<HH", len(pdu_req), 0x0004) + pdu_req
    sock.send(bytes([0x02]) + struct.pack("<HH", handle, len(l2cap_req)) + l2cap_req)

    time.sleep(0.3)

    # 5. Graceful disconnect
    sock.send(bytes([0x01, 0x06, 0x04, 0x03]) + struct.pack("<HB", handle, 0x13))
    sock.close()
    return (
        True,
        f"Command dispatched to {mac} (handle=0x{value_handle:04X}, bytes={payload.hex()})",
    )


def main():
    parser = argparse.ArgumentParser(description="Modular BLE Actuator Driver")
    # Positional arguments for backward compatibility with switchbot_ctl <mac> <action>
    parser.add_argument("pos_mac", nargs="?", help="Peripheral MAC address")
    parser.add_argument("pos_action", nargs="?", help="Action or raw hex payload")

    # Named arguments
    parser.add_argument("--mac", help="Target BLE MAC address")
    parser.add_argument(
        "--action", help="Action (press, on, off, rgb, brightness, white, open, close)"
    )
    parser.add_argument(
        "--profile",
        choices=[
            "auto",
            "switchbot",
            "bulb_triones",
            "bulb_govee",
            "tuya_ble",
            "generic",
        ],
        default="auto",
        help="Device communication profile",
    )
    parser.add_argument(
        "--handle", help="GATT characteristic value handle (hex or int, e.g. 0x0013)"
    )
    parser.add_argument(
        "--raw", "--payload", dest="raw_payload", help="Raw hex payload"
    )
    parser.add_argument("--brightness", type=int, help="Brightness level (0-100)")
    parser.add_argument(
        "--rgb", help="RGB hex or comma-separated: '#FF0000' or '255,0,0'"
    )
    parser.add_argument(
        "--scan-timeout", type=float, default=15.0, help="Scan timeout in seconds"
    )
    parser.add_argument(
        "--conn-timeout", type=float, default=5.0, help="Connect timeout in seconds"
    )

    args = parser.parse_args()

    mac = args.mac or args.pos_mac
    action = args.action or args.pos_action or "press"

    if not mac:
        print(json.dumps({"success": False, "error": "MAC address is required"}))
        sys.exit(1)

    raw_bytes = None
    # If action itself is an even-length hex string (e.g. '570100'), treat as raw payload
    if args.raw_payload:
        try:
            raw_bytes = bytes.fromhex(args.raw_payload)
        except ValueError:
            print(
                json.dumps(
                    {
                        "success": False,
                        "error": f"Invalid hex in --raw: {args.raw_payload}",
                    }
                )
            )
            sys.exit(1)
    elif len(action) >= 4 and len(action) % 2 == 0:
        try:
            raw_bytes = bytes.fromhex(action)
        except ValueError:
            pass

    # Profile resolution
    profile = args.profile
    if profile == "auto":
        # If raw hex starting with 7E, bulb_triones; 33, bulb_govee; 55aa, tuya; default switchbot
        if raw_bytes and raw_bytes.startswith(b"\x7e"):
            profile = "bulb_triones"
        elif raw_bytes and raw_bytes.startswith(b"\x33"):
            profile = "bulb_govee"
        elif raw_bytes and raw_bytes.startswith(b"\x55\xaa"):
            profile = "tuya_ble"
        else:
            profile = "switchbot"

    rgb_tuple = parse_rgb_string(args.rgb) if args.rgb else None

    # Handle resolution
    val_handle = None
    cccd_handle = None

    if args.handle:
        val_handle = int(args.handle, 16 if args.handle.startswith("0x") else 10)

    if profile == "switchbot":
        payload = build_switchbot_payload(action, raw_bytes)
        val_handle = val_handle or SWITCHBOT_VALUE_HANDLE
        cccd_handle = SWITCHBOT_CCCD_HANDLE
    elif profile == "bulb_triones":
        payload = build_triones_payload(action, args.brightness, rgb_tuple, raw_bytes)
        val_handle = val_handle or TRIONES_VALUE_HANDLE
    elif profile == "bulb_govee":
        payload = build_govee_payload(action, args.brightness, rgb_tuple, raw_bytes)
        val_handle = val_handle or GOVEE_VALUE_HANDLE
    elif profile == "tuya_ble":
        payload = build_tuya_payload(action, raw_bytes)
        val_handle = val_handle or TUYA_VALUE_HANDLE
    elif profile == "generic":
        if not raw_bytes:
            print(
                json.dumps(
                    {
                        "success": False,
                        "error": "Generic profile requires --raw/--payload hex",
                    }
                )
            )
            sys.exit(1)
        if val_handle is None:
            print(
                json.dumps(
                    {"success": False, "error": "Generic profile requires --handle"}
                )
            )
            sys.exit(1)
        payload = raw_bytes
    else:
        payload = build_switchbot_payload(action, raw_bytes)
        val_handle = val_handle or SWITCHBOT_VALUE_HANDLE

    ok, msg = execute_ble_command(
        mac=mac,
        payload=payload,
        value_handle=val_handle,
        cccd_handle=cccd_handle,
        timeout_scan=args.scan_timeout,
        timeout_conn=args.conn_timeout,
    )

    result = {
        "success": ok,
        "mac": mac.upper(),
        "profile": profile,
        "action": action,
        "handle": f"0x{val_handle:04X}",
        "payload": payload.hex(),
        "message": msg if ok else f"Command failed: {msg}",
    }
    if not ok:
        result["error"] = msg

    print(json.dumps(result))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
