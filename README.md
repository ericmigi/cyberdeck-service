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

## Submitting an HTTPS result to the nRF

When launched with `--native-uart --net-result-socket=/run/cyberdeck-service/net-result.sock`,
the daemon accepts local Unix datagrams on a mode-0600 socket. The packaged override
creates the root-only runtime directory. Bind the sender to its own Unix address
(a Linux abstract address is sufficient) to receive the outcome.

The datagram consists of a four-byte unsigned nonzero request ID, a two-byte
unsigned HTTP status (100–599), and zero to 192 raw body bytes. Both integers
are big endian. For example, Python can send
`struct.pack("!IH", request_id, response.status) + body`.
The daemon forwards these fields as `K230ToNrf.net_result` over the existing
PPoUART session. It replies with ASCII `DELIVERED <id>` when the nRF transport
ACKs the message. Check the matching ID and bytes on PebbleOS to confirm
application-level receipt.

A submission waits up to 30 seconds for the radio. Failure replies use
`ERROR <id> <reason>`, with `invalid-datagram`, `invalid-http-status`,
`id-conflict`, `busy` or `radio-timeout`. Retry a missing local reply or
transient failure with the same ID and content. One result can wait at a time.
The most recent 16 delivered requests are cached for this daemon process.
After a radio reset or daemon restart, the nRF may see the same ID again.
