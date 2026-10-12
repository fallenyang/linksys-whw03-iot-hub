#!/usr/bin/env python3
"""
Standalone Zigbee Coordinator for OpenWrt (EmberZNet 6.7.8 / EZSP v8).
Pairs Zigbee 3.0 devices (e.g. Third Reality Smart Button 3RSB22BZ) directly
without Home Assistant or heavy frameworks.
"""

import argparse
import asyncio
import logging
import os
import signal
import sys

from bellows import types
from bellows.ezsp import EZSP

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("coordinator")
# Surface everything bellows delivers so we can see trustCenterJoinHandler
# (and every other callback the NCP fires) without having to pre-register
# handlers for each one.
logging.getLogger("bellows").setLevel(logging.DEBUG)

DEFAULT_CHANNEL = 15
DEFAULT_PAN_ID = 0x1A2B
DEFAULT_EXT_PAN_ID = types.ExtendedPanId(
    [0xAA, 0xBB, 0xCC, 0xDD, 0x11, 0x22, 0x33, 0x44]
)
LINK_KEY = b"ZigBeeAlliance09"


class ZigbeeCoordinator:
    def __init__(
        self,
        port: str = "socket://127.0.0.1:8888",
        channel: int = DEFAULT_CHANNEL,
        pan_id: int = DEFAULT_PAN_ID,
        timeout: int = 300,
    ):
        self.port = port
        self.channel = channel
        self.pan_id = pan_id
        self.timeout = timeout
        self.ezsp = EZSP(
            {
                "path": self.port,
                "flow_control": None,
                "baudrate": 115200,
                "ezsp_version": 8,
            }
        )
        self.running = True
        self.paired_devices = {}

    def stop(self):
        log.info("Stopping coordinator...")
        self.running = False

    async def start(self):
        log.info(f"Connecting to EZSP radio on {self.port}...")
        await asyncio.wait_for(self.ezsp.connect(), timeout=20.0)
        log.info(f"Connected to NCP! Protocol: EZSP v{self.ezsp.ezsp_version}")

        # Register unified callback handler
        self.ezsp.add_callback(self.on_ezsp_callback)

        # 1. Fetch coordinator EUI64
        eui_res = await self.ezsp.getEui64()
        coordinator_eui = eui_res[0]
        log.info(f"Coordinator EUI64: {coordinator_eui}")

        # 2. Check current network state.
        # If the NCP is already joined (network was previously formed and stored
        # in NVRAM), we RESUME it via networkInit(NO_OPTIONS) instead of
        # re-forming. Re-forming on every start changes the network key and
        # orphans any joined devices. UG100 is explicit: do NOT re-call
        # setInitialSecurityState before networkInit, as that wipes the saved
        # security state and breaks communication on rejoin.
        net_state = await self.ezsp.networkState()
        log.info(f"Current NCP Network State: {net_state[0]}")

        if net_state[0] == types.EmberNetworkStatus.JOINED_NETWORK:
            await self._resume_network(coordinator_eui)
        else:
            await self._form_fresh_network(coordinator_eui)

        # 6. After form-or-resume, add the wildcard well-known TC link key
        # (bellows v5 pre_permit) and re-apply the trust-center join policies
        # (formNetwork wipes them; NVRAM-resume doesn't, but we re-assert
        # anyway because v8's pre_permit toggles them around permit windows).
        await self._refresh_transient_key()
        await self._apply_join_policies()

        # 7. Enumerate any existing children (sleepy end devices persist in
        # the NCP's RAM across coordinator restarts; useful as a sanity check
        # that a previously-paired device is still registered).
        await self._dump_children()

        # 8. Open Permit-Join Window
        log.info("Opening Permit-Join window for 254 seconds...")
        await self.ezsp.permitJoining(254)

        log.info("=" * 60)
        log.info(f">>> ZIGBEE COORDINATOR ACTIVE (Channel {self.channel}) <<<")
        log.info(f">>> Coordinator EUI64: {coordinator_eui} <<<")
        log.info(">>> PAIRING WINDOW OPEN (254s)! <<<")
        log.info(">>> PRESS BUTTON ON THIRD REALITY BUTTON TO PAIR NOW! <<<")
        log.info("=" * 60)

        # 3. Configure tables, child limits, stack profile, and power
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_STACK_PROFILE, 2
        )  # Zigbee Pro
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_SECURITY_LEVEL, 5
        )  # Standard security
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_ADDRESS_TABLE_SIZE, 16
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_TRUST_CENTER_ADDRESS_CACHE_SIZE, 16
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_KEY_TABLE_SIZE, 12
        )
        # Crucial for Sleepy End Devices (buttons/sensors):
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_MAX_END_DEVICE_CHILDREN, 32
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_INDIRECT_TRANSMISSION_TIMEOUT, 7680
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_END_DEVICE_POLL_TIMEOUT, 60
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_APPLICATION_ZDO_FLAGS,
            types.EmberZdoConfigurationFlags.APP_RECEIVES_SUPPORTED_ZDO_REQUESTS
            | types.EmberZdoConfigurationFlags.APP_HANDLES_UNSUPPORTED_ZDO_REQUESTS,
        )
        # Enable Boost Mode for SE2432L Power Amplifier on WHW03
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_TX_POWER_MODE, 1
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_PACKET_BUFFER_COUNT, 0xFF
        )

        # 5. Initial Security State (with coordinator Trust Center EUI64)
        sec_state = types.EmberInitialSecurityState()
        sec_state.bitmask = (
            types.EmberInitialSecurityBitmask.HAVE_PRECONFIGURED_KEY
            | types.EmberInitialSecurityBitmask.HAVE_NETWORK_KEY
            | types.EmberInitialSecurityBitmask.TRUST_CENTER_GLOBAL_LINK_KEY
            | types.EmberInitialSecurityBitmask.REQUIRE_ENCRYPTED_KEY
            | types.EmberInitialSecurityBitmask.HAVE_TRUST_CENTER_EUI64
        )
        sec_state.preconfiguredKey = types.EmberKeyData(LINK_KEY)
        sec_state.networkKey = types.EmberKeyData(os.urandom(16))
        sec_state.networkKeySequenceNumber = 0
        sec_state.preconfiguredTrustCenterEui64 = coordinator_eui

        status = await self.ezsp.setInitialSecurityState(sec_state)
        log.info(f"setInitialSecurityState result: {status}")

        # 6. Form Network
        log.info(
            f"Forming Zigbee network on Channel {self.channel}, PanId 0x{self.pan_id:04X}..."
        )
        params = types.EmberNetworkParameters()
        params.extendedPanId = DEFAULT_EXT_PAN_ID
        params.panId = types.EmberPanId(self.pan_id)
        params.radioTxPower = 8
        params.radioChannel = self.channel
        params.joinMethod = types.EmberJoinMethod.USE_MAC_ASSOCIATION
        params.nwkManagerId = types.EmberNodeId(0x0000)
        params.nwkUpdateId = 0
        params.channels = types.Channels(0x07FFF800)

        res = await self.ezsp._command("formNetwork", parameters=params)
        log.info(f"formNetwork command result: {res}")
        await asyncio.sleep(2.0)

        net_state = await self.ezsp.networkState()
        log.info(f"NCP Network State after formation: {net_state[0]}")
        if net_state[0] != types.EmberNetworkStatus.JOINED_NETWORK:
            log.error(f"Failed to join/form network! Current state: {net_state[0]}")
            return

        # 7. Add Transient Link Key (Mandatory for Zigbee 3.0 BDB joins)
        await self._refresh_transient_key()

        # 7b. Trust Center Policies for Zigbee 3.0 joins
        # CRITICAL: formNetwork resets these policies, so we must re-apply them
        # AFTER forming the network. Using exactly bellows' standard-permit
        # policy (ALLOW_JOINS | ALLOW_UNSECURED_REJOINS); the install-code bit
        # is only for install-code devices and blocks well-known-key joins.
        await self._apply_join_policies()

        # 8. Open Permit-Join Window
        log.info("Opening Permit-Join window for 254 seconds...")
        await self.ezsp.permitJoining(254)

        log.info("=" * 60)
        log.info(f">>> ZIGBEE COORDINATOR ACTIVE (Channel {self.channel}) <<<")
        log.info(f">>> Coordinator EUI64: {coordinator_eui} <<<")
        log.info(">>> PAIRING WINDOW OPEN (254s)! <<<")
        log.info(">>> PRESS BUTTON ON THIRD REALITY BUTTON TO PAIR NOW! <<<")
        log.info("=" * 60)

        # 9. Main monitor loop with periodic renewal and bounded countdown
        loop = asyncio.get_running_loop()
        start_time = loop.time()
        last_log_bucket = -1
        last_renew_time = start_time

        while self.running:
            now = loop.time()
            elapsed = int(now - start_time)
            remaining = self.timeout - elapsed

            if remaining <= 0:
                log.info(
                    f"Pairing / monitor session timeout ({self.timeout}s) reached."
                )
                break

            # Re-assert permit-join, transient key, and TC policies every 60 seconds.
            # formNetwork clears the TC policies and bellows v8 pre_permit() shows
            # the policy reverts after the permit window closes, so we must keep
            # re-applying them throughout the pairing session.
            if now - last_renew_time >= 60.0:
                last_renew_time = now
                log.info(
                    "Renewing permit-join window, transient key, and TC policies..."
                )
                try:
                    await self._refresh_transient_key()
                    await self._apply_join_policies()
                    await self.ezsp.permitJoining(254)
                except (TimeoutError, OSError, RuntimeError) as e:
                    log.warning(f"Error renewing permit-join: {e}")

            # Feedback log every 10 seconds
            bucket = elapsed // 10
            if bucket != last_log_bucket:
                last_log_bucket = bucket
                cnt_str = ""
                try:
                    c_res = await self.ezsp.readCounters()
                    active_cnt = [
                        f"{types.EmberCounterType(i).name.replace('COUNTER_', '')}={val}"
                        for i, val in enumerate(c_res[0])
                        if val > 0
                    ]
                    cnt_str = (
                        f" [MAC: {', '.join(active_cnt)}]"
                        if active_cnt
                        else " [0 RF packets heard]"
                    )
                except (TimeoutError, OSError, RuntimeError, KeyError):
                    pass

                if self.paired_devices:
                    dev_list = ", ".join(
                        f"0x{nid:04X} ({eui})"
                        for nid, eui in self.paired_devices.items()
                    )
                    log.info(
                        f"Coordinator (Ch {self.channel}). Paired: [{dev_list}]. Waiting for click... ({remaining}s remaining){cnt_str}"
                    )
                else:
                    log.info(
                        f"Coordinator (Ch {self.channel}). Waiting for pairing... ({remaining}s remaining){cnt_str}"
                    )

            await asyncio.sleep(1.0)

    async def _resume_network(self, coordinator_eui):
        """Resume an existing NVRAM-stored network via networkInit(NO_OPTIONS).

        This preserves the NCP's stored NWK key, TC link key, PAN id, and
        child table (children live in RAM but survive an EZSP soft reset and
        will simply re-poll once the network is back online).
        """
        log.info("Network already joined; resuming via networkInit(NO_OPTIONS)...")
        (init_status,) = await self.ezsp.networkInit(
            networkInitBitmask=types.EmberNetworkInitBitmask.NETWORK_INIT_NO_OPTIONS
        )
        log.info(f"networkInit result: {init_status}")
        # networkInit returns a sl_Status; map to readable form
        try:
            readable = types.sl_Status(init_status).name
        except (KeyError, ValueError, IndexError):
            readable = str(init_status)
        log.info(f"  sl_Status: {readable}")
        await asyncio.sleep(2.0)
        net_state = await self.ezsp.networkState()
        log.info(f"NCP Network State after resume: {net_state[0]}")
        if net_state[0] != types.EmberNetworkStatus.JOINED_NETWORK:
            log.error(
                f"networkInit did not bring the network up: {net_state[0]} — "
                f"the NVRAM token may be corrupt. Falling back to a fresh form."
            )
            await self._form_fresh_network(coordinator_eui)

    async def _form_fresh_network(self, coordinator_eui):
        """First-time form: configure tables, set security state, formNetwork.

        This is only used when the NCP has no NVRAM network (or networkInit
        failed). Re-forming generates a new random NWK key and orphans any
        previously joined devices.
        """
        # 3. Configure tables, child limits, stack profile, and power
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_STACK_PROFILE, 2
        )  # Zigbee Pro
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_SECURITY_LEVEL, 5
        )  # Standard security
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_ADDRESS_TABLE_SIZE, 16
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_TRUST_CENTER_ADDRESS_CACHE_SIZE, 16
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_KEY_TABLE_SIZE, 12
        )
        # Crucial for Sleepy End Devices (buttons/sensors):
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_MAX_END_DEVICE_CHILDREN, 32
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_INDIRECT_TRANSMISSION_TIMEOUT, 7680
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_END_DEVICE_POLL_TIMEOUT, 60
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_APPLICATION_ZDO_FLAGS,
            types.EmberZdoConfigurationFlags.APP_RECEIVES_SUPPORTED_ZDO_REQUESTS
            | types.EmberZdoConfigurationFlags.APP_HANDLES_UNSUPPORTED_ZDO_REQUESTS,
        )
        # Enable Boost Mode for SE2432L Power Amplifier on WHW03
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_TX_POWER_MODE, 1
        )
        await self.ezsp.setConfigurationValue(
            types.EzspConfigId.CONFIG_PACKET_BUFFER_COUNT, 0xFF
        )

        # 4. Initial Security State (with coordinator Trust Center EUI64)
        sec_state = types.EmberInitialSecurityState()
        sec_state.bitmask = (
            types.EmberInitialSecurityBitmask.HAVE_PRECONFIGURED_KEY
            | types.EmberInitialSecurityBitmask.HAVE_NETWORK_KEY
            | types.EmberInitialSecurityBitmask.TRUST_CENTER_GLOBAL_LINK_KEY
            | types.EmberInitialSecurityBitmask.REQUIRE_ENCRYPTED_KEY
            | types.EmberInitialSecurityBitmask.HAVE_TRUST_CENTER_EUI64
        )
        sec_state.preconfiguredKey = types.EmberKeyData(LINK_KEY)
        sec_state.networkKey = types.EmberKeyData(os.urandom(16))
        sec_state.networkKeySequenceNumber = 0
        sec_state.preconfiguredTrustCenterEui64 = coordinator_eui

        status = await self.ezsp.setInitialSecurityState(sec_state)
        log.info(f"setInitialSecurityState result: {status}")

        # 5. Form Network
        log.info(
            f"Forming Zigbee network on Channel {self.channel}, "
            f"PanId 0x{self.pan_id:04X}..."
        )
        params = types.EmberNetworkParameters()
        params.extendedPanId = DEFAULT_EXT_PAN_ID
        params.panId = types.EmberPanId(self.pan_id)
        params.radioTxPower = 8
        params.radioChannel = self.channel
        params.joinMethod = types.EmberJoinMethod.USE_MAC_ASSOCIATION
        params.nwkManagerId = types.EmberNodeId(0x0000)
        params.nwkUpdateId = 0
        params.channels = types.Channels(0x07FFF800)

        res = await self.ezsp._command("formNetwork", parameters=params)
        log.info(f"formNetwork command result: {res}")
        await asyncio.sleep(2.0)

        net_state = await self.ezsp.networkState()
        log.info(f"NCP Network State after formation: {net_state[0]}")
        if net_state[0] != types.EmberNetworkStatus.JOINED_NETWORK:
            log.error(f"Failed to form network! Current state: {net_state[0]}")
            return

    async def _dump_children(self):
        """Walk the NCP child table and address table; log every registered
        end device so a restart picks up the previously paired button."""
        log.info("--- Existing NCP children ---")
        for i in range(32):
            try:
                (status, child) = await self.ezsp.getChildData(index=i)
                if status == types.EmberStatus.SUCCESS:
                    eui64 = child["eui64"]
                    nwk = int(child["id"])
                    ntype = child["type"]
                    self.paired_devices[nwk] = str(eui64)
                    log.info(
                        f"  child[{i}]: nwk=0x{nwk:04x} eui={eui64} type={ntype.name}"
                    )
                elif status == types.EmberStatus.NOT_JOINED:
                    # slot empty -> stop, NCP returns NOT_JOINED past last index
                    break
                else:
                    log.debug(f"  child[{i}]: status={status.name}")
            except (TimeoutError, OSError, RuntimeError) as e:
                log.warning(f"  child[{i}] read failed: {e}")
                break

        try:
            (_s, size) = await self.ezsp.getConfigurationValue(
                types.EzspConfigId.CONFIG_ADDRESS_TABLE_SIZE
            )
            log.info(f"--- Address table ({size} entries) ---")
            for i in range(size):
                try:
                    (nwk,) = await self.ezsp.getAddressTableRemoteNodeId(
                        addressTableIndex=i
                    )
                    if nwk not in (0xFFFF, 0xFFFD, 0x0000):
                        (eui2,) = await self.ezsp.getAddressTableRemoteEui64(
                            addressTableIndex=i
                        )
                        log.info(f"  addr[{i}]: nwk=0x{nwk:04x} eui={eui2}")
                except (TimeoutError, OSError, RuntimeError):
                    pass
        except (TimeoutError, OSError, RuntimeError) as e:
            log.warning(f"address-table read failed: {e}")

    async def _refresh_transient_key(self):
        wildcard_ieee = types.EmberEUI64([0xFF] * 8)
        tc_link_key = types.EmberKeyData(LINK_KEY)
        res = await self.ezsp.addTransientLinkKey(
            partner=wildcard_ieee, transientKey=tc_link_key
        )
        log.info(f"addTransientLinkKey (wildcard ZigBeeAlliance09): {res}")

    async def _apply_join_policies(self):
        """Re-assert Trust Center policies that formNetwork() clears.

        Without this re-assertion, the NCP silently rejects new joiners and
        never fires the trustCenterJoinHandler callback, even though the MAC
        layer counts the join as JOIN_INDICATION=1.

        We use exactly ALLOW_JOINS | ALLOW_UNSECURED_REJOINS, matching bellows'
        own v8 pre_permit() standard-permit path. JOINS_USE_INSTALL_CODE_KEY is
        deliberately omitted: it is for install-code devices (bellows'
        permit_with_link_key path) and made the NCP refuse even the MAC
        association of a well-known-key device such as the 3RSB22BZ.
        """
        tc_policy = (
            types.EzspDecisionBitmask.ALLOW_JOINS
            | types.EzspDecisionBitmask.ALLOW_UNSECURED_REJOINS
        )
        await self.ezsp.setPolicy(types.EzspPolicyId.TRUST_CENTER_POLICY, tc_policy)
        await self.ezsp.setPolicy(
            types.EzspPolicyId.TC_KEY_REQUEST_POLICY,
            types.EzspDecisionId.ALLOW_TC_KEY_REQUESTS_AND_SEND_CURRENT_KEY,
        )
        await self.ezsp.setPolicy(
            types.EzspPolicyId.APP_KEY_REQUEST_POLICY,
            types.EzspDecisionId.ALLOW_APP_KEY_REQUESTS,
        )
        log.info("TC policies re-asserted (ALLOW_JOINS | UNSECURED_REJOINS)")

    def on_ezsp_callback(self, frame_name, *args):
        # Unpack nested tuples/lists if necessary
        unpacked = args
        if len(args) == 1 and isinstance(args[0], (list, tuple)):
            unpacked = args[0]

        if frame_name == "trustCenterJoinHandler":
            try:
                node_id, eui64, device_update, join_decision, *_rest = unpacked
                self.paired_devices[node_id] = str(eui64)
                log.info("=" * 60)
                log.info("*** DEVICE JOINED NETWORK! ***")
                log.info(f"    NodeID:        0x{node_id:04X}")
                log.info(f"    IEEE EUI64:    {eui64}")
                log.info(f"    Device Update: {device_update}")
                log.info(f"    Join Decision: {join_decision}")
                log.info("=" * 60)
            except (KeyError, ValueError, IndexError, TypeError, AttributeError) as e:
                log.warning(f"Error parsing trustCenterJoinHandler: {e}")

        elif frame_name == "incomingMessageHandler":
            try:
                (
                    _msg_type,
                    aps_frame,
                    lqi,
                    rssi,
                    sender,
                    _binding_idx,
                    _addr_idx,
                    message,
                    *_rest,
                ) = unpacked

                cluster_id = aps_frame.clusterId
                profile_id = aps_frame.profileId
                payload_hex = message.hex()

                log.info("-" * 55)
                log.info("*** INCOMING ZIGBEE MESSAGE ***")
                log.info(
                    f"    Sender NodeID: 0x{sender:04X} (RSSI: {rssi} dBm, LQI: {lqi})"
                )
                log.info(
                    f"    Cluster ID:    0x{cluster_id:04X} (Profile: 0x{profile_id:04X})"
                )
                log.info(f"    Payload hex:   {payload_hex}")

                # Decode Third Reality Smart Button events
                if cluster_id == 0x0006:
                    # On/Off Cluster
                    # Command 0x02: Toggle, 0x01: On, 0x00: Off
                    action = "TOGGLE (Single Click)"
                    if len(message) >= 3:
                        cmd = message[2]
                        if cmd == 0x00:
                            action = "OFF"
                        elif cmd == 0x01:
                            action = "ON (Double Click)"
                        elif cmd == 0x02:
                            action = "TOGGLE (Single Click)"
                    log.info(f"===> [BUTTON EVENT] On/Off Action: {action}")

                elif cluster_id == 0x0012:
                    # Multistate Input Cluster
                    # Attribute 0x0055 PresentValue: 1=Single, 2=Double, 3=Long
                    val_str = "Unknown"
                    if len(message) >= 5:
                        val = message[-1]
                        if val == 1:
                            val_str = "SINGLE CLICK"
                        elif val == 2:
                            val_str = "DOUBLE CLICK"
                        elif val == 3 or val == 0:
                            val_str = "LONG PRESS"
                    log.info(f"===> [BUTTON EVENT] Multistate Input Action: {val_str}")

                elif cluster_id == 0x0000:
                    log.info(
                        "===> [DEVICE EVENT] Basic Cluster (0x0000) device announcement/keepalive"
                    )
                log.info("-" * 55)

            except (KeyError, ValueError, IndexError, TypeError, AttributeError) as e:
                log.warning(f"Error parsing incomingMessageHandler: {e}")

        elif frame_name in (
            "stackStatusHandler",
            "childJoinHandler",
            "zdoResponseHandler",
            "incomingRouteRecordHandler",
        ):
            log.info(f"[EZSP Callback] {frame_name}: {unpacked}")

        else:
            # Catch-all: log every frame bellows delivers so we can see
            # trustCenterJoinHandler (or any other TC notification) even
            # if the schema above didn't match.
            log.info(f"[EZSP Callback:unhandled] {frame_name}: {unpacked}")


def main():
    parser = argparse.ArgumentParser(description="Zigbee Coordinator for OpenWrt")
    parser.add_argument(
        "--channel",
        type=int,
        default=DEFAULT_CHANNEL,
        help=f"Zigbee channel 11-26 (default: {DEFAULT_CHANNEL})",
    )
    parser.add_argument(
        "--pan-id",
        type=lambda x: int(x, 0),
        default=DEFAULT_PAN_ID,
        help=f"Zigbee Pan ID (default: 0x{DEFAULT_PAN_ID:04X})",
    )
    parser.add_argument(
        "--port",
        type=str,
        default="socket://127.0.0.1:8888",
        help="EZSP connection URL (default: socket://127.0.0.1:8888)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Pairing / monitoring timeout in seconds (default: 300)",
    )
    args = parser.parse_args()

    coord = ZigbeeCoordinator(
        port=args.port,
        channel=args.channel,
        pan_id=args.pan_id,
        timeout=args.timeout,
    )

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    def sig_handler():
        coord.stop()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, sig_handler)
        except NotImplementedError:
            pass

    try:
        loop.run_until_complete(coord.start())
    except KeyboardInterrupt:
        log.info("Interrupted by user. Exiting...")
    finally:
        loop.close()


if __name__ == "__main__":
    main()
