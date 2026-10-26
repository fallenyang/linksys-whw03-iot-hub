# Linksys Velop WHW03 Dedicated IoT Hub & Matter Gateway

## 1. System Overview & Hardware Architecture

The Linksys Velop WHW03 V1 hardware platform repurposed as an enterprise-grade, dedicated multi-protocol **Zigbee 3.0**, **Bluetooth Low Energy (BLE)**, and **Matter** smart home gateway.

```
                               Qualcomm IPQ4019 SoC
                      (Quad-Core ARM Cortex-A7 @ 717 MHz)
                         512 MB DDR3 RAM | 4 GB eMMC
                                      │
       ┌──────────────────────────────┼──────────────────────────────┐
       │ Internal AXI / PCIe          │ BLSP1 SPI1                   │ BLSP1 UART2
       ▼                              ▼                              ▼
┌──────────────┐               ┌──────────────┐               ┌──────────────┐
│ Network      │               │ Silicon Labs │               │ Qualcomm     │
│ Backhaul     │               │ EM3581 NCP   │               │ CSR8811 A08  │
│ Controller   │               │ (Zigbee 3.0) │               │ (BLE 5.0)    │
└──────┬───────┘               └──────┬───────┘               └──────┬───────┘
       │                              │                              │
       ├─ Dual GbE & 5GHz Wi-Fi       └─ /dev/spidev1.0              └─ /dev/ttyMSM2
       │  (IPv4/IPv6 Dual-Stack)         TCP Port 8888                  BCSP @ 115200
       │  (br-lan, wlan-5gh/5gl)         EZSP v8 Framing                LMP 4.2 (0x2918)
       │                                 Zigbee2MQTT Stack              BlueZ Subsystem
       └─ 2.4GHz Wi-Fi Radio
          (Permanently Muted for RF Coexistence)
```

### Hardware Register & Subsystem Map

| Subsystem | Hardware Controller | Bus / MMIO Interface | Linux Device Node | Technical Specifications |
| :--- | :--- | :--- | :--- | :--- |
| **Host CPU** | Qualcomm IPQ4019 | AXI Internal | `/dev/cpu` | 4x ARM Cortex-A7 @ 717 MHz, 32KB L1 I/D, 512KB L2 |
| **DRAM** | Nanya NT5CC256M16 | DDR3 Controller | System Memory | 512 MB DDR3-1333, 16-bit bus width |
| **Storage (eMMC)** | Micron / SanDisk 4GB | Qualcomm SDCC1 | `/dev/mmcblk0` | High-speed eMMC 5.0; Partition 19: 3.5GB ext4 `/data` |
| **Zigbee Coordinator**| Silicon Labs EM3581 | BLSP1 QUP SPI1 | `/dev/spidev1.0` | EmberZNet 6.7.8.0 NCP; EZSP v8; TCP port `8888` |
| **Bluetooth Transceiver**| Qualcomm CSR8811 A08 | BLSP1 UART2 | `/dev/ttyMSM2` | BCSP line discipline, 115200 baud, 8N1, LMP 4.2 |
| **2.4GHz Wi-Fi** | Qualcomm IPQ4019 | Internal AHB | `wlan-2g` | Muted (`disabled=1`) to eliminate RF interference with Zigbee & BLE |
| **Network Backhaul** | IPQ4019 ESS / QCA9886 | GMII / PCIe Gen2 | `br-lan` / `wlan-5gh` | Dual GbE & dual 5GHz 802.11ac with IPv4/IPv6 dual-stack |
| **Reset Controller** | SoC GPIO Line 60 | GPIO (gpiochip512) | Line `572` | Active-low hardware reset for CSR8811 transceiver |

---

## 2. Firmware Partitioning & Boot Topology

The firmware implements a strict separation of concerns between immutable base operating system layers and persistent runtime data.

```
/dev/mmcblk0 (4GB eMMC Storage Map)
┌───────────────────────┬───────────────────────┬───────────────────────────────┐
│ /dev/mmcblk0p1..p15   │ /dev/mmcblk0p16       │ /dev/mmcblk0p19               │
│ Bootloader, SBL,      │ OpenWrt /overlay      │ Persistent Data Partition     │
│ Device Tree, Kernel,  │ (ext4 / f2fs, ~100MB) │ (ext4, ~3.5GB mounted /data)  │
│ SquashFS (/rom)       │ Formatted on reset    │ Preserved across resets       │
└───────────────────────┴───────────────────────┴───────────────────────────────┘
```

### Mount Flow and Execution Sequencing

1. **Kernel Initialization:** The Linux kernel mounts the read-only SquashFS `/rom` and overlays `/dev/mmcblk0p16` as the writeable rootfs (`/overlay`).
2. **Firstboot Hook (`/etc/uci-defaults/15-iot-storage`):**
   - Checks for `/dev/mmcblk0p19`.
   - If unformatted, runs `mkfs.ext4 -F -L iot_data /dev/mmcblk0p19`.
   - Mounts `/dev/mmcblk0p19` to `/data`.
   - Executes `/data/iot-hub/bootstrap.sh start`.
3. **Procd Service Initialization (`/etc/init.d/iot-storage`):**
   - Registered at runlevel `START=15` (prior to networking and application daemons).
   - Validates `/proc/mounts` for `/data`.
   - Directs `bootstrap.sh` to link application binaries and load modules.
4. **Bootstrap Runtime Execution (`/data/iot-hub/bootstrap.sh`):**
   - **Python Module Resolution:** Injects `/data/iot-hub/src`, `/data/iot-hub/app`, and `/data/iot-hub/site-packages` into `/usr/lib/python3*/site-packages/iot_hub.pth`.
   - **Binary Linking:** Symlinks `ezsp_spi_bridge`, `em3581_btl_tool`, `hub_ctl`, `ble_ctl`, `switchbot_ctl`, and `ezsp-spi-flash` into `/usr/sbin/`.
   - **Init Linking:** Symlinks daemon scripts into `/etc/init.d/` and registers them with `procd`.
   - **WebGUI Assets:** Symlinks `/data/iot-hub/www/index.html` and `/data/iot-hub/www/cgi-bin/api.cgi` into Nginx root (`/www/`).
   - **Hardware Policy Enforcement:** Re-asserts `wireless.radio1.disabled='1'`, bridges ports `lan` + `wan` into `br-lan`, configures SLAAC-only IPv6 uplink interface (`wwan6`), and disables firewall drop daemons.

---

## 3. 2.4GHz Radio Frequency (RF) Coexistence Protection

### 2.4GHz ISM Band De-sensing Mitigation
The Silicon Labs EM3581 Zigbee coordinator (IEEE 802.15.4: 2405–2480 MHz) and the Qualcomm CSR8811 Bluetooth transceiver (BLE 5.0: 2402–2480 MHz) share the 2.4GHz ISM spectrum. In the WHW03 hardware enclosure, high-power 2.4GHz Wi-Fi transmissions introduce adjacent-channel desensitization across the co-located LNA front-ends, degrading Zigbee link margins and corrupting BLE advertising frames.

- **Mute Policy:** `wireless.radio1.disabled='1'` is permanently configured in UCI and enforced on every boot by `bootstrap.sh`.
- **Spectrum Protection:** Zigbee channels 11–26 (2405–2480 MHz) and BLE primary advertising channels 37 (2402 MHz), 38 (2426 MHz), and 39 (2480 MHz) operate in a dedicated, low-noise RF environment without Wi-Fi carrier saturation.
- **Network Backhaul:** Uplink communication to local home automation systems and cloud fabrics is routed over the 2-port Gigabit Ethernet switch (`br-lan`) or dual 5GHz Wi-Fi (with IPv4/IPv6 dual-stack support for Matter over IP).

---

## 4. Zigbee 3.0 Subsystem (Silicon Labs EM3581)

### Hardware Interconnect & Bus Timing
- **Host Interface:** BLSP1 QUP SPI1 master (`/dev/spidev1.0`).
- **SPI Parameters:** Mode 0 (CPOL=0, CPHA=0), 8 bits per word, clock rate up to 4 MHz.
- **Pins:** MOSI, MISO, SCK, CS (Hardware Chip Select), INT (Interrupt Request), RST (Hardware Reset).

### EZSP over TCP Architecture
The userspace driver `/usr/sbin/ezsp_spi_bridge` handles the physical SPI transaction layer and presents standard ASH-framed serial commands over TCP:

```
┌────────────────────────────────────────────────────────┐
│ Zigbee2MQTT / zigbee-herdsman                          │
│ Driver: ezsp (tcp://127.0.0.1:8888)                    │
└───────────────────────────┬────────────────────────────┘
                            │ TCP Stream (Port 8888)
                            ▼
┌────────────────────────────────────────────────────────┐
│ /usr/sbin/ezsp_spi_bridge                              │
│ - Negotiates EZSP v8 (16-bit Frame IDs)                │
│ - Translates TCP ASH byte stream to raw SPI frames     │
│ - Handles SPI wake handshakes and nWAKE assert         │
└───────────────────────────┬────────────────────────────┘
                            │ Linux SPI Protocol Driver
                            ▼
┌────────────────────────────────────────────────────────┐
│ /dev/spidev1.0 (BLSP1 QUP SPI Controller)              │
└───────────────────────────┬────────────────────────────┘
                            │ Physical SPI Bus
                            ▼
┌────────────────────────────────────────────────────────┐
│ Silicon Labs EM3581 Coprocessor                        │
│ Firmware: EmberZNet 6.7.8.0 NCP SPI                    │
└────────────────────────────────────────────────────────┘
```

- **Protocol Negotiation:** Auto-detects and locks to EZSP v8 with 16-bit frame identification.
- **TCP Bridge Daemon:** Listens on `127.0.0.1:8888`, allowing standard zigbee-herdsman adapters to connect via `ezsp://127.0.0.1:8888`.
- **Supported ZCL Clusters:** `0x0000` (Basic), `0x0003` (Identify), `0x0006` (On/Off), `0x0008` (Level Control), `0x0012` (Multistate Input), `0x0400` (Illuminance), `0x0402` (Temperature), `0x0405` (Relative Humidity), `0x0406` (Occupancy Sensing), `0x0500` (IAS Zone).

### NCP Flashing Tool (`em3581_btl_tool`)
The coprocessor bootloader can be updated in-place via SPI without external JTAG programmers:
```sh
/usr/sbin/em3581_btl_tool flash /data/iot-hub/firmware/NCP_SPI_EM3581_678.ebl
```
The tool drives nRESET and nWAKE pins, synchronizes with the Ember bootloader via SPI commands (`0x0A`, `0x0B`), and writes XMODEM-CRC blocks directly to flash sectors.

---

## 5. Bluetooth Subsystem (Qualcomm CSR8811)

### Hardware Pinout & Peripheral Configuration
- **UART Port:** BLSP1 UART2 (`/dev/ttyMSM2`, physical MMIO address `0x78b0000`, IRQ 33).
- **Reset GPIO:** SoC GPIO 60 (Linux sysfs GPIO `572` in `gpiochip512`).
- **UART Clock Source:** `gcc-ipq4019` branch clock `blsp1_uart2_apps_clk_src`.

### Initialization & Calibration Sequence (`init.d/csr8811`)
1. **Clock Recovery:** Unbinds and rebinds the `msm_serial` driver to force clock registration:
   ```sh
   echo -n "78b0000.serial" > /sys/bus/platform/drivers/msm_serial/unbind
   echo -n "78b0000.serial" > /sys/bus/platform/drivers/msm_serial/bind
   ```
2. **Hardware Power Cycling:** Pulls GPIO 60 low for 100ms, then high for 200ms.
3. **Transport Attachment:** Initializes BCSP line discipline at 115200 baud:
   ```sh
   /usr/bin/hciattach /dev/ttyMSM2 bcsp 115200 noflow
   ```
4. **PSKey Firmware Calibration:** Loads Linksys FCC RF parameter tables via `bccmd`:
   ```sh
   /usr/bin/bccmd -t HCI -d hci0 -b 115200 psload --reset /etc/psr_v1/pb-234-csr8x11-rev2.FCC.psr
   ```
5. **Re-attach & Interface Activation:** Re-runs `hciattach` and activates interface via `hciconfig hci0 up`.

### BLE Device Protocol Details
- **SwitchBot Bot (`WoHand`):**
  - GATT Service UUID: `cba20d00-224d-11e6-9fb8-0002a5d5c51b`.
  - Command Characteristic Handle: **`0x0013`** (`cba20002-224d-11e6-9fb8-0002a5d5c51b`).
  - Command Frames: Press (`57 01 00`), Turn ON (`57 01 01`), Turn OFF (`57 01 02`).
- **SwitchBot Motion Sensor (`WoSensor`):**
  - Service Data UUID: `0xFD3D`.
  - Byte 1, Bit 6 (`0x40`): PIR Motion State (`0 = clear`, `1 = motion detected`).
  - Byte 2: Battery Capacity (`0–100%`).
  - Byte 5: Light Intensity (`1 = dark`, `2 = bright`).

---

## 6. Web Server Architecture & REST API

### uHTTPd Lightweight Application Server
The base image utilizes OpenWrt's native, asynchronous C web server `uhttpd` for maximum reliability and minimal memory footprint (< 1 MB RAM):
- **Zero Socket Latency:** Directly executes `/cgi-bin/api.cgi` via standard POSIX CGI environment.
- **Static Assets:** Serves dashboard HTML and local QR code generator without external runtime dependencies.
- **Multi-Stack Access:** Binds to `0.0.0.0:80` and `[::]:80` across both wired `br-lan` and wireless `wlan-5gh` interfaces.

### REST API Protocol (`/cgi-bin/api.cgi`)

| Action | HTTP Method | Parameters | Response Description |
| :--- | :--- | :--- | :--- |
| `status` | `GET` | None | System uptime, CPU, memory, storage free, 5G Wi-Fi IP/SSID/channel, network IP/IPv6, radio health. |
| `wifi_scan` | `GET` | None | Scans dual 5GHz bands; returns SSID, RSSI, channel, band (`5GHz High` / `5GHz Low`), target radio. |
| `wifi_connect`| `POST` | `ssid`, `key`, `channel`, `radio` | Enforces 2.4G mute, configures active 5G STA in UCI, updates `wwan`, reloads Wi-Fi. |
| `get_network` | `GET` | None | Returns IP, netmask, gateway, DNS, and IPv6 GUA/ULA for `lan`, `wwan`, `lan6`, `wwan6`. |
| `set_network` | `POST` | `interface`, `proto`, `ipaddr`, `netmask`, `gateway`, `dns` | Updates static IP or DHCP on target interface in UCI. |
| `devices` | `GET` | None | Returns full registered device array from `/data/iot-hub/data/config.json`. |
| `save_device` | `POST` | Device JSON object | Upserts device (BLE MAC or Zigbee IEEE) into unified configuration. |
| `remove_device`| `POST` | `id` | Removes device from registry and notifies MQTT. |
| `matter_info` | `GET` | None | Returns Matter manual pairing code, passcode, discriminator, and UDP port. |
| `get_logs` | `GET` | None | Returns last 30 kernel/system log lines via `logread`. |

---

## 7. Unified Configuration Engine (`src/config_manager.py`)

All device mappings, cloud credentials, network configurations, and automation rules are stored in a single atomic JSON file on persistent eMMC:
- **Location:** `/data/iot-hub/data/config.json`.
- **Atomic Operations:** Modifications write to a temporary file (`config.json.tmp.<pid>`) followed by `os.replace` to guarantee integrity during power outages.

```json
{
  "system": {
    "version": "1.0.0",
    "hostname": "linksys-iot-hub"
  },
  "devices": [
    {
      "id": "00:12:4b:00:23:45:67:89",
      "ieee": "00:12:4b:00:23:45:67:89",
      "protocol": "zigbee",
      "name": "Hallway Button",
      "type": "button",
      "model": "3RSB22BZ",
      "vendor": "Third Reality"
    },
    {
      "id": "aa:bb:cc:dd:ee:01",
      "mac": "aa:bb:cc:dd:ee:01",
      "protocol": "ble",
      "name": "Living Room Bot",
      "type": "switch",
      "model": "WoHand",
      "vendor": "SwitchBot"
    }
  ],
  "services": {
    "sinricpro": {
      "enabled": true,
      "app_key": "YOUR_KEY",
      "app_secret": "YOUR_SECRET"
    },
    "matter": {
      "enabled": true,
      "port": 5540
    },
    "home_assistant": {
      "discovery": true
    }
  },
  "automations": [],
  "network": {
    "lan": {
      "ipaddr": "192.168.0.1",
      "proto": "static"
    }
  },
  "rf_coexistence": {
    "radio1_2g_disabled": true
  }
}
```

---

## 8. Build Specifications & ImageBuilder Pipeline

The base firmware is constructed using the OpenWrt ImageBuilder for `ipq40xx/generic`:

### GitHub Actions Workflow (`.github/workflows/build-firmware.yml`)
- **Target Architecture:** `ipq40xx/generic`
- **Device Profile:** `linksys_whw03`
- **Package Manifest:**
  ```make
  PACKAGES="uhttpd bluez-daemon bluez-utils bluez-utils-extra gpiod-tools \
            kmod-bluetooth kmod-hci-uart kmod-spi-dev kmod-fs-ext4 e2fsprogs \
            mosquitto-ssl mosquitto-client-ssl odhcp6c odhcpd-ipv6only \
            python3 python3-pip python3-websockets python3-asyncio \
            python3-sqlite3 python3-openssl iwinfo \
            -ppp -ppp-mod-pppoe -firewall4 -nftables-json"
  ```
- **Rootfs Overlay Injection (`FILES="image_files"`):**
  - `/etc/config/network`: Bridges `lan` + `wan` into `br-lan`, sets SLAAC-only `wwan6`.
  - `/etc/config/wireless`: Puts `radio1` in disabled state, sets `wlan-5gh` and `wlan-5gl` netdevs.
  - `/etc/config/dropbear`: Pre-configures SSH password and root authentication.
  - `/etc/config/uhttpd`: Binds web server to port 80 and `/cgi-bin/`.
  - `/etc/psr_v1/`: Hardware PSKey RF calibration for Qualcomm CSR8811 BLE.
  - `/etc/sysctl.d/99-iot-hub.conf`: Configures `accept_ra = 2`, dirty ratio writeback limits.
  - `/etc/uci-defaults/15-iot-storage`: Firstboot eMMC formatting and bootstrap hook.
  - `/www/`: Embedded default WebGUI and REST API.

---

## 9. Automated Test & Verification Suite

All modifications are verified via native linters and unit test suites:
- **Test Framework:** `pytest` (67 unit tests covering `api.cgi`, `config_manager`, BLE drivers, and Zigbee protocol parsers).
- **Python Linting & Formatting:** `ruff check src/ tests/ web/cgi-bin/` and `ruff format --check`.
- **Shell Validation:** `shellcheck tools/bootstrap.sh tools/install.sh image_files/etc/uci-defaults/15-iot-storage`.
- **Frontend Syntax Validation:** `biome check web/index.html`.

---

## 10. Repository Structure

```
linksys-iot-hub/
├── .github/workflows/
│   └── build-firmware.yml       # ImageBuilder base firmware & binary build pipeline
├── image_files/                 # Immutable base firmware overlay (injected by IB)
│   └── etc/
│       ├── banner               # Clean Linksys IoT Hub ASCII banner
│       ├── config/              # Default network, wireless, dhcp, system configs
│       ├── nginx/               # Nginx server blocks & reverse proxies
│       ├── sysctl.d/            # IPv6 SLAAC & flash wear mitigation tuning
│       └── uci-defaults/        # 15-iot-storage firstboot eMMC initialization hook
├── src/
│   ├── config_manager.py        # Unified JSON configuration manager
│   ├── zigbee_coordinator.py    # Native EZSP protocol coordinator
│   └── bridge.c                 # EZSP SPI↔TCP socket bridge daemon
├── tools/
│   ├── bootstrap.sh             # Decoupled platform recovery & setup handler
│   ├── hub_ctl                  # Unified CLI control tool
│   ├── ble_ctl                  # Direct HCI BLE peripheral driver
│   ├── switchbot_ctl.py         # Raw socket SwitchBot driver
│   ├── em3581_btl_tool.c        # In-system SPI firmware bootloader for EM3581
│   └── install.sh               # Standalone deployment script
├── web/
│   ├── index.html               # Single-page WebGUI dashboard
│   ├── assets/                  # Local QRious QR-code generator (zero CDN)
│   └── cgi-bin/api.cgi          # Unified JSON REST API
├── init.d/                      # procd service management scripts
├── tests/                       # Pytest unit tests (67 passed tests)
└── README.md                    # Technical documentation
```
