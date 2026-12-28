# GEM slot interface

The Ethernet driver patch in `firmware/kernel/patches/` adds `/dev/gemslot0`.
Frames live in a reserved pool of DDR slots that the Ethernet controller and
the FPGA both read and write directly, and the driver moves slot numbers between them.
The definitions are in `include/uapi/linux/gemslot.h`.

The device is single-open. The slot pool, steering state and direct streams are
device-wide, so a second `open(2)` of `/dev/gemslot0` fails with `-EBUSY` until
the first file is released. The daemon opens the device once at start-up and
keeps it open, so diagnostic tools such as `gemslot_test` and a second daemon
fail with `-EBUSY` while it runs; stop the daemon before opening the device
from another program.

## Slot pool

The pool holds two rings: board to host, which the FPGA fills and the Ethernet
controller sends, and host to board, which the Ethernet controller fills and
the FPGA reads. With the shipped kernel and device tree it is 40 MiB at
`0x2D800000`, with 2048 slots of 9728 bytes per ring. A frame starts 2 bytes
into its slot, so the IPv4 header and the VITA packet are word-aligned.

## Calls

Every call is an ioctl with magic `'G'`.

| Number | Call | Purpose |
|---|---|---|
| 0 | `GEMSLOT_GET_INFO` | Pool address, size and slot geometry |
| 1 | `GEMSLOT_TX_SUBMIT` | Diagnostic: send slots from user space |
| 2 | `GEMSLOT_TX_COMPLETIONS` | Diagnostic: slots the controller has sent |
| 3 | `GEMSLOT_RX_STEER` | Diagnostic: divert a UDP port's frames to user space |
| 4 | `GEMSLOT_RX_POLL` | Steered frames waiting |
| 5 | `GEMSLOT_RX_RETURN` | Give steered slots back |
| 6 | `GEMSLOT_WAIT` | Block until completions or steered frames are pending |
| 7 | `GEMSLOT_STREAM_START` | Hand a stream to the kernel pump |
| 8 | `GEMSLOT_STREAM_STOP` | Stop a stream and drain its slots |
| 9 | `GEMSLOT_STREAM_STATUS` | A stream's counters |
| 10 | `GEMSLOT_GET_CAPS` | Bit 0 set when the driver has the kernel pump |

In the call names, `TX` and `RX` are seen from the Ethernet controller: `TX` is
board to host, which is a receive stream for the client, and `RX` is host to
board.

`mmap` at offset 0 gives access to the pool, up to the size in
`GEMSLOT_GET_INFO`. Slot n of a ring starts at `tx_offset` or `rx_offset` plus n
times `slot_size`, and its frame 2 bytes later.

`GEMSLOT_TX_SUBMIT`, `GEMSLOT_TX_COMPLETIONS`, `GEMSLOT_RX_POLL` and
`GEMSLOT_RX_RETURN` return the number of slots they handled, at most 64 in one
call. The usual errors are:

| Error | Cause |
|---|---|
| `-EBUSY` | A stream already uses this direction. Most diagnostic calls of a direction also fail while its stream runs |
| `-ENETDOWN` | `GEMSLOT_STREAM_START` or `GEMSLOT_TX_SUBMIT` while the interface is down |
| `-ENODEV` | `GEMSLOT_STREAM_START` when the driver has no kernel pump, for example because the device tree does not name the FPGA's registers |
| `-ETIMEDOUT` | `GEMSLOT_STREAM_STOP` could not drain the stream's slots within a second |
| `-ENOENT` | `GEMSLOT_STREAM_STOP` or `GEMSLOT_STREAM_STATUS` for a stream that this file does not own |
| `-EINVAL` | A field out of range |

When the Ethernet link goes down, the running streams stop, and `active` in
`GEMSLOT_STREAM_STATUS` becomes 0.

The daemon streams through the kernel pump: a kernel thread moves slots
between the Ethernet controller and the FPGA with no per-frame work in user
space. One stream in each direction may run at a time. The daemon uses
`GEMSLOT_RX_POLL` and `GEMSLOT_RX_RETURN` at start-up to return slots an
earlier run left steered.

### Transmit stream fields

A transmit stream fills three more fields of `struct gemslot_stream_config`:

| Field | Meaning |
|---|---|
| `host_ip` | Host IPv4 source address in host byte order: a 32-bit integer holding the address as a big-endian numeric value (`192.168.2.10` is `0xC0A8020A`), the same form the driver decodes from the frame |
| `host_port` | Host UDP source port, host byte order |
| `stream_id` | VITA stream id the frames must carry, the value `OpenStream` returns |

All three must be non-zero for a transmit stream. The daemon fills them from
the source address and port of the host's first, empty VITA packet and the
stream id it assigned. A receive stream leaves them zero.

The receive classifier accepts only frames with a fixed 14-byte Ethernet,
20-byte IPv4 (no options), 8-byte UDP and 24-byte VITA header, and requires
the IPv4 and UDP lengths to agree with the Ethernet frame. VLAN tags, IPv4
options, fragments and mismatched lengths stay on the normal network stack.
Frames carrying Ethernet padding or a retained FCS therefore do not match:
keep `rx` checksum offload enabled on the interface (the default), which
makes the GEM discard the FCS before the frame reaches the classifier.

For a transmit stream the classifier steers a frame only when its UDP
destination port is the stream's data port and its source IPv4 address and
UDP source port match `host_ip` and `host_port`. Frames for the same port from
another sender stay on the normal stack.

Before submitting a steered frame, the kernel pump checks the VITA header
(packet type, class id, sample-count timestamp and trailer), the stream id,
the packet size against the frame length and the payload geometry for the
stream's format. A malformed frame, a frame for another stream, an empty frame
without the end-of-burst trailer or a frame whose payload holds no whole sample
or block is returned to the free ring and counted in the stream's `dropped`
status instead of being submitted; it does not advance `consumed_ticks`. A
non-empty payload without a whole sample or block is dropped even when the
trailer bit is set. Only an empty trailer-only end-of-burst frame (trailer bit
set, no payload) is accepted and submitted with zero samples; its timestamp is
its end tick. The end tick the driver reports is therefore only computed for
frames the depacketizer can accept.

The legacy `GEMSLOT_RX_STEER` path (the userspace pump, which the shipped
board daemon does not use) still matches by UDP destination port only and has
no source filter.

Closing `/dev/gemslot0` stops any direct stream the file owns and, once release
has cleaned up, makes the device available to the next open. If no transmit
stream is still draining at that point, the driver also clears the port map,
drains the steer ring and returns every steered or outstanding receive slot to
the free ring, so a userspace pump that exits without returning its slots does
not strand them or starve the receive ring. Otherwise the next close does this.

`GEMSLOT_STREAM_STOP` waits up to one second for the stream's slots to drain
and returns `-ETIMEDOUT` if they have not. `close(2)` cannot report a stop
failure to its caller: if stopping a stream owned by the closing file times
out, the driver logs a warning and clears the file's ownership while the pump
keeps draining. The device can be opened again meanwhile, but the draining
stream keeps its slots: until the pump clears it, starting that direction fails
with `-EBUSY`, and so does every diagnostic call that shares slots or
completions with it. A stop from a later opener returns `-ENOENT` because the
stream no longer has an owner. A caller that gets `-ETIMEDOUT` from
`GEMSLOT_STREAM_STOP` still owns the stream and may retry the stop.

A receive stream cannot drain while the Ethernet link is down, because its
queued frames are neither sent nor given back until the link returns. It then
drains without help. If a direction stays busy with the link up, a slot was lost
and only a reboot frees it.

Completions of `GEMSLOT_TX_SUBMIT` outlive the file that submitted the slots.
While any are unread, `GEMSLOT_STREAM_START` for receive fails with `-EBUSY`;
`GEMSLOT_TX_COMPLETIONS` reads them.

Frames that do not belong to a stream, SSH included, are copied into the
normal network stack.
