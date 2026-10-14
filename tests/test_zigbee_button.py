import unittest

from sinric_bridge.zigbee_bridge import (
    classify_button_action,
    parse_multistate_input,
    parse_on_off_command,
)


class TestZigbeeButtonDecoding(unittest.TestCase):
    def test_multistate_input_single_click(self):
        # Wire payload: 08 80 0a 55 00 21 01 00
        # 08: Frame control, 80: seq, 0A: Report Attributes, 55 00: PresentValue, 21: uint16, 01 00: 1
        payload = bytes.fromhex("08800a5500210100")
        self.assertEqual(parse_multistate_input(payload), 1)
        action = classify_button_action(0x0012, payload)
        self.assertEqual(action, ("single", "Single Click"))

    def test_multistate_input_double_click(self):
        # Wire payload: 08 84 0a 55 00 21 02 00
        payload = bytes.fromhex("08840a5500210200")
        self.assertEqual(parse_multistate_input(payload), 2)
        action = classify_button_action(0x0012, payload)
        self.assertEqual(action, ("double", "Double Click"))

    def test_multistate_input_long_press(self):
        # Vendor standard: PresentValue 3
        payload = bytes.fromhex("08860a5500210300")
        self.assertEqual(parse_multistate_input(payload), 3)
        action = classify_button_action(0x0012, payload)
        self.assertEqual(action, ("long", "Long Press"))

    def test_third_reality_long_press_hold_and_release(self):
        # Third Reality 3RSB22BZ wire payload for hold: PresentValue = 0x0000 (0)
        payload_hold = bytes.fromhex("08220a5500210000")
        self.assertEqual(parse_multistate_input(payload_hold), 0)
        self.assertEqual(
            classify_button_action(0x0012, payload_hold), ("long", "Long Press")
        )

        # Third Reality 3RSB22BZ wire payload for level control: cluster 0x0008
        payload_lvl = bytes.fromhex("08230a00002000")
        self.assertEqual(
            classify_button_action(0x0008, payload_lvl), ("long", "Long Press")
        )

        # Third Reality 3RSB22BZ wire payload for release: PresentValue = 0x00FF (255)
        payload_release = bytes.fromhex("08240a550021ff00")
        self.assertEqual(parse_multistate_input(payload_release), 255)
        self.assertIsNone(classify_button_action(0x0012, payload_release))

    def test_multistate_input_uint8(self):
        # Data type 0x20 (uint8)
        payload = bytes.fromhex("08800a55002001")
        self.assertEqual(parse_multistate_input(payload), 1)

    def test_multistate_read_attributes_response(self):
        # Cmd 0x01 (Read Attributes Response), status 0x00, type 0x21, val 2
        payload = bytes.fromhex("088001550000210200")
        self.assertEqual(parse_multistate_input(payload), 2)

    def test_on_off_commands(self):
        # Wire payload: 01 7f 01 (cmd 1 = On)
        payload_on = bytes.fromhex("017f01")
        self.assertEqual(parse_on_off_command(payload_on), "on")
        self.assertEqual(
            classify_button_action(0x0006, payload_on), ("single", "Single Click")
        )

        # Wire payload: 01 83 00 (cmd 0 = Off)
        payload_off = bytes.fromhex("018300")
        self.assertEqual(parse_on_off_command(payload_off), "off")
        self.assertEqual(
            classify_button_action(0x0006, payload_off), ("single", "Single Click")
        )

        # Cmd 2 = Toggle
        payload_toggle = bytes.fromhex("018502")
        self.assertEqual(parse_on_off_command(payload_toggle), "toggle")
        self.assertEqual(
            classify_button_action(0x0006, payload_toggle), ("single", "Single Click")
        )

    def test_invalid_payloads(self):
        self.assertIsNone(parse_multistate_input(b""))
        self.assertIsNone(parse_multistate_input(b"\x00\x00"))
        self.assertIsNone(parse_on_off_command(b""))
        self.assertIsNone(classify_button_action(0x9999, b"\x00\x00\x00"))


if __name__ == "__main__":
    unittest.main()
