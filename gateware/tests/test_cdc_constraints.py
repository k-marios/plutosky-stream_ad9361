"""The Gray-coded crossings carry the attributes the target constrains."""

import pytest
from migen import Signal

from cores.cdc import CDC_ROLES, cdc_role, tag_gray_source
from cores.fifo import AsyncFifo, AsyncFifoBuffered
from soc.targets.plutosky_stream import _add_gray_bus_skew_constraints


class RecordingPlatform:
    def __init__(self):
        self.commands = []

    def add_platform_command(self, command, **signals):
        self.commands.append(command.format(**{name: name for name in signals}))


def bus_skew(skew, source, target):
    return (
        "set_bus_skew "
        "-from [get_cells -hierarchical -filter {%s == TRUE}] "
        "-to [get_cells -hierarchical -filter {%s == TRUE}] %.3f"
        % (source, target, skew)
    )


def test_clock_domains_map_to_the_three_roles():
    assert CDC_ROLES == ("sys", "stream", "rfic")
    assert cdc_role("sys") == "sys"
    assert cdc_role("stream") == "stream"
    assert cdc_role("stream_rx0") == "stream"
    assert cdc_role("rfic") == "rfic"
    assert cdc_role("write") is None
    assert cdc_role("custom") is None


def test_gray_sources_are_tagged_for_their_pair():
    fifo = AsyncFifo(8, 4, write_role="rfic", read_role="stream")
    assert ("cdc_gray_rfic_to_stream", "true") in fifo.produce.q.attr
    assert ("cdc_gray_stream_to_rfic", "true") in fifo.consume.q.attr
    buffered = AsyncFifoBuffered(8, 4, write_role="sys", read_role="stream")
    assert ("cdc_gray_sys_to_stream", "true") in buffered.fifo.produce.q.attr
    assert ("cdc_gray_stream_to_sys", "true") in buffered.fifo.consume.q.attr


def test_a_single_clock_crossing_is_left_untagged():
    source = Signal(4)
    tag_gray_source(source, "sys", "sys")
    tag_gray_source(source, None, "stream")
    assert not source.attr
    with pytest.raises(ValueError):
        tag_gray_source(source, "cpu", "stream")


def test_the_target_bounds_every_gray_crossing():
    platform = RecordingPlatform()
    _add_gray_bus_skew_constraints(platform,
                                   sys_period_ns=20.0,
                                   stream_period_ns=10.0,
                                   rfic_period_ns=16.276)
    assert platform.commands == [
        bus_skew(10.0, "cdc_gray_rfic_to_stream", "mr_ff"),
        bus_skew(10.0, "cdc_gray_stream_to_rfic", "mr_ff"),
        bus_skew(10.0, "cdc_gray_sys_to_stream", "mr_ff"),
        bus_skew(10.0, "cdc_gray_stream_to_sys", "mr_ff"),
        bus_skew(16.276, "cdc_gray_rfic_to_sys", "mr_ff"),
    ]


def test_the_bus_skew_follows_the_clock_periods():
    platform = RecordingPlatform()
    _add_gray_bus_skew_constraints(platform,
                                   sys_period_ns=25.0,
                                   stream_period_ns=5.0,
                                   rfic_period_ns=16.276)
    assert platform.commands == [
        bus_skew(5.0, "cdc_gray_rfic_to_stream", "mr_ff"),
        bus_skew(5.0, "cdc_gray_stream_to_rfic", "mr_ff"),
        bus_skew(5.0, "cdc_gray_sys_to_stream", "mr_ff"),
        bus_skew(5.0, "cdc_gray_stream_to_sys", "mr_ff"),
        bus_skew(16.276, "cdc_gray_rfic_to_sys", "mr_ff"),
    ]
