# Installing the SD card

The [release page](https://github.com/k-marios/plutosky-stream_ad9361/releases) has the
card's files as a zip, the card zip. To build it yourself, follow
[build.md](build.md); `make release` puts it into `build/release/`.

## Before the first start

Fit a dummy load or an attenuator to both transmit ports. The board sends a test tone
there each time the daemon starts, also after a restart by hand or by itself, and its
transmit amplifiers are always on, as [board.md](board.md) explains. The daemon is the
program on the board that controls the radio.

## Write the card

1. Unpack the card zip. Open a terminal in the unpacked folder, the one with
   `SHA256SUMS` in it, and check the files:

   ```sh
   sha256sum -c SHA256SUMS
   ```

2. Format a microSD card as FAT32. The Zynq boot ROM does not read exFAT, which
   many systems choose for cards larger than 32 GB. On Linux, find the card's
   name and compare the size with your card:

   ```sh
   lsblk -o NAME,SIZE,MODEL,MOUNTPOINTS
   ```

   Below, replace `sdX` with that name. The card's partition is then `sdX1`, or
   `mmcblk0p1` if the card is `mmcblk0`. Unmount every partition of the card for
   which `lsblk` shows a mount point:

   ```sh
   sudo umount /dev/sdX1
   ```

   The next commands erase the whole card, or another disk if the name is wrong,
   so check it twice:

   ```sh
   sudo parted --script /dev/sdX mklabel msdos mkpart primary fat32 1MiB 100%
   sudo mkfs.vfat -F 32 /dev/sdX1
   ```

   If the second one says that the partition is mounted, unmount it and run it
   again. Then take the card out and insert it again, so that the computer mounts
   it.

3. Copy the contents of the folder, not the folder itself, to the top level of
   the card:

   ```text
   BOOT.bin
   devicetree.dtb
   uEnv.txt
   uImage
   uramdisk.image.gz
   README.txt
   LICENSES.txt
   SHA256SUMS
   ```

   The board needs the first five. Keep `LICENSES.txt` with them if you
   pass them on.

4. Eject the card, so that everything is written.

## First start

1. Unplug all USB cables from the board. It has no power switch, so this is how to
   switch it off.
2. Insert the card. The slot is on the other side of the board, behind the USB port
   marked DEBUG.
3. Set both of the small switches marked BOOT to off, away from the word ON. The board
   then starts from the card. In the vendor's case, open the case to reach them.
4. Connect Ethernet. Then connect the port marked DEBUG or the one marked USB2.0 to a
   computer or a USB power supply with a USB-C cable. Either port gives the board its
   power, and it starts.
5. Give the computer's Ethernet port an address in the board's network, such as
   `192.168.200.2` with the netmask `255.255.255.0`. The board has
   `192.168.200.10`. With NetworkManager, as on Ubuntu Desktop, replace `eth0` with the
   name that `ip link` shows for the port:

   ```sh
   sudo nmcli connection add type ethernet ifname eth0 con-name plutosky \
       ipv4.method manual ipv4.addresses 192.168.200.2/24
   sudo nmcli connection up plutosky
   ```

   `sudo nmcli connection delete plutosky` removes the setting again.
6. Log in as `root` with the vendor's default password `analog`:

   ```sh
   ssh root@192.168.200.10
   ```

   Change it with `passwd`. The root filesystem is a RAM disk, so the change
   lasts only until the next start. For a permanent one, build the card's files with
   `ROOT_PASSWORD_HASH` or `SSH_AUTHORIZED_KEYS`, as [security.md](security.md)
   describes. It also says how to turn SSH off.

   The board makes new SSH host keys at every start, so `ssh` warns of a changed
   key the next time. `ssh-keygen -R 192.168.200.10` forgets the old one.
7. See in the log on the board that the daemon is ready:

   ```sh
   grep plutosky /var/log/messages
   ```

   After some seconds it shows a line with `plutosky-stream 0.1.0 up:` and one with
   `control service on 0.0.0.0:30000`. If it does not, see [Read the log](#read-the-log).
8. Build and install the SoapySDR module on the computer, as the
   [README](../README.md#soapysdr-module) describes, and look for the board:

   ```sh
   SoapySDRUtil --find="driver=plutosky"
   ```

   It prints `Found device 0` with the board's address and serial. If it finds nothing, see
   [Troubleshooting](soapy-usage.md#troubleshooting).

[soapy-usage.md](soapy-usage.md) goes on from here.

## If the board does not answer

- Connect the port marked DEBUG to the computer. The computer gets two serial ports
  from it, such as `ttyUSB0` and `ttyUSB1`, which `sudo dmesg | tail` shows. The
  second one is the serial console, at 115200 baud with 8 data bits, no parity and
  1 stop bit. `sudo screen /dev/ttyUSB1 115200` opens it (package `screen`). It
  shows the start from U-Boot on and takes the same login.
- If the U-Boot variable `ipaddr_eth` is set in the board's flash memory, the
  board has that address instead. `fw_printenv ipaddr_eth` shows it.
- The port marked USB2.0, or USB on the vendor's case, is a network adapter with the
  board at `192.168.2.1`, where SSH works too.
- With nothing on the serial console, check that both BOOT switches are off, that the
  card is FAT32, and that `BOOT.bin` is at its top level.
- To go back to the firmware in the board's flash memory, unplug all USB cables, set
  BOOT switch 1 to on and leave 2 off.

[board.md](board.md#ports-and-switches) shows and lists all ports, switches and lights.

## Change the settings

The daemon starts from `/etc/init.d/S99plutosky`, which reads its settings from
`/opt/plutosky/config`. The comments in that file explain each of them. `DAEMON_OPTS` holds
the options of the daemon, which [daemon/README.md](../daemon/README.md#options) lists. Add
new ones to those that are already there, because the daemon needs them.

**Until the next start of the board:** change the file on the board and restart the daemon:

```sh
vi /opt/plutosky/config
/etc/init.d/S99plutosky restart
```

The root filesystem is a RAM disk, so the change is gone after the next start.

**For good:** change `firmware/rootfs-overlay/opt/plutosky/config` in the source code and
build the card's files again. The first time, this takes all steps in [build.md](build.md),
Vivado included, because `make firmware` puts together what the steps before it have built.
After that, `make firmware` alone is enough. If you set `ROOT_PASSWORD_HASH` or
`SSH_AUTHORIZED_KEYS` before, set it again, or the card has the vendor's password. Then copy
the files from `build/sd/` to the top level of the card. For the address there is a shorter
way.

## Set the address

The board has `192.168.200.10` with the netmask `255.255.255.0`. The boot loader's settings
in the board's flash memory go before the settings file, and they stay when the card
changes. To set another address, log in to the board and run:

```sh
fw_setenv ipaddr_eth 192.168.1.50
fw_setenv netmask_eth 255.255.255.0
reboot
```

If `fw_setenv` reports a bad CRC, stop: the flash memory then has no valid settings.

- `fw_printenv ipaddr_eth` shows the address that is set. `fw_setenv ipaddr_eth` without a
  value removes it, and the settings file counts again.
- To try an address until the next start, change `ETH_IPADDR` and `ETH_NETMASK` in
  `/opt/plutosky/config` and restart the daemon. An SSH connection to the old address stops
  then.
- For DHCP, build the card with an empty `ETH_IPADDR=` in the settings file, and leave
  `ipaddr_eth` unset. DHCP cannot be switched on while the board runs.
  `SoapySDRUtil --find="driver=plutosky"` shows the address that the board got.

If you cannot reach the board afterwards, log in over one of the USB ports, as described
[above](#if-the-board-does-not-answer).

## Read the log

The daemon's messages go to the system log on the board, marked `plutosky-streamd`:

```sh
grep -hs plutosky /var/log/messages.0 /var/log/messages
tail -F /var/log/messages
```

The log is in RAM, so it is empty after a start. When it reaches 200 KB, it moves to
`messages.0`. The board has no clock that runs without power, so the dates start in 1970.

After an error in its Linux kernel, the board restarts by itself within about 10 seconds, and
then needs as long as after any start. Programs have to set up their
[streams](soapy-usage.md#troubleshooting) again. The log is empty then, and only the serial
console has shown the error. To record it, leave this running on the computer, with the port
from [above](#if-the-board-does-not-answer):

```sh
sudo screen -L -Logfile board.log /dev/ttyUSB1 115200
```

Press no key in it while the board starts, because that can stop U-Boot. Ctrl-A, then K and Y,
ends the recording. Closing the window does not.

| Message | Meaning |
|---|---|
| `control service on` | The daemon is ready. `up: serial=` comes shortly before it, also when the daemon then fails |
| `LVDS aligned`, `clock supervisor gate: released` | Normal while the radio starts or changes its rate |
| `transmit streams are refused until the TX LVDS eye is found` | The board can only receive. Restart the daemon to try again |
| `did not converge` | The transmit calibration was disturbed or not good at this frequency. The image and the LO leakage may be stronger |
| `the radio's sample clock dropped out` | Start the streams again |
| `sessions already open` | The limit `--max-sessions` is reached |
| `SoC magic is`, `SoC CSR layout is version` | `BOOT.bin` and the other files are not from the same build. Copy all files to the card again |
| `daemon exited with status` | The daemon ended with an error, which is in the lines before, and starts again |
| `giving up after` | The daemon stays off. Remove the cause and restart it |

For a more detailed log, add the line `export RUST_LOG=debug` to `/opt/plutosky/config` and
restart the daemon.

## Stop and restart the daemon

```sh
/etc/init.d/S99plutosky stop
/etc/init.d/S99plutosky start
/etc/init.d/S99plutosky restart
```

When the daemon ends with an error, it starts again after 1, 2, 4 and 8 seconds. After five
failures in a row, each within 30 s of its start, it stays off. Remove the cause, which is in
the log, and use `restart`. [daemon/README.md](../daemon/README.md#running-on-the-board) has
the details and the settings for this.
