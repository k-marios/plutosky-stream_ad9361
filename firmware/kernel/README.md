# Kernel

The board kernel is the ADI Linux tree the PlutoSDR firmware uses, with the
macb slot patch. Received and transmitted frames sit in a reserved pool of DDR
slots that the FPGA reads and writes directly; the driver passes slot numbers
between the Ethernet controller and the FPGA. Ordinary traffic, SSH included,
shares `eth0`.

| Path | Content |
|---|---|
| `patches/` | The Ethernet driver patch |
| `dts/` | Device-tree sources. The card uses `plutosky-stream-split.dts` |
| `compiler.sh` | Finds the ARM compiler, for both build scripts |
| `build.sh` | Fetch the pinned ADI tree, apply the patch, build zImage and DTBs |
| `tools/` | The slot test tool and host-side library test |
| `board.config` | Kernel configuration |

## Building

From the repository root:

```sh
./firmware/kernel/build.sh
./firmware/kernel/tools/build.sh
```

or `make kernel` and `make tools`.

`build.sh` needs `dtc`, `bison`, `flex`, `bc`, the OpenSSL development files and
an ARM cross compiler, and `tools/build.sh` also needs `file`.
[docs/build.md](../../docs/build.md) says how to install them and how to choose
another compiler. The kernel and the device trees go to `firmware/kernel/out/`,
the tools to `firmware/kernel/build/tools/`. Neither is committed.

`build.sh` compiles with two jobs unless `JOBS` sets another number. `build.sh
clean` deletes the kernel's source tree and the tools, in
`firmware/kernel/build`.

Each run sets the source tree in `firmware/kernel/build/linux` back to the
pinned commit and applies the patches again. Changes made there are lost, so put
them into the file in `patches/` before you run it.

The rootfs build takes the stock PlutoSDR `uramdisk.image.gz`, applies
`../rootfs-overlay/` and installs the daemon and `csr.json`. It is driven by
`../scripts/build-rootfs.sh`.

## Tests

`firmware/kernel/tools/test-host.sh` tests the driver's library on the computer.
It needs no kernel build and no board.

`gemslot_test` tests the slot device on the board, where it is
`/opt/plutosky/gemslot_test`. Stop the daemon first with
`/etc/init.d/S99plutosky stop`, because only one program at a time can open the
device. `gemslot_test -h` lists its options.

## Kernel configuration

`board.config` is the vendor AD9361 configuration plus the options the slot
fast path needs. It is a development image, not a hardened one. The
security-relevant choices are:

| Option | Setting | Effect and recommendation |
|---|---|---|
| `CONFIG_DEVMEM` | `=y`, `CONFIG_STRICT_DEVMEM` off | `/dev/mem` can reach RAM. The shipped config runs the daemon with `--uio /dev/uio0`; `/dev/mem` is only the fallback. Verify UIO, then enable `CONFIG_STRICT_DEVMEM` (and `CONFIG_IO_STRICT_DEVMEM` where supported) or disable `DEVMEM`. |
| `CONFIG_PANIC_ON_OOPS` | `=y`, `CONFIG_PANIC_TIMEOUT` `10` | An error in the kernel (an oops) restarts the board. Without it, the kernel stops only the thread that failed, which may still hold locks, and the board can stay half working until somebody restarts it. Keep the timeout non-zero, or the kernel never restarts the board itself. An error at every start restarts the board again and again: `sysctl.kernel.panic_on_oops=0` at the end of `bootargs` in `uEnv.txt` turns this off. |
| `CONFIG_HARDENED_USERCOPY` | off | User/kernel copies skip slab bounds checks. Enable it, and consider `CONFIG_FORTIFY_SOURCE`, `CONFIG_INIT_ON_ALLOC_DEFAULT_ON`, `CONFIG_SLAB_FREELIST_RANDOM` and `CONFIG_SLAB_FREELIST_HARDENED` (all off). |
| `CONFIG_IKCONFIG_PROC` | on | Exposes `/proc/config.gz` (`CONFIG_IKCONFIG` is on too). Useful for bring-up; disable in production. |
| `CONFIG_DEBUG_FS` | on, `DEBUG_FS_ALLOW_ALL` | The vendor `/etc/inittab` mounts debugfs on `/sys/kernel/debug`. Disable or restrict for deployment. |
| `CONFIG_GCC_PLUGINS` | off | All tasks share one stack canary (`CONFIG_STACKPROTECTOR_PER_TASK` needs the plugins). With them on, the kernel does not build with GCC 13, and builds with GCC 11 only if its plugin headers are installed. |
| `CONFIG_KEXEC` | on | Lets root load another kernel. Disable it if unused. |

Except for the restart after an error, these are open recommendations for a
deployment image: check the `/dev/mem` fallback before enabling `STRICT_DEVMEM`.

Already enabled: `CONFIG_STACKPROTECTOR_STRONG`, `CONFIG_SECCOMP` and
`CONFIG_SECCOMP_FILTER`, `CONFIG_STRICT_KERNEL_RWX`, and a pinned
`CONFIG_DEFAULT_HOSTNAME` with `KBUILD_BUILD_USER` and `KBUILD_BUILD_HOST` set
by `build.sh`, so no builder identity appears in the kernel.

### Watchdogs

The kernel builds the watchdog core and both watchdog drivers
(`CONFIG_CADENCE_WATCHDOG` and `CONFIG_XILINX_WATCHDOG`).
`CONFIG_WATCHDOG_NOWAYOUT` is off. The device tree enables the Cadence watchdog
as `watchdog0` at `0xf8005000` with a 10 s timeout and `reset-on-timeout`, and
the vendor ramdisk's `/etc/init.d/S15watchdog` runs BusyBox
`watchdog -t 5 -T 10 /dev/watchdog`, which pets it every 5 s once userland is
up. It restarts the board after a hard hang that stops userland. After a kernel
error nothing pets it either, so it usually restarts the board 5 to 10 s later,
before the kernel's own 10 s are over. The kernel restarts the board if the
watchdog is off. Keep both enabled. Neither notices when only the daemon or only
one processor core hangs. With `CONFIG_WATCHDOG_NOWAYOUT` off, a process that
closes `/dev/watchdog` cleanly can disable it; consider enabling
`CONFIG_WATCHDOG_NOWAYOUT=y` for an unattended deployment.
