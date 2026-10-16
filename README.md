# Linksys Velop WHW03 Dedicated IoT Hub & Matter Gateway

This project repurposes a **Linksys Velop WHW03** mesh node into a high-performance **Bluetooth Low Energy (BLE)**, **Zigbee 3.0 Coordinator**, and **Matter / Smart Home Gateway**, featuring an immutable base OpenWrt firmware with factory-reset immunity, strict 2.4GHz RF coexistence protection, dual 5GHz Wi-Fi routing, an unmanaged 2-port Gigabit switch, and complete IPv6 GUA/ULA networking.

---

## 1. Hardware Architecture & Verification

The Linksys Velop WHW03 V1 hardware features two dedicated IoT radio co-processors in addition to its Qualcomm tri-band Wi-Fi radios:

| Subsystem | Hardware Controller | Interface / Bus | Kernel Node | Details & Firmware |
| :--- | :--- | :--- | :--- | :--- |
| **Host CPU** | Qualcomm IPQ4019 Quad-Core ARMv7 | Internal AXI | SoC | 717 MHz, 512 MB DDR3, 4 GB eMMC |
| **Zigbee 3.0** | Silicon Labs **EM3581** | SPI Controller 1 | `/dev/spidev1.0` | EZSP v8 NCP firmware, TCP bridge on port `8888` |
| **Bluetooth LE** | Qualcomm **CSR8811 A08** | BLSP1 UART2 | `/dev/ttyMSM2` | BCSP line discipline, 115200 baud, LMP 4.2 (0x2918) |
| **5GHz High Wi-Fi** | Qualcomm **QCA9886** PCIe | PCIe Bus 0 | `wlan-5gh` | Channels 100–165 (e.g. 149), 866.7 Mbps VHT80 |
| **5GHz Low Wi-Fi** | Qualcomm **IPQ4019** Integrated | SoC Radio 2 | `wlan-5gl` | Channels 36–64 (e.g. 36), 866.7 Mbps VHT80 |
| **2.4GHz Wi-Fi** | Qualcomm **IPQ4019** Integrated | SoC Radio 1 | `wlan-2g` | **Muted / Disabled by default** for Zigbee & BLE coexistence |
| **Gigabit Switch** | IPQ4019 Integrated Switch | Dual RJ45 | `br-lan` (`lan` + `wan`) | Unified 2-port Gigabit switch, default `192.168.0.1` |
| **Persistent Storage**| Onboard 4GB eMMC | MMC Host 0 | `/dev/mmcblk0p19` | 3.5 GB ext4 mounted at `/data` (Survives factory resets) |

---

## 2. Decoupled Firmware & Factory-Reset Immunity

To eliminate the need to re-flash firmware whenever Python application code or WebGUI assets are updated, the project uses a two-tier decoupled architecture:

```
┌─────────────────────────────────────────────────────────────────┐
│               Base OpenWrt Firmware (SquashFS /rom)             │
│  - Linux Kernel 6.6 / 6.12 with ext4 eMMC support               │
│  - Nginx SSL + uwsgi-cgi (Zero uhttpd)                          │
│  - BlueZ, Mosquitto, Python 3, odhcp6c, odhcpd-ipv6only         │
│  - No Firewall (-firewall4 -nftables) for zero drop overhead    │
└────────────────────────────────┬────────────────────────────────┘
                                 │
     Auto-mounts eMMC /dev/mmcblk0p19 -> /data on boot
                                 ▼
┌─────────────────────────────────────────────────────────────────┐
│           Persistent Application Storage (/data/iot-hub)        │
│  - Application code (/data/iot-hub/app/ & /src/)                │
│  - Unified Configuration (/data/iot-hub/data/config.json)       │
│  - SQLite Event History (/data/iot-hub/data/events.sqlite)      │
│  - Nginx WebGUI symlinks (/data/iot-hub/www/)                   │
│  - Platform daemons & bin links (/data/iot-hub/bin/ & init.d/)  │
└─────────────────────────────────────────────────────────────────┘
```

### Factory Reset Immunity
When an OpenWrt user runs `firstboot` or holds down the physical hardware reset button for 5 seconds, OpenWrt only formats the `/overlay` partition (`/dev/mmcblk0p16`). 

The 3.5GB persistent data partition (`/dev/mmcblk0p19`) is completely unmanaged by OpenWrt's factory reset routines. On first boot following a reset:
1. `/etc/uci-defaults/15-iot-storage` mounts `/dev/mmcblk0p19` to `/data`.
2. It invokes [`tools/bootstrap.sh`](tools/bootstrap.sh).
3. `bootstrap.sh` automatically restores Python path links (`.pth`), symlinks binaries to `/usr/sbin`, links init scripts to `/etc/init.d`, hooks the WebGUI into Nginx, re-mutes the 2.4GHz radio, enforces the `linksys-iot-hub` hostname, and starts all platform daemons.

---

## 3. RF Coexistence & Dual 5GHz Wi-Fi Routing

### The 2.4GHz Interference Problem
On the Linksys WHW03 mainboard, the high-power IPQ4019 2.4GHz Wi-Fi transmitter is located directly adjacent to the Silicon Labs EM3581 Zigbee coordinator (IEEE 802.15.4) and the Qualcomm CSR8811 Bluetooth transceiver (BLE 5.0). Running 2.4GHz Wi-Fi causes packet de-sensing, elevated noise floors, and dropped beacon frames for Zigbee and BLE.

### The Solution: Hardware-Level Wi-Fi Muting & Dual 5GHz Routing
- **2.4GHz Radio Disabled by Default:** In both [`image_files/etc/config/wireless`](image_files/etc/config/wireless) and [`tools/bootstrap.sh`](tools/bootstrap.sh), `wireless.radio1.disabled='1'` is permanently enforced.
- **Dual 5GHz Simultaneous Scanning:** The WebGUI and [`web/cgi-bin/api.cgi`](web/cgi-bin/api.cgi) scan both 5GHz radios simultaneously:
  - Channels $\ge 100$: Automatically routed through `radio0` (`wlan-5gh`, QCA9886 PCIe High-Band).
  - Channels $36 \le \text{channel} \le 64$: Automatically routed through `radio2` (`wlan-5gl`, IPQ4019 integrated Low-Band).
- **Zero RF Collisions:** Zigbee 3.0 and BLE operate in an unpolluted 2.4GHz ISM band with maximum reception sensitivity and transmission range.

---

## 4. Unified 2-Port Gigabit Switch & Subnet Safety

### Bridging the 2 Physical RJ45 Jacks (`br-lan`)
Unlike a traditional perimeter router with separate WAN and LAN ports, the Linksys IoT Hub operates as an appliance bridge. Both physical Ethernet ports (`lan` and `wan`) are bridged into `br-lan`:
- **Unmanaged 2-Port Switch:** Both RJ45 ports are interchangeable and switched at 1 Gbps wire speed in the IPQ4019 hardware switch fabric.
- **Passthrough Connectivity:** Users can plug the home network uplink into *either* port, and connect a secondary wired IoT device (e.g. Philips Hue Bridge, Lutron Caséta, Smart TV, or PC) into the *other* port.

### Preventing Subnet Collisions (`192.168.0.1`)
Most home gateway routers (such as eero Pro 6E, ASUS, Netgear, and ISP modems) assign LAN subnets in `192.168.1.0/24`. The IoT Hub's bridge defaults to **`192.168.0.1/24`** with an isolated DHCP pool (`192.168.0.100–150`). When plugged into an existing home network, `br-lan` operates without conflicting with upstream `192.168.1.1` gateways.

---

## 5. Complete IPv6 Architecture (Matter & ZeroConf Ready)

Matter is built strictly on top of IPv6; it does not support IPv4. To guarantee seamless zero-configuration pairing with Matter controllers (Apple HomePod, Amazon Echo, Google Nest, eero Pro 6E):

- **Dual-Stack IPv6 Client Support:** Both wired switch (`lan6`) and 5GHz Wi-Fi (`wwan6`) run OpenWrt's `odhcp6c` client with `proto 'dhcpv6'` and `reqaddress 'try'`.
- **Global & Local Addresses:** The hub automatically retrieves Global Unicast Addresses (GUA `2001:...`) and Unique Local Addresses (ULA `fd82:...`) from the home router.
- **Kernel SLAAC Routing:** Enabled via sysctl `net.ipv6.conf.all.accept_ra = 2`, allowing automatic Stateless Address Autoconfiguration.
- **mDNS Multicast Transparency:** Matter ZeroConf discovery (`ff02::fb:5353`) and commissioning on UDP port `5540` communicate unimpeded.

---

## 6. Base OpenWrt Optimizations

The base firmware image built via GitHub Actions incorporates several optimizations:

- **Nginx Replacing uhttpd:** Replaced `uhttpd` with `nginx-ssl`, `uwsgi`, and `uwsgi-cgi-plugin`, supporting HTTP/2, gzip compression, and pre-configured WebSocket reverse proxies for Matterbridge (`/matter/`) and Zigbee2MQTT (`/z2m/`).
- **Firewall Elimination:** Stripped `-firewall4` and `-nftables-json`. Because the IoT hub sits behind the home router's perimeter, eliminating the firewall removes packet inspection overhead, frees conntrack RAM, and prevents dropped Matter/mDNS discovery packets.
- **Kernel Flash Longevity:** Tuned sysctl parameters (`vm.swappiness = 10`, `vm.dirty_ratio = 10`, `fs.inotify.max_user_watches = 16384`, `net.core.somaxconn = 1024`).
- **Brand Cleanliness:** Removed all legacy ImmortalWrt references across system hostname (`linksys-iot-hub`), description, and ASCII banner.

---

## 7. CSR8811 Bluetooth Subsystem Bring-up Journey

Bringing up the onboard Qualcomm CSR8811 Bluetooth controller on modern OpenWrt / Linux kernels presented unique hardware and protocol challenges:

### Challenge 1: The "Silent" BLSP1 UART Port (`/dev/ttyMSM2`)
- **Symptom:** During initial boot on modern OpenWrt (Linux 6.6 / 6.12), the serial device `/dev/ttyMSM2` (BLSP1 UART2 at MMIO `0x78b0000`, IRQ 33) would refuse all I/O or freeze `hciattach`.
- **Root Cause:** Qualcomm's clock controller (`gcc-ipq4019`) did not initialize `blsp1_uart2_apps_clk_src` because BLSP1 UART2 lacked an active clock consumer in the upstream DTS.
- **Solution:** An unbind/bind driver cycle re-registers the clock tree and brings up the peripheral cleanly:
  ```sh
  echo -n "78b0000.serial" > /sys/bus/platform/drivers/msm_serial/unbind
  echo -n "78b0000.serial" > /sys/bus/platform/drivers/msm_serial/bind
  ```
  This creates `/dev/ttyMSM2` with `uartclk = 1843200`.

### Challenge 2: Hardware Reset and Power Sequencing
- **GPIO Line:** The CSR8811 reset pin is routed to SoC GPIO 60 (Linux line `572` in `gpiochip512`).
- **Sequencing:** To ensure the chip boots from its ROM state:
  ```sh
  echo 572 > /sys/class/gpio/export
  echo out > /sys/class/gpio/gpio572/direction
  echo 0 > /sys/class/gpio/gpio572/value && sleep 0.1
  echo 1 > /sys/class/gpio/gpio572/value && sleep 0.2
  ```

### Challenge 3: Transport Protocol (BCSP) & PSKey Calibration
- **Protocol:** The CSR8811 communicates via **BCSP (BlueCore Serial Protocol)** with CRC encapsulation, not 4-wire H4:
  ```sh
  /usr/bin/hciattach /dev/ttyMSM2 bcsp 115200 noflow
  ```
- **Radio Calibration:** To enable full LE reception, factory calibration is loaded using Linksys FCC parameters via `bccmd`:
  ```sh
  /usr/bin/bccmd -t HCI -d hci<idx> -b 115200 psload --reset /etc/psr_v1/pb-234-csr8x11-rev2.FCC.psr
  ```
  *(Without calibration, the chip accepts HCI commands but cannot receive LE advertising reports).*

---

## 8. BLE & Zigbee 3.0 Device Integration

### SwitchBot BLE Integration
- **SwitchBot Bot (`WoHand`):** Operates under GATT service `cba20d00-224d-11e6-9fb8-0002a5d5c51b`. Writes target value handle `0x0013` (Press: `57 01 00`, Turn ON: `57 01 01`, Turn OFF: `57 01 02`).
- **SwitchBot Motion Sensor (`WoSensor`):** Broadcasts telemetry beacons under UUID `0xFD3D`. PIR motion status is decoded in real-time from Byte 1 Bit 6 (`0x40`).

### Zigbee 3.0 Coordinator (EM3581 / EZSP v8)
- Communicates via SPI (`/dev/spidev1.0`) bridged over TCP port `8888` via `/usr/sbin/ezsp_spi_bridge`.
- Automatically forms and maintains a Zigbee 3.0 mesh with dynamic EZSP v8 16-bit framing, persistent child tables, and standard ZCL cluster support (`0x0006` On/Off, `0x0012` Multistate, `0x0406` Occupancy, `0x0500` IAS Zone).

---

## 9. Unified Dynamic Configuration & Web Dashboard

### Unified Configuration (`/data/iot-hub/data/config.json`)
All device registries, RF coexistence parameters, cloud tokens, network settings, and automation rules are unified in [`src/config_manager.py`](src/config_manager.py):
- Zero hardcoded mock devices; starts with a completely clean registry.
- Thread-safe, atomic file writing with automatic directory creation.

### Modern Web Dashboard (`http://192.168.0.1/`)
A single-page application served via Nginx without external CDN dependencies:
- **Dashboard:** Real-time Matter fabric status with dynamic QR code generation, radio telemetry, dual IPv4/IPv6 address badges, and CPU/memory gauges.
- **Devices:** Unified view of BLE and Zigbee devices with instant pairing modals and state toggling.
- **Automations:** Rule engine for local cross-protocol automations (e.g. Zigbee button click triggering SwitchBot BLE actuation).
- **Services:** Toggle and configure Sinric Pro, Matterbridge, Zigbee2MQTT, and Home Assistant discovery.
- **Settings:** Dual 5GHz Wi-Fi scanner and joiner with band indicators (`5GHz High` vs `5GHz Low`), IP assignment (Static / DHCP), and live system logs.

---

## 10. Local MQTT, Home Assistant Discovery & Sinric Pro

```
[ Alexa / Google Home ]
          │ (Free Cloud Voice Skills)
          ▼
   [ Sinric Pro Cloud ]
          │ (WebSocket wss://ws.sinric.pro)
          ▼
┌────────────────────────────────────────────────────────┐
│             Linksys Velop WHW03 IoT Hub                │
│                                                        │
│  ┌────────────────────┐      ┌──────────────────────┐  │
│  │  Silicon Labs NCP  │      │ Qualcomm CSR8811 BLE │  │
│  │   Zigbee 3.0       │      │  SwitchBot / Sensors │  │
│  └─────────┬──────────┘      └──────────┬───────────┘  │
│            └────────────┬───────────────┘              │
│                         ▼                              │
│              Local Mosquitto Broker                    │
│             (Port 1883 / HA Discovery)                 │
└─────────────────────────┬──────────────────────────────┘
                          │ (Local LAN MQTT)
                          ▼
            [ Home Assistant Instance ]
```

- **Dual-Stack Decoupling:** Even if internet connectivity drops, all sensor events stream locally over MQTT (`127.0.0.1:1883`).
- **Home Assistant Auto-Discovery:** Publishes MQTT discovery topics on startup (`homeassistant/switch/...`, `homeassistant/binary_sensor/...`).
- **Sinric Pro Cloud Bridge:** Free integration with Alexa and Google Home without requiring external subscription services.

---

## 11. Multi-Gesture Physical WPS Button Integration

The physical button on the WHW03 base is handled by `/etc/rc.wps/10-iot-wps`:

| Gesture Duration | Action Triggered | Indicator LED Behavior |
| :--- | :--- | :--- |
| **Short Click (< 3s)** | Open Zigbee Pairing Window (180s) | Breathing blue LED pulsing |
| **Medium Hold (3s - 7s)**| Re-scan BLE Peripherals & Refresh Cache | Rapid blinking blue LED for 3s |
| **Long Hold (>= 8s)** | Soft Restart of Platform Daemons | Solid red LED transitioning to blue |

---

## 12. Automated Verification & Testing

Every commit and build is verified against a strict automated testing and linting suite:
- **Unit Tests:** 67 tests passing (`pytest tests/`) covering `config_manager`, dual 5GHz auto-routing, BLE drivers, Zigbee coordinators, and API handlers.
- **Code Quality:** Python checks with `ruff check` and `ruff format`, JavaScript checks with `biome check`, and shell checks with `shellcheck`.

---

## 13. Building & Installation Guide

### Option 1: Base Firmware Image (Recommended for Fresh Nodes)
The GitHub Actions workflow [`.github/workflows/build-firmware.yml`](.github/workflows/build-firmware.yml) produces:
- `openwrt-*-squashfs-factory.bin` (for flashing from OEM Linksys firmware)
- `openwrt-*-squashfs-sysupgrade.bin` (for upgrading existing OpenWrt)

The base image includes Nginx, ext4 eMMC support, Mosquitto, odhcp6c, Python 3, BlueZ, pre-configured 2.4GHz mute, and the unified 2-port switch bridge.

### Option 2: Standalone Package (Existing OpenWrt Nodes)
To install the application package onto an existing OpenWrt installation on WHW03:
```sh
# Copy package bundle to router
tar -czf linksys-iot-hub.tar.gz tools/ src/ init.d/ web/ firmware/
scp -O linksys-iot-hub.tar.gz root@<ROUTER_IP>:/tmp/

# Extract and install
ssh root@<ROUTER_IP> "cd /tmp && tar -xzf linksys-iot-hub.tar.gz && ./tools/install.sh"
```

---

## 14. Project Structure

```
linksys-iot-hub/
├── .github/workflows/
│   └── build-firmware.yml     # CI: base firmware imagebuilder & package builds
├── image_files/               # Base OpenWrt rootfs overlay
│   └── etc/
│       ├── banner             # Clean Linksys IoT Hub ASCII banner
│       ├── config/            # Base network, wireless, dhcp, system configs
│       ├── nginx/             # Nginx configuration & reverse proxies
│       ├── sysctl.d/          # Flash wear & IPv6 SLAAC system tuning
│       └── uci-defaults/      # 15-iot-storage firstboot eMMC initialization
├── src/
│   ├── config_manager.py      # Unified JSON configuration store
│   ├── zigbee_coordinator.py  # Standalone Zigbee 3.0 coordinator (bellows)
│   └── bridge.c               # EZSP SPI↔TCP bridge daemon
├── tools/
│   ├── bootstrap.sh           # Decoupled platform recovery & setup handler
│   ├── hub_ctl                # Unified CLI controller
│   ├── ble_ctl                # Bluetooth Low Energy CLI driver
│   ├── switchbot_ctl.py       # Raw HCI SwitchBot Bot/Sensor driver
│   └── install.sh             # Universal deployment script
├── web/
│   ├── index.html             # Single-page WebGUI dashboard
│   ├── assets/                # Local QRious QR-code generator (zero CDN)
│   └── cgi-bin/api.cgi        # Unified JSON REST API
├── init.d/                    # Service procd scripts (csr8811, ezsp, mosquitto...)
├── tests/                     # Comprehensive pytest unit test suite (67 tests)
└── README.md                  # This document
```

---

## License

See repository for license details. Hardware-specific calibration profiles (`/etc/psr_v1/*.psr`) belong to their respective vendor and are loaded at runtime.
