"""Check emitted events and both log streams using a simulated nRF, never a real login."""

import os
from pathlib import Path
import select
import shutil
import struct
import subprocess
import tempfile
import time
import unittest

from native_uart import pp, unframe, wire


class InputLoggingTest(unittest.TestCase):
    def check_logging(self, *, jvm, debug):
        executable = os.environ.get("CYBERDECK_DAEMON", "./cyberdeck_daemon")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            events = path / "events"
            events.touch()
            # Only provide stty for the legacy bridge. Never modify the host console keymap.
            (path / "stty").symlink_to(shutil.which("stty"))
            args = ["--jar", os.environ["CYBERDECK_TEST_JAR"]] if jvm else ["--native-uart"]
            if debug:
                args.append("--debug-input")
            master, slave = os.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, slave)
            with (path / "log").open("wb") as log:
                proc = subprocess.Popen([executable, "--test", "--uinput", str(events),
                                         "--uart", os.ttyname(slave), *args],
                                        env={**os.environ, "PATH": tmp, "STATE_DIRECTORY": tmp},
                                        stdout=log, stderr=log)
                try:
                    self.exchange(master, events, jvm)
                finally:
                    proc.kill()
                    proc.wait(timeout=10)
            rows = [(typ, key, value) for _, _, typ, key, value in
                    struct.iter_unpack("@llHHi", events.read_bytes())]
            self.assertIn((1, 47, 1), rows)
            self.assertIn((1, 33, 1), rows)
            text = (path / "log").read_text(errors="replace")
            self.assertIn("Formatted keypress dropped", text)
            self.assertEqual("Keyboard 47 down" in text, debug)
            self.assertEqual("Formatted base=33" in text, debug)
            if not debug:
                for sensitive in ("base=", "layer=", "ctrl=", "alt=", "code=47", "Keyboard 47",
                                  "inbound pebble protocol packet", "Received message on endpoint",
                                  "COBS frame", "sendPacketImmediately"):
                    self.assertNotIn(sensitive, text)

    def exchange(self, master, events, jvm):
        deadline = time.monotonic() + 15
        buf = b""
        ready = False
        while not ready and time.monotonic() < deadline:
            if not select.select([master], [], [], 0.1)[0]:
                continue
            buf += os.read(master, 1024)
            while b"\0" in buf:
                encoded, buf = buf.split(b"\0", 1)
                if not encoded:
                    continue
                frame = unframe(encoded)
                if frame == b"\x02\x01":
                    os.write(master, wire(b"\x03\x01\x01"))
                elif frame == b"\x03\x01\x01" and jvm:
                    ready = True
                elif frame == b"\0" and not jvm:
                    os.write(master, wire(b"\x01"))
                    ready = True
        self.assertTrue(ready, "timed out awaiting the UART session")
        raw = bytes.fromhex("0a 04 08 2f 10 01")
        formatted = bytes.fromhex("22 08 08 21 10 00 18 00 20 00")
        unsupported = bytes.fromhex("22 08 08 7e 10 03 18 00 20 00")
        # Use distinct frames as the Kotlin PP runner reads one message at a time.
        for index, payload in enumerate((raw, formatted, unsupported)):
            os.write(master, wire(bytes([index << 3]) + pp(0xCD00, payload)))
            # Wait until the receiver ACKs each frame before sending the next.
            frame = b""
            while time.monotonic() < deadline:
                if not select.select([master], [], [], 0.1)[0]:
                    continue
                frame += os.read(master, 256)
                if wire(bytes([(index << 3) | 1])).strip(b"\0") + b"\0" in frame:
                    break
            else:
                self.fail("input frame was not acknowledged")
        while time.monotonic() < deadline:
            if "Formatted keypress dropped" in (events.parent / "log").read_text(errors="replace"):
                return
            time.sleep(.02)
        self.fail("input did not reach the application handler")

    def test_native_default_and_explicit_debug(self):
        for debug in (False, True):
            with self.subTest(debug=debug):
                self.check_logging(jvm=False, debug=debug)

    @unittest.skipUnless(os.environ.get("CYBERDECK_TEST_JAR"), "provide the packaged JVM JAR")
    def test_jvm_default_and_explicit_debug(self):
        for debug in (False, True):
            with self.subTest(debug=debug):
                self.check_logging(jvm=True, debug=debug)


if __name__ == "__main__":
    unittest.main()
