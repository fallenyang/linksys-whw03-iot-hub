#!/bin/sh
# -----------------------------------------------------------------------------
# Linksys Velop WHW03 V1 IoT Hub - Persistence & Bootstrap Handler
# Guarantees complete platform survival across OpenWrt factory resets.
# Application code lives decoupled on eMMC (/data/iot-hub).
# -----------------------------------------------------------------------------
set -e

HUB_ROOT="/data/iot-hub"
BIN_DIR="${HUB_ROOT}/bin"
INIT_DIR="${HUB_ROOT}/init.d"
APP_DIR="${HUB_ROOT}/app"
SRC_DIR="${HUB_ROOT}/src"
WWW_DIR="${HUB_ROOT}/www"
SITE_PACKAGES="${HUB_ROOT}/site-packages"

log() {
    echo "[bootstrap] $*"
    logger -t iot-bootstrap "$*" 2>/dev/null || true
}

# 1. Verify and mount persistent eMMC /data partition (mmcblk0p19)
ensure_data_mount() {
    if ! grep -q " /data " /proc/mounts; then
        mkdir -p /data
        if [ -b /dev/mmcblk0p19 ]; then
            log "Mounting eMMC persistent storage /dev/mmcblk0p19 -> /data..."
            fsck.ext4 -p /dev/mmcblk0p19 >/dev/null 2>&1 || true
            if ! mount -t ext4 -o rw,noatime,errors=continue /dev/mmcblk0p19 /data 2>/dev/null; then
                if command -v mkfs.ext4 >/dev/null 2>&1; then
                    log "Initializing unformatted eMMC partition /dev/mmcblk0p19 with ext4..."
                    mkfs.ext4 -F -L iot_data /dev/mmcblk0p19 >/dev/null 2>&1
                    mount -t ext4 -o rw,noatime,errors=continue /dev/mmcblk0p19 /data
                fi
            fi
        fi
    fi

    if ! grep -q " /data " /proc/mounts; then
        log "ERROR: Persistent storage /data could not be mounted."
        return 1
    fi

    mkdir -p /data/opt /data/packages /data/logs \
             "${BIN_DIR}" "${INIT_DIR}" "${APP_DIR}" "${SRC_DIR}" \
             "${WWW_DIR}/cgi-bin" "${WWW_DIR}/assets" "${SITE_PACKAGES}" "${HUB_ROOT}/data"
}

# 2. Python environment & module resolution via .pth
setup_python_paths() {
    log "Configuring Python site-packages path links..."
    for py_site in /usr/lib/python3*/site-packages; do
        if [ -d "$py_site" ]; then
            cat << 'EOF' > "${py_site}/iot_hub.pth"
/data/iot-hub/src
/data/iot-hub/app
/data/iot-hub/site-packages
EOF
        fi
    done

    # Ensure /opt symlink to /data/opt for chroot & npm runtimes
    if [ ! -e /opt ]; then
        ln -sf /data/opt /opt
    fi
}

# 3. Binaries and libraries symlinks
link_binaries() {
    log "Linking hub binaries and libraries..."
    mkdir -p /usr/sbin /usr/lib
    for bin in ezsp_spi_bridge em3581_btl_tool theengs_decoder hub_ctl ble_ctl switchbot_ctl ezsp-spi-flash; do
        if [ -f "${BIN_DIR}/${bin}" ]; then
            ln -sf "${BIN_DIR}/${bin}" "/usr/sbin/${bin}"
            chmod +x "/usr/sbin/${bin}" 2>/dev/null || true
        fi
    done

    # Link Theengs Decoder shared library to system library search path
    if [ -f "${BASE_DIR}/lib/libtheengs_decoder.so" ]; then
        ln -sf "${BASE_DIR}/lib/libtheengs_decoder.so" "/usr/lib/libtheengs_decoder.so"
    elif [ -f "${BIN_DIR}/libtheengs_decoder.so" ]; then
        ln -sf "${BIN_DIR}/libtheengs_decoder.so" "/usr/lib/libtheengs_decoder.so"
    fi
}

# 4. Init scripts symlinks & procd registration
link_init_scripts() {
    log "Registering and enabling init services..."
    mkdir -p /etc/init.d

    # Link application services from eMMC.
    # NOTE: iot-storage MUST remain a real file on rootfs (never symlinked to /data)
    # to avoid circular dependency before /data is mounted.
    for svc in csr8811 ezsp-bridge hub-core ble-bridge sinric-bridge matterbridge zigbee2mqtt; do
        if [ -f "${INIT_DIR}/${svc}" ]; then
            ln -sf "${INIT_DIR}/${svc}" "/etc/init.d/${svc}"
            chmod +x "/etc/init.d/${svc}" 2>/dev/null || true
        fi
    done

    # Ensure /etc/init.d/iot-storage is a real standalone script, not a dangling symlink
    if [ -L /etc/init.d/iot-storage ]; then
        rm -f /etc/init.d/iot-storage
    fi
    if [ ! -f /etc/init.d/iot-storage ] && [ -f /rom/etc/init.d/iot-storage ]; then
        cp -f /rom/etc/init.d/iot-storage /etc/init.d/iot-storage
        chmod +x /etc/init.d/iot-storage 2>/dev/null || true
    fi

    # Enable core platform services in procd (iot-storage is already managed on rootfs)
    /etc/init.d/mosquitto enable 2>/dev/null || true
    /etc/init.d/csr8811 enable 2>/dev/null || true
    /etc/init.d/ezsp-bridge enable 2>/dev/null || true
    /etc/init.d/hub-core enable 2>/dev/null || true
    /etc/init.d/ble-bridge enable 2>/dev/null || true
    /etc/init.d/matterbridge enable 2>/dev/null || true
    /etc/init.d/zigbee2mqtt enable 2>/dev/null || true
    /etc/init.d/sinric-bridge enable 2>/dev/null || true

    # IoT Hub Appliance: Disable firewall if present to guarantee unhindered Matter & mDNS discovery
    if [ -f /etc/init.d/firewall ]; then
        /etc/init.d/firewall disable 2>/dev/null || true
        /etc/init.d/firewall stop 2>/dev/null || true
    fi
}

# 5. Web Dashboard asset synchronization
link_web_assets() {
    log "Synchronizing WebGUI assets..."
    mkdir -p /www/cgi-bin /www/assets

    # Copy files rather than symlink to ensure rootfs /www is always self-contained
    # and uhttpd never falls back to directory listing if /data is unmounted.
    if [ -f "${WWW_DIR}/index.html" ]; then
        [ -L /www/index.html ] && rm -f /www/index.html
        cp -f "${WWW_DIR}/index.html" /www/index.html
    elif [ -f /data/iot-hub/www/index.html ]; then
        [ -L /www/index.html ] && rm -f /www/index.html
        cp -f /data/iot-hub/www/index.html /www/index.html
    elif [ ! -f /www/index.html ] && [ -f /rom/www/index.html ]; then
        cp -f /rom/www/index.html /www/index.html
    fi
    chmod 644 /www/index.html 2>/dev/null || true

    if [ -f "${WWW_DIR}/cgi-bin/api.cgi" ]; then
        [ -L /www/cgi-bin/api.cgi ] && rm -f /www/cgi-bin/api.cgi
        cp -f "${WWW_DIR}/cgi-bin/api.cgi" /www/cgi-bin/api.cgi
    elif [ -f /data/iot-hub/www/cgi-bin/api.cgi ]; then
        [ -L /www/cgi-bin/api.cgi ] && rm -f /www/cgi-bin/api.cgi
        cp -f /data/iot-hub/www/cgi-bin/api.cgi /www/cgi-bin/api.cgi
    elif [ ! -f /www/cgi-bin/api.cgi ] && [ -f /rom/www/cgi-bin/api.cgi ]; then
        cp -f /rom/www/cgi-bin/api.cgi /www/cgi-bin/api.cgi
    fi
    chmod +x /www/cgi-bin/api.cgi 2>/dev/null || true

    if [ -d "${WWW_DIR}/assets" ]; then
        cp -rf "${WWW_DIR}/assets/"* /www/assets/ 2>/dev/null || true
    elif [ -d /data/iot-hub/www/assets ]; then
        cp -rf /data/iot-hub/www/assets/* /www/assets/ 2>/dev/null || true
    elif [ -d /rom/www/assets ]; then
        cp -rf /rom/www/assets/* /www/assets/ 2>/dev/null || true
    fi

    # Ensure uhttpd configuration serves index.html and restarts if needed
    if command -v uci >/dev/null 2>&1; then
        IDX_SET="$(uci -q get uhttpd.main.index_page || true)"
        if [ "$IDX_SET" != "index.html" ]; then
            uci -q set uhttpd.main.index_page='index.html'
            uci -q commit uhttpd 2>/dev/null || true
            /etc/init.d/uhttpd reload 2>/dev/null || true
        fi
    fi
}

# 6. Strict RF Coexistence Guardrail (2.4GHz Wi-Fi Disabled)
enforce_rf_coexistence() {
    if command -v uci >/dev/null 2>&1; then
        # Ensure 2.4GHz Wi-Fi (radio1) is disabled by default to eliminate RF collisions
        # with Silicon Labs EM3581 Zigbee coordinator and CSR8811 Bluetooth
        RADIO1_DIS="$(uci get wireless.radio1.disabled 2>/dev/null || echo 0)"
        if [ "$RADIO1_DIS" != "1" ]; then
            log "Muting 2.4GHz Wi-Fi radio (radio1) for RF coexistence with Zigbee 3.0 & BLE 5.0..."
            uci set wireless.radio1.disabled='1'
            uci commit wireless 2>/dev/null || true
        fi
    fi
}

# 7. Brand integrity & Hostname enforcement
enforce_branding() {
    if command -v uci >/dev/null 2>&1; then
        CUR_HOST="$(uci get system.@system[0].hostname 2>/dev/null || true)"
        if [ "$CUR_HOST" != "linksys-iot-hub" ]; then
            log "Setting system hostname to 'linksys-iot-hub'..."
            uci set system.@system[0].hostname='linksys-iot-hub'
            uci set system.@system[0].description='Linksys IoT Hub'
            uci commit system 2>/dev/null || true
            echo "linksys-iot-hub" > /proc/sys/kernel/hostname 2>/dev/null || true
        fi
    fi
}

# 8. Unified 2-port Gigabit Switch & clean 5GHz Wi-Fi naming
enforce_network_topology() {
    if command -v uci >/dev/null 2>&1; then
        NET_CHANGED=0
        BR_SEC="$(uci show network 2>/dev/null | grep "name='br-lan'" | head -n1 | cut -d'.' -f2 | cut -d'=' -f1)"
        [ -z "$BR_SEC" ] && BR_SEC="br_lan"

        BR_PORTS="$(uci get network."${BR_SEC}".ports 2>/dev/null || true)"
        if ! echo "$BR_PORTS" | grep -qw "wan"; then
            log "Bridging physical Port 2 ('wan') into unified switch 'br-lan'..."
            uci add_list network."${BR_SEC}".ports='wan'
            NET_CHANGED=1
        fi
        if uci get network.wan >/dev/null 2>&1; then
            uci delete network.wan
            uci -q delete network.wan6
            NET_CHANGED=1
        fi

        # Ensure IPv4 and IPv6 client interfaces exist for dual 5GHz radios (High and Low)
        if [ "$(uci get network.wwan.proto 2>/dev/null)" != "dhcp" ]; then
            log "Configuring 5GHz High client interface 'wwan' (wlan-5gh)..."
            uci set network.wwan=interface
            uci set network.wwan.proto='dhcp'
            uci set network.wwan.device='wlan-5gh'
            uci set network.wwan.metric='10'
            NET_CHANGED=1
        fi
        if [ "$(uci get network.wwan_low.proto 2>/dev/null)" != "dhcp" ]; then
            log "Configuring 5GHz Low client interface 'wwan_low' (wlan-5gl)..."
            uci set network.wwan_low=interface
            uci set network.wwan_low.proto='dhcp'
            uci set network.wwan_low.device='wlan-5gl'
            uci set network.wwan_low.metric='20'
            NET_CHANGED=1
        fi
        if [ "$(uci get network.wwan6.proto 2>/dev/null)" != "dhcpv6" ]; then
            log "Configuring IPv6 client interface 'wwan6' for Matter & ZeroConf..."
            uci set network.wwan6=interface
            uci set network.wwan6.device='@wwan'
            uci set network.wwan6.proto='dhcpv6'
            uci set network.wwan6.reqaddress='try'
            uci set network.wwan6.reqprefix='auto'
            NET_CHANGED=1
        fi
        if [ "$(uci get network.wwan_low6.proto 2>/dev/null)" != "dhcpv6" ]; then
            log "Configuring IPv6 client interface 'wwan_low6'..."
            uci set network.wwan_low6=interface
            uci set network.wwan_low6.device='@wwan_low'
            uci set network.wwan_low6.proto='dhcpv6'
            uci set network.wwan_low6.reqaddress='try'
            uci set network.wwan_low6.reqprefix='auto'
            NET_CHANGED=1
        fi
        if [ "$(uci get network.lan6.proto 2>/dev/null)" != "dhcpv6" ]; then
            log "Configuring IPv6 client interface 'lan6' on switch 'br-lan'..."
            uci set network.lan6=interface
            uci set network.lan6.device='br-lan'
            uci set network.lan6.proto='dhcpv6'
            uci set network.lan6.reqaddress='try'
            uci set network.lan6.reqprefix='auto'
            NET_CHANGED=1
        fi

        # Kernel IPv6 SLAAC Router Advertisement acceptance
        sysctl -w net.ipv6.conf.all.accept_ra=2 >/dev/null 2>&1 || true
        sysctl -w net.ipv6.conf.default.accept_ra=2 >/dev/null 2>&1 || true

        if [ "$NET_CHANGED" -eq 1 ]; then
            uci commit network 2>/dev/null || true
            /etc/init.d/network reload 2>/dev/null || true
        fi

        WLAN_CHANGED=0
        if [ "$(uci get wireless.sta_5g.ifname 2>/dev/null)" != "wlan-5gh" ]; then
            uci -q set wireless.sta_5g.ifname='wlan-5gh'
            WLAN_CHANGED=1
        fi
        if [ "$(uci get wireless.sta_5g_low.ifname 2>/dev/null)" != "wlan-5gl" ]; then
            uci -q set wireless.sta_5g_low.ifname='wlan-5gl'
            WLAN_CHANGED=1
        fi
        if [ "$WLAN_CHANGED" -eq 1 ]; then
            uci commit wireless 2>/dev/null || true
        fi
    fi
}

# 9. Start platform services
start_services() {
    log "Starting platform daemons..."
    /etc/init.d/mosquitto start 2>/dev/null || true
    /etc/init.d/csr8811 start 2>/dev/null || true
    /etc/init.d/ezsp-bridge start 2>/dev/null || true
    /etc/init.d/hub-core start 2>/dev/null || true
    /etc/init.d/ble-bridge start 2>/dev/null || true
    /etc/init.d/matterbridge start 2>/dev/null || true
    /etc/init.d/zigbee2mqtt start 2>/dev/null || true
    /etc/init.d/sinric-bridge start 2>/dev/null || true
}

# Main execution entry
ensure_data_mount
setup_python_paths
link_binaries
link_init_scripts
link_web_assets
enforce_network_topology
enforce_rf_coexistence
enforce_branding

if [ "$1" = "start" ] || [ -z "$1" ]; then
    start_services
fi

log "Bootstrap sequence completed successfully."
exit 0
