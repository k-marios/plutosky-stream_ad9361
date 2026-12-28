SHELL := /bin/bash
ROOT := $(abspath $(dir $(lastword $(MAKEFILE_LIST))))
ifneq ($(words $(MAKEFILE_LIST)) $(words $(ROOT)),1 1)
$(error the path of the source code has a space, which the build cannot handle)
endif
DAEMON := $(ROOT)/daemon/target/armv7-unknown-linux-musleabihf/release/plutosky-streamd
CARGO_HOME_DIR := $(if $(CARGO_HOME),$(CARGO_HOME),$(HOME)/.cargo)
# Keep the builder's home and checkout paths out of the shipped binary.
DAEMON_RUSTFLAGS := --remap-path-prefix=$(HOME)=/builder \
	--remap-path-prefix=$(ROOT)=/plutosky-stream \
	--remap-path-prefix=$(ROOT)/daemon/target=/build-target \
	--remap-path-prefix=$(CARGO_HOME_DIR)=/cargo

# Each step uses what the ones before it have built.
.NOTPARALLEL:

.PHONY: all bootstrap daemon plugin bitstream kernel tools rootfs firmware release test clean

all: daemon plugin bitstream kernel tools firmware

bootstrap:
	$(ROOT)/firmware/scripts/fetch-vendor.sh

daemon:
	cd $(ROOT)/daemon && RUSTFLAGS="$${RUSTFLAGS:-} $(DAEMON_RUSTFLAGS)" \
		cargo zigbuild --release --target armv7-unknown-linux-musleabihf --locked
	$(ROOT)/firmware/scripts/daemon-licenses.py $(ROOT)/build/daemon-licenses.txt

plugin:
	cmake -S $(ROOT)/soapy -B $(ROOT)/soapy/build -DCMAKE_BUILD_TYPE=Release
	cmake --build $(ROOT)/soapy/build --parallel

bitstream:
	$(ROOT)/firmware/scripts/build-bitstream.sh

kernel:
	$(ROOT)/firmware/scripts/build-kernel.sh

tools:
	$(ROOT)/firmware/scripts/build-tools.sh

rootfs:
	VENDOR_RAMDISK=$(ROOT)/build/vendor/uramdisk.image.gz \
	  $(ROOT)/firmware/scripts/build-rootfs.sh $(DAEMON) $(ROOT)/build/gateware/csr.json

firmware:
	$(ROOT)/firmware/scripts/build-firmware.sh

release:
	$(ROOT)/firmware/scripts/make-release.sh

test:
	cd $(ROOT)/daemon && cargo test --release
	cmake -S $(ROOT)/soapy -B $(ROOT)/soapy/build -DCMAKE_BUILD_TYPE=Release
	cmake --build $(ROOT)/soapy/build --parallel
	ctest --test-dir $(ROOT)/soapy/build --output-on-failure
	$(ROOT)/firmware/kernel/tools/test-host.sh

clean:
	rm -rf $(ROOT)/build $(ROOT)/soapy/build $(ROOT)/daemon/target
