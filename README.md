# Linksys WHW03 Dedicated BLE & Zigbee IoT Hub

This project repurposes a **Linksys Velop WHW03** mesh router running **ImmortalWrt 24.10 / Linux 6.6** into a dedicated **BLE (Bluetooth Low Energy) and Zigbee Smart Home Coordinator & Hub**.

## Hardware Discovered & Verified
- **SoC:** Qualcomm IPQ4019 Quad-Core ARM Cortex-A7 (717 MHz)
- **RAM:** 512 MB DDR3 (360+ MB available)
- **Storage:** 4 GB eMMC (3.1 GB free on `/mnt/mmcblk0p19`)
- **Zigbee Radio:** Silicon Labs **EM3581** on SPI (`/dev/spidev1.0`, `silabs,em3581` DT node)
- **BLE Radio:** Qualcomm **CSR8811** on UART (`/dev/ttyMSM1`, `hci_uart` module)
- **Networking:** Dual Gigabit Ethernet

## Objectives
1. Disable all router/firewall/AP functions to dedicate 100% of the hardware to IoT services.
2. Initialize and attach the CSR8811 BLE radio (`hci0`).
3. Connect and interface with the EM3581 Zigbee coordinator over SPI via EZSP.
4. Expose BLE and Zigbee telemetry over local LAN (MQTT / TCP Socket / Sinric Pro).
