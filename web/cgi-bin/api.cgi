#!/bin/sh
# JSON API endpoint for Linksys IoT Hub status and control
echo "Content-Type: application/json"
echo "Access-Control-Allow-Origin: *"
echo ""

ACTION="${QUERY_STRING:-status}"

case "$ACTION" in
    permit_join)
        # Open Zigbee 180s permit join
        /usr/sbin/ezsp_spi_bridge permit 180 >/dev/null 2>&1
        echo '{"success":true,"message":"Permit join opened for 180s"}'
        exit 0
        ;;
    ble_scan)
        # Quick 5-second BLE advertisement scan
        DISCOVERED=$(timeout 5 bluetoothctl scan on 2>/dev/null | grep -E "Device|RSSI" | head -n 15 | sed 's/"/\\"/g' | tr '\n' '#' | sed 's/#/\\n/g')
        echo "{\"success\":true,\"raw\":\"$DISCOVERED\"}"
        exit 0
        ;;
    restart_zigbee)
        /etc/init.d/ezsp-bridge restart >/dev/null 2>&1
        echo '{"success":true,"message":"Restarted ezsp-bridge service"}'
        exit 0
        ;;
    *)
        # Default: System Status
        UPTIME=$(cat /proc/uptime | awk '{print $1}')
        MEM_FREE=$(cat /proc/meminfo | grep MemAvailable | awk '{print $2}')
        MEM_TOTAL=$(cat /proc/meminfo | grep MemTotal | awk '{print $2}')
        
        # Check Zigbee Daemon
        if pidof ezsp_spi_bridge >/dev/null; then
            ZIGBEE_STATUS="online"
            ZIGBEE_PORT="8888"
        else
            ZIGBEE_STATUS="offline"
            ZIGBEE_PORT=""
        fi

        # Check BLE
        if hciconfig 2>/dev/null | grep -q "UP RUNNING"; then
            BLE_STATUS="online"
        else
            BLE_STATUS="ready"
        fi

        # 5GHz Wi-Fi Uplink Status
        IP_5G=$(ip -4 addr show phy0-sta0 2>/dev/null | grep -o 'inet [0-9.]*' | awk '{print $2}')
        [ -z "$IP_5G" ] && IP_5G=$(ip -4 addr show wwan 2>/dev/null | grep -o 'inet [0-9.]*' | awk '{print $2}')
        [ -z "$IP_5G" ] && IP_5G="Disconnected"

        cat <<EOF
{
  "system": {
    "model": "Linksys WHW03 V1",
    "cpu": "Qualcomm IPQ4019 Quad-Core ARM Cortex-A7",
    "uptime_seconds": $UPTIME,
    "memory_available_kb": $MEM_FREE,
    "memory_total_kb": $MEM_TOTAL,
    "uplink_5g_ip": "$IP_5G"
  },
  "zigbee": {
    "status": "$ZIGBEE_STATUS",
    "chip": "Silicon Labs EM3581",
    "eui64": "00:0D:6F:00:00:00:00:01",
    "tcp_port": 8888,
    "protocol": "EZSP v4 / EmberZNet 5.7.3.0",
    "zha_path": "socket://$IP_5G:8888"
  },
  "bluetooth": {
    "status": "$BLE_STATUS",
    "chip": "Qualcomm CSR8811",
    "bus": "/dev/ttyMSM1"
  }
}
EOF
        ;;
esac
