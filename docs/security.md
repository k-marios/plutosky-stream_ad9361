# Security

The board is a networked RF transceiver with no authentication on its control
plane. Keep it on a trusted, isolated network or a direct link. This document
describes the default login, what another host on the network can do, the
controls the release provides, and the vendor services and privileges that
remain enabled.

## Default root login and SSH

The card's files boot the stock PlutoSDR ramdisk, which starts Dropbear SSH and
gives `root` the vendor default password `analog`. The root filesystem is a RAM
disk: Dropbear generates fresh host keys at every boot (unless saved keys are
restored from QSPI), and a password changed with `passwd` lasts only until the
next reboot. The board also restarts by itself after an error in its kernel, so
do not rely on `passwd` on a board that runs unattended.

Change the password at the first login:

```sh
passwd
```

For a permanent change, build the card's files without the default password.

### Build-time options

`firmware/scripts/build-rootfs.sh` (and `make firmware`, which calls it) accepts
two environment variables:

- `ROOT_PASSWORD_HASH` replaces root's hash in `/etc/shadow`. Pass a SHA-256
  (`$5$`) or SHA-512 (`$6$`) crypt string, as printed by `openssl passwd -5` or
  `openssl passwd -6`. After the `$5$` or `$6$` prefix, only the crypt alphabet
  `[./0-9A-Za-z$=]` is accepted; the build rejects any other character.
- `SSH_AUTHORIZED_KEYS` names a file to install as
  `/root/.ssh/authorized_keys` (directory mode 700, file mode 600). When it is
  set without `ROOT_PASSWORD_HASH`, root's password is locked (`!` in
  `/etc/shadow`), so SSH accepts only the authorized key.

Examples:

```sh
ROOT_PASSWORD_HASH="$(openssl passwd -5)" make firmware
SSH_AUTHORIZED_KEYS=$HOME/.ssh/id_ed25519.pub make firmware
```

`make firmware` needs the results of the steps before it, see
[build.md](build.md). Quote a literal hash with single quotes so the shell does
not expand it. The build stops when one of the two variables is set but empty,
as it is when the passwords typed for `openssl` differ. With neither option the
build leaves the vendor login unchanged and prints a note. Give the option again
with every `make firmware`, because each build starts from the vendor's login.

### Disabling SSH and other services

The build leaves SSH on, because it is the usual way to log in to the board. If
you do not need it, block TCP port 22 at the network boundary, or build the
card's files without it. A file in `firmware/rootfs-overlay/` replaces the
vendor's file of the same name, so a script that does nothing keeps the service
from starting:

```sh
printf '#!/bin/sh\n' > firmware/rootfs-overlay/etc/init.d/S50dropbear
chmod 755 firmware/rootfs-overlay/etc/init.d/S50dropbear
make firmware
```

You can then log in only on a serial port: the console on the USB port marked
DEBUG, or the one that the USB port marked USB2.0 gives the computer. Both need the
password, and a card built with `SSH_AUTHORIZED_KEYS` alone has none, so set
`ROOT_PASSWORD_HASH` too. `netstat -ltn` on the board shows whether something
still listens on port 22.

The same works for `S45msd`, `S50avahi-daemon` and `S98autostart`, which are
described [below](#vendor-services-left-enabled). `S41network` starts the web
server and the DHCP server for the USB port. To keep only the DHCP server, copy
the script from `firmware/build/ramdisk/root/etc/init.d/`, where each build
leaves it, to `firmware/rootfs-overlay/etc/init.d/`, delete the line
`httpd -h /www` in the copy, and run `make firmware` again.

## Control plane

gRPC control on TCP port 30000 and UDP discovery on port 30001 are plaintext and
unauthenticated. There is no TLS, no password or token and no authorization
check. A session id is a coordination handle, not a credential: ids are
clock-seeded and sequential, and prove only that a client opened a session.

Read-only calls need no session, so any host that can reach port 30000 can
query the board, its sensors and its hardware state. A host that can reach the
port can also open a session and, when no stream is running, take control from
an idle or non-streaming owner: it can retune, change gain, bandwidth or
sample rate, change hardware state, start or stop transmit streams (when the
transmit interface is calibrated) and turn transmit off. While another session
has a running stream, a second session's attempt to take control fails, but
the control endpoint and discovery still answer. HTTP/2 keepalive ends a
silent session after about 8 s (the daemon sends a ping after 2 s without
traffic and waits 6 s for a reply); if that session controlled the radio,
control is released and TX turns off. That is a tidiness mechanism, not access
control.

Controls in this release:

- `--bind <addr>` binds the control listener and discovery responder to one
  address. The default is `0.0.0.0`, all interfaces. Binding a specific address
  keeps the unauthenticated control plane off other networks; a wildcard bind
  is needed to receive broadcast discovery probes, so clients should pass
  `addr=` when the daemon is bound to one address.
- `--max-sessions <N>` limits the open sessions (default 8, `0` for no limit)
  and refuses a further `Session` call with `RESOURCE_EXHAUSTED`. It keeps the
  board's two processor cores from too many sessions.
- The limit is no protection against an attack. Any client that can reach port
  30000 can keep all sessions open and lock out the others, because the daemon
  does not end idle sessions. Restart the daemon to close them, and allow only
  the managing hosts to reach the port.
- Put the board behind a firewall or on an isolated VLAN that lets only the
  managing hosts reach it. They need TCP 30000, UDP 30001 and the UDP data port
  of each stream, and TCP 22 for SSH. The board picks that port anew for each stream, from 32768 to
  60999.

Set daemon options in `DAEMON_OPTS` in `/opt/plutosky/config`. Add them to the
ones that are already there, which the daemon needs:

```sh
DAEMON_OPTS="--csr-json /opt/plutosky/csr.json --uio /dev/uio0 --chip ad9361 --bind 192.168.200.10 --max-sessions 4"
```

The `--bind` address must be one that the board has when the daemon starts.
Otherwise the daemon ends with "Cannot assign requested address", and the
supervisor gives up after five tries.
[install-sd.md](install-sd.md#change-the-settings) says how to make such a change
permanent.

These controls reduce exposure; they do not add authentication. Do not expose
the control port to an untrusted network.

## Stream data path

`OpenStream` returns an ephemeral UDP data port and a VITA stream id. Sample
data then moves directly between the host and the FPGA slots; the daemon does
not proxy it.

### Receive (board to host)

Before `StartStream`, the host sends one empty VITA packet, the hello, to the
data port ([control-protocol.md](control-protocol.md#streams)). The
daemon waits up to 2 s for it, records the source port and the board address on
that path, and sends the stream's frames to the declared `host_ip` at that
source port. Datagrams from any other source address are ignored, so a LAN host
cannot redirect an opened stream by sending a packet first; the first foreign
source is logged and later ones are counted, and the wait still ends at its
deadline under a flood. The source port may differ from the declared
`host_port`.

The VITA stream id and packet contents are not authenticated. A host on the
same L2 segment that can spoof the declared address (for example through ARP
poisoning) can still disturb the path, so keep that network segment isolated.
The SoapySDR module accepts packets only from the board's IPv4 address used for
control (`addr=`, or the source address of the discovery reply) and from the
stream's data port. It logs the first other source once per stream, with the
expected address and port. A program of your own should apply the same checks.

### Transmit (host to board)

The host sends VITA packets to the board's data port from the same address and
port that sent the hello. On the shipped kernel-pump path, the driver steers a
frame to the running transmit stream only when its UDP destination port is the
stream's data port and its source address and source port match the host path
learned from the hello. The pump also validates the VITA header, stream id,
packet size and payload geometry, and returns malformed or foreign steered
frames to the free ring instead of submitting them or counting their end
ticks. The depacketizer separately checks the VITA stream id; the stream id is
a small sequential number, not a secret.

The source match is a filter, not authentication. A LAN host that can spoof
the host's address and port, or an on-path attacker, can inject transmit
samples while a stream runs. The legacy userspace-pump `GEMSLOT_RX_STEER` path,
which the board daemon does not use, still matches by destination port only.
[slot-ioctl.md](slot-ioctl.md) describes the kernel-pump fields and checks.

### Discovery

UDP discovery on port 30001 answers the fixed probe from any source with the
board name, serial, version, control port and MAC address. Replies are
unauthenticated and can be spoofed; the SoapySDR module accepts the first valid
reply it receives. Use `addr=<board>` on networks where another host could
answer, and keep discovery off untrusted segments. Binding the daemon to a
specific address with `--bind` also stops it receiving broadcast probes.

## Vendor services left enabled

Apart from installing `/opt/plutosky` and its init script (and the optional
root-login changes above), the build repacks the stock PlutoSDR ramdisk and
changes only the iiod autostart lines of the USB gadget script. The following
vendor services remain:

- **Dropbear SSH** (`/etc/init.d/S50dropbear`) with the default root login
  described above. Host keys are generated at every boot because the root
  filesystem is a RAM disk; saved QSPI keys, if present, are restored by
  `S21misc` below.
- **Avahi/mDNS** (`/etc/init.d/S50avahi-daemon`) announces the board on the
  local network and adds another listening service. Disable it if nothing uses
  mDNS.
- **USB mass storage** (`/etc/init.d/S45msd`) exposes the vendor update image
  and files to a USB host, and the vendor update flow can write boot images.
  Connect the port marked USB2.0 only to trusted hosts, or [disable the
  service](#disabling-ssh-and-other-services).
- **USB gadget networking** (RNDIS/ECM through `S23udc` and `S40network`)
  creates another network interface. The daemon binds all interfaces by
  default, so the control plane is reachable over USB networking too unless
  `--bind` limits it. A DHCP server (`udhcpd` in `S41network`) gives the computer
  on the USB port an address.
- **Web server** (`httpd` in `/etc/init.d/S41network`) serves the vendor's
  information pages on TCP port 80, on every interface and without a login.
  Block the port if you do not use it, or
  [build the card's files without it](#disabling-ssh-and-other-services).
- **Serial login**: `/etc/inittab` offers the same root login on the serial
  console (the USB port marked DEBUG) and on the USB port marked USB2.0
  (`ttyGS0`).
- **`/etc/init.d/S98autostart`** sources `/mnt/jffs2/autorun.sh` from QSPI flash
  at boot as root. Anything that can write that flash, including a prepared
  QSPI image, runs code as root at power-on. Do not flash untrusted QSPI
  images; remove the script if the autorun hook is not used.
- **`/etc/init.d/S21misc`** restores a saved `/etc/shadow`, Dropbear host keys
  and `/root/.ssh/authorized_keys` from `/mnt/jffs2` when their checksums match.
  On a board that has used the vendor password or key save feature, this
  overrides the login settings in the card's files, so clear the saved files
  before you rely on the new settings.
- **`/etc/init.d/S15watchdog`** starts the hardware watchdog; see
  [firmware/kernel/README.md](../firmware/kernel/README.md) for the kernel
  watchdog configuration.

## Daemon privileges and DMA

`/etc/init.d/S99plutosky` runs the daemon as root under a supervisor, which
[daemon/README.md](../daemon/README.md#running-on-the-board) describes. Neither
of them switches user. The process holds `/dev/uio0` for the CSR window and
`/dev/gemslot0` for the slot pool, and through the CSR window it controls the
FPGA's AXI HP masters. The slot-pool base is a register, and the Zynq-7000 has
no IOMMU on those ports, so a memory-safety bug in the network-facing code
could read or write any of DDR. Because the daemon is also root, the same bug
would be a full board compromise.

The daemon is Rust, the vendored ADI driver is not network-facing, and the
diagnostic CSRs are reachable only through the root-only CSR window, but the
daemon does not drop privileges after opening the devices. Keep the board on a
trusted network, restrict SSH and physical access, and update the daemon
promptly. Restricting the control plane with `--bind`, `--max-sessions` and a
firewall reduces the exposure until a privilege-drop design exists.

The kernel configuration notes in
[firmware/kernel/README.md](../firmware/kernel/README.md) list the remaining
recommendations for an unattended deployment.

## Operational checklist

- Use a direct connection, an isolated switch or a dedicated VLAN with no route
  to untrusted networks. Do not port-forward the control, discovery or SSH
  ports.
- At the firewall, let only the managing hosts reach the board: TCP 22, TCP 30000,
  UDP 30001 and UDP 32768 to 60999 (the data ports of the streams). Set `--bind` to
  the management address.
- Change the root password after every start, or build the card's files with
  `ROOT_PASSWORD_HASH` and/or `SSH_AUTHORIZED_KEYS`. Disable Dropbear if SSH is
  not needed.
- Pass `addr=` in clients instead of relying on discovery where another host
  could answer, and do not share the media segment with untrusted hosts.
- Disable the vendor services you do not use (mDNS, the web server on TCP port
  80, USB mass storage, the QSPI autorun hook), and check a board that was used
  before for logins saved in its QSPI flash.
- Treat TX mute as maximum attenuation, not RF off. The onboard transmit
  amplifiers stay powered and the gateware does not drive the external
  amplifier PTT line; see [board.md](board.md).
