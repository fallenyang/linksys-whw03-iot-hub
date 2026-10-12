"""
Diagnostic probe for EZSP permit-join on the WHW03 NCP.

Skips the 256-second sleep inside bellows' v8 pre_permit() and instead calls
the underlying steps explicitly so we can iterate quickly. Verifies the
wildcard ZigBeeAlliance09 transient link key is actually stored in the NCP
key table before AND after formNetwork, and watches counters while the
permit-join window is open.
"""

import asyncio
import logging
import sys

from bellows import types
from bellows.ezsp import EZSP

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("probe")
logging.getLogger("bellows").setLevel(logging.DEBUG)


def parse_counter_blob(vals):
    interesting_names = {
        "COUNTER_MAC_TX_BROADCAST",
        "COUNTER_MAC_RX_BROADCAST",
        "COUNTER_MAC_TX_UNICAST_SUCCESS",
        "COUNTER_MAC_RX_UNICAST",
        "COUNTER_MAC_TX_UNICAST_RETRY",
        "COUNTER_MAC_TX_UNICAST_FAILED",
        "COUNTER_APS_DATA_TX_BROADCAST",
        "COUNTER_APS_DATA_RX_BROADCAST",
        "COUNTER_APS_DATA_TX_UNICAST",
        "COUNTER_APS_DATA_RX_UNICAST",
        "COUNTER_JOIN_INDICATION",
        "COUNTER_CHILD_REMOVED",
        "COUNTER_NWK_DECRYPTION_FAILURE",
        "COUNTER_APS_DECRYPTION_FAILURE",
    }
    out = {}
    for i, v in enumerate(vals):
        try:
            name = types.EmberCounterType(i).name
        except ValueError:
            continue
        if v and (name in interesting_names or name.startswith("COUNTER_MAC_")):
            out[name.replace("COUNTER_", "")] = v
    return out


async def dump_keys(ezsp, kt_size, label):
    log.info(f"--- {label} key table dump ---")
    for i in range(kt_size):
        (s, key_struct) = await ezsp.getKeyTableEntry(index=i)
        if s == types.EmberStatus.SUCCESS:
            log.info(f"  [{i}] ieee={key_struct.ieee} key={key_struct.key}")
        elif s == types.EmberStatus.NOT_FOUND:
            log.info(f"  [{i}] <not found>")
        elif s == types.EmberStatus.TABLE_ENTRY_ERASED:
            log.info(f"  [{i}] <erased>")
        else:
            log.info(f"  [{i}] status={s}")


async def main():
    ezsp = EZSP(
        {
            "path": "socket://127.0.0.1:8888",
            "flow_control": None,
            "baudrate": 115200,
            "ezsp_version": 8,
        }
    )
    log.info("Connecting to EZSP v8 on socket://127.0.0.1:8888 ...")
    await asyncio.wait_for(ezsp.connect(), timeout=20.0)
    log.info(f"Connected. Protocol: EZSP v{ezsp.ezsp_version}")

    (_status, kt_size) = await ezsp.getConfigurationValue(
        types.EzspConfigId.CONFIG_KEY_TABLE_SIZE
    )
    log.info(f"NCP reports key-table size = {kt_size}")

    (_s, transient_ttl) = await ezsp.getConfigurationValue(
        types.EzspConfigId.CONFIG_TRANSIENT_KEY_TIMEOUT_S
    )
    log.info(f"NCP reports CONFIG_TRANSIENT_KEY_TIMEOUT_S = {transient_ttl}")

    # Explicitly set a long TTL so the wildcard key survives long enough
    # for the button to authenticate.
    (s,) = await ezsp.setConfigurationValue(
        types.EzspConfigId.CONFIG_TRANSIENT_KEY_TIMEOUT_S, 255
    )
    log.info(f"setConfigurationValue(CONFIG_TRANSIENT_KEY_TIMEOUT_S, 255) -> {s}")
    (_s, transient_ttl_after) = await ezsp.getConfigurationValue(
        types.EzspConfigId.CONFIG_TRANSIENT_KEY_TIMEOUT_S
    )
    log.info(f"NCP reports CONFIG_TRANSIENT_KEY_TIMEOUT_S = {transient_ttl_after}")

    await dump_keys(ezsp, kt_size, "BEFORE addTransientLinkKey")

    # Verify the NCP supports getTransientLinkKey (EZSP v8 only)
    if ezsp.ezsp_version >= 8:
        try:
            (s, transient) = await ezsp._command(
                "getTransientLinkKey",
                eui64=types.EUI64.convert("FF:FF:FF:FF:FF:FF:FF:FF"),
            )
            log.info(f"getTransientLinkKey(wildcard) BEFORE add -> {s}, {transient}")
        except (RuntimeError, KeyError) as e:
            log.warning(f"getTransientLinkKey failed: {e}")

    # Explicitly add the wildcard well-known TC link key (bellows v5 pre_permit does this)
    wildcard_ieee = types.EUI64.convert("FF:FF:FF:FF:FF:FF:FF:FF")
    tc_link_key = types.KeyData(b"ZigBeeAlliance09")
    (s,) = await ezsp.addTransientLinkKey(
        partner=wildcard_ieee, transientKey=tc_link_key
    )
    log.info(f"addTransientLinkKey(wildcard, ZigBeeAlliance09) -> {s}")

    # Verify the key actually landed
    if ezsp.ezsp_version >= 8:
        try:
            (s, transient) = await ezsp._command(
                "getTransientLinkKey", eui64=wildcard_ieee
            )
            log.info(f"getTransientLinkKey(wildcard) AFTER add -> {s}, {transient}")
        except (RuntimeError, KeyError) as e:
            log.warning(f"getTransientLinkKey failed: {e}")

        # Compare with a SPECIFIC (non-wildcard) EUI64 - the Third Reality button is
        # an unknown IEEE until it joins, but we can synthesise one to compare TTL.
        fake_ieee = types.EUI64.convert("00:0D:6F:00:0A:01:02:03")
        (s2,) = await ezsp.addTransientLinkKey(
            partner=fake_ieee, transientKey=tc_link_key
        )
        log.info(f"addTransientLinkKey(SPECIFIC, ZigBeeAlliance09) -> {s2}")
        try:
            (s, transient) = await ezsp._command("getTransientLinkKey", eui64=fake_ieee)
            log.info(f"getTransientLinkKey(SPECIFIC) AFTER add -> {s}, {transient}")
        except (RuntimeError, KeyError) as e:
            log.warning(f"getTransientLinkKey failed: {e}")

    await dump_keys(ezsp, kt_size, "AFTER addTransientLinkKey")

    # Now set the security state and form the network
    (coordinator_eui,) = await ezsp.getEui64()
    log.info(f"Coordinator EUI64: {coordinator_eui}")

    sec_state = types.EmberInitialSecurityState()
    sec_state.bitmask = (
        types.EmberInitialSecurityBitmask.HAVE_PRECONFIGURED_KEY
        | types.EmberInitialSecurityBitmask.HAVE_NETWORK_KEY
        | types.EmberInitialSecurityBitmask.TRUST_CENTER_GLOBAL_LINK_KEY
        | types.EmberInitialSecurityBitmask.REQUIRE_ENCRYPTED_KEY
    )
    sec_state.preconfiguredKey = types.EmberKeyData(b"ZigBeeAlliance09")
    sec_state.networkKey = types.EmberKeyData(
        bytes.fromhex("0123456789ABCDEFFEDCBA9876543210")
    )
    sec_state.networkKeySequenceNumber = 0
    sec_state.preconfiguredTrustCenterEui64 = coordinator_eui
    (s,) = await ezsp.setInitialSecurityState(sec_state)
    log.info(f"setInitialSecurityState -> {s}")

    params = types.EmberNetworkParameters()
    params.extendedPanId = types.ExtendedPanId(
        [0xAA, 0xBB, 0xCC, 0xDD, 0x11, 0x22, 0x33, 0x44]
    )
    params.panId = types.EmberPanId(0x1A2B)
    params.radioTxPower = 8
    params.radioChannel = 15
    params.joinMethod = types.EmberJoinMethod.USE_MAC_ASSOCIATION
    params.nwkManagerId = types.EmberNodeId(0x0000)
    params.nwkUpdateId = 0
    params.channels = types.Channels(0x07FFF800)
    (s,) = await ezsp._command("formNetwork", parameters=params)
    log.info(f"formNetwork -> {s}")
    await asyncio.sleep(2.0)
    (state,) = await ezsp.networkState()
    log.info(f"networkState -> {state}")

    await dump_keys(ezsp, kt_size, "AFTER formNetwork")

    # Set TC policy AFTER formNetwork. Bellows' standard permit() (v8 pre_permit)
    # uses exactly ALLOW_JOINS | ALLOW_UNSECURED_REJOINS: a well-known-key device
    # like the 3RSB22BZ uses that path. JOINS_USE_INSTALL_CODE_KEY made the NCP
    # refuse even the MAC association (button only beaconed).
    policy = (
        types.EzspDecisionBitmask.ALLOW_JOINS
        | types.EzspDecisionBitmask.ALLOW_UNSECURED_REJOINS
    )
    (s,) = await ezsp.setPolicy(types.EzspPolicyId.TRUST_CENTER_POLICY, policy)
    log.info(f"setPolicy(TC, ALLOW_JOINS|UNSECURED=0x03) -> {s}")
    (s,) = await ezsp.setPolicy(
        types.EzspPolicyId.TC_KEY_REQUEST_POLICY,
        types.EzspDecisionId.ALLOW_TC_KEY_REQUESTS_AND_SEND_CURRENT_KEY,
    )
    log.info(f"setPolicy(TC_KEY_REQUEST, SEND_CURRENT) -> {s}")
    (s,) = await ezsp.setPolicy(
        types.EzspPolicyId.APP_KEY_REQUEST_POLICY,
        types.EzspDecisionId.ALLOW_APP_KEY_REQUESTS,
    )
    log.info(f"setPolicy(APP_KEY_REQUEST, ALLOW) -> {s}")

    await dump_keys(ezsp, kt_size, "AFTER setPolicy")

    await ezsp.permitJoining(254)
    log.info("=" * 60)
    log.info(">>> PAIRING WINDOW OPEN. PRESS THE BUTTON NOW. <<<")
    log.info(">>> Watching for 90s, then exiting. <<<")
    log.info("=" * 60)

    start = asyncio.get_running_loop().time()
    while asyncio.get_running_loop().time() - start < 600:
        await asyncio.sleep(10)
        try:
            (vals,) = await ezsp.readCounters()
            log.info(
                f"counters@{(asyncio.get_running_loop().time() - start):.0f}s: {parse_counter_blob(vals)}"
            )
        except (TimeoutError, OSError, RuntimeError) as e:
            log.warning(f"readCounters failed: {e}")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Interrupted")
