# Optional K230 native UART package

This local riscv64 package adds the audited daemon from commit
`1d2251042e39cf0e690514ed51f3b79bb5c9c84d` alongside the installed
`cyberdeck-service`. Installation leaves the current unit, JAR and factory
self-test in place. The package has no maintainer scripts.

## Enable or revert on Debian

Install the add-on on the K230 with `sudo apt install ./cyberdeck-service-native_0.1+native.2-1_riscv64.deb`.
To use the native backend on its next service start, run:

```sh
sudo install -d /etc/systemd/system/cyberdeck-service.service.d
sudo ln -s /usr/share/cyberdeck-service-native/native-uart.conf /etc/systemd/system/cyberdeck-service.service.d/90-native-uart.conf
sudo systemctl daemon-reload
systemctl show -p ExecStart cyberdeck-service.service
```

The effective command should use `/usr/lib/cyberdeck-service-native/cyberdeck_daemon --native-uart`.
Restart `cyberdeck-service.service` when a brief interruption to nRF input is acceptable.
This version keeps raw and formatted key contents out of normal logs. Use
`--debug-input` only with synthetic keys. The factory JVM executable belongs
to the original base package and has its own logging behavior.
A ready session produces `PPoG session opened, ready` after an nRF ACK. To revert:

```sh
sudo rm /etc/systemd/system/cyberdeck-service.service.d/90-native-uart.conf
sudo systemctl daemon-reload
sudo systemctl restart cyberdeck-service.service
sudo apt remove cyberdeck-service-native
```

## Reproduce the package

Run `debian/native-addon/build.sh /path/to/tested/cyberdeck_daemon /output/directory`
from a Linux checkout with GNU coreutils and dpkg-deb 1.22.22. The script checks
the original ELF SHA-256 and packages the verified bytes with fixed ownership,
timestamps and compression settings. It includes this file and the upstream copyright.

To rebuild the ELF, mount the daemon checkout at `/src`, initialize its pinned
`src/nanopb` submodule, and build in that directory. The verified toolchain used
Debian trixie arm64 image `debian@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0`,
GNU make 4.4.1-2, GCC/G++ riscv64 cross metapackages 4:14.2.0-1, cross binutils
2.44-3, OpenJDK 21.0.13.1+2-1~deb13u1, and protobuf compiler/Python
3.21.12-11+deb13u1.

```sh
make -Bj4 cyberdeck_daemon JAVA_HOME=/usr/lib/jvm/java-21-openjdk-arm64 CC=riscv64-linux-gnu-gcc CXX=riscv64-linux-gnu-g++
sha256sum cyberdeck_daemon
```

The tested ELF SHA-256 is `acae1051b052847a3fda3973fa0385a1141e1dfc3940801d4a5e3914ca54eb2d`.
