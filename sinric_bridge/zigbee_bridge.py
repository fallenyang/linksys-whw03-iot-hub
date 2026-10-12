"""
Zigbee -> Sinric Pro bridge.

Owns the single-client EZSP TCP bridge and translates Zigbee device reports into
Sinric Pro sensor events, and Sinric Pro commands into Zigbee commands.

Why a single owner: the `ezsp_spi_bridge` accepts exactly one TCP EZSP client at
a time, and the Sinric Pro WebSocket is also a single session per appkey. This
module is therefore meant to run INSIDE the same process as the Sinric client
(see sinric_hub.py) rather than as a separate daemon.

Config schema (per device in /etc/sinric_config.json "devices"):
    {
      "name":      "Hallway Motion",
      "type":      "motion",              # sinric device template hint
      "sinric_id": "YOUR_SINRIC_ID",
      "protocol":  "zigbee",
      "ieee":      "aa:bb:cc:dd:ee:ff"    # Zigbee IEEE (optional; matched by
    }                                     #   cluster if omitted)

Supported Zigbee cluster -> Sinric mappings are in ZIGBEE_CLUSTER_MAP.
"""

import asyncio
import logging

log = logging.getLogger("ZigbeeBridge")

# ---------------------------------------------------------------------------
# Zigbee cluster -> Sinric Pro action mapping.
#
# Each entry: cluster_id -> (sinric_action, value_builder(decoded_value))
# The value_builder returns the exact Sinric `value` object.
# ---------------------------------------------------------------------------
ZIGBEE_CLUSTER_MAP = {
    # On/Off (relays, bulbs, plugs)
    0x0006: ("setPowerState", lambda v: {"state": "On" if v else "Off"}),
    # Level Control (dimmers)
    0x0008: ("setPowerLevel", lambda v: {"powerLevel": int(v)}),
    # Temperature Measurement (attribute value is 0.01 degC)
    0x0402: ("currentTemperature", lambda v: {"temperature": round(v / 100.0, 2)}),
    # Relative Humidity (0.01 %)
    0x0405: ("currentHumidity", lambda v: {"humidity": round(v / 100.0, 2)}),
    # Occupancy Sensing (PIR)
    0x0406: ("motion", lambda v: {"state": "detected" if v else "notDetected"}),
    # IAS Zone (door/window contact): bit0 = alarm1 (open)
    0x0500: ("setContactState", lambda v: {"state": "open" if v else "closed"}),
    # IAS Zone motion variant returns same cluster; caller decides by device type
    # Electrical Measurement -> power usage (watts)
    0x0B04: ("powerUsage", lambda v: {"power": float(v)}),
}

# Sinric device "type" -> which cluster carries its primary state. Used to pick
# the right action when a device reports several clusters.
SINRIC_TYPE_CLUSTER = {
    "switch": 0x0006,
    "light": 0x0006,
    "dimmable": 0x0008,
    "motion": 0x0406,
    "contact": 0x0500,
    "temperature": 0x0402,
    "humidity": 0x0405,
    "power": 0x0B04,
    # A Zigbee button surfaces as a Sinric doorbell press (handled specially).
    "button": 0x0012,
}


class ZigbeeBridge:
    """Owns the EZSP connection and maps Zigbee <-> Sinric.

    `send_sinric_event(device_id, action, value)` is injected by the caller so
    this module does not need to know how the WebSocket is managed.
    """

    def __init__(self, devices, send_sinric_event, port="socket://127.0.0.1:8888",
                 channel=15):
        self.port = port
        self.channel = channel
        self.send_sinric_event = send_sinric_event
        self.running = True
        self.ezsp = None

        # Zigbee devices declared in config (protocol == "zigbee").
        self.zigbee_devices = [d for d in devices if d.get("protocol") == "zigbee"]
        # ieee(hex-lower) -> config entry
        self._by_ieee = {}
        for d in self.zigbee_devices:
            ieee = (d.get("ieee") or "").replace(":", "").lower()
            if ieee:
                self._by_ieee[ieee] = d
        # nwk -> config entry (resolved on join / first message)
        self._by_nwk = {}
        # de-dupe sensor spam: (ieee, action) -> last value
        self._last_state = {}

    # -- EZSP lifecycle -----------------------------------------------------

    async def run(self):
        """Connect, resume/form the network, and process callbacks forever."""
        from bellows import types
        from bellows.ezsp import EZSP

        self.ezsp = EZSP(
            {
                "path": self.port,
                "flow_control": None,
                "baudrate": 115200,
                "ezsp_version": 8,
            }
        )
        log.info(f"[Zigbee] connecting to EZSP bridge on {self.port} ...")
        await asyncio.wait_for(self.ezsp.connect(), timeout=20.0)
        log.info(f"[Zigbee] connected (EZSP v{self.ezsp.ezsp_version})")
        self.ezsp.add_callback(self._on_ezsp_callback)

        (state,) = await self.ezsp.networkState()
        if state != types.EmberNetworkStatus.JOINED_NETWORK:
            # Resume the NVRAM-stored network (same as the standalone
            # coordinator): networkInit restores the stored NWK key, TC link
            # key, PAN id and rejoins the stack.
            log.info("[Zigbee] no active network; attempting NVRAM resume ...")
            try:
                await self.ezsp.networkInit(
                    networkInitBitmask=types.EmberNetworkInitBitmask.NETWORK_INIT_NO_OPTIONS
                )
                await asyncio.sleep(2.0)
                (state,) = await self.ezsp.networkState()
            except (TimeoutError, OSError, RuntimeError) as e:
                log.debug(f"[Zigbee] networkInit failed: {e}")

        if state != types.EmberNetworkStatus.JOINED_NETWORK:
            log.info("[Zigbee] no stored network; skipping Zigbee bridging "
                     "(pair a device first)")
            return
        log.info("[Zigbee] network is up; bridging Zigbee devices to Sinric")

        # Keep the coordinator's permit window / policies fresh (matching the
        # standalone coordinator's behaviour) without blocking the event loop.
        asyncio.create_task(self._renew_loop())

    async def _renew_loop(self):
        from bellows import types
        while self.running:
            try:
                wildcard = types.EmberEUI64([0xFF] * 8)
                await self.ezsp.addTransientLinkKey(
                    partner=wildcard, transientKey=types.EmberKeyData(b"ZigBeeAlliance09")
                )
                policy = (types.EzspDecisionBitmask.ALLOW_JOINS
                          | types.EzspDecisionBitmask.ALLOW_UNSECURED_REJOINS)
                await self.ezsp.setPolicy(types.EzspPolicyId.TRUST_CENTER_POLICY, policy)
            except (TimeoutError, OSError, RuntimeError) as e:
                log.debug(f"[Zigbee] renew failed: {e}")
            await asyncio.sleep(60)

    def stop(self):
        self.running = False

    # -- Zigbee -> Sinric ---------------------------------------------------

    def _resolve_device(self, nwk, eui64):
        """Find the config entry for a reporting node by IEEE, then NWK."""
        if eui64 is not None:
            key = str(eui64).replace(":", "").lower()
            dev = self._by_ieee.get(key)
            if dev:
                self._by_nwk[nwk] = dev
                return dev
        return self._by_nwk.get(nwk)

    def _on_ezsp_callback(self, frame_name, *args):
        if frame_name != "incomingMessageHandler":
            return
        unpacked = args[0] if (len(args) == 1 and isinstance(args[0], (list, tuple))) else args
        try:
            (_mtype, aps_frame, lqi, rssi, sender, _bidx, _aidx, message, *_rest) = unpacked
            cluster = aps_frame.clusterId
            endpoint = aps_frame.destEndpoint
            zcl_cmd = message[2] if len(message) >= 3 else None
        except (KeyError, ValueError, IndexError, TypeError, AttributeError) as e:
            log.debug(f"[Zigbee] unparsable incoming message: {e}")
            return

        # Dispatch asynchronously; callbacks must not block.
        asyncio.create_task(
            self._handle_report(sender, cluster, endpoint, message, zcl_cmd, lqi, rssi)
        )

    async def _handle_report(self, nwk, cluster, endpoint, message, zcl_cmd, lqi, rssi):
        dev = self._resolve_device(nwk, None)
        # Without a device mapping we can still log the raw report for discovery.
        if not dev:
            log.info(f"[Zigbee] report from unconfigured 0x{nwk:04x} "
                     f"cluster=0x{cluster:04X} ep={endpoint} payload={message.hex()}")
            return

        mapping = ZIGBEE_CLUSTER_MAP.get(cluster)
        if not mapping:
            log.debug(f"[Zigbee] no Sinric mapping for cluster 0x{cluster:04X}")
            return

        action, value_fn = mapping
        decoded = self._decode(cluster, message, zcl_cmd)
        if decoded is None:
            return

        # De-dupe: only forward on state change (Sinric rate-limits sensor events).
        key = (dev.get("ieee", str(nwk)), action)
        if self._last_state.get(key) == decoded:
            return
        self._last_state[key] = decoded

        value = value_fn(decoded)
        log.info(f"[Zigbee] {dev.get('name', nwk)} -> Sinric {action} {value} "
                 f"(rssi={rssi} lqi={lqi})")
        await self.send_sinric_event(dev["sinric_id"], action, value)

    @staticmethod
    def _decode(cluster, message, zcl_cmd):
        """Best-effort decode of a ZCL report/command into a simple value."""
        # On/Off command (button click or relay report)
        if cluster == 0x0006 and zcl_cmd is not None:
            # 0x00 Off, 0x01 On, 0x02 Toggle
            return {0x00: False, 0x01: True, 0x02: True}.get(zcl_cmd)
        # Multistate Input (Third Reality button: 1=single,2=double,3=long)
        if cluster == 0x0012 and message:
            return message[-1] if len(message) >= 5 else None
        # Attribute report: [frame_ctrl, seq, cmd=0x0A, attrid(2), type, value...]
        if len(message) >= 6 and message[2] == 0x0A:
            attrid = (message[3] | (message[4] << 8))
            dtype = message[5]
            raw = message[6:]
            if dtype in (0x20,):  # uint8
                val = raw[0] if raw else None
            elif dtype in (0x21, 0x22):  # uint16 / uint24-ish
                val = int.from_bytes(raw[:2], "little") if len(raw) >= 2 else None
            elif dtype in (0x29,):  # int16
                val = int.from_bytes(raw[:2], "little", signed=True) if len(raw) >= 2 else None
            elif dtype in (0x18, 0x10):  # bitmap8 / bool
                val = bool(raw[0]) if raw else None
            else:
                val = int.from_bytes(raw[:2], "little") if len(raw) >= 2 else None
            # Boolean attributes: coerce truthiness for motion/contact/onoff
            if attrid in (0x0000, 0x0055) or cluster in (0x0406, 0x0500, 0x0006):
                return bool(val)
            return val
        return None

    # -- Sinric -> Zigbee ---------------------------------------------------

    async def send_command(self, device_id, action, value):
        """Relay a Sinric command to the matching Zigbee device."""
        if not self.ezsp:
            return False
        entry = next((d for d in self.zigbee_devices
                      if d.get("sinric_id") == device_id), None)
        if not entry:
            return False
        # Command translation is intentionally minimal; extend per device type.
        # (Zigbee actuation requires the target's NWK + endpoint, resolved from
        # the address table once the device is joined.)
        log.info(f"[Zigbee] Sinric command {action} {value} for {entry.get('name')} "
                 f"(translation TODO for this device type)")
        return False
