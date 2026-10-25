"""
Theengs Decoder C-Extension & ctypes Bridge for Linksys WHW03 IoT Hub.

Provides ultra-fast C++ BLE advertisement decoding (<1ms per frame)
with support for 130+ BLE device brands without manual packet slicing.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import subprocess
from typing import Any

logger = logging.getLogger("TheengsDecoder")

SO_CANDIDATE_PATHS = [
    "/usr/lib/libtheengs_decoder.so",
    "/data/iot-hub/lib/libtheengs_decoder.so",
    os.path.join(os.path.dirname(__file__), "../build/libtheengs_decoder.so"),
    os.path.join(os.path.dirname(__file__), "../build/libtheengs_decoder_native.so"),
    "/tmp/theengs_decoder/libtheengs_decoder.so",
    "/tmp/theengs_decoder/libtheengs_decoder_native.so",
]

BIN_CANDIDATE_PATHS = [
    "/usr/sbin/theengs_decoder",
    "/data/iot-hub/bin/theengs_decoder",
    os.path.join(os.path.dirname(__file__), "../build/theengs_decoder"),
    "/tmp/theengs_decoder/theengs_decoder_arm",
    "/tmp/theengs_decoder/theengs_test",
]


def extract_ad_structures(payload_bytes: bytes) -> dict[str, Any]:
    """Parse Bluetooth SIG advertising AD structures into Theengs JSON input fields."""
    ad_data: dict[str, Any] = {}
    i = 0
    p_len = len(payload_bytes)

    while i < p_len:
        length = payload_bytes[i]
        if length == 0 or (i + 1 + length) > p_len:
            break

        ad_type = payload_bytes[i + 1]
        data = payload_bytes[i + 2 : i + 1 + length]

        # 0x16: Service Data - 16-bit UUID
        if ad_type == 0x16 and len(data) >= 2:
            uuid16 = f"{data[1]:02x}{data[0]:02x}"
            ad_data["servicedatauuid"] = uuid16
            ad_data["servicedata"] = data[2:].hex()

        # 0x20: Service Data - 32-bit UUID
        elif ad_type == 0x20 and len(data) >= 4:
            uuid32 = f"{data[3]:02x}{data[2]:02x}{data[1]:02x}{data[0]:02x}"
            ad_data["servicedatauuid"] = uuid32
            ad_data["servicedata"] = data[4:].hex()

        # 0xFF: Manufacturer Specific Data
        elif ad_type == 0xFF and len(data) >= 2:
            ad_data["manufacturerdata"] = data.hex()

        # 0x08, 0x09: Shortened or Complete Local Name
        elif ad_type in (0x08, 0x09) and data:
            try:
                ad_data["name"] = data.decode("utf-8", errors="ignore").strip("\x00")
            except (UnicodeDecodeError, AttributeError):
                pass

        i += 1 + length

    return ad_data


class TheengsDecoderWrapper:
    """Wrapper around libtheengs_decoder.so C-API with CLI fallback."""

    def __init__(self, lib_path: str | None = None, bin_path: str | None = None):
        self._lib: ctypes.CDLL | None = None
        self._decoder_ptr: int | None = None
        self._bin_path: str | None = None
        self._available: bool = False

        # 1. Attempt loading shared library via ctypes (fastest in-memory path)
        paths_to_try = [lib_path] if lib_path else SO_CANDIDATE_PATHS
        for p in paths_to_try:
            if p and os.path.isfile(p):
                try:
                    lib = ctypes.CDLL(p)
                    lib.theengs_init.restype = ctypes.c_void_p
                    lib.theengs_free_decoder.argtypes = [ctypes.c_void_p]
                    lib.theengs_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
                    lib.theengs_decode.restype = ctypes.c_void_p
                    lib.theengs_free_string.argtypes = [ctypes.c_void_p]

                    ptr = lib.theengs_init()
                    if ptr:
                        self._lib = lib
                        self._decoder_ptr = ptr
                        self._available = True
                        logger.info(f"Loaded TheengsDecoder native shared library: {p}")
                        break
                except (OSError, AttributeError) as err:
                    logger.debug(f"Failed loading {p}: {err}")

        # 2. Check CLI fallback binary if shared library is not loaded
        if not self._available:
            bin_paths = [bin_path] if bin_path else BIN_CANDIDATE_PATHS
            for bp in bin_paths:
                if bp and os.path.isfile(bp) and os.access(bp, os.X_OK):
                    self._bin_path = bp
                    self._available = True
                    logger.info(f"Using TheengsDecoder CLI binary: {bp}")
                    break

        if not self._available:
            logger.warning("TheengsDecoder library/binary not found.")

    def __del__(self):
        if self._lib and self._decoder_ptr:
            try:
                self._lib.theengs_free_decoder(self._decoder_ptr)
            except (OSError, AttributeError):
                pass
            self._decoder_ptr = None

    @property
    def is_available(self) -> bool:
        return self._available

    def decode_advertisement(
        self, mac: str, rssi: int, payload_bytes: bytes
    ) -> dict[str, Any] | None:
        """Decode raw BLE advertisement structures into rich telemetry dictionary."""
        if not self._available or not payload_bytes:
            return None

        ad_dict = extract_ad_structures(payload_bytes)
        if not ad_dict:
            return None

        ad_dict["id"] = mac.upper()
        ad_dict["rssi"] = rssi

        json_input = json.dumps(ad_dict)

        # Path A: Fast In-Memory ctypes decode
        if self._lib and self._decoder_ptr:
            try:
                res_ptr = self._lib.theengs_decode(
                    self._decoder_ptr, json_input.encode("utf-8")
                )
                if res_ptr:
                    res_bytes = ctypes.string_at(res_ptr)
                    self._lib.theengs_free_string(res_ptr)
                    decoded = json.loads(res_bytes.decode("utf-8"))
                    return self._standardize_telemetry(decoded)
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
                logger.debug(f"TheengsDecoder C-API decode error: {e}")
                return None

        # Path B: CLI Subprocess fallback
        if self._bin_path:
            try:
                proc = subprocess.run(
                    [self._bin_path, json_input],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    decoded = json.loads(proc.stdout.strip())
                    return self._standardize_telemetry(decoded)
            except (subprocess.SubprocessError, json.JSONDecodeError) as e:
                logger.debug(f"TheengsDecoder CLI decode error: {e}")

        return None

    def _standardize_telemetry(self, raw_data: dict[str, Any]) -> dict[str, Any]:
        """Map Theengs Decoder attributes to standardized IoT Hub telemetry keys."""
        telemetry: dict[str, Any] = dict(raw_data)

        # Standardize temperature
        if "tempc" in raw_data and "temperature" not in raw_data:
            telemetry["temperature"] = raw_data["tempc"]
        elif "temp" in raw_data and "temperature" not in raw_data:
            telemetry["temperature"] = raw_data["temp"]

        # Standardize humidity
        if "hum" in raw_data and "humidity" not in raw_data:
            telemetry["humidity"] = raw_data["hum"]

        # Standardize battery
        if "batt" in raw_data and "battery" not in raw_data:
            telemetry["battery"] = raw_data["batt"]

        # Standardize motion
        if "motion" in raw_data:
            telemetry["motion"] = bool(raw_data["motion"])

        # Standardize contact / open state
        if "open" in raw_data and "contact" not in raw_data:
            telemetry["contact"] = not bool(raw_data["open"])

        # Standardize light / lux
        if "lux" in raw_data and "light" not in raw_data:
            telemetry["light"] = raw_data["lux"]

        # Metadata flag
        telemetry["theengs_decoded"] = True
        return telemetry
