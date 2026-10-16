from tools.ble_ctl import (
    build_govee_payload,
    build_switchbot_payload,
    build_triones_payload,
    build_tuya_payload,
    parse_rgb_string,
)


class TestSwitchBotPayloads:
    def test_actions(self):
        assert build_switchbot_payload("press") == bytes([0x57, 0x01, 0x00])
        assert build_switchbot_payload("on") == bytes([0x57, 0x01, 0x01])
        assert build_switchbot_payload("off") == bytes([0x57, 0x01, 0x02])
        assert build_switchbot_payload("down") == bytes([0x57, 0x01, 0x03])
        assert build_switchbot_payload("up") == bytes([0x57, 0x01, 0x04])
        assert build_switchbot_payload("open") == bytes(
            [0x57, 0x0F, 0x45, 0x01, 0x05, 0xFF, 0x00]
        )
        assert build_switchbot_payload("close") == bytes(
            [0x57, 0x0F, 0x45, 0x01, 0x05, 0xFF, 0x64]
        )
        assert build_switchbot_payload("pause") == bytes(
            [0x57, 0x0F, 0x45, 0x01, 0x00, 0xFF]
        )
        assert build_switchbot_payload("plug_on") == bytes(
            [0x57, 0x0F, 0x50, 0x01, 0x01, 0x80]
        )
        assert build_switchbot_payload("plug_off") == bytes(
            [0x57, 0x0F, 0x50, 0x01, 0x01, 0x00]
        )

    def test_case_and_defaults(self):
        assert build_switchbot_payload("ON") == bytes([0x57, 0x01, 0x01])
        assert build_switchbot_payload("unknown_action") == bytes([0x57, 0x01, 0x00])

    def test_raw_payload_override(self):
        raw = bytes([0xAA, 0xBB, 0xCC])
        assert build_switchbot_payload("press", raw_payload=raw) == raw


class TestTrionesPayloads:
    def test_power(self):
        assert build_triones_payload("on") == bytes(
            [0x7E, 0x00, 0x04, 0xF0, 0x00, 0x01, 0xFF, 0x00, 0xEF]
        )
        assert build_triones_payload("off") == bytes(
            [0x7E, 0x00, 0x04, 0x00, 0x00, 0x00, 0xFF, 0x00, 0xEF]
        )
        assert build_triones_payload("true") == bytes(
            [0x7E, 0x00, 0x04, 0xF0, 0x00, 0x01, 0xFF, 0x00, 0xEF]
        )
        assert build_triones_payload("false") == bytes(
            [0x7E, 0x00, 0x04, 0x00, 0x00, 0x00, 0xFF, 0x00, 0xEF]
        )

    def test_rgb(self):
        p = build_triones_payload("rgb", rgb=(255, 0, 128))
        assert p == bytes([0x7E, 0x07, 0x05, 0x03, 0xFF, 0x00, 0x80, 0x00, 0xEF])

    def test_brightness(self):
        p = build_triones_payload("brightness", brightness=50)
        assert len(p) == 9
        assert p[0] == 0x7E
        assert p[3] == 50
        assert p[8] == 0xEF

    def test_white(self):
        p = build_triones_payload("white", brightness=100)
        assert p == bytes([0x7E, 0x00, 0x05, 0x03, 0x00, 0x00, 0x00, 0xFF, 0xEF])


class TestGoveePayloads:
    def test_power(self):
        on_p = build_govee_payload("on")
        assert len(on_p) == 20
        assert on_p[0] == 0x33
        assert on_p[1] == 0x01
        assert on_p[2] == 0x01
        # verify xor checksum
        xor_sum = 0
        for b in on_p[:19]:
            xor_sum ^= b
        assert on_p[19] == xor_sum

        off_p = build_govee_payload("off")
        assert len(off_p) == 20
        assert off_p[1] == 0x01
        assert off_p[2] == 0x00

    def test_rgb(self):
        p = build_govee_payload("rgb", rgb=(10, 20, 30))
        assert len(p) == 20
        assert p[0] == 0x33
        assert p[1] == 0x05
        assert p[2] == 0x02
        assert p[3] == 10
        assert p[4] == 20
        assert p[5] == 30

    def test_brightness(self):
        p = build_govee_payload("brightness", brightness=100)
        assert len(p) == 20
        assert p[0] == 0x33
        assert p[1] == 0x04
        assert p[2] == 255


class TestTuyaPayloads:
    def test_power(self):
        on_p = build_tuya_payload("on")
        assert on_p.startswith(
            bytes([0x55, 0xAA, 0x00, 0x06, 0x00, 0x05, 0x01, 0x01, 0x00, 0x01, 0x01])
        )
        assert on_p[-1] == (sum(on_p[:-1]) & 0xFF)

        off_p = build_tuya_payload("off")
        assert off_p.startswith(
            bytes([0x55, 0xAA, 0x00, 0x06, 0x00, 0x05, 0x01, 0x01, 0x00, 0x01, 0x00])
        )
        assert off_p[-1] == (sum(off_p[:-1]) & 0xFF)


class TestRgbParsing:
    def test_comma_separated(self):
        assert parse_rgb_string("255,100,50") == (255, 100, 50)
        assert parse_rgb_string(" 0 , 128 , 255 ") == (0, 128, 255)

    def test_hex_string(self):
        assert parse_rgb_string("#FF0080") == (255, 0, 128)
        assert parse_rgb_string("00FF00") == (0, 255, 0)

    def test_invalid(self):
        assert parse_rgb_string("invalid") is None
        assert parse_rgb_string("1,2") is None
