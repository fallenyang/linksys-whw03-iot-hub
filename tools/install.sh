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
echo "==> Preparing eMMC persistent directories and rootfs links..."
mkdir -p /usr/sbin /etc/init.d /www/cgi-bin /www/assets /data/iot-hub

# 4. Copy Base Init Script for early storage mount
if [ -f "$DIR/init.d/iot-storage" ]; then
    cp -f "$DIR/init.d/iot-storage" /etc/init.d/
elif [ -f "$DIR/etc/init.d/iot-storage" ]; then
    cp -f "$DIR/etc/init.d/iot-storage" /etc/init.d/
fi
chmod +x /etc/init.d/iot-storage 2>/dev/null || true
/etc/init.d/iot-storage enable 2>/dev/null || true
/etc/init.d/iot-storage start 2>/dev/null || true

# 5. Populate Decoupled Platform on /data/iot-hub
if grep -q " /data " /proc/mounts; then
    mkdir -p /data/iot-hub/bin /data/iot-hub/init.d /data/iot-hub/app \
             /data/iot-hub/src /data/iot-hub/firmware /data/iot-hub/www/cgi-bin \
             /data/iot-hub/www/assets /data/iot-hub/site-packages /data/iot-hub/data

    # Install bootstrap handler
    if [ -f "$DIR/tools/bootstrap.sh" ]; then
        cp -f "$DIR/tools/bootstrap.sh" /data/iot-hub/bootstrap.sh
    elif [ -f "$DIR/bootstrap.sh" ]; then
        cp -f "$DIR/bootstrap.sh" /data/iot-hub/bootstrap.sh
    fi
    chmod +x /data/iot-hub/bootstrap.sh 2>/dev/null || true

    # Binaries
    for bin in ezsp_spi_bridge em3581_btl_tool theengs_decoder hub_ctl ble_ctl switchbot_ctl ezsp-spi-flash; do
        if [ -f "$DIR/build/$bin" ]; then
            cp -f "$DIR/build/$bin" /data/iot-hub/bin/
        elif [ -f "$DIR/usr/sbin/$bin" ]; then
            cp -f "$DIR/usr/sbin/$bin" /data/iot-hub/bin/
        elif [ -f "$DIR/tools/$bin" ]; then
            cp -f "$DIR/tools/$bin" /data/iot-hub/bin/
        elif [ -f "$DIR/tools/$bin.py" ]; then
            cp -f "$DIR/tools/$bin.py" "/data/iot-hub/bin/$bin"
        elif [ -f "$DIR/$bin" ]; then
            cp -f "$DIR/$bin" /data/iot-hub/bin/
        fi
        [ -f "/data/iot-hub/bin/$bin" ] && chmod +x "/data/iot-hub/bin/$bin" 2>/dev/null || true
    done
    ln -sf ble_ctl /data/iot-hub/bin/switchbot_ctl 2>/dev/null || true
    
    if [ -f "$DIR/build/libtheengs_decoder.so" ]; then
        cp -f "$DIR/build/libtheengs_decoder.so" /data/iot-hub/bin/
    elif [ -f "$DIR/usr/lib/libtheengs_decoder.so" ]; then
        cp -f "$DIR/usr/lib/libtheengs_decoder.so" /data/iot-hub/bin/
    fi
    [ -f /data/iot-hub/bin/libtheengs_decoder.so ] && ln -sf /data/iot-hub/bin/libtheengs_decoder.so /usr/lib/ 2>/dev/null || true

    # Init scripts
    for svc in csr8811 ezsp-bridge hub-core ble-bridge sinric-bridge matterbridge zigbee2mqtt iot-storage; do
        if [ -f "$DIR/init.d/$svc" ]; then
            cp -f "$DIR/init.d/$svc" /data/iot-hub/init.d/
        elif [ -f "$DIR/etc/init.d/$svc" ]; then
            cp -f "$DIR/etc/init.d/$svc" /data/iot-hub/init.d/
        fi
        [ -f "/data/iot-hub/init.d/$svc" ] && chmod +x "/data/iot-hub/init.d/$svc" 2>/dev/null || true
    done

    # Python apps and core sources
    [ -f "$DIR/bridge/hub_core.py" ] && cp -f "$DIR/bridge/hub_core.py" /data/iot-hub/app/
    [ -f "$DIR/root/hub_core.py" ] && cp -f "$DIR/root/hub_core.py" /data/iot-hub/app/
    [ -f "$DIR/bridge/ble_bridge.py" ] && cp -f "$DIR/bridge/ble_bridge.py" /data/iot-hub/app/
    [ -f "$DIR/root/ble_bridge.py" ] && cp -f "$DIR/root/ble_bridge.py" /data/iot-hub/app/
    [ -f "$DIR/bridge/theengs_decoder.py" ] && cp -f "$DIR/bridge/theengs_decoder.py" /data/iot-hub/app/
    [ -f "$DIR/root/theengs_decoder.py" ] && cp -f "$DIR/root/theengs_decoder.py" /data/iot-hub/app/
    [ -f "$DIR/services/sinric_service.py" ] && cp -f "$DIR/services/sinric_service.py" /data/iot-hub/app/
    [ -f "$DIR/root/sinric_service.py" ] && cp -f "$DIR/root/sinric_service.py" /data/iot-hub/app/
    [ -f "$DIR/sinric_bridge/sinric_hub.py" ] && cp -f "$DIR/sinric_bridge/sinric_hub.py" /data/iot-hub/app/
    [ -f "$DIR/root/sinric_hub.py" ] && cp -f "$DIR/root/sinric_hub.py" /data/iot-hub/app/
    [ -f "$DIR/sinric_bridge/zigbee_bridge.py" ] && cp -f "$DIR/sinric_bridge/zigbee_bridge.py" /data/iot-hub/app/
    [ -f "$DIR/root/zigbee_bridge.py" ] && cp -f "$DIR/root/zigbee_bridge.py" /data/iot-hub/app/
    [ -f "$DIR/src/zigbee_coordinator.py" ] && cp -f "$DIR/src/zigbee_coordinator.py" /data/iot-hub/app/
    [ -f "$DIR/root/zigbee_coordinator.py" ] && cp -f "$DIR/root/zigbee_coordinator.py" /data/iot-hub/app/
    [ -f "$DIR/src/config_manager.py" ] && cp -f "$DIR/src/config_manager.py" /data/iot-hub/src/
    [ -f "$DIR/root/config_manager.py" ] && cp -f "$DIR/root/config_manager.py" /data/iot-hub/src/
    [ -f "$DIR/firmware/NCP_SPI_EM3581_678.ebl" ] && cp -f "$DIR/firmware/NCP_SPI_EM3581_678.ebl" /data/iot-hub/firmware/
    [ -f "$DIR/root/ncp-fw/NCP_SPI_EM3581_678.ebl" ] && cp -f "$DIR/root/ncp-fw/NCP_SPI_EM3581_678.ebl" /data/iot-hub/firmware/

    # Web Dashboard and API
    [ -f "$DIR/web/index.html" ] && cp -f "$DIR/web/index.html" /data/iot-hub/www/
    [ -f "$DIR/www/index.html" ] && cp -f "$DIR/www/index.html" /data/iot-hub/www/
    [ -f "$DIR/web/cgi-bin/api.cgi" ] && cp -f "$DIR/web/cgi-bin/api.cgi" /data/iot-hub/www/cgi-bin/
    [ -f "$DIR/www/cgi-bin/api.cgi" ] && cp -f "$DIR/www/cgi-bin/api.cgi" /data/iot-hub/www/cgi-bin/
    chmod +x /data/iot-hub/www/cgi-bin/api.cgi 2>/dev/null || true
    [ -d "$DIR/web/assets" ] && cp -rf "$DIR/web/assets/"* /data/iot-hub/www/assets/ 2>/dev/null || true
    [ -d "$DIR/www/assets" ] && cp -rf "$DIR/www/assets/"* /data/iot-hub/www/assets/ 2>/dev/null || true

    # Execute platform bootstrap to wire symlinks and launch services
    echo "==> Executing /data/iot-hub/bootstrap.sh..."
    /data/iot-hub/bootstrap.sh start || true
fi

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
if [ -f "$DIR/tools/wps_button_handler.sh" ]; then
    cp -f "$DIR/tools/wps_button_handler.sh" /etc/rc.wps/10-iot-wps
elif [ -f "$DIR/wps_button_handler.sh" ]; then
    cp -f "$DIR/wps_button_handler.sh" /etc/rc.wps/10-iot-wps
fi
chmod +x /etc/rc.wps/10-iot-wps 2>/dev/null || true


# 11. Enable & Start Services
echo "==> Enabling services in procd..."
/etc/init.d/iot-storage enable 2>/dev/null || true
/etc/init.d/mosquitto enable 2>/dev/null || true
/etc/init.d/csr8811 enable
/etc/init.d/ezsp-bridge enable
/etc/init.d/hub-core enable
/etc/init.d/ble-bridge enable
/etc/init.d/sinric-bridge enable
/etc/init.d/uhttpd enable 2>/dev/null || true

echo "==> Starting Mosquitto, Bluetooth, Zigbee & Hub Core daemons..."
/etc/init.d/mosquitto start 2>/dev/null || true
/etc/init.d/csr8811 start 2>/dev/null || true
/etc/init.d/ezsp-bridge start 2>/dev/null || true
/etc/init.d/hub-core start 2>/dev/null || true
/etc/init.d/ble-bridge start 2>/dev/null || true
/etc/init.d/sinric-bridge start 2>/dev/null || true

echo "=========================================================="
echo "  Linksys IoT Hub Installation Completed!"
echo "  - Web Dashboard: Available at http://<router-ip>/"
echo "  - Flash Coprocessor: em3581_btl_tool flash /root/ncp-fw/NCP_SPI_EM3581_678.ebl"
echo "  - CLI Status: hub_ctl status"
echo "=========================================================="
