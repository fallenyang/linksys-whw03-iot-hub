# Changelog

All notable changes to the **Linksys WHW03 IoT Hub** project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Added

- **Standalone Zigbee coordinator** (`src/zigbee_coordinator.py`): dependency-light
  EZSP v8 coordinator for the Silicon Labs EM3581 (EmberZNet 6.7.8) that forms a
  Zigbee network and pairs Zigbee 3.0 devices (e.g. Third Reality smart buttons)
  without Home Assistant or a full zigpy stack.
  - NVRAM **resume** path via `networkInit(NETWORK_INIT_NO_OPTIONS)` when a network
    already exists, falling back to a fresh `formNetwork` only when none is stored.
    This preserves the stored NWK key, Trust Center link key, and joined children
    across coordinator restarts.
  - Startup child-table and address-table enumeration.
  - Catch-all EZSP callback logger that surfaces every callback frame the NCP
    delivers (including `trustCenterJoinHandler`).
- **`tools/permit_probe.py`**: diagnostic EZSP probe that verifies wildcard transient
  link-key storage (`getTransientLinkKey`), reads the NCP key table, and reports
  MAC/APS counters live during a permit-join window.
- **`tools/em3581_btl_tool.c`**: standalone Ember bootloader (AN711/EBL) over SPI for
  flashing EM3581 NCP firmware from the router.
- **`init.d/csr8811`**: robust CSR8811 bring-up service (UART registration, hardware
  reset, BCSP attach, PSR calibration with `--reset`, re-attach, scan modes).
- **`sinric_bridge/zigbee_bridge.py`**: Zigbee → Sinric Pro bridge. Owns the
  single-client EZSP connection in-process (alongside the Sinric WebSocket and the
  BLE monitor), resumes the NVRAM network, decodes ZCL reports, and maps Zigbee
  clusters to Sinric device events (motion, contact, temperature, humidity, on/off,
  level, power) with per-device de-duplication.
- **CHANGELOG.md** (this file).

### Fixed

- **Trust Center policy ordering** — `setPolicy(TRUST_CENTER_POLICY, …)` is now
  applied **after** `formNetwork`/`networkInit`. `formNetwork` resets the volatile
  (RAM-only) TC policies, so policies applied beforehand were silently ineffective:
  the NCP accepted MAC/NWK association (`JOIN_INDICATION` incremented) but the Trust
  Center phase stalled and the child was evicted (`CHILD_REMOVED` incremented), with
  no `trustCenterJoinHandler` delivered to the host. Re-applying after the network is
  up (and on every renewal cycle) matches bellows' own `start_network()`/`pre_permit()`
  semantics.
- **Wrong BLE UART device path** — corrected `/dev/ttyMSM1` → `/dev/ttyMSM2`
  (BLSP1 UART2) across the BLE bridge init script and the CGI API. `/dev/ttyMSM1` does
  not exist on the WHW03; the CSR8811 is wired to `/dev/ttyMSM2`.
- **BLE controller was deaf without RF calibration** — the CSR8811 accepts HCI
  commands but delivers no LE advertising reports until the factory PSR calibration
  is loaded. The working sequence is `bccmd psload --reset <psr>` followed by a
  **required** `hciattach` re-attach (the reset tears down the BCSP session). New
  `init.d/csr8811` implements this (bring the controller up, calibrate, re-attach),
  and `init.d/ble-bridge` is now a compatibility shim delegating to it.
- **Hardcoded HCI index** — `switchbot_ctl` bound to HCI device 0 unconditionally.
  After a re-attach the kernel may hand out `hci1` (or higher), so the controller
  now auto-detects the index from `/sys/class/bluetooth/`. Also corrected the GATT
  value handle to `0x0013` (the declaration at `0x0012` is not writable).
- **Sinric Pro events were silently dropped** (why motion never reached the activity
  log). Two independent defects:
  1. Wrong action name — the Motion Sensor action is the literal **`motion`**, not
     `setMotionState` (which does not exist in the Sinric protocol).
  2. Signature/bytes mismatch — the HMAC was computed over compact JSON
     (`separators=(",", ":")`) but the envelope was re-serialized with
     `json.dumps(msg)`, whose whitespace differs. Sinric verifies against the raw
     payload slice on the wire, so every event failed verification and was dropped
     with no error. The payload is now serialized **once** and spliced into the
     envelope so the signed bytes equal the transmitted bytes.
- **Hardcoded HCI index in the BLE monitor** — same fix as `switchbot_ctl`; the
  Sinric bridge now resolves the HCI index dynamically.
- **`CONFIG_KEY_TABLE_SIZE`** — set to the firmware-supported value (12); the previous
  value caused `ERROR_INVALID_VALUE (54)` on this NCP.
- **`ezsp_spi_bridge` NCP reset handling** — drain the initial SPI reset notification
  after `ncp_reset()`, mark the client ready on connect, and emit an initial RSTACK so
  TCP EZSP hosts (bellows) negotiate cleanly. Callback drain is now bounded against a
  stuck `nHOST_INT` and tolerates `hint < 0`.
- **SPI reply wait budget** — increased config `wait_bytes` 512 → 4000 so radio-touching
  EZSP commands (`formNetwork`, `permitJoining`) no longer intermittently miss replies.

### Changed

- **Web GUI** (`web/index.html`): visual/interaction polish — consistent panel and
  typography rhythm, responsive layout improvements, subtle motion with
  `prefers-reduced-motion` support, and clearer loading/empty/error states. Live
  fields are populated from the status API instead of hardcoded values.
- **Sanitization for public release**: removed personal identifiers (Wi-Fi SSID,
  private uplink IP, device names, and hardware EUI64s) from the web assets and
  documentation; replaced with generic placeholders or dynamic API-populated values.

### Security

- Removed real network/device identifiers from all committed files prior to public
  push (see `chore: sanitize` commits).

---

## [0.1.0] — Prior work

Initial development of the WHW03 IoT Hub: hardware audit, EM3581 SPI bridge,
CSR8811 Bluetooth bring-up, Sinric Pro cloud bridge, multi-tab Web GUI, and the
OpenWrt ImageBuilder CI pipeline.

- `feat`: EM3581 SPI→TCP `ezsp_spi_bridge` daemon (ARMv7 musl, cross-compiled via Zig).
- `feat(ble)`: BLE scanning, SwitchBot Bot actuation over the CSR8811, and paired-device
  management.
- `feat(ble)`: real-time SwitchBot motion telemetry and Sinric Pro cloud bridge.
- `feat(web)`: multi-tab dashboard (Overview, BLE, Zigbee, Network, Logs) with a JSON
  CGI API backend.
- `ci`: GitHub Actions workflow to cross-compile the bridge and assemble a full
  OpenWrt 25.12.5 ImageBuilder firmware image alongside the bootloader and tools.
- `docs`: hardware architecture, CSR8811 bring-up journey, and BLE protocol notes.

[Unreleased]: https://github.com/fallenyang/linksys-whw03-iot-hub/compare/HEAD
