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
import hashlib
import logging
import time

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
            # Resume the NVRAM-stored network first (cheap; preserves any
            # previously joined devices).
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
            # This EM3581 firmware does not persist formNetwork() to NVRAM, so
            # resume fails after a reboot. Form a fresh network and STAY
            # CONNECTED: as long as this daemon runs, the network (and any
            # joined devices) stay up, so persistence is not required.
            log.info("[Zigbee] no stored network; forming a new network ...")
            if not await self._form_network():
                log.warning("[Zigbee] could not form a network; Zigbee bridging disabled")
                return
        log.info("[Zigbee] network is up; bridging Zigbee devices to Sinric")

        # Keep the permit window / policies / transient key fresh so a device
        # can be paired at any time (no separate permit step needed).
        asyncio.create_task(self._renew_loop())

    async def _form_network(self):
        """Form a fresh coordinator network (used when NVRAM resume fails)."""
        from bellows import types

        # Table / stack / power configuration.
        for cfg_id, val in (
            (types.EzspConfigId.CONFIG_STACK_PROFILE, 2),
            (types.EzspConfigId.CONFIG_SECURITY_LEVEL, 5),
            (types.EzspConfigId.CONFIG_ADDRESS_TABLE_SIZE, 16),
            (types.EzspConfigId.CONFIG_TRUST_CENTER_ADDRESS_CACHE_SIZE, 16),
            (types.EzspConfigId.CONFIG_KEY_TABLE_SIZE, 12),
            (types.EzspConfigId.CONFIG_MAX_END_DEVICE_CHILDREN, 32),
            (types.EzspConfigId.CONFIG_INDIRECT_TRANSMISSION_TIMEOUT, 7680),
            (types.EzspConfigId.CONFIG_END_DEVICE_POLL_TIMEOUT, 60),
            (types.EzspConfigId.CONFIG_TX_POWER_MODE, 1),
            (types.EzspConfigId.CONFIG_PACKET_BUFFER_COUNT, 0xFF),
        ):
            try:
                await self.ezsp.setConfigurationValue(cfg_id, val)
            except (TimeoutError, OSError, RuntimeError) as e:
                log.debug(f"[Zigbee] config {cfg_id} not applied: {e}")

        (coordinator_eui,) = await self.ezsp.getEui64()
        # Use a STABLE network key derived from the coordinator EUI64. This NCP
        # does not persist formNetwork() to NVRAM, so without a deterministic
        # key every restart would generate a new one and orphan joined devices
        # (they then attempt a secured rejoin with the old key, which shows up
        # as NWK_DECRYPTION_FAILURE with JOIN_INDICATION stuck at 0).
        net_key = hashlib.sha256(
            b"whw03-iot-hub:" + bytes(coordinator_eui)
        ).digest()[:16]
        sec = types.EmberInitialSecurityState()
        sec.bitmask = (
            types.EmberInitialSecurityBitmask.HAVE_PRECONFIGURED_KEY
            | types.EmberInitialSecurityBitmask.HAVE_NETWORK_KEY
            | types.EmberInitialSecurityBitmask.TRUST_CENTER_GLOBAL_LINK_KEY
            | types.EmberInitialSecurityBitmask.REQUIRE_ENCRYPTED_KEY
            | types.EmberInitialSecurityBitmask.HAVE_TRUST_CENTER_EUI64
        )
        sec.preconfiguredKey = types.EmberKeyData(b"ZigBeeAlliance09")
        sec.networkKey = types.EmberKeyData(net_key)
        sec.networkKeySequenceNumber = 0
        sec.preconfiguredTrustCenterEui64 = coordinator_eui
        try:
            await self.ezsp.setInitialSecurityState(sec)
        except (TimeoutError, OSError, RuntimeError) as e:
            log.warning(f"[Zigbee] setInitialSecurityState failed: {e}")

        params = types.EmberNetworkParameters()
        params.extendedPanId = types.ExtendedPanId(
            [0xAA, 0xBB, 0xCC, 0xDD, 0x11, 0x22, 0x33, 0x44]
        )
        params.panId = types.EmberPanId(0x1A2B)
        params.radioTxPower = 8
        params.radioChannel = self.channel
        params.joinMethod = types.EmberJoinMethod.USE_MAC_ASSOCIATION
        params.nwkManagerId = types.EmberNodeId(0x0000)
        params.nwkUpdateId = 0
        params.channels = types.Channels(0x07FFF800)
        try:
            await self.ezsp._command("formNetwork", parameters=params)
        except (TimeoutError, OSError, RuntimeError) as e:
            log.warning(f"[Zigbee] formNetwork failed: {e}")
            return False
        await asyncio.sleep(2.0)
        (state,) = await self.ezsp.networkState()
        if state != types.EmberNetworkStatus.JOINED_NETWORK:
            log.warning(f"[Zigbee] network did not come up: {state}")
            return False
        log.info(f"[Zigbee] formed network on channel {self.channel}")
        return True

    async def _renew_loop(self):
        """Keep the join window, TC policies and transient key fresh.

        Renewing every 60 s means a device can be paired at any time without a
        separate 'open permit join' step, and matches bellows' pre_permit()
        semantics (policies are volatile and reset by formNetwork).
        """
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
                await self.ezsp.setPolicy(
                    types.EzspPolicyId.TC_KEY_REQUEST_POLICY,
                    types.EzspDecisionId.ALLOW_TC_KEY_REQUESTS_AND_SEND_CURRENT_KEY,
                )
                await self.ezsp.permitJoining(254)

                # Surface join activity so a pairing attempt is visible.
                try:
                    (vals,) = await self.ezsp.readCounters()
                    interesting = {
                        "JOIN_INDICATION": vals[16],
                        "CHILD_REMOVED": vals[17],
                        "NWK_DECRYPTION_FAILURE": vals[25],
                    }
                    if any(interesting.values()):
                        log.info(f"[Zigbee] counters: {interesting}")
                except (TimeoutError, OSError, RuntimeError, IndexError):
                    pass

                # Enumerate the child table so a registered device is visible
                # (and so a mapped device can be resolved by NWK address).
                try:
                    from bellows import types as _t
                    for i in range(32):
                        (status, child) = await self.ezsp.getChildData(index=i)
                        if status == _t.EmberStatus.SUCCESS:
                            nwk = int(child.id)
                            eui = child.eui64
                            log.info(f"[Zigbee] child[{i}]: nwk=0x{nwk:04x} "
                                     f"eui={eui} type={child.type.name}")
                            key = str(eui).replace(":", "").lower()
                            dev = self._by_ieee.get(key)
                            if dev:
                                self._by_nwk[nwk] = dev
                                log.info(f"[Zigbee] child mapped to '{dev.get('name')}'")
                        elif status == _t.EmberStatus.NOT_JOINED:
                            break
                except (TimeoutError, OSError, RuntimeError, IndexError,
                        KeyError, AttributeError, TypeError):
                    pass
            except (TimeoutError, OSError, RuntimeError) as e:
                log.warning(f"[Zigbee] renew failed: {e}")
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
        if frame_name == "trustCenterJoinHandler":
            unpacked = args[0] if (len(args) == 1 and isinstance(args[0], (list, tuple))) else args
            log.info(f"[Zigbee] DEVICE JOIN: trustCenterJoinHandler -> {unpacked}")
            try:
                nwk, eui64, _upd, _decision, *_ = unpacked
                key = str(eui64).replace(":", "").lower()
                dev = self._by_ieee.get(key)
                if dev:
                    self._by_nwk[int(nwk)] = dev
                    log.info(f"[Zigbee] mapped joined device 0x{int(nwk):04x} to "
                             f"'{dev.get('name')}'")
            except (KeyError, ValueError, IndexError, TypeError):
                pass
            return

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

        # Zigbee buttons (e.g. Third Reality 3RSB22BZ) send either an On/Off
        # command (0x0006) or a Multistate Input report (0x0012) per click.
        # Sinric has no "button" template; a click maps to a Doorbell press.
        if dev.get("type") == "button" and cluster in (0x0006, 0x0012):
            # A single physical click can produce several ZCL frames; debounce
            # so one click == one Sinric event.
            key = ("btn", dev.get("ieee", str(nwk)))
            now = time.monotonic()
            if now - self._last_state.get(key, 0.0) < 2.0:
                return
            self._last_state[key] = now
            log.info(f"[Zigbee] {dev.get('name', nwk)} button press -> Sinric DoorbellPress")
            await self.send_sinric_event(
                dev["sinric_id"], "DoorbellPress", {"state": "pressed"}
            )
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
