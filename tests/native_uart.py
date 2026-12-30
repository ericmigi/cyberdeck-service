"""Run on Linux with CYBERDECK_DAEMON pointing to a Linux build."""

import os
import select
import signal
import socket
import stat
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
        self.slave = slave
        self.addCleanup(os.close, self.master)
        self.addCleanup(os.close, slave)
        self.events = Path(self.tmp.name) / "events"
        self.events.touch()
        self.socket_path = str(Path(self.tmp.name) / "result.sock")
        executable = os.environ.get("CYBERDECK_DAEMON", "./cyberdeck_daemon")
        self.proc = subprocess.Popen(
            [executable, "--native-uart", "--test", "--uart", os.ttyname(slave),
             "--uinput", str(self.events), "--net-result-socket", self.socket_path],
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


    def result_client(self):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(client.close)
        client.bind(bytes([0]) + os.urandom(20))
        client.settimeout(4)
        until = time.monotonic() + 2
        while not os.path.exists(self.socket_path):
            if time.monotonic() >= until:
                self.fail("result socket was not created")
            time.sleep(.01)
        self.assertEqual(stat.S_IMODE(os.stat(self.socket_path).st_mode), 0o600)
        client.connect(self.socket_path)
        return client

    def test_net_result_queued_until_radio_ack_and_idempotent(self):
        client = self.result_client()
        # Protobuf expected bytes are independently constructed for this fixture.
        body = bytes(range(192))
        request = struct.pack("!IH", 123, 200) + body
        client.send(request)
        client.send(struct.pack("!IH", 123, 201))
        self.assertEqual(client.recv(128), b"ERROR 123 id-conflict")
        client.send(struct.pack("!IH", 124, 200))
        self.assertEqual(client.recv(128), b"ERROR 124 busy")
        self.handshake()
        net = bytes.fromhex("08 7b 10 c8 01 1a c0 01") + body
        wrapper = bytes.fromhex("12 c8 01") + net
        self.assertEqual(self.frame(), b"\x08" + pp(0xcd00, wrapper))
        self.assertFalse(select.select([client], [], [], .05)[0])
        self.send(9)
        self.assertEqual(client.recv(128), b"DELIVERED 123")
        client.send(request)
        self.assertEqual(client.recv(128), b"DELIVERED 123")
        self.assertFalse(select.select([self.master], [], [], .05)[0])
        client.send(request[:-1])
        self.assertEqual(client.recv(128), b"ERROR 123 id-conflict")

    def stall_daemon_writes(self):
        # Fill the daemon's side of the UART so that its next write times out.
        # The kernel moves queued bytes on in the background, which makes room again for a while.
        os.set_blocking(self.slave, False)
        for size in (4096, 1):
            full = 0
            while full < 5:
                try:
                    os.write(self.slave, b"\x01" * size)
                    full = 0
                except BlockingIOError:
                    full += 1
                    time.sleep(.01)

    def drain(self):
        os.set_blocking(self.master, False)
        with self.assertRaises(BlockingIOError):
            while True:
                os.read(self.master, 65536)
        self.buffer = b""

    def test_net_result_send_timeout_restarts_the_link(self):
        client = self.result_client()
        self.handshake()
        self.stall_daemon_writes()
        client.send(struct.pack("!IH", 7, 200))
        time.sleep(.7)
        self.drain()
        self.assertEqual(self.frame(), b"\x02\x01")

    def test_failed_reply_does_not_replay_the_frame(self):
        client = self.result_client()
        self.handshake()
        client.send(struct.pack("!IH", 7, 200))
        self.assertEqual(self.frame()[:1], b"\x08")
        # The daemon waits for the ACK; its answer to this reset request times out instead.
        self.stall_daemon_writes()
        self.send(2, b"\x01")
        time.sleep(1.2)
        self.drain()
        self.assertEqual(self.frame(), b"\x02\x01")
        # A frame boundary alone must not deliver that reset request again.
        os.write(self.master, b"\0")
        self.assertEqual(self.frame(), b"\x02\x01")

    def test_net_result_expires_when_no_radio_appears(self):
        client = self.result_client()
        client.send(struct.pack("!IH", 19, 502))
        client.settimeout(35)
        self.assertEqual(client.recv(128), b"ERROR 19 radio-timeout")

    def test_net_result_retries_across_peer_reset_and_validates_limits(self):
        client = self.result_client()
        for data, expected in [
            (b"xyz", b"ERROR 0 invalid-datagram"),
            (struct.pack("!IH", 0, 200), b"ERROR 0 invalid-datagram"),
            (struct.pack("!IH", 1, 99), b"ERROR 1 invalid-http-status"),
            (struct.pack("!IH", 1, 600), b"ERROR 1 invalid-http-status"),
            (struct.pack("!IH", 1, 200) + bytes(193), b"ERROR 1 invalid-datagram"),
        ]:
            client.send(data)
            self.assertEqual(client.recv(128), expected)
        self.handshake()
        client.send(struct.pack("!IH", 42, 204))
        expected = b"\x08" + pp(0xcd00, bytes.fromhex("12 07 08 2a 10 cc 01 1a 00"))
        self.assertEqual(self.frame(), expected)
        self.send(2, b"\x01")
        self.assertEqual(self.frame(), b"\x03\x01\x01")
        self.send(3, b"\x01\x01")
        self.confirm_open()
        self.assertEqual(self.frame(), expected)
        self.send(9)
        self.assertEqual(client.recv(128), b"DELIVERED 42")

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
