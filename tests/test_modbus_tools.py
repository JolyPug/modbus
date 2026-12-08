import threading
import unittest
from unittest.mock import patch

from common.modbus_tools import (
    ScanConfig, add_crc, build_read_request, find_response, parse_number_list,
    scan_modbus, validate_config,
)


def frame(*values):
    return bytes(add_crc(bytearray(values)))


class FakeSerial:
    def __init__(self, **kwargs):
        self.data = b""
        self.timeout = kwargs["timeout"]
        self.requests = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def reset_input_buffer(self):
        self.data = b""

    def write(self, request):
        self.requests.append(request)
        if request[0] == 2:
            self.data = request + frame(2, request[1], 2, 0x12, 0x34)
        return len(request)

    def flush(self):
        pass

    @property
    def in_waiting(self):
        return len(self.data)

    def read(self, size):
        chunk, self.data = self.data[:size], self.data[size:]
        return chunk


class ProtocolTests(unittest.TestCase):
    def test_request_crc(self):
        self.assertEqual(build_read_request(1, 3, 0, 1).hex(), "010300000001840a")

    def test_valid_and_exception(self):
        request = build_read_request(1, 3, 0, 1)
        reply = frame(1, 3, 2, 0x12, 0x34)
        exception = frame(1, 0x83, 2)
        self.assertEqual(find_response(reply, request), reply)
        self.assertEqual(find_response(exception, request), exception)

    def test_reject_bad_frames(self):
        request = build_read_request(1, 3, 0, 1)
        reply = frame(1, 3, 2, 0, 1)
        for invalid in (request, frame(2, 3, 2, 0, 1), frame(1, 4, 2, 0, 1),
                        frame(1, 3, 4, 0, 1, 0, 2), reply[:-1],
                        reply[:-1] + bytes([reply[-1] ^ 1]), frame(1, 0x84, 2)):
            with self.subTest(invalid=invalid):
                self.assertEqual(find_response(invalid, request), b"")

    def test_echo_noise_and_fragment(self):
        request = build_read_request(1, 3, 0, 1)
        reply = frame(1, 3, 2, 0, 5)
        self.assertFalse(find_response(request + reply[:4], request))
        self.assertEqual(find_response(b"\xff" + request + reply, request), reply)

    def test_coil(self):
        request = build_read_request(1, 1, 65535, 1)
        reply = frame(1, 1, 1, 1)
        self.assertEqual(find_response(reply, request), reply)

    def test_registers_and_timeout(self):
        self.assertEqual(parse_number_list("0,0x33,2-3"), [0, 2, 3, 51])
        for bad in ("65536", "0-999999999", "-1"):
            with self.assertRaises(ValueError):
                parse_number_list(bad)
        for bad in (0, float("nan"), float("inf")):
            config = ScanConfig("COM2", [9600], ["N"], [1], [1], [0], [3], bad)
            with self.assertRaises(ValueError):
                validate_config(config)

    def test_discovery_and_deep(self):
        for discovery, expected in ((True, 1), (False, 4)):
            with self.subTest(discovery=discovery):
                config = ScanConfig("COM2", [9600], ["N"], [1], [1, 2], [0, 51], [3, 4], 0.01,
                                    discovery=discovery)
                hits, progress, logs = [], [], []
                with patch("common.modbus_tools.serial.Serial", FakeSerial):
                    scan_modbus(config, threading.Event(), logs.append, hits.append,
                                lambda done, total: progress.append((done, total)))
                self.assertEqual(len(hits), expected)
                self.assertEqual(hits[0].address, 2)
                self.assertEqual(hits[0].value, 0x1234)
                self.assertEqual(progress[-1], (8, 8))

    def test_stop_after_first(self):
        config = ScanConfig("COM2", [9600], ["N"], [1], [2, 3], [0, 51], [3], 0.01,
                            discovery=True, stop_on_first=True)
        hits = []
        with patch("common.modbus_tools.serial.Serial", FakeSerial):
            scan_modbus(config, threading.Event(), lambda message: None, hits.append)
        self.assertEqual(len(hits), 1)


if __name__ == "__main__":
    unittest.main()
