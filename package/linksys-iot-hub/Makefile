include $(TOPDIR)/rules.mk

PKG_NAME:=linksys-iot-hub
PKG_VERSION:=1.0.0
PKG_RELEASE:=1

PKG_BUILD_DIR:=$(BUILD_DIR)/$(PKG_NAME)-$(PKG_VERSION)

include $(INCLUDE_DIR)/package.mk

define Package/linksys-iot-hub
  SECTION:=utils
  CATEGORY:=Utilities
  TITLE:=Linksys Velop WHW03 IoT Hub (Zigbee EZSP v8 & SwitchBot BLE)
  DEPENDS:=+kmod-spi-dev +kmod-bluetooth +kmod-hci-uart +bluez-daemon +uhttpd +python3 +python3-pip +python3-websockets +python3-asyncio +python3-sqlite3 +python3-openssl +e2fsprogs +mosquitto-nossl +mosquitto-client-nossl
  URL:=https://github.com/fallenyang/linksys-whw03-iot-hub
endef

define Package/linksys-iot-hub/description
  Turns Linksys Velop WHW03 into an IoT smart home hub with local Zigbee 3.0 coordinator
  (Silicon Labs EM3581 EZSP v8), BLE SwitchBot driver (CSR8811), and Sinric Pro Cloud bridge.
endef

define Build/Prepare
	mkdir -p $(PKG_BUILD_DIR)
	$(CP) ../../src/* $(PKG_BUILD_DIR)/
	$(CP) ../../tools/* $(PKG_BUILD_DIR)/
endef

define Build/Compile
	$(TARGET_CC) $(TARGET_CFLAGS) $(EXTRA_CFLAGS) \
		$(PKG_BUILD_DIR)/board.c $(PKG_BUILD_DIR)/bridge.c $(PKG_BUILD_DIR)/config.c \
		$(PKG_BUILD_DIR)/control.c $(PKG_BUILD_DIR)/ezsp.c $(PKG_BUILD_DIR)/gpio.c \
		$(PKG_BUILD_DIR)/main.c $(PKG_BUILD_DIR)/probe.c $(PKG_BUILD_DIR)/spi.c \
		$(PKG_BUILD_DIR)/zcl.c -o $(PKG_BUILD_DIR)/ezsp_spi_bridge
	$(TARGET_CC) $(TARGET_CFLAGS) $(EXTRA_CFLAGS) -I$(PKG_BUILD_DIR) \
		$(PKG_BUILD_DIR)/gpio.c $(PKG_BUILD_DIR)/spi.c $(PKG_BUILD_DIR)/config.c \
		$(PKG_BUILD_DIR)/board.c $(PKG_BUILD_DIR)/em3581_btl_tool.c -o $(PKG_BUILD_DIR)/em3581_btl_tool
endef

define Package/linksys-iot-hub/install
	$(INSTALL_DIR) $(1)/usr/sbin $(1)/etc/init.d $(1)/root/ncp-fw $(1)/www/cgi-bin $(1)/etc/uci-defaults $(1)/etc
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/ezsp_spi_bridge $(1)/usr/sbin/
	$(INSTALL_BIN) $(PKG_BUILD_DIR)/em3581_btl_tool $(1)/usr/sbin/
	$(INSTALL_BIN) ../../tools/hub_ctl $(1)/usr/sbin/
	$(INSTALL_BIN) ../../tools/ble_ctl.py $(1)/usr/sbin/ble_ctl
	ln -sf ble_ctl $(1)/usr/sbin/switchbot_ctl
	$(INSTALL_BIN) ../../tools/ezsp-spi-flash $(1)/usr/sbin/
	$(INSTALL_BIN) ../../init.d/ezsp-bridge $(1)/etc/init.d/
	$(INSTALL_BIN) ../../init.d/hub-core $(1)/etc/init.d/
	$(INSTALL_BIN) ../../init.d/ble-bridge $(1)/etc/init.d/
	$(INSTALL_BIN) ../../init.d/sinric-bridge $(1)/etc/init.d/
	$(INSTALL_BIN) ../../init.d/matterbridge $(1)/etc/init.d/
	$(INSTALL_BIN) ../../init.d/zigbee2mqtt $(1)/etc/init.d/
	$(INSTALL_BIN) ../../init.d/csr8811 $(1)/etc/init.d/
	$(INSTALL_BIN) ../../init.d/iot-storage $(1)/etc/init.d/
	$(INSTALL_DATA) ../../bridge/hub_core.py $(1)/root/
	$(INSTALL_DATA) ../../bridge/ble_bridge.py $(1)/root/
	$(INSTALL_DATA) ../../bridge/theengs_decoder.py $(1)/root/
	$(INSTALL_DATA) ../../services/sinric_service.py $(1)/root/
	$(INSTALL_DATA) ../../sinric_bridge/sinric_hub.py $(1)/root/
	$(INSTALL_DATA) ../../sinric_bridge/theengs_decoder.py $(1)/root/
	$(INSTALL_DATA) ../../sinric_bridge/zigbee_bridge.py $(1)/root/
	$(INSTALL_DATA) ../../src/zigbee_coordinator.py $(1)/root/
	$(INSTALL_DATA) ../../firmware/NCP_SPI_EM3581_678.ebl $(1)/root/ncp-fw/
	$(INSTALL_DATA) ../../web/index.html $(1)/www/
	$(INSTALL_BIN) ../../web/cgi-bin/api.cgi $(1)/www/cgi-bin/
	$(INSTALL_DATA) ../../sinric_bridge/config.json.example $(1)/etc/sinric_config.json.example
endef

define Package/linksys-iot-hub/postinst
#!/bin/sh
[ -n "$$IPKG_INSTROOT" ] || {
	BOARD_ID="$$(cat /tmp/sysinfo/board_name 2>/dev/null || cat /proc/device-tree/model 2>/dev/null || true)"
	case "$$BOARD_ID" in
		*whw03*|*WHW03*)
			;;
		*)
			echo "FATAL: linksys-iot-hub is strictly locked to Linksys Velop WHW03 V1 hardware. Aborting installation to prevent hardware damage." >&2
			exit 1
			;;
	esac
	/etc/init.d/iot-storage enable
	/etc/init.d/iot-storage start 2>/dev/null || true
	/etc/init.d/csr8811 enable
	/etc/init.d/ezsp-bridge enable
	/etc/init.d/hub-core enable
	/etc/init.d/ble-bridge enable
	/etc/init.d/sinric-bridge enable
	/etc/init.d/matterbridge enable
	/etc/init.d/zigbee2mqtt enable
	/etc/init.d/uhttpd enable 2>/dev/null || true
	/etc/init.d/csr8811 start 2>/dev/null || true
	/etc/init.d/ezsp-bridge start 2>/dev/null || true
	/etc/init.d/hub-core start 2>/dev/null || true
	/etc/init.d/ble-bridge start 2>/dev/null || true
	/etc/init.d/sinric-bridge start 2>/dev/null || true
}
exit 0
endef

$(eval $(call BuildPackage,linksys-iot-hub))
