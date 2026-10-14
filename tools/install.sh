#!/bin/sh
# -----------------------------------------------------------------------------
# Linksys Velop WHW03 IoT Hub - Universal Installer
# Compatible with:
#   - OpenWrt v25+ (apk-tools)
#   - OpenWrt v21/v22/v23/v24 (opkg)
# -----------------------------------------------------------------------------
set -e

DIR="$(cd "$(dirname "$0")" && pwd)"

echo "=========================================================="
echo "  Linksys Velop WHW03 IoT Hub - Installer"
echo "  Hardware Target: Linksys WHW03 V1 (IPQ4019)"
echo "=========================================================="

# 1. Detect Package Manager (apk vs opkg)
if command -v apk >/dev/null 2>&1; then
    PKG_MGR="apk"
    echo "==> Detected OpenWrt v25+ (apk package manager)"
elif command -v opkg >/dev/null 2>&1; then
    PKG_MGR="opkg"
    echo "==> Detected legacy OpenWrt (opkg package manager)"
else
    echo "==> Warning: Neither apk nor opkg found. Assuming manual environment."
    PKG_MGR="none"
fi

# 2. Install Kernel Drivers & Runtime Dependencies
if [ "$1" != "--no-deps" ]; then
    echo "==> Installing system dependencies via $PKG_MGR..."
    if [ "$PKG_MGR" = "apk" ]; then
        apk update || true
        apk add --allow-untrusted \
            kmod-spi-dev kmod-bluetooth kmod-hci-uart bluez-daemon uhttpd \
            python3 python3-pip python3-websockets python3-asyncio \
            python3-sqlite3 python3-openssl || true
    elif [ "$PKG_MGR" = "opkg" ]; then
        opkg update || true
        opkg install \
            kmod-spi-dev kmod-bluetooth kmod-hci-uart bluez-daemon uhttpd \
            python3 python3-pip python3-websockets python3-asyncio \
            python3-sqlite3 python3-openssl || true
    fi
fi

# 3. Create Target Directories
echo "==> Installing binaries and daemons..."
mkdir -p /usr/sbin /etc/init.d /root/ncp-fw /www/cgi-bin /etc

# 4. Copy Binaries
[ -f "$DIR/usr/sbin/ezsp_spi_bridge" ] && cp -f "$DIR/usr/sbin/ezsp_spi_bridge" /usr/sbin/
[ -f "$DIR/usr/sbin/em3581_btl_tool" ] && cp -f "$DIR/usr/sbin/em3581_btl_tool" /usr/sbin/
[ -f "$DIR/usr/sbin/hub_ctl" ] && cp -f "$DIR/usr/sbin/hub_ctl" /usr/sbin/
[ -f "$DIR/usr/sbin/switchbot_ctl" ] && cp -f "$DIR/usr/sbin/switchbot_ctl" /usr/sbin/
[ -f "$DIR/usr/sbin/ezsp-spi-flash" ] && cp -f "$DIR/usr/sbin/ezsp-spi-flash" /usr/sbin/
chmod +x /usr/sbin/ezsp_spi_bridge /usr/sbin/em3581_btl_tool /usr/sbin/hub_ctl \
         /usr/sbin/switchbot_ctl /usr/sbin/ezsp-spi-flash 2>/dev/null || true

# 5. Copy Init Scripts
[ -f "$DIR/etc/init.d/csr8811" ] && cp -f "$DIR/etc/init.d/csr8811" /etc/init.d/
[ -f "$DIR/etc/init.d/ezsp-bridge" ] && cp -f "$DIR/etc/init.d/ezsp-bridge" /etc/init.d/
[ -f "$DIR/etc/init.d/sinric-bridge" ] && cp -f "$DIR/etc/init.d/sinric-bridge" /etc/init.d/
[ -f "$DIR/etc/init.d/ble-bridge" ] && cp -f "$DIR/etc/init.d/ble-bridge" /etc/init.d/
chmod +x /etc/init.d/csr8811 /etc/init.d/ezsp-bridge /etc/init.d/sinric-bridge /etc/init.d/ble-bridge 2>/dev/null || true

# 6. Copy Python daemons & precompiled EM3581 firmware
[ -f "$DIR/root/sinric_hub.py" ] && cp -f "$DIR/root/sinric_hub.py" /root/
[ -f "$DIR/root/zigbee_bridge.py" ] && cp -f "$DIR/root/zigbee_bridge.py" /root/
[ -f "$DIR/root/zigbee_coordinator.py" ] && cp -f "$DIR/root/zigbee_coordinator.py" /root/
[ -f "$DIR/root/ncp-fw/NCP_SPI_EM3581_678.ebl" ] && cp -f "$DIR/root/ncp-fw/NCP_SPI_EM3581_678.ebl" /root/ncp-fw/
[ -f "$DIR/etc/sinric_config.json.example" ] && cp -n "$DIR/etc/sinric_config.json.example" /etc/sinric_config.json.example

# 7. Copy Web Dashboard & LuCI integration if present
[ -f "$DIR/www/index.html" ] && cp -f "$DIR/www/index.html" /www/
[ -f "$DIR/www/cgi-bin/api.cgi" ] && cp -f "$DIR/www/cgi-bin/api.cgi" /www/cgi-bin/
chmod +x /www/cgi-bin/api.cgi 2>/dev/null || true

if [ -d "$DIR/usr/share/luci" ]; then
    mkdir -p /usr/share/luci/menu.d /usr/share/rpcd/acl.d /www/luci-static/resources/view/iot_hub
    cp -rf "$DIR/usr/share/luci/"* /usr/share/luci/ 2>/dev/null || true
    cp -rf "$DIR/usr/share/rpcd/"* /usr/share/rpcd/ 2>/dev/null || true
    cp -rf "$DIR/www/luci-static/"* /www/luci-static/ 2>/dev/null || true
fi

# 8. Enable & Start Services
echo "==> Enabling services in procd..."
/etc/init.d/csr8811 enable
/etc/init.d/ezsp-bridge enable
/etc/init.d/sinric-bridge enable
/etc/init.d/ble-bridge enable
/etc/init.d/uhttpd enable 2>/dev/null || true

echo "==> Starting CSR8811 Bluetooth & EZSP Bridge..."
/etc/init.d/csr8811 start 2>/dev/null || true
/etc/init.d/ezsp-bridge start 2>/dev/null || true
/etc/init.d/sinric-bridge start 2>/dev/null || true

echo "=========================================================="
echo "  Linksys IoT Hub Installation Completed!"
echo "  - Web Dashboard: Available at http://<router-ip>/"
echo "  - Flash Coprocessor: em3581_btl_tool flash /root/ncp-fw/NCP_SPI_EM3581_678.ebl"
echo "  - CLI Status: hub_ctl status"
echo "=========================================================="
