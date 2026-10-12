# Linksys Velop WHW03 Dedicated BLE & Zigbee IoT Gateway

This project repurposes a **Linksys Velop WHW03** mesh node into a high-performance **Bluetooth Low Energy (BLE)** and **Zigbee 3.0 Coordinator & Smart Home Gateway**, integrating with **Sinric Pro** (for native Amazon Alexa & Google Home control) and exposing a local real-time Web GUI dashboard.

---

## 1. Hardware Architecture & Verification

The Linksys Velop WHW03 V1 hardware features two dedicated IoT radio co-processors in addition to its Qualcomm Wi-Fi radios:

| Subsystem | Hardware Controller | Interface / Bus | Kernel Node | Details & Firmware |
| :--- | :--- | :--- | :--- | :--- |
| **Host CPU** | Qualcomm IPQ4019 Quad-Core ARMv7 | Internal AXI | SoC | 717 MHz, 512 MB DDR3, 4 GB eMMC |
| **Zigbee 3.0** | Silicon Labs **EM3581** | SPI Controller 1 | `/dev/spidev1.0` | EZSP v8 NCP firmware, TCP bridge on port `8888` |
| **Bluetooth LE** | Qualcomm **CSR8811 A08** | BLSP1 UART2 | `/dev/ttyMSM2` | BCSP line discipline, 115200 baud, LMP 4.2 (0x2918) |
| **Network Uplink** | IPQ4019 5GHz Wi-Fi STA / Dual GbE | `phy0-sta0` / `eth0` | `192.168.0.1` | Wi-Fi Station client + Ethernet WAN fallback |

---

## 2. Engineering Journey: Reviving the CSR8811 Bluetooth Subsystem

Bringing up the onboard Qualcomm CSR8811 Bluetooth controller on modern OpenWrt / Linux kernels presented unique hardware and protocol challenges. Below is the detailed breakdown of the investigation, root causes, and solutions implemented.

### Challenge 1: The "Silent" BLSP1 UART Port (`/dev/ttyMSM2`)
- **Symptom:** During initial boot on modern OpenWrt (Linux 6.6 / 6.12), the serial device `/dev/ttyMSM2` (BLSP1 UART2 at physical MMIO `0x78b0000`, IRQ 33) would refuse all I/O or freeze `hciattach`.
- **Root Cause:** Qualcomm's clock controller (`gcc-ipq4019`) did not initialize the UART branch clock `blsp1_uart2_apps_clk_src` because the device tree node for BLSP1 UART2 was marked without an active clock consumer in the standard upstream DTS.
- **Solution:** An unbind/bind cycle on the driver re-registers the clock tree and brings up the peripheral cleanly:
  ```sh
  echo -n "78b0000.serial" > /sys/bus/platform/drivers/msm_serial/unbind
  echo -n "78b0000.serial" > /sys/bus/platform/drivers/msm_serial/bind
  ```
  This creates `/dev/ttyMSM2` with `uartclk = 1843200`, fully powered and ready for communication.

### Challenge 2: Hardware Reset and Power Sequencing
- **GPIO Line:** The CSR8811 reset pin is routed to SoC GPIO 60 (Linux GPIO line `572` in `gpiochip512`).
- **Sequencing:** To ensure the chip boots from its ROM state:
  ```sh
  echo 572 > /sys/class/gpio/export
  echo out > /sys/class/gpio/gpio572/direction
  echo 0 > /sys/class/gpio/gpio572/value && sleep 0.1
  echo 1 > /sys/class/gpio/gpio572/value && sleep 0.2
  ```

### Challenge 3: Transport Protocol (BCSP vs H4) & PSKey Calibration
- **Transport Line Discipline:** The CSR8811 on WHW03 communicates via **BCSP (BlueCore Serial Protocol)** with SLIP-like CRC encapsulation, not standard 4-wire H4.
- **Attachment:**
  ```sh
  /usr/bin/hciattach /dev/ttyMSM2 bcsp 115200 noflow
  ```
- **Radio Calibration:** To enable full Bluetooth 4.2 capabilities and link budgets, the factory calibration profile is loaded using Linksys factory parameters via `bccmd`:
  ```sh
  /usr/bin/bccmd -t HCI -d hci<idx> -b 115200 psload --reset /etc/psr_v1/pb-234-csr8x11-rev2.FCC.psr
  ```
  Resulting state: **HCI Version 4.2 (0x8), LMP Version 4.2 (Subversion 0x2918)**.

  > ⚠️ **Two hard-won details.** Without the calibration load the controller accepts
  > HCI commands but **delivers no LE advertising reports — it is effectively deaf**
  > (a scan finds zero devices). Also, `psload --reset` resets the controller and
  > tears down the BCSP session, so **`hciattach` must be re-attached afterwards**.
  > The complete, working bring-up (calibrate → re-attach → `hciconfig up`) is
  > implemented in `init.d/csr8811`; `init.d/ble-bridge` delegates to it.

- **HCI device index is not always 0.** After a re-attach the kernel may register the
  controller as `hci1` (or higher). Consumers must resolve the index dynamically
  (e.g. from `/sys/class/bluetooth/`) rather than assuming `hci0` — see
  `tools/switchbot_ctl.py`.

---

## 3. BLE Device Integration & Protocol Secrets

### 3.1 SwitchBot Bot Control (Motor Actuation)
SwitchBot Bot (`WoHand`) operates under Bluetooth Low Energy GATT service `cba20d00-224d-11e6-9fb8-0002a5d5c51b`.

1. **Characteristic Handles Discovery:**
   - Characteristic Declaration Handle: `0x0012` (`cba20002-224d-11e6-9fb8-0002a5d5c51b`)
   - **Characteristic Value Handle: `0x0013`** *(Writing to declaration 0x0012 is rejected by the Bot; writes must target value handle `0x0013`)*
   - Client Characteristic Configuration Descriptor (CCCD): `0x0011`
2. **Duty Cycle & Hibernation Handling:**
   - The Bot sleeps ~90% of the time to preserve its CR2 battery (500+ day battery life).
   - Attempting an arbitrary connection while the Bot's radio is sleeping results in connection aborts (`0x0e`).
   - **Solution:** Our driver starts an ultra-low latency LE scan, synchronizes with the incoming advertising beacon window, and immediately fires `HCI_LE_Create_Connection` (`0x200d`) with random address type (`AddrType = 1`).
3. **Payload Structure:**
   - **Press:** `57 01 00`
   - **Turn ON:** `57 01 01`
   - **Turn OFF:** `57 01 02`
   Both ATT Write Command (`0x52`) and Write Request (`0x12`) are transmitted, returning positive ACK: `01ff00`.

### 3.2 SwitchBot Motion Sensor (Real-time Telemetry)
The SwitchBot Motion Sensor (`WoSensor`) broadcasts encrypted and unencrypted telemetry beacons in both `ADV_IND` and `SCAN_RSP`:
- **Service Data UUID:** `0xFD3D`
- **Device Type:** Model `'s'` (`0x73`)
- **Status Byte 1 (offset 1):** Bit 6 (`0x40`) represents PIR Motion:
  - `0`: **Clear / Idle (No Motion)**
  - `1`: **Motion Detected**
- **Battery Byte 2 (offset 2):** Battery capacity (`0 - 100%`)
- **Light Intensity (offset 5):**
  - `0x01`: Dark
  - `0x02`: Bright
- **Active Scanning Uplink:** When motion is detected, the sensor emits an immediate multi-packet advertising burst (`4-5 packets/sec`). Our background monitor parses this in real-time with zero polling delay.

---

## 3.3 Zigbee 3.0 Coordinator (EM3581 / EZSP v8)

The Zigbee side uses the EM3581 NCP over SPI, exposed to userspace as a TCP EZSP
socket by the `ezsp_spi_bridge` daemon (port `8888`). A standalone coordinator
(`src/zigbee_coordinator.py`, using [`bellows`](https://github.com/zigpy/bellows))
forms the network and pairs Zigbee 3.0 devices without Home Assistant or a full
zigpy stack.

### Operational notes (hard-won)

- **Trust Center policies must be applied _after_ `formNetwork`/`networkInit`.**
  `formNetwork` resets the NCP's volatile (RAM-only) TC policies. Setting them
  beforehand produces a silent failure mode: the NCP accepts MAC/NWK association
  (`JOIN_INDICATION` increments) but the Trust Center phase stalls, the child is
  evicted (`CHILD_REMOVED` increments), and no `trustCenterJoinHandler` reaches the
  host. Re-apply the policies after the network is up, and on every renewal cycle.
- **Permit standard well-known-key joins with `ALLOW_JOINS | ALLOW_UNSECURED_REJOINS`.**
  Do **not** add `JOINS_USE_INSTALL_CODE_KEY` unless the devices actually carry
  install codes — including it makes the NCP refuse even the MAC association of a
  well-known-key device (it only beacon-requests and never associates).
- **Resume, don't re-form.** On restart, if `networkState() == JOINED_NETWORK`, call
  `networkInit(NETWORK_INIT_NO_OPTIONS)` to restore the NVRAM-stored NWK key, TC link
  key, and child table. Re-forming generates a fresh random network key and orphans
  every joined device.
- **The wildcard transient link key** (`FF:FF:FF:FF:FF:FF:FF:FF` → `ZigBeeAlliance09`)
  is re-added on every permit, mirroring bellows' own `pre_permit()`. The reported
  `remainingTimeSeconds = 0` for a wildcard entry is expected on this NCP.
- **Only one EZSP host may connect to the bridge at a time.** The SPI bridge is a
  single TCP client; a second client tears down the first session.

`tools/permit_probe.py` is a diagnostic probe for verifying transient-key storage and
watching MAC/APS counters live during a permit-join window.

---

## 3.4 Sinric Pro Cloud Integration & Zigbee Mapping

Sinric Pro is the cloud bridge to **Alexa** and **Google Home**. Both the BLE and
Zigbee sides feed it from a single daemon (`sinric_bridge/sinric_hub.py`), which owns
the Sinric WebSocket, the BLE monitor, and (via `zigbee_bridge.py`) the EZSP
connection — each of these is a single-owner resource, so they live in one process.

### Sending events (device → cloud)

Two details are easy to get wrong and both cause **silent** drops (no error, nothing
in the Activity Log):

1. **Use the exact capability action.** A Motion Sensor event is `action: "motion"`
   with `value: {"state": "detected" | "notDetected"}` — **not** `setMotionState`.
2. **Sign exactly the bytes you send.** The HMAC-SHA256 (over the payload, key =
   `app_secret`, standard base64) is verified against the *raw payload slice on the
   wire*. Serialize the payload once and splice it into the envelope; re-serializing
   the envelope changes whitespace and breaks verification. `createdAt` must be
   current (the server discards messages older than 60 s).

`SinricHubBridge.sign_message()` implements the byte-exact envelope.

### Zigbee → Sinric mapping

One Sinric virtual device is created per Zigbee device (dashboard side); the bridge
maps Zigbee clusters to Sinric actions:

| Zigbee cluster | Sinric device | Event action | Value |
| :--- | :--- | :--- | :--- |
| `0x0406` Occupancy (PIR) | Motion Sensor | `motion` | `{"state":"detected"\|"notDetected"}` |
| `0x0500` IAS Zone (contact) | Contact Sensor | `setContactState` | `{"state":"open"\|"closed"}` |
| `0x0402` Temperature | Temperature Sensor | `currentTemperature` | `{"temperature": <°C>}` |
| `0x0405` Humidity | — | `currentHumidity` | `{"humidity": <%>}` |
| `0x0006` On/Off | Switch / Light | `setPowerState` | `{"state":"On"\|"Off"}` |
| `0x0008` Level | Dimmable | `setPowerLevel` | `{"powerLevel": <0-100>}` |
| `0x0B04` Electrical | Power Sensor | `powerUsage` | `{"power": <W>}` |

Config: a Zigbee device is a normal entry with `"protocol": "zigbee"` and an `ieee`:

```json
{ "name": "Hallway Motion", "type": "motion",
  "sinric_id": "YOUR_SINRIC_ID", "protocol": "zigbee",
  "ieee": "aa:bb:cc:dd:ee:ff" }
```

> **Platform limits (official):** Sinric's motion/contact capabilities map to Alexa
> and the Sinric app/portal; **Google Home does not support motion/contact nouns**.
> Switch/light/temperature do map to Google.

> **Network persistence caveat:** on this EM3581 firmware, `formNetwork` does not
> appear to persist to NVRAM (`networkInit` reports no stored network after a reboot),
> so the Zigbee bridge currently only attaches when a network is already up. Persisting
> the network (or re-forming on boot) is a known follow-up.

---

## 4. Software Architecture

```
                       +---------------------------------------+
                       |   Sinric Pro Cloud (ws.sinric.pro)    |
                       |      (Alexa / Google Home Skills)     |
                       +-------------------+-------------------+
                                           | WebSocket (WSS)
                                           | HMAC-SHA256 Signed
+------------------------------------------v------------------------------------------+
|  Linksys Velop WHW03 (OpenWrt Gateway)                                               |
|                                                                                      |
|   +------------------------------------+    +------------------------------------+   |
|   | /root/sinric_hub.py                |    | /www/cgi-bin/api.cgi               |   |
|   | - WebSocket client for Sinric Pro  |    | - REST API for Web GUI             |   |
|   | - Passive & Active BLE Beacon Mon  |    | - Dispatches commands to local CLI |   |
|   | - Live state cache (/tmp/sensor)   |    +------------------+-----------------+   |
|   +------------------+-----------------+                       |                     |
|                      |                                         |                     |
|                      +--------------------+--------------------+                     |
|                                           |                                          |
|                               +-----------v-----------+                              |
|                               | /usr/sbin/switchbot_ctl|                             |
|                               | Raw HCI Socket Driver |                              |
|                               +-----------+-----------+                              |
|                                           |                                          |
|                                   +-------v-------+                                  |
|                                   |  hci0 (CSR8811)|                                 |
|                                   +-------+-------+                                  |
|                                           |                                          |
+-------------------------------------------|------------------------------------------+
                                            | 2.4GHz BLE
                       +--------------------+--------------------+
                       |                                         |
            +----------v----------+                   +----------v----------+
            |   SwitchBot Bot     |                   | SwitchBot Motion    |
            |   (GATT Motor Arm)  |                   | (PIR Beacon Telemetry)|
            +---------------------+                   +---------------------+
```

---

## 5. Web Interface & Endpoints

- **Web GUI:** Available directly on port 80: `http://<device-ip>/` (default gateway
  `http://192.168.0.1/`, or the current Wi-Fi STA IP). The dashboard is a single
  self-contained `index.html` with no external CDN dependencies.
  - **Overview:** System status, dual WAN IP, RAM/CPU metrics, coordinator badges.
  - **Bluetooth & SwitchBot:**
    - Live paired list with real-time motion indicators (**`🚨 MOTION DETECTED`** / **`💤 CLEAR / IDLE`**).
    - Battery percentage, ambient light levels, and last-seen timestamps.
    - One-click trigger buttons: **⚡ Press**, **Turn ON**, **Turn OFF**.
    - Manual device pairing and live BLE scan.
  - **Zigbee 3.0:** Network permit-join, device mapping, EZSP v8 bridge status.
  - **Sinric Pro Cloud:** Config editor and bridge daemon status.
  - Responsive layout, reduced-motion support, and loading/empty/error states.
- **REST API (`/cgi-bin/api.cgi`):**
  - `?action=status`: Full system and subsystem health metrics.
  - `?action=ble_paired`: Active paired devices with live sensor telemetry.
  - `?action=ble_trigger&mac=<MAC>&cmd=press`: Execute motor arm actuation.
  - `?action=ble_scan`: Discover nearby BLE peripherals.
  - `?action=zigbee_devices`: Zigbee node/child listing.
  - `?action=permit_join`: Open a Zigbee pairing window.

---

## 6. Installation & Configuration

1. Copy configuration template:
   ```sh
   cp /etc/sinric_config.json.example /etc/sinric_config.json
   ```
2. Insert your Sinric Pro credentials and device IDs:
   ```json
   {
     "sinricpro": {
       "app_key": "YOUR_APP_KEY",
       "app_secret": "YOUR_APP_SECRET"
     },
     "devices": [
       {
         "name": "Living Room Bot",
         "type": "switch",
         "sinric_id": "YOUR_SWITCH_ID",
         "protocol": "ble",
         "mac": "AA:BB:CC:DD:EE:01"
       },
       {
         "name": "Hallway Motion",
         "type": "motion",
         "sinric_id": "YOUR_MOTION_ID",
         "protocol": "ble",
         "mac": "AA:BB:CC:DD:EE:02"
       }
     ]
   }
   ```
3. Restart the cloud bridge:
   ```sh
   /etc/init.d/sinric-bridge restart
   ```

---

## 7. Project Structure

```
linksys-iot-hub/
├── README.md                  # This document
├── CHANGELOG.md               # Notable changes (Keep a Changelog)
├── firmware/                  # NCP firmware (.ebl), flash notes, OpenWrt manifest
├── src/                       # ezsp_spi_bridge (C) + zigbee_coordinator.py
│   ├── bridge.c / ezsp.c …    #   SPI↔EZSP TCP bridge daemon
│   └── zigbee_coordinator.py  #   Standalone Zigbee 3.0 coordinator (bellows)
├── tools/                     # Diagnostic & flashing utilities
│   ├── switchbot_ctl.py       #   Raw HCI SwitchBot driver
│   ├── permit_probe.py        #   EZSP permit-join / transient-key probe
│   └── em3581_btl_tool.c      #   Ember standalone bootloader (AN711/EBL)
├── init.d/                    # procd service scripts (ezsp-bridge, csr8811 BLE, sinric-bridge)
├── web/                       # Web GUI (index.html) + JSON CGI API (cgi-bin/api.cgi)
├── sinric_bridge/             # Sinric Pro cloud bridge + config template
└── .github/workflows/         # CI: cross-compile bridge + assemble firmware image
```

See [CHANGELOG.md](CHANGELOG.md) for the full history of notable changes.

---

## License

See repository for license information. Hardware-specific calibration blobs
(`/etc/psr_v1/*.psr`) belong to their respective vendor and are **not** included.
