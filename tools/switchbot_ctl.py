#!/usr/bin/env python3
"""
SwitchBot Bot Controller for Linksys Velop WHW03
Direct HCI socket controller utilizing onboard Qualcomm CSR8811 Bluetooth radio.
Supports Press, Turn ON, and Turn OFF.
"""

import sys
import os
import socket
import struct
import argparse
import time

COMMANDS = {
    "press": bytes([0x57, 0x01, 0x00]),
    "on": bytes([0x57, 0x01, 0x01]),
    "off": bytes([0x57, 0x01, 0x02]),
}

def control_bot(mac: str, action: str = "press", raw_payload: bytes = None) -> bool:
    cmd = raw_payload if raw_payload else COMMANDS.get(action, COMMANDS["press"])
    mac = mac.strip().upper()
    mac_rev = bytes([int(x, 16) for x in reversed(mac.split(':'))])

    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    try:
        sock.bind((0,))
    except Exception as e:
        print(f'{{"success": false, "error": "Failed to bind to hci0: {e}"}}')
        return False

    fb = struct.pack('<IIIHxx', 0xffffffff, 0xffffffff, 0xffffffff, 0)
    sock.setsockopt(0, 2, fb)

    # 1. Listen for target device's advertisement
    scan_param = struct.pack('<BHHBB', 0x01, 0x0012, 0x0012, 0x00, 0x00)
    sock.send(bytes([0x01]) + struct.pack('<HB', 0x200b, len(scan_param)) + scan_param)
    time.sleep(0.02)
    sock.send(bytes([0x01]) + struct.pack('<HBBB', 0x200c, 2, 1, 0))

    adv_addr_type = None
    sock.settimeout(12.0)
    t0 = time.time()
    while time.time() - t0 < 12.0:
        try:
            pkt = sock.recv(1024)
            if not pkt or pkt[0] != 0x04: continue
            if pkt[1] == 0x3e and len(pkt) > 4 and pkt[3] == 0x02:
                num = pkt[4]
                idx = 5
                for _ in range(num):
                    if idx + 8 > len(pkt): break
                    addr_type = pkt[idx+1]
                    addr_bytes = pkt[idx+2:idx+8]
                    seen_mac = ':'.join('%02X' % b for b in reversed(addr_bytes))
                    idx += 8
                    dlen = pkt[idx]
                    idx += 1 + dlen + 1
                    if seen_mac == mac:
                        adv_addr_type = addr_type
                        break
            if adv_addr_type is not None:
                break
        except socket.timeout:
            break

    # Stop scan
    sock.send(bytes([0x01]) + struct.pack('<HBBB', 0x200c, 2, 0, 0))
    time.sleep(0.02)

    if adv_addr_type is None:
        sock.close()
        print(f'{{"success": false, "error": "SwitchBot {mac} did not advertise within 12s"}}')
        return False

    # 2. Connect directly to Bot
    params = struct.pack('<HHBB6sBHHHHHH',
        0x0012, 0x0012, 0x00, adv_addr_type, mac_rev, 0x00,
        0x0018, 0x0028, 0x0000, 0x00c8, 0x0000, 0x0000
    )
    sock.send(bytes([0x01, 0x0d, 0x20, len(params)]) + params)

    sock.settimeout(4.0)
    t0 = time.time()
    connected_handle = None
    while time.time() - t0 < 4.0:
        try:
            pkt = sock.recv(1024)
            if not pkt or pkt[0] != 0x04: continue
            if pkt[1] == 0x3e and len(pkt) > 4 and pkt[3] == 0x01:
                status = pkt[4]
                handle = struct.unpack('<H', pkt[5:7])[0]
                if status == 0:
                    connected_handle = handle
                    break
        except socket.timeout:
            break

    if connected_handle is not None:
        # 3. Deliver ATT Write Command to handle 0x0016
        att_pdu = bytes([0x52, 0x16, 0x00]) + cmd
        l2cap_pkt = struct.pack('<HH', len(att_pdu), 0x0004) + att_pdu
        acl_pkt = bytes([0x02]) + struct.pack('<HH', connected_handle | (0x00 << 12), len(l2cap_pkt)) + l2cap_pkt
        sock.send(acl_pkt)
        time.sleep(2.0)

        # 4. Graceful disconnect
        sock.send(bytes([0x01, 0x06, 0x04, 0x03]) + struct.pack('<HB', connected_handle, 0x13))
        sock.close()
        print(f'{{"success": true, "mac": "{mac}", "action": "{action}", "message": "SwitchBot Bot {action.upper()} executed successfully"}}')
        return True
    else:
        sock.send(bytes([0x01, 0x0e, 0x20, 0x00]))
        sock.close()
        print(f'{{"success": false, "error": "Connection to {mac} timed out"}}')
        return False

def main():
    parser = argparse.ArgumentParser(description="SwitchBot Bot Controller")
    parser.add_argument("--mac", required=True, help="SwitchBot MAC address")
    parser.add_argument("--action", choices=["press", "on", "off"], default="press")
    parser.add_argument("--raw", help="Raw hex payload")
    args = parser.parse_args()

    raw_payload = bytes.fromhex(args.raw) if args.raw else None
    ok = control_bot(args.mac, args.action, raw_payload)
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
