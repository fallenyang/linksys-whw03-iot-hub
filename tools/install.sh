#!/bin/sh
# -----------------------------------------------------------------------------
# Linksys Velop WHW03 V1 IoT Hub Installer
# STRICT HARDWARE LOCKDOWN: Linksys Velop WHW03 V1 ONLY
# -----------------------------------------------------------------------------
set -e

DIR="$(cd "$(dirname "$0")" && pwd)"

echo "=========================================================="
echo "  Linksys Velop WHW03 V1 IoT Hub - Installer"
echo "  Hardware Target: Linksys WHW03 V1 (IPQ4019) ONLY"
echo "=========================================================="

# 1. Hardware Verification (Mandatory Safety Gate)
BOARD_ID="$(cat /tmp/sysinfo/board_name 2>/dev/null || cat /proc/device-tree/model 2>/dev/null || true)"
case "$BOARD_ID" in
    *whw03*|*WHW03*)
        echo "==> [PASS] Verified hardware model: Linksys Velop WHW03 ($BOARD_ID)"
        ;;
    *)
        echo ""
        echo "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
        echo "FATAL HARDWARE MISMATCH: INSTALLATION ABORTED"
        echo "This IoT hub package is strictly designed and pinned to"
        echo "Linksys Velop WHW03 V1 hardware. Attempting to run this on"
        echo "unsupported devices ('$BOARD_ID') may cause permanent"
        echo "hardware damage to other radios or power controllers."
        echo "!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!"
        echo ""
        exit 1
        ;;
esac

# 2. Detect Package Manager (apk vs opkg)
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
[ -f "$DIR/usr/sbin/ble_ctl" ] && cp -f "$DIR/usr/sbin/ble_ctl" /usr/sbin/
[ -f "$DIR/usr/sbin/switchbot_ctl" ] && cp -f "$DIR/usr/sbin/switchbot_ctl" /usr/sbin/
ln -sf /usr/sbin/ble_ctl /usr/sbin/switchbot_ctl 2>/dev/null || true
[ -f "$DIR/usr/sbin/ezsp-spi-flash" ] && cp -f "$DIR/usr/sbin/ezsp-spi-flash" /usr/sbin/
chmod +x /usr/sbin/ezsp_spi_bridge /usr/sbin/em3581_btl_tool /usr/sbin/hub_ctl \
         /usr/sbin/ble_ctl /usr/sbin/switchbot_ctl /usr/sbin/ezsp-spi-flash 2>/dev/null || true

# 5. Copy Init Scripts
[ -f "$DIR/etc/init.d/csr8811" ] && cp -f "$DIR/etc/init.d/csr8811" /etc/init.d/
[ -f "$DIR/etc/init.d/ezsp-bridge" ] && cp -f "$DIR/etc/init.d/ezsp-bridge" /etc/init.d/
[ -f "$DIR/etc/init.d/sinric-bridge" ] && cp -f "$DIR/etc/init.d/sinric-bridge" /etc/init.d/
[ -f "$DIR/etc/init.d/ble-bridge" ] && cp -f "$DIR/etc/init.d/ble-bridge" /etc/init.d/
[ -f "$DIR/etc/init.d/iot-storage" ] && cp -f "$DIR/etc/init.d/iot-storage" /etc/init.d/
chmod +x /etc/init.d/csr8811 /etc/init.d/ezsp-bridge /etc/init.d/sinric-bridge \
         /etc/init.d/ble-bridge /etc/init.d/iot-storage 2>/dev/null || true

# 6. Initialize eMMC Storage (/data) if partition exists
/etc/init.d/iot-storage enable 2>/dev/null || true
/etc/init.d/iot-storage start 2>/dev/null || true

# 7. Copy Python daemons & precompiled EM3581 firmware (prefer eMMC /data/iot-hub)
if grep -q " /data " /proc/mounts; then
    mkdir -p /data/iot-hub/app /data/iot-hub/firmware /data/iot-hub/www/cgi-bin /data/iot-hub/site-packages
    [ -f "$DIR/root/sinric_hub.py" ] && cp -f "$DIR/root/sinric_hub.py" /data/iot-hub/app/
    [ -f "$DIR/root/zigbee_bridge.py" ] && cp -f "$DIR/root/zigbee_bridge.py" /data/iot-hub/app/
    [ -f "$DIR/root/zigbee_coordinator.py" ] && cp -f "$DIR/root/zigbee_coordinator.py" /data/iot-hub/app/
    [ -f "$DIR/root/ncp-fw/NCP_SPI_EM3581_678.ebl" ] && cp -f "$DIR/root/ncp-fw/NCP_SPI_EM3581_678.ebl" /data/iot-hub/firmware/
    ln -sf /data/iot-hub/app/sinric_hub.py /root/sinric_hub.py
    ln -sf /data/iot-hub/app/zigbee_bridge.py /root/zigbee_bridge.py
    ln -sf /data/iot-hub/app/zigbee_coordinator.py /root/zigbee_coordinator.py
    ln -sf /data/iot-hub/firmware /root/ncp-fw
    [ -f "$DIR/www/index.html" ] && cp -f "$DIR/www/index.html" /data/iot-hub/www/
    [ -f "$DIR/www/cgi-bin/api.cgi" ] && cp -f "$DIR/www/cgi-bin/api.cgi" /data/iot-hub/www/cgi-bin/
    chmod +x /data/iot-hub/www/cgi-bin/api.cgi 2>/dev/null || true
    ln -sf /data/iot-hub/www/index.html /www/index.html
    ln -sf /data/iot-hub/www/cgi-bin/api.cgi /www/cgi-bin/api.cgi
else
    [ -f "$DIR/root/sinric_hub.py" ] && cp -f "$DIR/root/sinric_hub.py" /root/
    [ -f "$DIR/root/zigbee_bridge.py" ] && cp -f "$DIR/root/zigbee_bridge.py" /root/
    [ -f "$DIR/root/zigbee_coordinator.py" ] && cp -f "$DIR/root/zigbee_coordinator.py" /root/
    [ -f "$DIR/root/ncp-fw/NCP_SPI_EM3581_678.ebl" ] && cp -f "$DIR/root/ncp-fw/NCP_SPI_EM3581_678.ebl" /root/ncp-fw/
    [ -f "$DIR/www/index.html" ] && cp -f "$DIR/www/index.html" /www/
    [ -f "$DIR/www/cgi-bin/api.cgi" ] && cp -f "$DIR/www/cgi-bin/api.cgi" /www/cgi-bin/
    chmod +x /www/cgi-bin/api.cgi 2>/dev/null || true
fi
[ -f "$DIR/etc/sinric_config.json.example" ] && cp -n "$DIR/etc/sinric_config.json.example" /etc/sinric_config.json.example

# 8. Copy LuCI integration if present
if [ -d "$DIR/usr/share/luci" ]; then
    mkdir -p /usr/share/luci/menu.d /usr/share/rpcd/acl.d /www/luci-static/resources/view/iot_hub
    cp -rf "$DIR/usr/share/luci/"* /usr/share/luci/ 2>/dev/null || true
    cp -rf "$DIR/usr/share/rpcd/"* /usr/share/rpcd/ 2>/dev/null || true
    cp -rf "$DIR/www/luci-static/"* /www/luci-static/ 2>/dev/null || true
fi

# 9. Configure Multi-Gesture Physical WPS Button Controller
echo "==> Configuring physical WPS button gesture handler..."
mkdir -p /etc/rc.wps
[ -f "$DIR/tools/wps_button_handler.sh" ] && cp -f "$DIR/tools/wps_button_handler.sh" /etc/rc.wps/10-iot-wps
chmod +x /etc/rc.wps/10-iot-wps 2>/dev/null || true

# 10. Configure Daily Configuration & Network Snapshots (03:00 AM Cron)
echo "==> Configuring daily configuration snapshot cron job..."
mkdir -p /etc/crontabs /data/backup
if ! grep -q "hub_ctl backup" /etc/crontabs/root 2>/dev/null; then
    echo "0 3 * * * /usr/sbin/hub_ctl backup >/dev/null 2>&1" >> /etc/crontabs/root
fi
/etc/init.d/cron enable 2>/dev/null || true
/etc/init.d/cron restart 2>/dev/null || true

# 11. Enable & Start Services
echo "==> Enabling services in procd..."
/etc/init.d/iot-storage enable 2>/dev/null || true
/etc/init.d/mosquitto enable 2>/dev/null || true
/etc/init.d/csr8811 enable
/etc/init.d/ezsp-bridge enable
/etc/init.d/sinric-bridge enable
/etc/init.d/ble-bridge enable
/etc/init.d/uhttpd enable 2>/dev/null || true

echo "==> Starting Mosquitto, CSR8811 Bluetooth & EZSP Bridge..."
/etc/init.d/mosquitto start 2>/dev/null || true
/etc/init.d/csr8811 start 2>/dev/null || true
/etc/init.d/ezsp-bridge start 2>/dev/null || true
/etc/init.d/sinric-bridge start 2>/dev/null || true

echo "=========================================================="
echo "  Linksys IoT Hub Installation Completed!"
echo "  - Web Dashboard: Available at http://<router-ip>/"
echo "  - Flash Coprocessor: em3581_btl_tool flash /root/ncp-fw/NCP_SPI_EM3581_678.ebl"
echo "  - CLI Status: hub_ctl status"
echo "=========================================================="
