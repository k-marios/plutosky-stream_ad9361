#!/usr/bin/env python3
"""Writes the licences of the libraries that are part of the daemon's binary.

Usage: daemon-licenses.py OUTPUT

`make daemon` runs this, so that the list always belongs to the daemon that was
built. It reads the packages from cargo and musl's notice from zig, which links it."""

import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TARGET = "armv7-unknown-linux-musleabihf"
LICENSE_FILE = re.compile(r"(licen[cs]e|copying|copyright|notice|unlicense)", re.IGNORECASE)

HEAD = """Licences of the libraries in the plutosky-stream daemon
=======================================================

The daemon is one file that contains the libraries below. Its own licence is in
LICENSE, and that of the Analog Devices driver in it is in NOTICE. Libraries
under Apache-2.0, alone or as a choice, come under the text in LICENSE. The
other texts follow the list.

It also contains the Rust standard library, copyright (c) The Rust Project
Contributors, under MIT or Apache-2.0, and the C library musl, whose notice is
the last text of this file.
"""


def output_of(*command):
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout


def linked_packages(metadata):
    """The packages whose code is in the binary: not those that only run during the
    build, such as macros."""
    packages = {package["id"]: package for package in metadata["packages"]}
    nodes = {node["id"]: node for node in metadata["resolve"]["nodes"]}
    root = metadata["resolve"]["root"]
    found, waiting = {}, [root]
    while waiting:
        package = waiting.pop()
        macro = any("proc-macro" in target["kind"] for target in packages[package]["targets"])
        if package in found or macro:
            continue
        found[package] = packages[package]
        waiting += [dep["pkg"] for dep in nodes[package]["deps"]
                    if any(kind["kind"] is None for kind in dep["dep_kinds"])]
    del found[root]
    return sorted(found.values(), key=lambda package: (package["name"], package["version"]))


def license_texts(package):
    folder = os.path.dirname(package["manifest_path"])
    texts = []
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if LICENSE_FILE.match(name) and os.path.isfile(path):
            with open(path, encoding="utf-8", errors="replace") as handle:
                texts.append("\n".join(line.rstrip() for line in handle).strip())
    return texts


def is_apache(text):
    return "Apache License" in text[:300] and "END OF TERMS AND CONDITIONS" in text


def musl_notice():
    folder = re.search(r'lib_dir"?\s*[:=]\s*"([^"]+)"', output_of("zig", "env")).group(1)
    with open(os.path.join(folder, "libc", "musl", "COPYRIGHT"), encoding="utf-8") as handle:
        return handle.read().strip()


def main():
    packages = linked_packages(json.loads(output_of(
        "cargo", "metadata", "--format-version", "1", "--locked", "--filter-platform", TARGET,
        "--manifest-path", os.path.join(ROOT, "daemon", "Cargo.toml"))))
    texts = {}
    for package in packages:
        found = license_texts(package)
        if not found:
            # One of several packages from the same source, which all have the same licence.
            found = next((other for other in map(license_texts, (
                sibling for sibling in packages
                if (sibling["repository"], sibling["license"]) ==
                (package["repository"], package["license"]))) if other), [])
        if not found:
            sys.exit("no licence text in %s %s" % (package["name"], package["version"]))
        for text in found:
            if not is_apache(text):
                texts.setdefault(text, []).append(package["name"])

    lines = [HEAD]
    for package in packages:
        lines.append("%s %s: %s\n    %s" % (package["name"], package["version"], package["license"],
                                            package["repository"] or "https://crates.io"))
    for text, names in list(texts.items()) + [(musl_notice(), ["musl"])]:
        lines += ["", "-" * 79, "%s:" % ", ".join(sorted(set(names))), "", text]
    os.makedirs(os.path.dirname(os.path.abspath(sys.argv[1])), exist_ok=True)
    with open(sys.argv[1], "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")
    print("licences of %d libraries -> %s" % (len(packages) + 1, sys.argv[1]))


if __name__ == "__main__":
    main()
