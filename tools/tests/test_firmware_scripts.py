"""The firmware image helpers against synthetic inputs.

``mkimage.py`` is exercised end to end and its legacy-image header and CRCs are
recomputed here. ``extract-uboot.py`` is given a synthetic Zynq image and must
find the partition by its load address and wrap it in an ELF32 executable.
``build-rootfs.sh`` is asked to validate its inputs, which checks the root
password hash alphabet without unpacking a vendor ramdisk.
``build-bitstream.sh`` runs in a tree of its own with stand-ins for the LiteX
target and Vivado. ``fetch-vendor.sh``, the kernel's ``build.sh`` and the
top-level Makefile run in such a tree too, with stand-ins for what they fetch
and call, and ``build-rootfs.sh`` repacks a small ramdisk.
``daemon-licenses.py`` gets its packages from a stand-in for cargo.
"""

import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import zipfile
import zlib

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPTS = os.path.join(ROOT, "firmware", "scripts")
MKIMAGE = os.path.join(SCRIPTS, "mkimage.py")
EXTRACT_UBOOT = os.path.join(SCRIPTS, "extract-uboot.py")
BUILD_ROOTFS = os.path.join(SCRIPTS, "build-rootfs.sh")
BUILD_BITSTREAM = os.path.join(SCRIPTS, "build-bitstream.sh")
FETCH_VENDOR = os.path.join(SCRIPTS, "fetch-vendor.sh")
DAEMON_LICENSES = os.path.join(SCRIPTS, "daemon-licenses.py")
BUILD_KERNEL = os.path.join(ROOT, "firmware", "kernel", "build.sh")
ARM_COMPILER = os.path.join(ROOT, "firmware", "kernel", "compiler.sh")

# Elaborates as the LiteX target does: csr.json goes into the output directory,
# the Vivado project and its constraints below it.
STAND_IN_LITEX = """#!/bin/bash
while [ "$1" != --output-dir ]; do shift; done
mkdir -p "$2/gateware"
echo "registers $RUN" > "$2/csr.json"
touch "$2/gateware/plutosky_stream.tcl"
printf '%b\\n' "${LIMITS-set_bus_skew -from a -to b 10\\nset_bus_skew -from c -to d 10}" \
    > "$2/gateware/plutosky_stream.xdc"
"""
# Writes the lines of Vivado 2026.2's reports that say whether timing is met.
STAND_IN_VIVADO = """#!/bin/bash
[ -z "${VIVADO_EXITS:-}" ] || exit "$VIVADO_EXITS"
echo "1. checking no_clock (${NO_CLOCK:-0})
All user specified timing constraints are met." > plutosky_stream_timing.rpt
[ -z "${TIMING:-}" ] || echo "$TIMING" > plutosky_stream_timing.rpt
[ -n "${NO_SKEW_REPORT:-}" ] ||
    printf 'Bus Skew Report\\n%b\\n' "${SKEW:-$SKEW_MET\\n$SKEW_MET}" > plutosky_stream_bus_skew.rpt
echo "bitstream $RUN" > plutosky_stream.bit
"""
SKEW_MET = "Slack (MET) :             8.274ns  (requirement - actual skew)"
SKEW_VIOLATED = "Slack (VIOLATED) :        -0.726ns  (requirement - actual skew)"
MISSED_TIMING = {
    "timing": {"TIMING": "Timing constraints are not met."},
    "no_timing_constraints": {"TIMING": "There are no user specified timing constraints."},
    "unclocked_register": {"NO_CLOCK": "1"},
    "skew": {"SKEW": SKEW_MET + "\\n" + SKEW_VIOLATED},
    "one_skew_constraint_dropped": {"SKEW": SKEW_MET},
    "no_skew_constraints": {"SKEW": "No bus skew constraints"},
    "no_skew_limits": {"SKEW": "No bus skew constraints", "LIMITS": ""},
    "no_skew_report": {"NO_SKEW_REPORT": "1"},
}

UIMAGE_MAGIC = 0x27051956
OS_LINUX = 5
ARCH_ARM = 2
TYPE_KERNEL = 2
TYPE_RAMDISK = 3
COMP_NONE = 0
COMP_GZIP = 1
UIMAGE_HEADER_BYTES = 64

IHT_OFFSET = 0x40
IHT_VERSION = 0x01020000
IMAGE_HEADER_WORD = 0x20
PHT_WORD = 0x30
PHT_OFFSET = PHT_WORD * 4
DATA_OFFSET = 0x200
U_BOOT_LOAD = 0x04000000
U_BOOT_ENTRY = 0x04000000
ELF_PAYLOAD_OFFSET = 0x1000

VALID_PASSWORD_HASHES = [
    "$5$plutosalt$xstIdzyDf9F2aJyZF4MxcrByzZlM4V5ajsdo/bOS6YD",
    "$6$plutosalt$"
    "r5DELLr2WihCUPh6W9zpvXS6xWtWiZsmMPpEoJIKtgm0kV4LKZhScJv3dipmX"
    "bORKKV8t91WxwRCepy9iqllI1",
    "$6$rounds=5000$plutosalt$abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789./=",
]
INVALID_PASSWORD_HASHES = [
    # A backslash would be interpreted by awk -v when the hash is installed.
    "$6$plutosalt$abcdef\\ghijkl",
    # A colon splits /etc/shadow fields, and whitespace would split the line.
    "$5$plutosalt$abcdef:ghijkl",
    "$6$plutosalt$abcdef ghijkl",
    "$5$plutosalt$abcdef\tghijkl",
    # Characters outside the crypt alphabet, and unsupported prefixes.
    "$6$plutosalt$abcdef*ghijkl",
    "$6$plutosalt$abcdef+ghijkl",
    "$1$plutosalt$abcdefghijkl",
    "$6$",
]


def run(script, *args):
    return subprocess.run([sys.executable, script, *args],
                          capture_output=True, text=True)


def run_build_rootfs(tmp_path, password_hash, **settings):
    """Run build-rootfs.sh in validate-only mode with a synthetic vendor image."""
    vendor = tmp_path / "uramdisk.image.gz"
    vendor.write_bytes(b"\0" * 128)
    env = dict(os.environ)
    for key in ("VENDOR_RAMDISK", "ROOT_PASSWORD_HASH", "SSH_AUTHORIZED_KEYS",
                "ROOTFS_VALIDATE_ONLY"):
        env.pop(key, None)
    env["VENDOR_RAMDISK"] = str(vendor)
    env["ROOTFS_VALIDATE_ONLY"] = "1"
    if password_hash is not None:
        env["ROOT_PASSWORD_HASH"] = password_hash
    env.update(settings)
    return subprocess.run(["bash", BUILD_ROOTFS], env=env, capture_output=True, text=True)


def write_script(path, text):
    path.write_text(text)
    path.chmod(0o755)
    return str(path)


def run_build_bitstream(tmp_path, run_name, **extra):
    """Run build-bitstream.sh in a copy of the tree and return its exit code with
    what it left for the firmware build."""
    tree = tmp_path / "tree"
    scripts = tree / "firmware" / "scripts"
    if not tree.exists():
        scripts.mkdir(parents=True)
        (tree / "gateware").mkdir()
        shutil.copy(BUILD_BITSTREAM, scripts)
    tools = tmp_path / "bin"
    tools.mkdir(exist_ok=True)
    write_script(tools / "vivado", STAND_IN_VIVADO)
    settings = tmp_path / "settings64.sh"
    settings.write_text("PATH=%s:$PATH\n" % tools)
    env = dict(os.environ, RUN=run_name, VIVADO_SETTINGS=str(settings), SKEW_MET=SKEW_MET,
               PYTHON=write_script(tools / "litex-python", STAND_IN_LITEX))
    for key in ("BUILD_DIR", "ALLOW_TIMING_FAILURE"):
        env.pop(key, None)
    env.update(extra)
    done = subprocess.run(["bash", str(scripts / "build-bitstream.sh")], env=env,
                          cwd=str(tmp_path), capture_output=True, text=True)
    out = tree / "build" / "gateware"
    return done, [(out / name).read_text().strip() if (out / name).exists() else None
                  for name in ("plutosky_stream.bit", "csr.json")]


def uimage_fields(image):
    magic = struct.unpack_from(">I", image, 0)[0]
    hcrc, timestamp, size, load, entry, dcrc = struct.unpack_from(">6I", image, 4)
    os_type, arch, image_type, comp = struct.unpack_from(">4B", image, 28)
    name = image[32:64].split(b"\0", 1)[0].decode("ascii")
    return {
        "magic": magic,
        "header_crc": hcrc,
        "timestamp": timestamp,
        "size": size,
        "load": load,
        "entry": entry,
        "data_crc": dcrc,
        "os": os_type,
        "arch": arch,
        "type": image_type,
        "comp": comp,
        "name": name,
    }


def header_crc(image):
    header = bytearray(image[:UIMAGE_HEADER_BYTES])
    header[4:8] = b"\0\0\0\0"
    return zlib.crc32(header) & 0xffffffff


def make_boot_image(partitions):
    """A minimal Zynq BOOT.bin holding the given (load, entry, payload) parts."""
    placed = []
    cursor = DATA_OFFSET
    for load, entry, payload in partitions:
        assert len(payload) % 4 == 0
        cursor = (cursor + 15) & ~15
        placed.append((cursor, load, entry, payload))
        cursor += len(payload)
    end = max(cursor, PHT_OFFSET + len(partitions) * 0x40)
    blob = bytearray(end)
    struct.pack_into("<IIII", blob, IHT_OFFSET, IHT_VERSION, len(partitions), 0,
                     IMAGE_HEADER_WORD)
    struct.pack_into("<IIII", blob, IMAGE_HEADER_WORD * 4, 0, PHT_WORD, 0, 0)
    for index, (start, load, entry, payload) in enumerate(placed):
        struct.pack_into("<10I", blob, PHT_OFFSET + index * 0x40,
                         0, 0, len(payload) // 4, load, entry, start // 4,
                         0, 0, 0, 0)
        blob[start:start + len(payload)] = payload
    return bytes(blob)


def test_mkimage_ramdisk_header_crcs_and_payload(tmp_path):
    data = b"\x1f\x8b" + bytes(range(32))
    source = tmp_path / "rootfs.cpio.gz"
    output = tmp_path / "uramdisk.image.gz"
    source.write_bytes(data)

    done = run(MKIMAGE, "ramdisk", str(source), str(output),
               "--comp", "gzip", "--name", "plutosky-stream")
    assert done.returncode == 0, done.stdout + done.stderr
    image = output.read_bytes()
    fields = uimage_fields(image)

    assert len(image) == UIMAGE_HEADER_BYTES + len(data)
    assert fields["magic"] == UIMAGE_MAGIC
    assert fields["header_crc"] == header_crc(image)
    assert fields["data_crc"] == zlib.crc32(data) & 0xffffffff
    assert fields["timestamp"] == 0
    assert fields["size"] == len(data)
    assert fields["load"] == 0
    assert fields["entry"] == 0
    assert fields["os"] == OS_LINUX
    assert fields["arch"] == ARCH_ARM
    assert fields["type"] == TYPE_RAMDISK
    assert fields["comp"] == COMP_GZIP
    assert fields["name"] == "plutosky-stream"
    assert image[UIMAGE_HEADER_BYTES:] == data


def test_mkimage_kernel_options_round_trip(tmp_path):
    data = b"\x00" * 17 + b"kernel-data"
    source = tmp_path / "zImage"
    output = tmp_path / "uImage"
    source.write_bytes(data)

    done = run(MKIMAGE, "kernel", str(source), str(output),
               "--load", "0x8000", "--entry", "0x8000",
               "--timestamp", "0x12345678", "--name", "test-kernel")
    assert done.returncode == 0, done.stdout + done.stderr
    image = output.read_bytes()
    fields = uimage_fields(image)

    assert fields["magic"] == UIMAGE_MAGIC
    assert fields["header_crc"] == header_crc(image)
    assert fields["data_crc"] == zlib.crc32(data) & 0xffffffff
    assert fields["timestamp"] == 0x12345678
    assert fields["size"] == len(data)
    assert fields["load"] == 0x8000
    assert fields["entry"] == 0x8000
    assert fields["type"] == TYPE_KERNEL
    assert fields["comp"] == COMP_NONE
    assert fields["name"] == "test-kernel"
    assert image[UIMAGE_HEADER_BYTES:] == data


def test_extract_uboot_finds_the_partition_by_load_address_and_wraps_it(tmp_path):
    fsbl = b"FSBL" * 16
    other = b"OTHR" * 12
    uboot = b"U-Boot payload!!" * 6
    blob = make_boot_image([
        (0x00000000, 0x00000000, fsbl),
        (0x00100000, 0x00100000, other),
        (U_BOOT_LOAD, U_BOOT_ENTRY, uboot),
    ])
    image = tmp_path / "BOOT.bin"
    output = tmp_path / "u-boot.elf"
    image.write_bytes(blob)

    done = run(EXTRACT_UBOOT, str(image), str(output))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "U-Boot partition 2: %d bytes" % len(uboot) in done.stdout

    elf = output.read_bytes()
    assert elf[:4] == b"\x7fELF"
    assert elf[4] == 1          # ELFCLASS32
    assert elf[5] == 1          # ELFDATA2LSB
    assert elf[6] == 1          # EV_CURRENT
    e_type, e_machine = struct.unpack_from("<HH", elf, 16)
    assert (e_type, e_machine) == (2, 40)
    assert struct.unpack_from("<I", elf, 20)[0] == 1
    assert struct.unpack_from("<I", elf, 24)[0] == U_BOOT_ENTRY
    assert struct.unpack_from("<I", elf, 28)[0] == 52       # e_phoff
    assert struct.unpack_from("<I", elf, 32)[0] == 0        # e_shoff
    assert struct.unpack_from("<HH", elf, 40) == (52, 32)   # e_ehsize, e_phentsize
    assert struct.unpack_from("<H", elf, 44)[0] == 1        # e_phnum
    phdr = struct.unpack_from("<8I", elf, 52)
    assert phdr == (1, ELF_PAYLOAD_OFFSET, U_BOOT_LOAD, U_BOOT_LOAD,
                    len(uboot), len(uboot), 5, 0x1000)
    assert len(elf) == ELF_PAYLOAD_OFFSET + len(uboot)
    assert elf[ELF_PAYLOAD_OFFSET:] == uboot


def test_extract_uboot_rejects_an_image_without_a_header_table(tmp_path):
    image = tmp_path / "BOOT.bin"
    output = tmp_path / "u-boot.elf"
    image.write_bytes(b"\0" * 0x100)

    done = run(EXTRACT_UBOOT, str(image), str(output))
    assert done.returncode != 0
    assert "image header table 0x01020000 not found" in done.stderr
    assert not output.exists()


def test_extract_uboot_rejects_an_image_without_a_uboot_partition(tmp_path):
    image = tmp_path / "BOOT.bin"
    output = tmp_path / "u-boot.elf"
    image.write_bytes(make_boot_image([
        (0x00000000, 0x00000000, b"FSBL" * 16),
        (0x00100000, 0x00100000, b"OTHR" * 12),
    ]))

    done = run(EXTRACT_UBOOT, str(image), str(output))
    assert done.returncode != 0
    assert "no U-Boot partition at load 0x04000000" in done.stderr
    assert not output.exists()


def test_extract_uboot_rejects_a_partition_past_the_end(tmp_path):
    blob = make_boot_image([(U_BOOT_LOAD, U_BOOT_ENTRY, b"U-Boot payload!!" * 6)])
    image = tmp_path / "BOOT.bin"
    output = tmp_path / "u-boot.elf"
    image.write_bytes(blob[:-8])

    done = run(EXTRACT_UBOOT, str(image), str(output))
    assert done.returncode != 0
    assert "U-Boot partition extends past the image" in done.stderr
    assert not output.exists()


@pytest.mark.parametrize("password_hash", VALID_PASSWORD_HASHES)
def test_build_rootfs_accepts_crypt_password_hashes(tmp_path, password_hash):
    done = run_build_rootfs(tmp_path, password_hash)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "build-rootfs.sh: inputs are valid" in done.stdout


@pytest.mark.parametrize("password_hash", INVALID_PASSWORD_HASHES)
def test_build_rootfs_rejects_malformed_password_hashes(tmp_path, password_hash):
    done = run_build_rootfs(tmp_path, password_hash)
    assert done.returncode == 1
    assert "ROOT_PASSWORD_HASH must be a SHA-256 or SHA-512 crypt hash" in done.stderr
    assert "after $5$ or $6$ use only [./0-9A-Za-z$=]" in done.stderr
    assert "inputs are valid" not in done.stdout


def test_build_rootfs_accepts_no_password_hash(tmp_path):
    done = run_build_rootfs(tmp_path, None)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "build-rootfs.sh: inputs are valid" in done.stdout


@pytest.mark.parametrize("name", ["ROOT_PASSWORD_HASH", "SSH_AUTHORIZED_KEYS"])
def test_build_rootfs_refuses_an_empty_root_login(tmp_path, name):
    # As in ROOT_PASSWORD_HASH="$(openssl passwd -5)" with two different passwords.
    done = run_build_rootfs(tmp_path, None, **{name: ""})
    assert done.returncode == 1
    assert name + " is empty" in done.stderr


def test_build_bitstream_takes_a_relative_virtualenv(tmp_path):
    folder = tmp_path / "venv" / "bin"
    folder.mkdir(parents=True)
    write_script(folder / "python", STAND_IN_LITEX)
    done, published = run_build_bitstream(tmp_path, "one", PYTHON="", LITEX_VENV="venv")
    assert done.returncode == 0, done.stderr
    assert published == ["bitstream one", "registers one"]


@pytest.mark.parametrize("build_dir", [None, "relative/dir", "{tmp}/with a space"])
def test_build_bitstream_publishes_the_bitstream_and_its_registers(tmp_path, build_dir):
    extra = {} if build_dir is None else {"BUILD_DIR": build_dir.format(tmp=tmp_path)}
    for run_name in ("one", "two"):
        done, published = run_build_bitstream(tmp_path, run_name, **extra)
        assert done.returncode == 0, done.stderr
        assert published == ["bitstream " + run_name, "registers " + run_name]


@pytest.mark.parametrize("extra", [
    {"VIVADO_EXITS": "1"},
    # Vivado reports success without a bitstream.
    {"VIVADO_EXITS": "0"},
    {"BUILD_DIR": "tree/build/gateware"},
    {"BUILD_DIR": "tree/build"},
], ids=["vivado_fails", "no_bitstream", "output_dir", "above_output_dir"])
def test_build_bitstream_keeps_the_last_pair_when_it_fails(tmp_path, extra):
    run_build_bitstream(tmp_path, "one")
    done, published = run_build_bitstream(tmp_path, "two", **extra)
    assert done.returncode != 0
    assert published == ["bitstream one", "registers one"]


@pytest.mark.parametrize("missed", MISSED_TIMING.values(), ids=MISSED_TIMING)
def test_build_bitstream_refuses_a_design_that_misses_timing(tmp_path, missed):
    run_build_bitstream(tmp_path, "one")
    done, published = run_build_bitstream(tmp_path, "two", **missed)
    assert done.returncode != 0
    assert re.search("do not meet|does not meet|are not timed", done.stderr)
    assert published == ["bitstream one", "registers one"]

    done, published = run_build_bitstream(tmp_path, "three", ALLOW_TIMING_FAILURE="1", **missed)
    assert done.returncode == 0, done.stderr
    assert "warning: ALLOW_TIMING_FAILURE=1" in done.stderr
    assert published == ["bitstream three", "registers three"]


def zip_of(path, **members):
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in members.items():
            archive.writestr(name.replace("__", "."), data)
    return "file://%s" % path, hashlib.sha256(path.read_bytes()).hexdigest()


def fetch_vendor(tree, uboot, **env):
    """Runs fetch-vendor.sh with a release that holds this U-Boot, and returns
    the U-Boot it leaves for the boot image."""
    release = hashlib.sha256(uboot).hexdigest()[:8]
    sd = zip_of(tree / ("sd-%s.zip" % release), uramdisk__image__gz=b"ramdisk",
                BOOT__bin=make_boot_image([(U_BOOT_LOAD, U_BOOT_ENTRY, uboot)]))
    qspi = zip_of(tree / ("qspi-%s.zip" % release), fsbl__elf=b"FSBL")
    (tree / "firmware" / "upstream.lock").write_text(
        "VENDOR_SD_URL=%s\nVENDOR_SD_SHA256=%s\n"
        "VENDOR_QSPI_URL=%s\nVENDOR_QSPI_SHA256=%s\n" % (sd + qspi))
    done = subprocess.run(["bash", str(tree / "firmware" / "scripts" / "fetch-vendor.sh")],
                          env=dict({k: v for k, v in os.environ.items()
                                    if k not in ("VENDOR_DIR", "VENDOR_UBOOT")}, **env),
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    return (tree / "build" / "vendor" / "u-boot.elf").read_bytes()


@pytest.mark.skipif(not (shutil.which("curl") and shutil.which("unzip")),
                    reason="needs curl and unzip")
def test_fetch_vendor_takes_u_boot_from_the_release_it_fetched(tmp_path):
    scripts = tmp_path / "firmware" / "scripts"
    scripts.mkdir(parents=True)
    for script in (FETCH_VENDOR, EXTRACT_UBOOT):
        shutil.copy(script, scripts)
    old, new = b"U-Boot, old one!" * 4, b"U-Boot, new one!" * 4
    override = tmp_path / "mine.elf"
    override.write_bytes(b"U-Boot of my own")

    assert fetch_vendor(tmp_path, old)[ELF_PAYLOAD_OFFSET:] == old
    assert fetch_vendor(tmp_path, new)[ELF_PAYLOAD_OFFSET:] == new
    assert fetch_vendor(tmp_path, new, VENDOR_UBOOT=str(override)) == b"U-Boot of my own"
    assert fetch_vendor(tmp_path, new)[ELF_PAYLOAD_OFFSET:] == new


STAND_IN_MAKE = """#!/bin/bash
mkdir -p "$2/arch/arm/boot" && cp "$2/driver.c" "$2/arch/arm/boot/zImage"
"""
STAND_IN_DTC = """#!/bin/bash
in=${*: -1}
while [ "$1" != -o ]; do shift; done
grep -q ';' "$in" || { echo "FATAL ERROR: Unable to parse input tree" >&2; exit 1; }
cp "$in" "$2"
"""
DRIVER_PATCH = """--- a/driver.c
+++ b/driver.c
@@ -1,3 +1,3 @@
 first
-second
+patched
 third
"""


def git(tree, *args):
    # Without the user's own settings, which may ask for a signature.
    alone = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@t",
                           *args], check=True, capture_output=True, text=True,
                          env=alone).stdout.strip()


@pytest.fixture
def kernel_tree(tmp_path):
    """A tree with the kernel's build.sh, a small upstream repository, one patch
    and stand-ins for make, dtc and the compiler."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    git(upstream, "init", "-q")
    git(upstream, "config", "uploadpack.allowAnySHA1InWant", "true")
    kernel = tmp_path / "firmware" / "kernel"
    (kernel / "patches").mkdir(parents=True)
    (kernel / "dts").mkdir()
    shutil.copy(BUILD_KERNEL, kernel)
    shutil.copy(ARM_COMPILER, kernel)
    (kernel / "patches" / "0001-driver.patch").write_text(DRIVER_PATCH)
    (kernel / "board.config").write_text("")
    for name in ("plutosky-stream.dts", "plutosky-stream-split.dts"):
        (kernel / "dts" / name).write_text("%s;\n" % name)
    tools = tmp_path / "bin"
    tools.mkdir()
    write_script(tools / "make", STAND_IN_MAKE)
    write_script(tools / "dtc", STAND_IN_DTC)

    def build(driver=None, **settings):
        if driver is not None:
            (upstream / "driver.c").write_text(driver)
            git(upstream, "add", "driver.c")
            git(upstream, "commit", "-q", "-m", "driver")
            (tmp_path / "firmware" / "upstream.lock").write_text(
                "LINUX_REMOTE=file://%s\nLINUX_SHA=%s\n"
                % (upstream, git(upstream, "rev-parse", "HEAD")))
        env = dict(os.environ, PATH="%s:%s" % (tools, os.environ["PATH"]), REAL_CC="true")
        env.update(settings)
        return subprocess.run(["bash", str(kernel / "build.sh")], env=env,
                              capture_output=True, text=True)

    build.kernel = kernel
    build.tools = tools
    build.dts = kernel / "dts"
    build.out = kernel / "out"
    return build


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_kernel_build_moves_a_patched_tree_to_a_new_pin(kernel_tree):
    # The second build is one of the same pin.
    for driver, rest in (("first\nsecond\nthird\n", ""), (None, ""),
                         ("first\nsecond\nthird\nfourth\n", "fourth\n")):
        done = kernel_tree(driver)
        assert done.returncode == 0, done.stdout + done.stderr
        assert (kernel_tree.out / "zImage").read_text() == "first\npatched\nthird\n" + rest


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
@pytest.mark.parametrize("broken", ["plutosky-stream.dts", "plutosky-stream-split.dts"])
def test_kernel_build_stops_at_a_device_tree_that_does_not_compile(kernel_tree, broken):
    assert kernel_tree("first\nsecond\nthird\n").returncode == 0
    output = kernel_tree.out / {"plutosky-stream.dts": "devicetree.dtb"}.get(
        broken, "devicetree-split.dtb")
    assert output.read_text() == broken + ";\n"
    (kernel_tree.dts / broken).write_text("no semicolon\n")
    done = kernel_tree()
    assert done.returncode != 0
    assert "Unable to parse input tree" in done.stderr
    assert not output.exists()


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
@pytest.mark.parametrize("prefix", ["test-arm-", "%s/with space/test-arm-"])
def test_kernel_build_wraps_a_compiler_of_the_same_name(kernel_tree, tmp_path, prefix):
    # The wrapper is first on PATH, under the name of the compiler that it starts.
    name = "test-arm-gcc"
    folder = kernel_tree.tools
    if "/" in prefix:
        prefix %= tmp_path
        folder = tmp_path / "with space"
        folder.mkdir()
    write_script(folder / name, '#!/bin/sh\necho "compiler $*"\n')
    write_script(kernel_tree.tools / "make",
                 STAND_IN_MAKE + 'echo "prefix $CROSS_COMPILE" >> "%s/prefix"\n' % tmp_path)
    done = kernel_tree("first\nsecond\nthird\n", CROSS_COMPILE=prefix, REAL_CC="")
    assert done.returncode == 0, done.stdout + done.stderr
    assert set((tmp_path / "prefix").read_text().splitlines()) == {"prefix test-arm-"}
    wrappers = kernel_tree.kernel / "build" / "ccwrap"
    path = "%s:%s:%s" % (wrappers, kernel_tree.tools, os.environ["PATH"])
    done = subprocess.run([str(wrappers / name), "-c", "a.c"], env=dict(os.environ, PATH=path),
                          capture_output=True, text=True, timeout=10)
    assert done.stdout == "compiler -mfloat-abi=soft -c a.c\n"


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_kernel_build_stops_on_a_directory_without_a_prefix(kernel_tree):
    # It would take the compiler for the computer itself.
    write_script(kernel_tree.tools / "gcc", "#!/bin/sh\n")
    done = kernel_tree("first\nsecond\nthird\n", CROSS_COMPILE="%s/" % kernel_tree.tools,
                       REAL_CC="")
    assert done.returncode == 1
    assert "no prefix after it" in done.stderr


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_kernel_build_leaves_no_wrapper_of_another_compiler(kernel_tree):
    wrappers = kernel_tree.kernel / "build" / "ccwrap"
    wrappers.mkdir(parents=True)
    (wrappers / "other-gcc").write_text("")
    assert kernel_tree("first\nsecond\nthird\n").returncode == 0
    assert "other-gcc" not in os.listdir(wrappers)


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_kernel_clean_needs_no_compiler(kernel_tree):
    assert kernel_tree("first\nsecond\nthird\n").returncode == 0
    build = kernel_tree.kernel / "build"
    assert build.is_dir()
    done = subprocess.run(["bash", str(kernel_tree.kernel / "build.sh"), "clean"],
                          env=dict(os.environ, REAL_CC="no-such-compiler"))
    assert done.returncode == 0 and not build.exists()


@pytest.mark.parametrize("installed, real_cc, chosen", [
    (["test-arm-gcc", "test-arm-gcc-11"], "", "test-arm-gcc-11"),
    (["test-arm-gcc"], "", "test-arm-gcc"),
    (["test-arm-gcc", "test-arm-gcc-13"], "test-arm-gcc-13", "test-arm-gcc-13"),
    (["test-arm-gcc"], "test-arm-gcc-13", None),
    ([], "", None)])
def test_arm_compiler_choice(tmp_path, installed, real_cc, chosen):
    for name in installed:
        write_script(tmp_path / name, "#!/bin/sh\n")
    done = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", '. "$1"; echo "$real_cc"', "-", ARM_COMPILER],
        env=dict(os.environ, PATH="%s:%s" % (tmp_path, os.environ["PATH"]), cross="test-arm-",
                 REAL_CC=real_cc, CC="cc"), capture_output=True, text=True)
    if chosen:
        assert (done.returncode, done.stdout) == (0, "%s\n" % (tmp_path / chosen)), done.stderr
    else:
        assert done.returncode == 1 and "no ARM compiler" in done.stderr


@pytest.mark.skipif(not all(shutil.which(tool) for tool in ("fakeroot", "cpio", "gzip")),
                    reason="needs fakeroot, cpio and gzip")
@pytest.mark.parametrize("umask", [0o022, 0o027, 0o077])
def test_rootfs_modes_do_not_depend_on_the_umask_of_the_checkout(tmp_path, umask):
    tree = tmp_path / "tree"
    vendor = tmp_path / "vendor"
    (vendor / "etc" / "init.d").mkdir(parents=True)
    (vendor / "opt").mkdir()
    disabled = re.findall(r'^disable "(.*)"$', open(BUILD_ROOTFS).read(), re.M)
    assert disabled
    (vendor / "etc" / "init.d" / "S23udc").write_text(
        "".join(line.replace("\\$", "$") + "\n" for line in disabled))
    for path in (vendor, vendor / "etc", vendor / "etc" / "init.d", vendor / "opt"):
        path.chmod(0o755)
    archive = subprocess.run("find . | cpio -o -H newc --quiet | gzip", shell=True, check=True,
                             cwd=str(vendor), capture_output=True).stdout
    image = tmp_path / "uramdisk.image.gz"
    image.write_bytes(b"\0" * UIMAGE_HEADER_BYTES + archive)

    # As git leaves them: only the executable bit is recorded.
    shutil.copytree(os.path.join(ROOT, "firmware", "rootfs-overlay"),
                    tree / "firmware" / "rootfs-overlay")
    (tree / "firmware" / "scripts").mkdir()
    shutil.copy(BUILD_ROOTFS, tree / "firmware" / "scripts")
    for parent, _, files in os.walk(tree / "firmware" / "rootfs-overlay"):
        os.chmod(parent, 0o777 & ~umask)
        for name in files:
            executable = os.access(os.path.join(parent, name), os.X_OK)
            os.chmod(os.path.join(parent, name), (0o777 if executable else 0o666) & ~umask)
    env = {k: v for k, v in os.environ.items()
           if k not in ("ROOT_PASSWORD_HASH", "SSH_AUTHORIZED_KEYS", "ROOTFS_VALIDATE_ONLY")}
    done = subprocess.run(["bash", str(tree / "firmware" / "scripts" / "build-rootfs.sh")],
                          env=dict(env, VENDOR_RAMDISK=str(image)), capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    listing = subprocess.run("gzip -dc '%s' | cpio -tv --quiet"
                             % (tree / "build" / "out" / "rootfs.cpio.gz"),
                             shell=True, check=True, capture_output=True, text=True).stdout
    modes = {line.split()[-1]: line.split()[0] for line in listing.splitlines()}
    assert modes == {
        ".": "drwxr-xr-x", "etc": "drwxr-xr-x", "etc/init.d": "drwxr-xr-x",
        "etc/init.d/S23udc": "-rwxr-xr-x", "etc/init.d/S99plutosky": "-rwxr-xr-x",
        "opt": "drwxr-xr-x", "opt/plutosky": "drwxr-xr-x", "opt/plutosky/config": "-rw-r--r--"}


def test_card_settings_do_not_depend_on_those_in_the_flash():
    with open(os.path.join(ROOT, "firmware", "boot", "uEnv.txt"), "rb") as f:
        text = f.read().decode("ascii")
    assert text.endswith("\n") and "\r" not in text
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    settings = dict(line.split("=", 1) for line in lines)
    assert len(settings) == len(lines)
    bootargs = settings.pop("bootargs").split()
    assert {"console=ttyPS0,115200", "root=/dev/ram0",
            "uio_pdrv_genirq.of_id=generic-uio"} <= set(bootargs)
    assert settings == {
        # Another firmware can have saved other names, such as uramdisk.image.xz.
        "kernel_image": "uImage",
        "devicetree_image": "devicetree.dtb",
        "ramdisk_image": "uramdisk.image.gz",
        # An empty value removes the variable. With "kuiper" in mode_rootfs there would
        # be no ramdisk, and U-Boot would run a saved uenvcmd before the start.
        "mode_rootfs": "",
        "uenvcmd": "",
        # The saved command can end with saveenv, which writes the flash at every start.
        "adi_loadvals": "true"}
    with open(os.path.join(SCRIPTS, "make-release.sh")) as f:
        card = re.search(r"^card=\((.*)\)$", f.read(), re.MULTILINE).group(1).split()
    names = [value for key, value in settings.items() if key.endswith("_image")]
    assert sorted(names + ["BOOT.bin", "uEnv.txt"]) == sorted(card)


def test_release_zip_has_the_card_files_and_a_guide(tmp_path):
    # The tree is inside a repository that is not its own.
    tree = tmp_path / "tree"
    if shutil.which("git"):
        git(tmp_path, "init", "-q")
        git(tmp_path, "commit", "-q", "--allow-empty", "-m", "something else")
    texts = ["NOTICE", "LICENSE", "firmware/kernel/COPYING"]
    for name in texts + ["firmware/build.conf", "firmware/boot/card-readme.txt",
                         "firmware/scripts/make-release.sh"]:
        (tree / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(os.path.join(ROOT, name), tree / name)
    card = ["BOOT.bin", "devicetree.dtb", "uEnv.txt", "uImage", "uramdisk.image.gz"]
    (tree / "build" / "sd").mkdir(parents=True)
    for name in card:
        (tree / "build" / "sd" / name).write_text(name)
    (tree / "build" / "sd" / "SHA256SUMS").write_text("".join(
        "%s  %s\n" % (hashlib.sha256(name.encode()).hexdigest(), name) for name in card))
    (tree / "build" / "sd" / "notes.txt").write_text("not for the card")
    (tree / "build" / "daemon-licenses.txt").write_text("the daemon's libraries\n")
    script = ["bash", str(tree / "firmware" / "scripts" / "make-release.sh")]
    with open(tree / "firmware" / "build.conf", "a") as conf:
        conf.write("SOURCE_URL=\n")

    done = subprocess.run(script, check=True, capture_output=True, text=True)
    guide = (tree / "firmware" / "boot" / "card-readme.txt").read_text()
    with zipfile.ZipFile(done.stdout.strip()) as release:
        files = {name.split("/", 1)[1]: release.read(name)
                 for name in release.namelist() if not name.endswith("/")}
    assert files["README.txt"].decode() == guide
    sums = dict(reversed(line.split()) for line in files.pop("SHA256SUMS").decode().splitlines())
    assert sums == {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    assert set(files) == set(card) | {"README.txt", "LICENSES.txt"}
    # Every text is there in full, in the order that the head of the file names.
    texts.append("build/daemon-licenses.txt")
    parts = re.split(r"^#{78}\n# (.*)\n#{78}\n\n", files["LICENSES.txt"].decode(),
                     flags=re.MULTILINE)
    assert re.findall(r"^(\S+)   ", parts[0], re.MULTILINE) == parts[1::2] == texts
    for name, part in zip(texts, parts[2::2]):
        assert part.strip() == (tree / name).read_text().strip()

    # A run that fails leaves no zip that looks like its result.
    for broken, how in (("build/sd/uImage", "missing"), ("build/sd/uImage", "of another build"),
                        ("build/daemon-licenses.txt", "missing"), ("LICENSE", "missing"),
                        ("NOTICE", "missing"), ("firmware/kernel/COPYING", "missing")):
        subprocess.run(script, check=True, capture_output=True)
        kept = (tree / broken).read_bytes()
        (tree / broken).unlink()
        if how != "missing":
            (tree / broken).write_text(how)
        failed = subprocess.run(script, capture_output=True, text=True)
        assert failed.returncode != 0
        assert ("run make firmware" in failed.stderr) == broken.startswith("build/sd")
        assert ("run make daemon" in failed.stderr) == (broken == "build/daemon-licenses.txt")
        assert not list((tree / "build" / "release").glob("*.zip*"))
        (tree / broken).write_bytes(kept)

    if shutil.which("git"):
        git(tree, "init", "-q")
        git(tree, "add", "LICENSE")
        git(tree, "commit", "-q", "-m", "release")
        with open(tree / "firmware" / "build.conf", "a") as conf:
            conf.write("SOURCE_URL=https://example.org/source\n")
        subprocess.run(script, check=True, capture_output=True)
        built = next((tree / "build" / "release").glob("*/README.txt")).read_text()
        assert built == (guide + "\nThe source code is at https://example.org/source\n"
                         "\nBuilt from commit %s.\n" % git(tree, "rev-parse", "--short=12", "HEAD"))


def test_daemon_licenses_lists_what_is_in_the_binary(tmp_path):
    apache = "Apache License\nVersion 2.0\nEND OF TERMS AND CONDITIONS\n"
    files = {
        "daemon": {}, "direct": {"LICENSE-MIT": "MIT of direct\n", "LICENSE-APACHE": apache},
        "deep": {"COPYING": "MIT of deep  \n"}, "sibling": {}, "builder": {"LICENSE": "builder"},
        "tester": {"LICENSE": "tester"}, "macro": {"LICENSE": "macro"},
        "behind_macro": {"LICENSE": "behind macro"}}
    for name, texts in files.items():
        (tmp_path / name).mkdir()
        for file, text in texts.items():
            (tmp_path / name / file).write_text(text)
    needs = {"daemon": [("direct", None), ("builder", "build"), ("tester", "dev"),
                        ("macro", None)],
             "direct": [("deep", None), ("sibling", None)], "macro": [("behind_macro", None)]}
    source = {"deep": "https://example.org/deep", "sibling": "https://example.org/deep"}
    metadata = {
        "packages": [{"id": name, "name": name, "version": "1.0", "license": "MIT",
                      "repository": source.get(name), "manifest_path": str(tmp_path / name / "x"),
                      "targets": [{"kind": ["proc-macro" if name == "macro" else "lib"]}]}
                     for name in files],
        "resolve": {"root": "daemon", "nodes": [
            {"id": name, "deps": [{"pkg": package, "dep_kinds": [{"kind": kind}]}
                                  for package, kind in needs.get(name, [])]} for name in files]}}
    musl = tmp_path / "lib" / "libc" / "musl"
    musl.mkdir(parents=True)
    (musl / "COPYRIGHT").write_text("MIT of musl\n")
    answer = tmp_path / "metadata.json"
    write_script(tmp_path / "cargo", '#!/bin/sh\ncat "%s"\n' % answer)
    write_script(tmp_path / "zig", '#!/bin/sh\necho \'{ "lib_dir": "%s" }\'\n' % (tmp_path / "lib"))
    env = dict(os.environ, PATH="%s:%s" % (tmp_path, os.environ["PATH"]))
    result = tmp_path / "out" / "licences.txt"

    def run():
        answer.write_text(json.dumps(metadata))
        return subprocess.run([sys.executable, DAEMON_LICENSES, str(result)], env=env,
                              capture_output=True, text=True)

    done = run()
    assert done.returncode == 0, done.stderr
    text = result.read_text()
    assert re.findall(r"^(\w+) 1\.0: MIT$", text, re.MULTILINE) == ["deep", "direct", "sibling"]
    # One text for the two packages of one source, none for Apache-2.0, which is in LICENSE.
    assert re.findall(r"^-{79}\n(.*):\n\n(.*)$", text, re.MULTILINE) == [
        ("deep, sibling", "MIT of deep"), ("direct", "MIT of direct"), ("musl", "MIT of musl")]
    assert "END OF TERMS" not in text

    # A library whose licence is not found must not go out without one.
    source["sibling"] = metadata["packages"][3]["repository"] = "https://example.org/other"
    failed = run()
    assert failed.returncode != 0 and "no licence text in sibling 1.0" in failed.stderr


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_make_refuses_a_path_with_a_space(tmp_path):
    spaced = tmp_path / "with space"
    plain = tmp_path / "plain"
    for folder in (spaced, plain):
        folder.mkdir()
        shutil.copy(os.path.join(ROOT, "Makefile"), folder)
    for start, makefile, refused in ((spaced, "Makefile", True),
                                     (plain, spaced / "Makefile", True),
                                     (spaced, plain / "Makefile", False),
                                     (plain, "Makefile", False)):
        done = subprocess.run(["make", "-n", "-f", str(makefile), "clean"], cwd=str(start),
                              capture_output=True, text=True)
        assert (done.returncode != 0) == refused, (start, makefile, done.stdout, done.stderr)
        assert ("has a space" in done.stderr) == refused
        assert ("%s/build" % plain in done.stdout) == (not refused)


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_make_all_runs_the_steps_in_order_with_parallel_jobs(tmp_path):
    shutil.copy(os.path.join(ROOT, "Makefile"), tmp_path)
    scripts = tmp_path / "firmware" / "scripts"
    scripts.mkdir(parents=True)
    (tmp_path / "daemon").mkdir()
    step = '#!/bin/sh\necho "start $0" >> "%s/log"\nsleep 0.2\necho "end $0" >> "%s/log"\n' % (
        tmp_path, tmp_path)
    for name in ("cargo", "cmake"):
        write_script(tmp_path / name, step)
    steps = ["daemon-licenses.py", "build-bitstream.sh", "build-kernel.sh", "build-tools.sh",
             "build-firmware.sh"]
    for name in steps:
        write_script(scripts / name, step)
    env = {k: v for k, v in os.environ.items() if k not in ("MAKEFLAGS", "MAKELEVEL")}
    env["PATH"] = "%s:%s" % (tmp_path, env["PATH"])
    subprocess.run(["make", "-j4", "all"], cwd=str(tmp_path), env=env, check=True,
                   capture_output=True)
    log = [(line.split()[0], os.path.basename(line.split()[1]))
           for line in (tmp_path / "log").read_text().splitlines()]
    # The module is built after the daemon and its list of licences.
    assert log == [(edge, name) for name in ["cargo", steps[0], "cmake", "cmake"] + steps[1:]
                   for edge in ("start", "end")]
