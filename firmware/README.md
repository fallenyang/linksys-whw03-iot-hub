# Comprehensive Router & EM3581 Chip Firmware Flashing Guide

This guide details the complete process for updating both the **OpenWrt Host Router** and the embedded **Silicon Labs EM3581 Zigbee Coprocessor Chip**.

> [!IMPORTANT]
> ### 📌 TARGET HARDWARE: SPECIFICALLY FOR WHW03 V1
> This guide and the pin assignments are **specifically intended for Linksys Velop WHW03 V1**. Do not drive GPIO 29 on V1 boards (eMMC storage bus).

> [!CAUTION]
> ### ⚠️ DISCLAIMER & NO LIABILITY
> **USE AT YOUR OWN RISK.** Flashing hardware coprocessors carries inherent risks. The authors and contributors are not responsible for any damage, hardware failure, bricked devices, data loss, or other issues caused by following this guide.

---

## 🧭 Part 1: Updating the Host Router (OpenWrt)

### 1. Target Hardware & Images (Included in this directory)
* **Supported Models**: Linksys Velop WHW03 V1 (Qualcomm IPQ4019).
* **Factory Install Image**: `firmware/openwrt-ipq40xx-generic-linksys_whw03-squashfs-factory.bin` (for stock Linksys firmware).
* **Sysupgrade Image**: `firmware/openwrt-ipq40xx-generic-linksys_whw03-squashfs-sysupgrade.bin` (for existing OpenWrt).

### 2. Router Kernel & Module Prerequisites
Once booted into OpenWrt, install the required SPI character device driver:
```bash
# SSH into router
ssh root@<ROUTER_IP>

# Install SPI userspace dev module
opkg update
opkg install kmod-spidev
```

Verify that `/dev/spidev1.0` is active:
```bash
ls -l /dev/spidev1.0
# crw------- 1 root root 153, 0 /dev/spidev1.0
```

---

## ⚡ Part 2: Upgrading the Silicon Labs EM3581 Chip (EZSP v4 ➔ EZSP v8)

### 1. Why Update the EM3581 Chip?
* **Stock Firmware**: EmberZNet `5.7.3.0` (EZSP v4).
* **The Problem**: Stock firmware contains an unfixable cryptographic association bug (`Status 0xAD`) that prevents modern Zigbee 3.0 devices (IKEA TRADFRI, Philips Hue, Aqara) from receiving network encryption keys.
* **The Solution**: Upgrade to **EmberZNet 6.7.8.0 Build 373 (EZSP v8)**, which provides full Zigbee 3.0 standard compliance.

---

### 2. Files Required for Flashing

| File Name | Description | Source / Location |
| :--- | :--- | :--- |
| **`NCP_SPI_EM3581_678.ebl`** | Silicon Labs EmberZNet 6.7.8.0 NCP SPI application image for EM3581. | Silicon Labs Simplicity Studio / Gecko SDK 2.7 or prebuilt repository release. |
| **`ezsp-spi-flash`** | OpenWrt SPI flashing tool script. | Included in `/usr/sbin/ezsp-spi-flash` on the router. |
| **`zbroot.tar.gz`** | Minimal vendor runtime containing Silicon Labs `TestNCP_SPI` (EBL bootloader XMODEM-over-SPI engine). | Extracted from stock firmware rootfs or vendor recovery image. |

---

### 3. Step-by-Step Chip Flashing Commands

1. **Copy the firmware image to the router**:
   ```bash
   scp -O NCP_SPI_EM3581_678.ebl root@<ROUTER_IP>:/root/ncp-fw/
   ```

2. **Stop running bridge daemons**:
   ```bash
   ssh root@<ROUTER_IP>
   killall -9 ezsp_spi_bridge 2>/dev/null || true
   /etc/init.d/ezsp-bridge stop 2>/dev/null || true
   ```

3. **Execute the SPI Flash Utility**:
   ```bash
   ezsp-spi-flash /root/ncp-fw/NCP_SPI_EM3581_678.ebl
   ```

4. **Flashing Progress Output**:
   ```
   ==> board Linksys WHW03 (hardware revision 1): nWAKE=55 nCS=56
   ==> transferring (do not interrupt once it reports a size)
   Starting bootloader communications...
   EBL upload: 100% complete
   Flashing successful!
   ==> checking the radio:
   EmberZNet version: 6.7.8.0 build 373 (EZSP v8)
   EUI64: 00:0D:6F:00:00:00:00:01
   ```

---

## 🛡️ Bootloader & Flash Safety / Recovery

* **Standalone Bootloader Protection**:
  * The EM3581 standalone bootloader lives in a dedicated, hardware-protected flash region (`0x08000000 - 0x08003FFF`) that cannot be overwritten by application `.ebl` images.
  * If a transfer is interrupted or corrupted, the bootloader remains intact and automatically restarts in recovery mode upon the next hardware reset (`nWAKE` asserted).
  * You can re-flash the `.ebl` image at any time without risk of hard-bricking the coprocessor.
