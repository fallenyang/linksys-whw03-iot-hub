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

try:
    from bellows.exception import ControllerError, EzspError

    _EZSP_EXCEPTIONS = (ControllerError, EzspError, TimeoutError, OSError, RuntimeError)
except ImportError:
    _EZSP_EXCEPTIONS = (TimeoutError, OSError, RuntimeError)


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
    # A Zigbee button surfaces as a Sinric doorbell press or smart button event.
    "button": 0x0012,
}


def parse_multistate_input(payload: bytes) -> int | None:
    """Decode ZCL Multistate Input (0x0012) PresentValue attribute report/response.

    Returns the integer present value (1=single press, 2=double press, 3=long press),
    or None if attribute 0x0055 is not found.
    """
    if len(payload) < 3:
        return None
    frame_control = payload[0]
    offset = 3 if (frame_control & 0x04) else 1
    if len(payload) < offset + 2:
        return None
    cmd_id = payload[offset + 1]
    if cmd_id not in (0x0A, 0x01):
        return None
    attr_offset = offset + 2
    while attr_offset < len(payload):
        if attr_offset + 2 > len(payload):
            break
        attr_id = int.from_bytes(
            payload[attr_offset : attr_offset + 2], byteorder="little"
        )
        attr_offset += 2
        if cmd_id == 0x01:
            if attr_offset >= len(payload):
                break
            status = payload[attr_offset]
            attr_offset += 1
            if status != 0:
                continue
        if attr_id == 0x0055:
            if attr_offset >= len(payload):
                return None
            data_type = payload[attr_offset]
            attr_offset += 1
            if data_type == 0x20 and attr_offset < len(payload):
                return payload[attr_offset]
            elif data_type == 0x21 and attr_offset + 2 <= len(payload):
                return int.from_bytes(
                    payload[attr_offset : attr_offset + 2], byteorder="little"
                )
            elif data_type == 0x39 and attr_offset + 4 <= len(payload):
                import struct

                val = struct.unpack("<f", payload[attr_offset : attr_offset + 4])[0]
                return round(val)
            return None
        else:
            return None
    return None


def parse_on_off_command(payload: bytes) -> str | None:
    """Decode ZCL On/Off (0x0006) command."""
    if len(payload) < 3:
        return None
    frame_control = payload[0]
    offset = 3 if (frame_control & 0x04) else 1
    if len(payload) < offset + 2:
        return None
    cmd_id = payload[offset + 1]
    if cmd_id == 0x00:
        return "off"
    elif cmd_id == 0x01:
        return "on"
    elif cmd_id == 0x02:
        return "toggle"
    return None


def classify_button_action(cluster: int, payload: bytes) -> tuple[str, str] | None:
    """Classify button action from cluster and payload into (click_type, label)."""
    if cluster == 0x0012:
        val = parse_multistate_input(payload)
        if val == 1:
            return ("single", "Single Click")
        elif val == 2:
            return ("double", "Double Click")
        elif val in (0, 3):
            # Third Reality 3RSB22BZ sends PresentValue=0 for long press hold (3 on other vendors);
            # 255 (0x00FF) is sent on release and is ignored.
            return ("long", "Long Press")
        return None
    elif cluster == 0x0006:
        cmd = parse_on_off_command(payload)
        if cmd in ("on", "off", "toggle"):
            return ("single", "Single Click")
        return None
    elif cluster == 0x0008:
        # Third Reality buttons send Level Control (0x0008) alongside long press hold
        return ("long", "Long Press")
    return None


class ZigbeeBridge:
    """Owns the EZSP connection and maps Zigbee <-> Sinric.

    `send_sinric_event(device_id, action, value)` is injected by the caller so
    this module does not need to know how the WebSocket is managed.
    """

    def __init__(
        self,
        devices,
        send_sinric_event,
        port="socket://127.0.0.1:8888",
        channel=15,
        loop=None,
    ):
        self.port = port
        self.channel = channel
        self.send_sinric_event = send_sinric_event
        self.running = True
        self.ezsp = None
        self.loop = loop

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

        # Pairing mode & discovery state
        self.permit_remaining = 0
        self.permit_last_applied = -1
        self.discovered_devices = []
        self.on_device_joined = None
        self.on_permit_expired = None
        self.last_counters = {}
        self.last_children = []
        self._endpoint_registered = False
        self._pending_button_tasks = {}

    def add_device_mapping(self, dev):
        """Dynamically add or update a Zigbee device mapping at runtime."""
        self.zigbee_devices = [
            d for d in self.zigbee_devices if d.get("ieee") != dev.get("ieee")
        ]
        self.zigbee_devices.append(dev)
        ieee = (dev.get("ieee") or "").replace(":", "").lower()
        if ieee:
            self._by_ieee[ieee] = dev
        for child in self.last_children:
            if (child.get("ieee") or "").replace(":", "").lower() == ieee:
                self._by_nwk[child["nwk"]] = dev

    async def open_permit_join(self, duration_s=180):
        """Open network pairing window for specified duration in seconds."""
        from bellows import types

        self.permit_remaining = max(1, int(duration_s))
        self.permit_last_applied = -1
        if self.ezsp:
            try:
                wildcard = types.EmberEUI64([0xFF] * 8)
                await self.ezsp.addTransientLinkKey(
                    partner=wildcard,
                    transientKey=types.EmberKeyData(b"ZigBeeAlliance09"),
                )
                await self.ezsp.setPolicy(
                    types.EzspPolicyId.TRUST_CENTER_POLICY,
                    types.EzspDecisionId.ALLOW_PRECONFIGURED_KEY_JOINS,
                )
                await self.ezsp.setPolicy(
                    types.EzspPolicyId.TC_KEY_REQUEST_POLICY,
                    types.EzspDecisionId.ALLOW_TC_KEY_REQUESTS_AND_SEND_CURRENT_KEY,
                )
                await self.ezsp.permitJoining(min(self.permit_remaining, 254))
                log.info(f"[Zigbee] pairing mode opened for {self.permit_remaining}s")
            except _EZSP_EXCEPTIONS as e:
                log.warning(f"[Zigbee] open_permit_join failed: {e}")

    async def close_permit_join(self):
        """Immediately close network pairing window."""
        self.permit_remaining = 0
        self.permit_last_applied = 0
        if self.ezsp:
            try:
                await self.ezsp.permitJoining(0)
                log.info("[Zigbee] pairing mode closed: permitJoining(0)")
            except _EZSP_EXCEPTIONS as e:
                log.warning(f"[Zigbee] close_permit_join failed: {e}")

    def permit_join(self, duration_s=180):
        """Thread-safe / synchronous entry to open/close permit join window."""
        dur = int(duration_s)
        coro = self.open_permit_join(dur) if dur > 0 else self.close_permit_join()
        try:
            loop = asyncio.get_running_loop()
            return asyncio.create_task(coro)
        except RuntimeError:
            loop = self.loop
            if loop and loop.is_running():
                return asyncio.run_coroutine_threadsafe(coro, loop)
            return None

    # -- EZSP lifecycle -----------------------------------------------------

    async def _register_endpoint(self):
        """Register Coordinator Endpoint 1 to receive incoming ZCL messages."""
        if self._endpoint_registered:
            return
        clusters = [
            0x0000,  # Basic
            0x0006,  # On/Off (button click)
            0x0008,  # Level Control
            0x0012,  # Multistate Input (button multi-click)
            0x0402,  # Temperature
            0x0405,  # Humidity
            0x0406,  # Occupancy / Motion
            0x0500,  # IAS Zone
            0x0B04,  # Electrical Measurement
        ]
        try:
            (status,) = await self.ezsp.addEndpoint(
                endpoint=1,
                profileId=0x0104,  # Zigbee Home Automation (ZHA)
                deviceId=0x0005,  # Configuration Tool / Coordinator
                deviceVersion=0,
                inputClusterCount=len(clusters),
                outputClusterCount=2,
                inputClusterList=clusters,
                outputClusterList=[0x0006, 0x0008],
            )
            self._endpoint_registered = True
            log.info(f"[Zigbee] registered application endpoint 1 (status: {status})")
        except _EZSP_EXCEPTIONS as e:
            log.warning(f"[Zigbee] addEndpoint failed: {e}")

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

        # Always register coordinator application endpoint 1 so that incoming
        # ZCL command / attribute frames (cluster 0x0006 On/Off, 0x0012 Multistate
        # Input) are routed to our application callback rather than dropped.
        await self._register_endpoint()

        (state,) = await self.ezsp.networkState()
        if state != types.EmberNetworkStatus.JOINED_NETWORK:
            # Register endpoint while stack is down, prior to resume or form
            await self._register_endpoint()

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
                log.warning(
                    "[Zigbee] could not form a network; Zigbee bridging disabled"
                )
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
        net_key = hashlib.sha256(b"whw03-iot-hub:" + bytes(coordinator_eui)).digest()[
            :16
        ]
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
        """Manage permit join countdown, counter updates, and child table tracking."""
        from bellows import types

        tick = 0
        while self.running:
            if not getattr(self.ezsp, "is_ezsp_running", False):
                break
            try:
                # Handle permit-joining window countdown
                if self.permit_remaining > 0:
                    if self.permit_last_applied <= 0:
                        # Window just opened
                        wildcard = types.EmberEUI64([0xFF] * 8)
                        await self.ezsp.addTransientLinkKey(
                            partner=wildcard,
                            transientKey=types.EmberKeyData(b"ZigBeeAlliance09"),
                        )
                        await self.ezsp.setPolicy(
                            types.EzspPolicyId.TRUST_CENTER_POLICY,
                            types.EzspDecisionId.ALLOW_PRECONFIGURED_KEY_JOINS,
                        )
                        await self.ezsp.setPolicy(
                            types.EzspPolicyId.TC_KEY_REQUEST_POLICY,
                            types.EzspDecisionId.ALLOW_TC_KEY_REQUESTS_AND_SEND_CURRENT_KEY,
                        )
                        await self.ezsp.permitJoining(min(self.permit_remaining, 254))
                        log.info(
                            f"[Zigbee] pairing window active: permitJoining({min(self.permit_remaining, 254)})"
                        )
                    self.permit_remaining -= 1
                    self.permit_last_applied = self.permit_remaining
                    if self.permit_remaining <= 0:
                        await self.ezsp.permitJoining(0)
                        self.permit_last_applied = 0
                        log.info("[Zigbee] pairing window expired: permitJoining(0)")
                        if self.on_permit_expired:
                            try:
                                res = self.on_permit_expired()
                                if asyncio.iscoroutine(res):
                                    asyncio.create_task(res)
                            except (TypeError, ValueError, RuntimeError, OSError) as e:
                                log.warning(f"[Zigbee] on_permit_expired error: {e}")
                elif self.permit_last_applied > 0:
                    await self.ezsp.permitJoining(0)
                    self.permit_last_applied = 0
                    log.info("[Zigbee] pairing window closed: permitJoining(0)")

                # Every 30 seconds: read counters and enumerate children
                if tick % 30 == 0:
                    try:
                        (vals,) = await self.ezsp.readCounters()
                        self.last_counters = {
                            "MAC_RX_UNICAST": vals[2],
                            "APS_DATA_RX_UNICAST": vals[8],
                            "JOIN_INDICATION": vals[16],
                            "CHILD_REMOVED": vals[17],
                            "NWK_DECRYPTION_FAILURE": vals[25],
                        }
                    except (TimeoutError, OSError, RuntimeError, IndexError):
                        pass

                    try:
                        from bellows import types as _t

                        children = []
                        for i in range(32):
                            (status, child) = await self.ezsp.getChildData(index=i)
                            if status == _t.EmberStatus.SUCCESS:
                                nwk = int(child.id)
                                eui = child.eui64
                                key = str(eui).replace(":", "").lower()
                                dev = self._by_ieee.get(key)
                                if dev:
                                    self._by_nwk[nwk] = dev
                                children.append(
                                    {
                                        "index": i,
                                        "nwk": nwk,
                                        "ieee": str(eui),
                                        "type": child.type.name,
                                        "name": dev.get("name") if dev else None,
                                    }
                                )
                            elif status == _t.EmberStatus.NOT_JOINED:
                                break
                        self.last_children = children
                    except (
                        TimeoutError,
                        OSError,
                        RuntimeError,
                        IndexError,
                        KeyError,
                        AttributeError,
                        TypeError,
                    ):
                        pass

                tick += 1
            except _EZSP_EXCEPTIONS as e:
                log.warning(f"[Zigbee] renew tick failed: {e}")
            await asyncio.sleep(1)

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
        log.info(f"[Zigbee] EZSP callback: {frame_name}")
        if frame_name == "trustCenterJoinHandler":
            unpacked = (
                args[0]
                if (len(args) == 1 and isinstance(args[0], (list, tuple)))
                else args
            )
            log.info(f"[Zigbee] DEVICE JOIN: trustCenterJoinHandler -> {unpacked}")
            try:
                nwk, eui64, _upd, _decision, *_ = unpacked
                key = str(eui64).replace(":", "").lower()
                dev = self._by_ieee.get(key)
                if dev:
                    self._by_nwk[int(nwk)] = dev
                    log.info(
                        f"[Zigbee] mapped joined device 0x{int(nwk):04x} to "
                        f"'{dev.get('name')}'"
                    )
                else:
                    item = {
                        "protocol": "zigbee",
                        "nwk": int(nwk),
                        "ieee": str(eui64).lower(),
                        "time": time.time(),
                        "status": "unconfigured",
                    }
                    if not any(
                        d.get("ieee") == item["ieee"] for d in self.discovered_devices
                    ):
                        self.discovered_devices.append(item)
                        log.info(
                            f"[Zigbee] discovered new unconfigured device: {item['ieee']} (NWK: 0x{int(nwk):04x})"
                        )
                    if self.on_device_joined:
                        try:
                            res = self.on_device_joined(item)
                            if asyncio.iscoroutine(res):
                                asyncio.create_task(res)
                        except (TypeError, ValueError, RuntimeError, OSError) as e:
                            log.warning(f"[Zigbee] on_device_joined hook error: {e}")
            except (KeyError, ValueError, IndexError, TypeError):
                pass
            return

        if frame_name != "incomingMessageHandler":
            return
        unpacked = (
            args[0] if (len(args) == 1 and isinstance(args[0], (list, tuple))) else args
        )
        try:
            (_mtype, aps_frame, lqi, rssi, sender, _bidx, _aidx, message, *_rest) = (
                unpacked
            )
            cluster = int(aps_frame.clusterId)
            endpoint = int(
                getattr(
                    aps_frame,
                    "destinationEndpoint",
                    getattr(aps_frame, "destEndpoint", 1),
                )
            )
            zcl_cmd = message[2] if len(message) >= 3 else None
        except (KeyError, ValueError, IndexError, TypeError, AttributeError) as e:
            log.warning(f"[Zigbee] unparsable incoming message: {e}")
            return

        # Dispatch asynchronously; callbacks must not block.
        asyncio.create_task(
            self._handle_report(sender, cluster, endpoint, message, zcl_cmd, lqi, rssi)
        )

    async def _dispatch_button_event(self, dev, nwk, click_type: str, label: str):
        sinric_id = dev.get("sinric_id")
        dev_name = dev.get("name", str(nwk))
        dev_type = dev.get("type", "button")
        log.info(f"[Zigbee] {dev_name} button {click_type} ({label}) -> Sinric events")
        if not sinric_id:
            return

        press_state = (
            f"{click_type}Press"
            if click_type in ("single", "double", "long")
            else click_type
        )
        # 1. Send Smart Button event to Sinric Pro
        await self.send_sinric_event(
            sinric_id, "setSmartButtonState", {"state": press_state}
        )

        # 2. For single click, also send DoorbellPress if configured as button or doorbell
        # to ensure compatibility with Alexa doorbell press announcements and routines
        if click_type == "single" and dev_type in ("button", "doorbell"):
            await self.send_sinric_event(
                sinric_id, "DoorbellPress", {"state": "pressed"}
            )

    async def _handle_report(self, nwk, cluster, endpoint, message, zcl_cmd, lqi, rssi):
        log.info(
            f"[Zigbee] RX from 0x{nwk:04x} cluster=0x{cluster:04X} ep={endpoint} "
            f"cmd={zcl_cmd} payload={message.hex()} lqi={lqi} rssi={rssi}"
        )
        dev = self._resolve_device(nwk, None)
        if not dev and len(self.zigbee_devices) == 1:
            dev = self.zigbee_devices[0]
            self._by_nwk[nwk] = dev
            log.info(
                f"[Zigbee] auto-bound configured Zigbee device '{dev.get('name')}' to 0x{nwk:04x}"
            )

        # Without a device mapping we can still log the raw report for discovery.
        if not dev:
            suggested_type = "sensor"
            if cluster in (0x0006, 0x0012):
                suggested_type = "button"
            elif cluster == 0x0406:
                suggested_type = "motion"
            elif cluster in (0x0402, 0x0405):
                suggested_type = "temperature"

            for d in self.discovered_devices:
                if d.get("nwk") == nwk:
                    d["suggested_type"] = suggested_type
                    d["last_cluster"] = cluster
                    break

            log.info(
                f"[Zigbee] report from unconfigured 0x{nwk:04x} (type: {suggested_type}) "
                f"cluster=0x{cluster:04X} ep={endpoint} payload={message.hex()}"
            )
            return

        # Zigbee buttons (e.g. Third Reality 3RSB22BZ) send either an On/Off
        # command (0x0006) or a Multistate Input report (0x0012) per click.
        # Buttons map to setSmartButtonState (and DoorbellPress for single);
        # Switch devices map to setPowerState toggle.
        if dev.get("type") in ("button", "switch", "doorbell") and cluster in (
            0x0006,
            0x0008,
            0x0012,
        ):
            dev_key = dev.get("ieee", str(nwk))

            if cluster in (0x0008, 0x0012):
                # Cancel any pending 0x0006 fallback timer for this device
                pending = self._pending_button_tasks.pop(dev_key, None)
                if pending and not pending.done():
                    pending.cancel()

                action_info = classify_button_action(cluster, message)
                if not action_info:
                    return
                click_type, label = action_info

                now = time.monotonic()
                if now - self._last_state.get(("btn", dev_key), 0.0) < 0.35:
                    return
                self._last_state[("btn", dev_key)] = now

                await self._dispatch_button_event(dev, nwk, click_type, label)
                return

            elif cluster == 0x0006:
                if dev.get("type") == "switch":
                    cmd = parse_on_off_command(message)
                    cur_state = self._last_state.get(("pwr", dev_key), False)
                    if cmd == "on":
                        new_state = True
                    elif cmd == "off":
                        new_state = False
                    else:
                        new_state = not cur_state
                    self._last_state[("pwr", dev_key)] = new_state
                    st_str = "On" if new_state else "Off"
                    log.info(
                        f"[Zigbee] {dev.get('name', nwk)} switch -> Sinric setPowerState ({st_str})"
                    )
                    await self.send_sinric_event(
                        dev["sinric_id"], "setPowerState", {"state": st_str}
                    )
                    return

                # For buttons that send both 0x0006 and 0x0012 (e.g. Third Reality),
                # defer 0x0006 briefly to see if the richer 0x0012 arrives.
                pending = self._pending_button_tasks.pop(dev_key, None)
                if pending and not pending.done():
                    pending.cancel()

                async def _delayed_0006():
                    try:
                        await asyncio.sleep(0.06)
                        now = time.monotonic()
                        if now - self._last_state.get(("btn", dev_key), 0.0) < 0.35:
                            return
                        self._last_state[("btn", dev_key)] = now
                        await self._dispatch_button_event(
                            dev, nwk, "single", "Single Click"
                        )
                    except asyncio.CancelledError:
                        pass
                    finally:
                        self._pending_button_tasks.pop(dev_key, None)

                task = asyncio.create_task(_delayed_0006())
                self._pending_button_tasks[dev_key] = task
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
        log.info(
            f"[Zigbee] {dev.get('name', nwk)} -> Sinric {action} {value} "
            f"(rssi={rssi} lqi={lqi})"
        )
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
            attrid = message[3] | (message[4] << 8)
            dtype = message[5]
            raw = message[6:]
            if dtype in (0x20,):  # uint8
                val = raw[0] if raw else None
            elif dtype in (0x21, 0x22):  # uint16 / uint24-ish
                val = int.from_bytes(raw[:2], "little") if len(raw) >= 2 else None
            elif dtype in (0x29,):  # int16
                val = (
                    int.from_bytes(raw[:2], "little", signed=True)
                    if len(raw) >= 2
                    else None
                )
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
        entry = next(
            (d for d in self.zigbee_devices if d.get("sinric_id") == device_id), None
        )
        if not entry:
            return False
        # Command translation is intentionally minimal; extend per device type.
        # (Zigbee actuation requires the target's NWK + endpoint, resolved from
        # the address table once the device is joined.)
        log.info(
            f"[Zigbee] Sinric command {action} {value} for {entry.get('name')} "
            f"(translation TODO for this device type)"
        )
        return False
