#!/bin/sh
# -----------------------------------------------------------------------------
# Multi-gesture WPS button controller for Linksys WHW03 V1 IoT Hub
# Gestures:
#   Short click (<3s):    Toggle Zigbee pairing mode (180s) + breathing blue LED
#   Medium hold (3-7s):   Trigger BLE passive scan / peripheral cache refresh
#   Long hold (>=8s):     Soft restart of IoT Hub services (ezsp-bridge + sinric-bridge)
# -----------------------------------------------------------------------------

SEEN_SEC="${SEEN:-0}"

# Flash RGB LED helper
set_led() {
    COLOR="$1"
    MODE="$2" # none, timer
    BASE="/sys/class/leds/${COLOR}:indicator"
    [ -d "$BASE" ] || return 0
    echo "$MODE" > "$BASE/trigger" 2>/dev/null
    if [ "$MODE" = "timer" ]; then
        echo "250" > "$BASE/delay_on" 2>/dev/null
        echo "250" > "$BASE/delay_off" 2>/dev/null
    elif [ "$MODE" = "none" ]; then
        VAL="$3"
        echo "${VAL:-0}" > "$BASE/brightness" 2>/dev/null
    fi
}

logger -t iot-button "WPS button released after ${SEEN_SEC}s"

if [ "$SEEN_SEC" -ge 8 ]; then
    # Long hold (>=8s): Soft restart IoT services
    logger -t iot-button "Long press detected (${SEEN_SEC}s): restarting IoT Hub daemons"
    set_led "red" "none" "255"
    /etc/init.d/ezsp-bridge restart >/dev/null 2>&1
    /etc/init.d/sinric-bridge restart >/dev/null 2>&1
    sleep 2
    set_led "red" "none" "0"
    set_led "blue" "none" "255"

elif [ "$SEEN_SEC" -ge 3 ]; then
    # Medium hold (3-7s): Trigger BLE peripheral scan / refresh
    logger -t iot-button "Medium press detected (${SEEN_SEC}s): scanning BLE peripherals"
    set_led "blue" "timer"
    # Run BLE active inquiry in background
    timeout 5 hcitool scan >/dev/null 2>&1 &
    sleep 3
    set_led "blue" "none" "255"

else
    # Short press (<3s): Toggle Zigbee pairing mode (180s)
    logger -t iot-button "Short press detected (${SEEN_SEC}s): toggling Zigbee pairing"
    /usr/sbin/hub_ctl toggle 180
fi

# Always return 0 to prevent fallback to standard WiFi WPS station/AP
exit 0
