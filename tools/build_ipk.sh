#!/bin/bash
set -e

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BUILD_DIR="$REPO_DIR/build/packages"
rm -rf "$BUILD_DIR"
mkdir -p "$BUILD_DIR"

echo "==> 1. Compiling static ARM binaries & Theengs Decoder if needed..."
mkdir -p "$REPO_DIR/build"
if [ ! -f "$REPO_DIR/build/ezsp_spi_bridge" ]; then
    zig cc -target arm-linux-musleabihf -O2 -s -static "$REPO_DIR"/src/*.c -o "$REPO_DIR/build/ezsp_spi_bridge"
fi
if [ ! -f "$REPO_DIR/build/em3581_btl_tool" ]; then
    zig cc -target arm-linux-musleabihf -O2 -s -static -I"$REPO_DIR/src" \
        "$REPO_DIR"/src/gpio.c "$REPO_DIR"/src/spi.c "$REPO_DIR"/src/config.c "$REPO_DIR"/src/board.c \
        "$REPO_DIR"/tools/em3581_btl_tool.c -o "$REPO_DIR/build/em3581_btl_tool"
fi
if [ ! -f "$REPO_DIR/build/theengs_decoder" ]; then
    zig c++ -target arm-linux-musleabihf -O2 -s -static -std=c++17 \
        -I"$REPO_DIR/src/theengs" -I"$REPO_DIR/src/theengs/arduino_json/src" \
        "$REPO_DIR/src/theengs/decoder.cpp" "$REPO_DIR/src/theengs/main.cpp" \
        -o "$REPO_DIR/build/theengs_decoder"
fi
if [ ! -f "$REPO_DIR/build/libtheengs_decoder.so" ]; then
    zig c++ -target arm-linux-musleabihf -O2 -s -shared -fPIC -std=c++17 \
        -I"$REPO_DIR/src/theengs" -I"$REPO_DIR/src/theengs/arduino_json/src" \
        "$REPO_DIR/src/theengs/decoder.cpp" "$REPO_DIR/src/theengs/c_api.cpp" \
        -o "$REPO_DIR/build/libtheengs_decoder.so"
fi

echo "==> 2. Building linksys-iot-hub.ipk..."
PKG_TMP="$(mktemp -d)"
DATA_DIR="$PKG_TMP/data"
CTRL_DIR="$PKG_TMP/control"

mkdir -p "$DATA_DIR/usr/sbin" "$DATA_DIR/usr/lib" "$DATA_DIR/etc/init.d" "$DATA_DIR/root/ncp-fw" \
         "$DATA_DIR/www/cgi-bin" "$DATA_DIR/etc" "$CTRL_DIR"

# Install binaries and scripts
cp "$REPO_DIR/build/ezsp_spi_bridge" "$DATA_DIR/usr/sbin/"
chmod 755 "$DATA_DIR/usr/sbin/ezsp_spi_bridge"

cp "$REPO_DIR/build/em3581_btl_tool" "$DATA_DIR/usr/sbin/"
chmod 755 "$DATA_DIR/usr/sbin/em3581_btl_tool"

cp "$REPO_DIR/build/theengs_decoder" "$DATA_DIR/usr/sbin/"
chmod 755 "$DATA_DIR/usr/sbin/theengs_decoder"

cp "$REPO_DIR/build/libtheengs_decoder.so" "$DATA_DIR/usr/lib/"
chmod 755 "$DATA_DIR/usr/lib/libtheengs_decoder.so"

cp "$REPO_DIR/tools/hub_ctl" "$DATA_DIR/usr/sbin/"
chmod 755 "$DATA_DIR/usr/sbin/hub_ctl"

cp "$REPO_DIR/tools/ble_ctl.py" "$DATA_DIR/usr/sbin/ble_ctl"
chmod 755 "$DATA_DIR/usr/sbin/ble_ctl"
ln -sf ble_ctl "$DATA_DIR/usr/sbin/switchbot_ctl"

cp "$REPO_DIR/tools/ezsp-spi-flash" "$DATA_DIR/usr/sbin/"
chmod 755 "$DATA_DIR/usr/sbin/ezsp-spi-flash"

# Init scripts
cp "$REPO_DIR/init.d/ezsp-bridge" "$DATA_DIR/etc/init.d/"
chmod 755 "$DATA_DIR/etc/init.d/ezsp-bridge"

cp "$REPO_DIR/init.d/hub-core" "$DATA_DIR/etc/init.d/"
chmod 755 "$DATA_DIR/etc/init.d/hub-core"

cp "$REPO_DIR/init.d/ble-bridge" "$DATA_DIR/etc/init.d/"
chmod 755 "$DATA_DIR/etc/init.d/ble-bridge"

cp "$REPO_DIR/init.d/sinric-bridge" "$DATA_DIR/etc/init.d/"
chmod 755 "$DATA_DIR/etc/init.d/sinric-bridge"

cp "$REPO_DIR/init.d/matterbridge" "$DATA_DIR/etc/init.d/"
chmod 755 "$DATA_DIR/etc/init.d/matterbridge"

cp "$REPO_DIR/init.d/zigbee2mqtt" "$DATA_DIR/etc/init.d/"
chmod 755 "$DATA_DIR/etc/init.d/zigbee2mqtt"

cp "$REPO_DIR/init.d/csr8811" "$DATA_DIR/etc/init.d/"
chmod 755 "$DATA_DIR/etc/init.d/csr8811"

cp "$REPO_DIR/init.d/iot-storage" "$DATA_DIR/etc/init.d/"
chmod 755 "$DATA_DIR/etc/init.d/iot-storage"

# Physical WPS button multi-gesture handler
mkdir -p "$DATA_DIR/etc/rc.wps"
cp "$REPO_DIR/tools/wps_button_handler.sh" "$DATA_DIR/etc/rc.wps/10-iot-wps"
chmod 755 "$DATA_DIR/etc/rc.wps/10-iot-wps"

# Python daemons & firmware
cp "$REPO_DIR/bridge/hub_core.py" "$DATA_DIR/root/"
chmod 755 "$DATA_DIR/root/hub_core.py"

cp "$REPO_DIR/bridge/ble_bridge.py" "$DATA_DIR/root/"
chmod 755 "$DATA_DIR/root/ble_bridge.py"

cp "$REPO_DIR/bridge/theengs_decoder.py" "$DATA_DIR/root/"
chmod 644 "$DATA_DIR/root/theengs_decoder.py"

cp "$REPO_DIR/services/sinric_service.py" "$DATA_DIR/root/"
chmod 755 "$DATA_DIR/root/sinric_service.py"

cp "$REPO_DIR/sinric_bridge/sinric_hub.py" "$DATA_DIR/root/"
chmod 755 "$DATA_DIR/root/sinric_hub.py"

cp "$REPO_DIR/sinric_bridge/theengs_decoder.py" "$DATA_DIR/root/"
chmod 644 "$DATA_DIR/root/theengs_decoder.py"

cp "$REPO_DIR/sinric_bridge/zigbee_bridge.py" "$DATA_DIR/root/"
chmod 755 "$DATA_DIR/root/zigbee_bridge.py"

cp "$REPO_DIR/src/zigbee_coordinator.py" "$DATA_DIR/root/"
chmod 755 "$DATA_DIR/root/zigbee_coordinator.py"

cp "$REPO_DIR/firmware/NCP_SPI_EM3581_678.ebl" "$DATA_DIR/root/ncp-fw/"
chmod 644 "$DATA_DIR/root/ncp-fw/NCP_SPI_EM3581_678.ebl"

cp "$REPO_DIR/sinric_bridge/config.json.example" "$DATA_DIR/etc/sinric_config.json.example"

# Web GUI & Offline Assets
mkdir -p "$DATA_DIR/www/assets" "$DATA_DIR/data/iot-hub/www/assets" "$DATA_DIR/data/iot-hub/www/cgi-bin"
cp "$REPO_DIR/web/index.html" "$DATA_DIR/www/"
chmod 644 "$DATA_DIR/www/index.html"
cp "$REPO_DIR/web/index.html" "$DATA_DIR/data/iot-hub/www/"
chmod 644 "$DATA_DIR/data/iot-hub/www/index.html"
if [ -d "$REPO_DIR/web/assets" ]; then
    cp -r "$REPO_DIR/web/assets/"* "$DATA_DIR/www/assets/" 2>/dev/null || true
    cp -r "$REPO_DIR/web/assets/"* "$DATA_DIR/data/iot-hub/www/assets/" 2>/dev/null || true
fi

cp "$REPO_DIR/web/cgi-bin/api.cgi" "$DATA_DIR/www/cgi-bin/"
chmod 755 "$DATA_DIR/www/cgi-bin/api.cgi"
cp "$REPO_DIR/web/cgi-bin/api.cgi" "$DATA_DIR/data/iot-hub/www/cgi-bin/"
chmod 755 "$DATA_DIR/data/iot-hub/www/cgi-bin/api.cgi"

# Unified Python Modules
mkdir -p "$DATA_DIR/usr/lib/python3/dist-packages"
cp "$REPO_DIR/src/config_manager.py" "$DATA_DIR/usr/lib/python3/dist-packages/"
chmod 644 "$DATA_DIR/usr/lib/python3/dist-packages/config_manager.py"

# Bootstrap Handler
mkdir -p "$DATA_DIR/data/iot-hub"
cp "$REPO_DIR/tools/bootstrap.sh" "$DATA_DIR/data/iot-hub/bootstrap.sh"
chmod 755 "$DATA_DIR/data/iot-hub/bootstrap.sh"
ln -sf /data/iot-hub/bootstrap.sh "$DATA_DIR/usr/sbin/hub-bootstrap"

# Control metadata
cat << 'EOF' > "$CTRL_DIR/control"
Package: linksys-iot-hub
Version: 1.0.0-1
Architecture: arm_cortex-a7_neon-vfpv4
Maintainer: Andy <fallenyang>
Section: utils
Priority: optional
Depends: kmod-spi-dev, kmod-bluetooth, kmod-hci-uart, bluez-daemon, python3, python3-pip, python3-websockets, python3-asyncio, python3-sqlite3, python3-openssl
Description: Linksys Velop WHW03 IoT Hub (Zigbee EZSP v8, SwitchBot BLE & Matter Bridge)
EOF

cat << 'EOF' > "$CTRL_DIR/postinst"
#!/bin/sh
BOARD_ID="$(cat /tmp/sysinfo/board_name 2>/dev/null || cat /proc/device-tree/model 2>/dev/null || true)"
case "$BOARD_ID" in
    *whw03*|*WHW03*)
        ;;
    *)
        echo "FATAL: linksys-iot-hub is strictly locked to Linksys Velop WHW03 V1 hardware. Aborting installation to prevent hardware damage." >&2
        exit 1
        ;;
esac

/etc/init.d/iot-storage enable 2>/dev/null || true
/etc/init.d/iot-storage start 2>/dev/null || true

if [ -x /data/iot-hub/bootstrap.sh ]; then
    /data/iot-hub/bootstrap.sh start || true
else
    /etc/init.d/mosquitto enable 2>/dev/null || true
    /etc/init.d/mosquitto start 2>/dev/null || true
    /etc/init.d/csr8811 enable 2>/dev/null || true
    /etc/init.d/ezsp-bridge enable 2>/dev/null || true
    /etc/init.d/matterbridge enable 2>/dev/null || true
    /etc/init.d/csr8811 start 2>/dev/null || true
    /etc/init.d/ezsp-bridge start 2>/dev/null || true
fi
exit 0
EOF
chmod 755 "$CTRL_DIR/postinst"

(cd "$DATA_DIR" && tar czf "$PKG_TMP/data.tar.gz" .)
(cd "$CTRL_DIR" && tar czf "$PKG_TMP/control.tar.gz" .)
echo "2.0" > "$PKG_TMP/debian-binary"

(cd "$PKG_TMP" && tar czf "$BUILD_DIR/linksys-iot-hub_1.0.0-1_arm_cortex-a7_neon-vfpv4.ipk" ./debian-binary ./control.tar.gz ./data.tar.gz)
rm -rf "$PKG_TMP"

echo "==> 3. Building luci-app-iot-hub.ipk..."
LUCI_TMP="$(mktemp -d)"
LUCI_DATA="$LUCI_TMP/data"
LUCI_CTRL="$LUCI_TMP/control"

mkdir -p "$LUCI_DATA/usr/share/luci/menu.d" \
         "$LUCI_DATA/usr/share/rpcd/acl.d" \
         "$LUCI_DATA/www/luci-static/resources/view/iot_hub" \
         "$LUCI_CTRL"

cp "$REPO_DIR/package/luci-app-iot-hub/root/usr/share/luci/menu.d/luci-app-iot-hub.json" "$LUCI_DATA/usr/share/luci/menu.d/"
cp "$REPO_DIR/package/luci-app-iot-hub/root/usr/share/rpcd/acl.d/luci-app-iot-hub.json" "$LUCI_DATA/usr/share/rpcd/acl.d/"
cp "$REPO_DIR/package/luci-app-iot-hub/htdocs/luci-static/resources/view/iot_hub/overview.js" "$LUCI_DATA/www/luci-static/resources/view/iot_hub/"

cat << 'EOF' > "$LUCI_CTRL/control"
Package: luci-app-iot-hub
Version: 1.0.0-1
Architecture: all
Maintainer: Andy <fallenyang>
Section: luci
Priority: optional
Depends: linksys-iot-hub, luci-base
Description: LuCI support for Linksys Velop WHW03 IoT Hub Gateway
EOF

(cd "$LUCI_DATA" && tar czf "$LUCI_TMP/data.tar.gz" .)
(cd "$LUCI_CTRL" && tar czf "$LUCI_TMP/control.tar.gz" .)
echo "2.0" > "$LUCI_TMP/debian-binary"

(cd "$LUCI_TMP" && tar czf "$BUILD_DIR/luci-app-iot-hub_1.0.0-1_all.ipk" ./debian-binary ./control.tar.gz ./data.tar.gz)
rm -rf "$LUCI_TMP"

echo "==> 4. Building universal OpenWrt v25+ (apk) & legacy package bundle..."
BUNDLE_TMP="$(mktemp -d)"
mkdir -p "$BUNDLE_TMP/linksys-iot-hub"
# Copy all package contents and install script
cp -a "$REPO_DIR/build/ezsp_spi_bridge" "$REPO_DIR/build/em3581_btl_tool" \
      "$REPO_DIR/build/theengs_decoder" "$REPO_DIR/build/libtheengs_decoder.so" \
      "$REPO_DIR/tools/hub_ctl" "$REPO_DIR/tools/ble_ctl.py" \
      "$REPO_DIR/tools/ezsp-spi-flash" "$REPO_DIR/tools/install.sh" \
      "$REPO_DIR/tools/bootstrap.sh" "$REPO_DIR/tools/wps_button_handler.sh" "$BUNDLE_TMP/linksys-iot-hub/"

mkdir -p "$BUNDLE_TMP/linksys-iot-hub/usr/sbin" \
         "$BUNDLE_TMP/linksys-iot-hub/usr/lib" \
         "$BUNDLE_TMP/linksys-iot-hub/etc/init.d" \
         "$BUNDLE_TMP/linksys-iot-hub/root/ncp-fw" \
         "$BUNDLE_TMP/linksys-iot-hub/www/cgi-bin" \
         "$BUNDLE_TMP/linksys-iot-hub/etc" \
         "$BUNDLE_TMP/linksys-iot-hub/usr/share/luci/menu.d" \
         "$BUNDLE_TMP/linksys-iot-hub/usr/share/rpcd/acl.d" \
         "$BUNDLE_TMP/linksys-iot-hub/www/luci-static/resources/view/iot_hub"

mv "$BUNDLE_TMP/linksys-iot-hub/ezsp_spi_bridge" "$BUNDLE_TMP/linksys-iot-hub/usr/sbin/"
mv "$BUNDLE_TMP/linksys-iot-hub/em3581_btl_tool" "$BUNDLE_TMP/linksys-iot-hub/usr/sbin/"
mv "$BUNDLE_TMP/linksys-iot-hub/theengs_decoder" "$BUNDLE_TMP/linksys-iot-hub/usr/sbin/"
mv "$BUNDLE_TMP/linksys-iot-hub/libtheengs_decoder.so" "$BUNDLE_TMP/linksys-iot-hub/usr/lib/"
mv "$BUNDLE_TMP/linksys-iot-hub/hub_ctl" "$BUNDLE_TMP/linksys-iot-hub/usr/sbin/"
mv "$BUNDLE_TMP/linksys-iot-hub/ble_ctl.py" "$BUNDLE_TMP/linksys-iot-hub/usr/sbin/ble_ctl"
ln -sf ble_ctl "$BUNDLE_TMP/linksys-iot-hub/usr/sbin/switchbot_ctl"
mv "$BUNDLE_TMP/linksys-iot-hub/ezsp-spi-flash" "$BUNDLE_TMP/linksys-iot-hub/usr/sbin/"

cp -a "$REPO_DIR/init.d/"* "$BUNDLE_TMP/linksys-iot-hub/etc/init.d/"
cp -a "$REPO_DIR/bridge/hub_core.py" "$BUNDLE_TMP/linksys-iot-hub/root/"
cp -a "$REPO_DIR/bridge/ble_bridge.py" "$BUNDLE_TMP/linksys-iot-hub/root/"
cp -a "$REPO_DIR/services/sinric_service.py" "$BUNDLE_TMP/linksys-iot-hub/root/"
cp -a "$REPO_DIR/sinric_bridge/sinric_hub.py" "$BUNDLE_TMP/linksys-iot-hub/root/"
cp -a "$REPO_DIR/sinric_bridge/theengs_decoder.py" "$BUNDLE_TMP/linksys-iot-hub/root/"
cp -a "$REPO_DIR/sinric_bridge/zigbee_bridge.py" "$BUNDLE_TMP/linksys-iot-hub/root/"
cp -a "$REPO_DIR/src/zigbee_coordinator.py" "$BUNDLE_TMP/linksys-iot-hub/root/"
cp -a "$REPO_DIR/src/config_manager.py" "$BUNDLE_TMP/linksys-iot-hub/root/"
cp -a "$REPO_DIR/firmware/NCP_SPI_EM3581_678.ebl" "$BUNDLE_TMP/linksys-iot-hub/root/ncp-fw/"
cp -a "$REPO_DIR/sinric_bridge/config.json.example" "$BUNDLE_TMP/linksys-iot-hub/etc/sinric_config.json.example"
cp -a "$REPO_DIR/web/index.html" "$BUNDLE_TMP/linksys-iot-hub/www/"
cp -a "$REPO_DIR/web/cgi-bin/api.cgi" "$BUNDLE_TMP/linksys-iot-hub/www/cgi-bin/"

cp "$REPO_DIR/package/luci-app-iot-hub/root/usr/share/luci/menu.d/luci-app-iot-hub.json" "$BUNDLE_TMP/linksys-iot-hub/usr/share/luci/menu.d/"
cp "$REPO_DIR/package/luci-app-iot-hub/root/usr/share/rpcd/acl.d/luci-app-iot-hub.json" "$BUNDLE_TMP/linksys-iot-hub/usr/share/rpcd/acl.d/"
cp "$REPO_DIR/package/luci-app-iot-hub/htdocs/luci-static/resources/view/iot_hub/overview.js" "$BUNDLE_TMP/linksys-iot-hub/www/luci-static/resources/view/iot_hub/"

(cd "$BUNDLE_TMP" && tar czf "$BUILD_DIR/linksys-iot-hub-v1.0.0-whw03v1.tar.gz" linksys-iot-hub)
rm -rf "$BUNDLE_TMP"

echo "==> Packages created in $BUILD_DIR:"
ls -lh "$BUILD_DIR"/*

