"""Run on Linux with CYBERDECK_DAEMON pointing to a Linux build."""

import os
import select
import signal
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


def wire(packet):
    """COBS using runs split at zero and 254 nonzero bytes."""
    encoded = bytearray()
    for run in packet.split(b"\0"):
        while len(run) >= 254:
            encoded += b"\xff" + run[:254]
            run = run[254:]
        encoded.append(len(run) + 1)
        encoded += run
    return b"\0" + encoded + b"\0"


def unframe(frame):
    data = bytearray()
    while frame:
        size = frame[0]
        if not size or size > len(frame):
            raise ValueError("bad COBS block")
        data += frame[1:size]
        frame = frame[size:]
        if frame and size != 255:
            data.append(0)
    return bytes(data)


def pp(endpoint, data):
    return struct.pack(">HH", len(data), endpoint) + data


class NativeUARTTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.master, slave = os.openpty()
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, slave)
        self.events = Path(self.tmp.name) / "events"
        self.events.touch()
        executable = os.environ.get("CYBERDECK_DAEMON", "./cyberdeck_daemon")
        self.proc = subprocess.Popen(
            [executable, "--native-uart", "--test", "--uart", os.ttyname(slave),
             "--uinput", str(self.events)],
            # The mocked keymap tools must not modify the host VT.
            env={**os.environ, "STATE_DIRECTORY": self.tmp.name, "PATH": self.tmp.name},
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(self.stop)
        self.buffer = b""
        self.assertEqual(self.frame(), b"\x02\x01")

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=5)

    def frame(self, timeout=4):
        until = time.monotonic() + timeout
        while True:
            self.buffer = self.buffer.lstrip(b"\0")
            if b"\0" in self.buffer:
                frame, self.buffer = self.buffer.split(b"\0", 1)
                return unframe(frame)
            delay = until - time.monotonic()
            if delay <= 0 or not select.select([self.master], [], [], delay)[0]:
                self.fail("timed out waiting for UART frame")
            self.buffer += os.read(self.master, 1024)

    def send(self, header, payload=b""):
        os.write(self.master, wire(bytes([header]) + payload))

    def handshake(self):
        self.send(3, b"\x01\x01")
        self.assertEqual(self.frame(), b"\x03\x01\x01")
        self.confirm_open()

    def confirm_open(self):
        self.assertEqual(self.frame(), b"\x00")
        self.send(1)

    def test_missing_final_handshake_resynchronizes(self):
        self.send(3, b"\x01\x01")
        self.assertEqual(self.frame(), b"\x03\x01\x01")
        # The nRF never received that ResetComplete, so it ignores OPEN-only DATA.
        self.assertEqual(self.frame(), b"\x00")
        self.assertEqual(self.frame(), b"\x00")
        self.assertEqual(self.frame(), b"\x02\x01")
        self.handshake()
        # An open peer may reboot between the host request and the corresponding ACK.
        self.proc.terminate()
        self.assertEqual(self.frame(), b"\x08" + pp(0xCD00, b"\x0a\x00"))
        self.send(2, b"\x01")
        self.assertEqual(self.frame(), b"\x03\x01\x01")
        self.assertEqual(self.proc.wait(timeout=4), 0)


    def test_silent_peer_recovers_after_idle(self):
        self.handshake()
        self.assertEqual(self.frame(timeout=20), b"\x08")
        self.assertEqual(self.frame(), b"\x08")
        self.assertEqual(self.frame(), b"\x02\x01")
        self.handshake()
        self.proc.terminate()
        self.assertEqual(self.frame(), b"\x08" + pp(0xCD00, b"\x0a\x00"))
        self.send(9)
        self.assertEqual(self.proc.wait(timeout=4), 0)

    def test_retry_handshake_and_reliable_disconnect(self):
        self.assertEqual(self.frame(), b"\x02\x01")
        self.handshake()
        self.proc.send_signal(signal.SIGTERM)
        msg = b"\x08" + pp(0xCD00, b"\x0a\x00")
        self.assertEqual(self.frame(), msg)
        self.send(1)  # Wrong sequence does not release the outstanding packet.
        self.assertEqual(self.frame(), msg)
        self.send(9)
        self.assertEqual(self.proc.wait(timeout=4), 0)

    def test_formatted_keys_and_touchpad_share_the_native_link(self):
        self.handshake()
        # nRF emits an unshifted KEY_A followed by relative motion (2, 3).
        formatted = pp(0xCD00, bytes.fromhex("22 08 08 1e 10 00 18 00 20 00"))
        touch = pp(0xCD00, bytes.fromhex("12 06 08 02 10 03 18 01"))
        self.send(0, formatted + touch)
        self.assertEqual(self.frame(), b"\x01")
        self.proc.terminate()
        self.assertEqual(self.frame(), b"\x08" + pp(0xCD00, b"\x0a\x00"))
        self.send(9)
        self.assertEqual(self.proc.wait(timeout=4), 0)
        events = [(typ, code, value) for _, _, typ, code, value in
                  struct.iter_unpack("@llHHi", self.events.read_bytes())]
        self.assertEqual(events, [
            (1, 30, 1), (0, 0, 0), (1, 30, 0), (0, 0, 0),
            (2, 0, 2), (2, 1, 3), (0, 0, 0),
        ])

    def test_fragmentation_replay_wrap_reset_and_input(self):
        self.handshake()
        key = pp(0xCD00, b"\x0a\x04\x08\x1e\x10\x01")
        # Malformed COBS and overlong frame must resynchronize at the delimiter.
        os.write(self.master, b"\0\x08\x01\0" + b"\x01" * 320 + b"\0")
        # Split header across frames, duplicate first fragment, skip an SN.
        for seq, payload, ack in [(0, key[:2], 0), (0, key[:2], 0),
                                  (2, b"lost", 0), (1, key[2:] + key, 1)]:
            self.send(seq << 3, payload)
            self.assertEqual(self.frame(), bytes([ack << 3 | 1]))
        for i in range(2, 33):
            data = pp(0x9321, b"x" * 252)
            self.send((i % 32) << 3, data)
            self.assertEqual(self.frame(), bytes([(i % 32) << 3 | 1]))
        self.send(8, key[:5])
        self.assertEqual(self.frame(), b"\x09")
        # Peer restart clears its partial message and sequence numbers.
        self.send(2, b"\x01")
        self.assertEqual(self.frame(), b"\x03\x01\x01")
        self.send(3, b"\x01\x01")
        self.confirm_open()
        self.send(0, key)
        self.assertEqual(self.frame(), b"\x01")
        self.proc.terminate()
        self.assertEqual(self.frame(), b"\x08" + pp(0xCD00, b"\x0a\x00"))
        self.send(9)
        self.assertEqual(self.proc.wait(timeout=4), 0)
        events = [(typ, code, value) for _, _, typ, code, value in
                  struct.iter_unpack("@llHHi", self.events.read_bytes())]
        self.assertEqual(events, [(1, 30, 1), (0, 0, 0)] * 2 +
                         [(1, 30, 0), (0, 0, 0), (1, 30, 1), (0, 0, 0)])


if __name__ == "__main__":
    unittest.main()
