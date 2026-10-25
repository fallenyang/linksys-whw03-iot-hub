import shutil
import tempfile
import unittest

from sinric_bridge.theengs_decoder import TheengsDecoderWrapper, extract_ad_structures


class TestTheengsDecoder(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.decoder = TheengsDecoderWrapper()

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_extract_ad_structures(self):
        # 02 01 06 -> Flags (len 2, type 0x01)
        # 09 16 3d fd 54 00 64 10 19 28 -> Service Data 16-bit (len 9, type 0x16, uuid 0xfd3d)
        payload = bytes.fromhex("02010609163dfd540064101928")
        parsed = extract_ad_structures(payload)
        self.assertEqual(parsed.get("servicedatauuid"), "fd3d")
        self.assertEqual(parsed.get("servicedata"), "540064101928")

    def test_extract_manufacturer_and_name(self):
        # 09 09 54 65 73 74 44 65 76 00 -> Local name "TestDev" (len 9, type 0x09)
        # 05 ff 59 00 12 34 -> Manufacturer data 0x0059 (len 5, type 0xFF)
        payload = bytes.fromhex("0909546573744465760005ff59001234")
        parsed = extract_ad_structures(payload)
        self.assertEqual(parsed.get("name"), "TestDev")
        self.assertEqual(parsed.get("manufacturerdata"), "59001234")

    def test_decode_switchbot_meter(self):
        if not self.decoder.is_available:
            self.skipTest("TheengsDecoder native library not available")

        # SwitchBot Meter payload with 0xfd3d service data
        raw_payload = bytes.fromhex("02010609163dfd540064101928")
        result = self.decoder.decode_advertisement("C0:38:96:11:22:33", -68, raw_payload)

        self.assertIsNotNone(result)
        self.assertEqual(result.get("brand"), "SwitchBot")
        self.assertEqual(result.get("id"), "C0:38:96:11:22:33")
        self.assertEqual(result.get("battery"), 100)
        self.assertEqual(result.get("humidity"), 40)
        self.assertTrue(result.get("theengs_decoded"))

    def test_unrecognized_payload_returns_none(self):
        if not self.decoder.is_available:
            self.skipTest("TheengsDecoder native library not available")

        # Unknown/empty service data
        raw_payload = bytes.fromhex("0201060316ffff")
        result = self.decoder.decode_advertisement("00:11:22:33:44:55", -75, raw_payload)
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
