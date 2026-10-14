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

The Zigbee subsystem uses the onboard Silicon Labs EM3581 NCP over SPI, exposed to userspace as an ASH-over-TCP bridge by `/usr/sbin/ezsp_spi_bridge` on port `8888`. The coordinator daemon (`sinric_bridge/zigbee_bridge.py`, using [`bellows`](https://github.com/zigpy/bellows)) forms and maintains a persistent Zigbee 3.0 mesh without requiring Home Assistant or heavy middleware.

### Operational Invariants & Architecture Fixes

- **Network Persistence Across Restarts:** The bridge maintains the active coordinator network, encryption frame counters, and child tables across host daemon restarts by avoiding hardware NCP power cycling on ASH RST frames. Reconnecting immediately re-attaches to the live network (`EmberNetworkStatus.JOINED_NETWORK`).
- **Dynamic EZSP v8 Framing & Callback Queuing:** The bridge automatically negotiates and locks to EZSP v8 (16-bit Frame IDs). Non-callback standard command replies (`0x0000..0x000F` including `noCallbacks 0x0007`) are filtered, preventing callback polling loops and connection resets.
- **Application Endpoint Registration:** Application Endpoint 1 is registered automatically on coordinator bring-up across standard ZCL clusters (`0x0000` Basic, `0x0006` On/Off, `0x0008` Level Control, `0x0012` Multistate Input, `0x0402` Temperature, `0x0405` Humidity, `0x0406` Motion, `0x0500` IAS Zone). This guarantees the NCP APS layer routes incoming unicast reports directly to the host rather than discarding them.
- **Trust Center Policy Timing:** TC policies (`ALLOW_JOINS | ALLOW_UNSECURED_REJOINS`) and the wildcard transient link key (`FF:FF:FF:FF:FF:FF:FF:FF` → `ZigBeeAlliance09`) are applied immediately following network initialization and refreshed on pairing windows.
- **Sleepy End Device Rejoining:** Battery-powered devices (such as Third Reality buttons and contact sensors) perform secured rejoins (`STANDARD_SECURITY_SECURED_REJOIN`) using the persistent deterministic network key, immediately mapping to their child table slot upon wake-up.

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

### Zigbee → Sinric Mapping

The gateway pairs Zigbee devices, registers them to virtual Sinric Pro cloud endpoints, and translates incoming ZCL frames:

| Zigbee Cluster | Sinric Device Type | Event Action | Value & Behavior |
| :--- | :--- | :--- | :--- |
| `0x0012` Multistate / `0x0006` On/Off | Smart Button | `setSmartButtonState` | `{"state": "singlePress" \| "doublePress" \| "longPress"}` |
| `0x0006` On/Off (Single Click) | Doorbell / Button | `DoorbellPress` | `{"state": "pressed"}` (for Alexa chime announcements) |
| `0x0006` On/Off | Switch / Light | `setPowerState` | `{"state": "On" \| "Off"}` (toggle on physical clicks) |
| `0x0406` Occupancy (PIR) | Motion Sensor | `motion` | `{"state": "detected" \| "notDetected"}` (change-only debounce) |
| `0x0500` IAS Zone (contact) | Contact Sensor | `setContactState` | `{"state": "open" \| "closed"}` |
| `0x0402` Temperature | Temperature Sensor | `currentTemperature` | `{"temperature": <°C>}` |
| `0x0405` Humidity | Humidity Sensor | `currentHumidity` | `{"humidity": <%>}` |
| `0x0008` Level Control | Dimmable Light | `setPowerLevel` | `{"powerLevel": <0-100>}` |
| `0x0B04` Electrical Measurement| Power Sensor | `powerUsage` | `{"power": <W>}` |

#### Third Reality Smart Button (3RSB22BZ) Decoding
- **Single Click:** Decoded from `0x0012` (`PresentValue = 1`) or `0x0006` (`cmd = 1`), dispatches `singlePress` and `DoorbellPress`.
- **Double Click:** Decoded from `0x0012` (`PresentValue = 2`), dispatches `doublePress`.
- **Long Press / Hold:** Decoded from `0x0012` (`PresentValue = 0` or `3`) and `0x0008`, dispatches `longPress`. Release frames (`PresentValue = 255`) are safely ignored.

#### Dedicated Device Configuration (`/etc/devices.json`)
Devices are managed independently from cloud credentials in `/etc/devices.json` (editable via Web GUI, CLI `hub_ctl`, or JSON file directly):

```json
[
  {
    "name": "Living Room Bot",
    "type": "switch",
    "sinric_id": "YOUR_SWITCH_ID",
    "protocol": "ble",
    "mac": "aa:bb:cc:dd:ee:01"
  },
  {
    "name": "Hallway Motion",
    "type": "motion",
    "sinric_id": "YOUR_MOTION_ID",
    "protocol": "ble",
    "mac": "aa:bb:cc:dd:ee:02"
  },
  {
    "name": "Hallway Button",
    "type": "button",
    "sinric_id": "YOUR_BUTTON_ID",
    "protocol": "zigbee",
    "ieee": "00:12:4b:00:23:45:67:89"
  }
]
```

> **Platform limits (official):** Sinric's motion and contact capabilities map natively to Alexa and the Sinric app/portal; **Google Home does not support motion/contact nouns**. Switch, light, and temperature capabilities map to both Alexa and Google Home.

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
  - **Overview:** System status, radio co-processor health, coordinator badges, memory/CPU load, and active pairing mode countdown.
  - **Pairing Mode (WPS Button + Web UI):**
    - One-click pairing mode (180s/300s window) via Web GUI or physical WPS push button on the router base.
    - Front panel tri-color LED animation: **breathing blue/green** while pairing is active, returning to **solid blue** when idle/operational.
    - Auto-discovery modal displaying newly detected Zigbee and BLE devices with one-click registration.
  - **Device Management Tab:**
    - Dedicated interactive CRUD interface for managing `/etc/devices.json`.
    - Add, edit, or delete devices with instant Sinric Pro WebSocket re-synchronization without taking down the Zigbee network.
  - **Device Activity & Events Feed (replacing raw syslog):**
    - Real-time event log with rich status icons (`🔘 Smart Button`, `🚨 Motion Detected`, `💤 Motion Cleared`, `🤖 SwitchBot Action`, `☁️ Cloud Sync`).
    - Exact timestamps, protocol tags (BLE / Zigbee / Cloud), payload parameters, and one-click log export/clear.
  - **Bluetooth & SwitchBot:**
    - Real-time battery %, light levels, and motion status.
    - Manual actuation: **⚡ Press**, **Turn ON**, **Turn OFF**.
- **REST API (`/cgi-bin/api.cgi`) & IPC Socket (`/var/run/sinric_hub.sock`):**
  - `?action=status`: Comprehensive coordinator, BLE, Zigbee child table, and memory metrics.
  - `?action=pair&duration=180`: Trigger pairing window with LED feedback.
  - `?action=events`: Retrieve real-time structured device events from `/tmp/device_events.json`.
  - `?action=devices_get / devices_save`: Dynamic CRUD for `/etc/devices.json`.
  - `?action=ble_trigger&mac=<MAC>&cmd=press`: Execute motor arm actuation.
- **CLI Management Utility (`/usr/bin/hub_ctl`):**
  ```sh
  hub_ctl status         # Inspect paired children, counters, and pairing state
  hub_ctl pair 180       # Open 180-second Zigbee pairing window
  hub_ctl pair stop      # Close pairing window immediately
  hub_ctl events         # View real-time device activity log
  hub_ctl devices        # View registered devices in JSON
  ```

---

## 6. Installation & Configuration

### A. Deployment Options

* **Option 1: Pre-assembled OpenWrt Firmware (Fresh Nodes)**:
  Download the factory or sysupgrade `.bin` image generated by GitHub Actions. All daemons, kernel drivers, Python dependencies, and web assets are pre-installed.
* **Option 2: Standalone Package & LuCI App (Existing OpenWrt Nodes)**:
  Install onto any existing OpenWrt system running on the WHW03 without reflashing the OS:

  **For OpenWrt v25+ (`apk` package manager):**
  ```sh
  # Copy universal package bundle to router:
  scp -O linksys-iot-hub-v1.0.0-openwrt-universal.tar.gz root@<ROUTER_IP>:/tmp/
  # Extract and run universal installer (automatically resolves apk dependencies):
  ssh root@<ROUTER_IP> "cd /tmp && tar -xzf linksys-iot-hub-*.tar.gz && ./linksys-iot-hub/install.sh"
  ```

  **For OpenWrt v21 / v22 / v23 / v24 (`opkg` package manager):**
  ```sh
  scp -O linksys-iot-hub_*.ipk luci-app-iot-hub_*.ipk root@<ROUTER_IP>:/tmp/
  opkg update
  opkg install /tmp/linksys-iot-hub_*.ipk /tmp/luci-app-iot-hub_*.ipk
  ```
  Accessible in LuCI under **Services → IoT Hub Gateway** or directly via port 80.

---

### B. Upgrading the EM3581 Coprocessor (One-time setup per node)

Flash the embedded Silicon Labs EM3581 coprocessor to EmberZNet 6.7.8.0 (EZSP v8) using the zero-dependency native C tool:
```sh
em3581_btl_tool flash /root/ncp-fw/NCP_SPI_EM3581_678.ebl
```
*(No recompilation needed; the image works on all WHW03 V1 units and reads each chip's unique factory EUI64).*

---

### C. Configuration

1. **Cloud Credentials (`/etc/sinric_config.json`):**
   ```json
   {
     "sinricpro": {
       "app_key": "YOUR_APP_KEY",
       "app_secret": "YOUR_APP_SECRET"
     }
   }
   ```
2. **Device Registration (`/etc/devices.json`):**
   Populate via the Web GUI **Devices** tab, `hub_ctl`, or direct JSON edit:
   ```json
   [
     {
       "name": "Hallway Button",
       "type": "button",
       "sinric_id": "YOUR_BUTTON_ID",
       "protocol": "zigbee",
       "ieee": "00:12:4b:00:23:45:67:89"
     },
     {
       "name": "Hallway Motion",
       "type": "motion",
       "sinric_id": "YOUR_MOTION_ID",
       "protocol": "ble",
       "mac": "aa:bb:cc:dd:ee:02"
     }
   ]
   ```
3. Restart the IoT gateway services:
   ```sh
   /etc/init.d/ezsp-bridge restart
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
