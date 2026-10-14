include $(TOPDIR)/rules.mk

LUCI_TITLE:=LuCI support for Linksys Velop WHW03 IoT Hub
LUCI_DEPENDS:=+linksys-iot-hub +luci-base
LUCI_PKGARCH:=all

PKG_NAME:=luci-app-iot-hub
PKG_VERSION:=1.0.0
PKG_RELEASE:=1

include $(TOPDIR)/feeds/luci/luci.mk

# call BuildPackage - OpenWrt buildroot signature
$(eval $(call BuildPackage,$(PKG_NAME)))
