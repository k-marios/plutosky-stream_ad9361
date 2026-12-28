"""Resets in the Verilog of the whole design."""

import re

import pytest

from soc.targets.plutosky_stream import StreamSoC


@pytest.fixture(scope="module")
def verilog():
    soc = StreamSoC(rx_streams=1, tx_streams=1, rx_iddr=True, ident_version=False)
    soc.finalize()
    return str(soc.platform.get_verilog(soc))


@pytest.mark.parametrize("core", ["hpw", "hpr", "rx0", "tx0"])
def test_the_stream_reset_reaches_every_stream_core(verilog, core):
    reset = f"stream_{core}_rst"
    assert re.findall(rf"^ *{reset} <= (.*);$", verilog, re.M) == ["stream_rst"]
    assert re.search(rf"^ *if \({reset}\) begin$", verilog, re.M)


@pytest.mark.parametrize("core", ["hpw", "hpr", "rx0", "tx0"])
def test_vivado_keeps_a_reset_register_for_every_stream_core(verilog, core):
    assert re.search(rf'^\(\* dont_touch = "true" \*\)\s+reg\s+stream_{core}_rst\b', verilog, re.M)


def test_only_the_processing_system_resets_the_register_bus(verilog):
    """A reset from the bus itself would leave the CPU's write unanswered."""
    assert re.findall(r"^assign sys_rst = (.*);$", verilog, re.M) == ["ps7_rst"]
