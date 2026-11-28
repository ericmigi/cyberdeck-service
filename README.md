# Cyberdeck service

The Debian service connects the K230 Linux console to the nRF over
`/dev/ttyS2`. Its default transport uses the packaged libpebble3 JVM bridge.

For a K230 with PPoUART v1, add `--native-uart` to the daemon's existing
arguments to select the native transport. This opens the UART directly at
115200 8N1 and uses a one-packet window in each direction. Both transports
dispatch to the same keyboard, touchpad, Sharp redraw and overlay handlers.
The native link confirms that the nRF has opened its session by sending a
header-only DATA frame and checking its sequence-numbered ACK. After 15
seconds of inactivity the same probe checks the peer. Two unanswered probes
trigger a fresh reset handshake and release held keys. SIGTERM sends the existing K230 Disconnect message before exit.

Build with the normal `make cyberdeck_daemon` target. On Linux, run
`python3 tests/native_uart.py -v` to exercise the built daemon through a
pseudo-terminal and inspect its emitted Linux input events. Set
`CYBERDECK_DAEMON` to test a different executable.

Normal operation records service status and failures. Input diagnostics require
the explicit `--debug-input` switch, which logs actual keys, modifiers and JVM
transport diagnostics. Use it only with synthetic input. The `--test` switch
alone keeps the normal logging behavior.
