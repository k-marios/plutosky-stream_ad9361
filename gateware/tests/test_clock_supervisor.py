"""The clock supervisor's reset values, and its rate window at other system clocks."""

import pytest
from migen import ClockDomain, Module, run_simulation

from soc.cores.clock_supervisor import ClockSupervisor


class Harness(Module):
    def __init__(self, clk_freq=50e6, window_cycles=None):
        self.clock_domains.cd_rfic = ClockDomain()
        self.submodules.dut = ClockSupervisor(clk_freq=clk_freq,
                                              window_cycles=window_cycles)


def measure_rate(clk_freq, sys_period_ns, rfic_period_ns, window_cycles=None):
    """Run one rate window and return the measured DATA_CLK rate in kHz."""
    dut = Harness(clk_freq=clk_freq, window_cycles=window_cycles)
    window = dut.dut.window_cycles
    state = {}

    def stim():
        # A full window plus a few cycles for the registered rate output.
        for _ in range(window + 8):
            yield
        state["rate"] = yield dut.dut.rate_khz

    run_simulation(dut, {"sys": [stim()], "rfic": []},
                   clocks={"sys": sys_period_ns, "rfic": rfic_period_ns})
    return state["rate"]


def test_the_rate_window_is_one_millisecond_of_the_system_clock():
    assert ClockSupervisor().window_cycles == 50000
    assert ClockSupervisor(clk_freq=40e6).window_cycles == 40000
    assert ClockSupervisor(clk_freq=100e6).window_cycles == 100000
    assert ClockSupervisor(clk_freq=66_666_666).window_cycles == 66667
    with pytest.raises(ValueError):
        ClockSupervisor(clk_freq=0)
    with pytest.raises(ValueError):
        ClockSupervisor(clk_freq=50e6, window_cycles=1)


def test_the_supervisor_is_on_from_the_start():
    # The daemon never turns it on, so the register's reset value decides.
    dut = ClockSupervisor()
    assert dut._supervisor_enable.storage.reset.value == 1
    assert dut._force_hold.storage.reset.value == 0


@pytest.mark.parametrize("clk_freq,sys_period_ns,rfic_period_ns,expected_khz", [
    (1_000_000, 1000, 200, 5000),
    (2_000_000, 500, 200, 5000),
    (1_000_000, 1000, 400, 2500),  # half the DATA_CLK rate, same 1 ms window
])
def test_the_rate_follows_the_system_clock(clk_freq, sys_period_ns, rfic_period_ns,
                                           expected_khz):
    # Simulated clocks keep the same 1 ms window at a small cycle count: at
    # 1 MHz the derived window is 1000 cycles. A fixed 50,000-cycle window
    # would misreport each of these by at least a factor of two.
    rate = measure_rate(clk_freq, sys_period_ns, rfic_period_ns)
    assert abs(rate - expected_khz) <= expected_khz // 50, rate


def test_the_rate_stays_khz_across_fifty_and_one_hundred_megahertz():
    # Shortened windows keep the simulation quick; clk_freq rescales both to
    # kHz. With DATA_CLK at 62.5 MHz (16 ns) both must report about 62500 kHz.
    at_50 = measure_rate(50e6, 20, 16, window_cycles=5000)
    at_100 = measure_rate(100e6, 10, 16, window_cycles=5000)
    assert abs(at_50 - 62500) <= 625, at_50
    assert abs(at_100 - 62500) <= 625, at_100
    assert abs(at_50 - at_100) <= 625, (at_50, at_100)
