"""The clock supervisor as Verilog, from a stopped clock to the slowest radio rate.

The supervisor holds the rfic domain in reset until DATA_CLK is in band and steady.
If it lets go too early, or again and again, the domain runs on a bad clock, and the
transmit interface can fail its calibration. Each test drives DATA_CLK through a list
of steps and looks at the supervisor at the end of each.
"""

import shutil
import subprocess
from collections import namedtuple

import pytest

pytestmark = pytest.mark.skipif(
    shutil.which("iverilog") is None or shutil.which("vvp") is None,
    reason="needs iverilog and vvp")

HELD, ARMING, RELEASED = range(3)

# Cycles of the 50 MHz system clock in a window. The supervisor measures over one
# millisecond. A tenth of it is enough at faster clocks, where it still counts many edges.
WINDOW = 50_000
SHORT_WINDOW = 5_000

# A release takes eight steady windows. The first window of a new clock is not full, and the
# second has nothing steady to compare with.
WINDOWS_TO_RELEASE = 10

# DATA_CLK in kHz. In 2R2T it is four times the radio rate, and the radio runs in 2R2T up
# to 15.36 MS/s. Only a build for one channel has the slowest radio rate in 1R1T.
SLOWEST_2R2T_KHZ = 4 * 520.834
SLOWEST_1R1T_KHZ = 2 * 520.834
FASTEST_KHZ = 61_440
POWER_ON_KHZ = 122_880  # About what the chip sends between its reset and its set-up.

# One step: DATA_CLK in kHz, 0 for none, or a range to pick a new rate from twice in each
# window. It lasts for a number of windows.
Step = namedtuple("Step", "khz windows hold enable", defaults=(0, 1))
# The supervisor at the end of a step. `releases` counts from the start, and the two rates
# are the slowest and the fastest it has measured while released.
Seen = namedtuple("Seen", "state reset ready alive rate epoch resets releases "
                          "released_min released_max")

TESTBENCH = """
`timescale 1ns/1ps
module tb;
  reg sys_clk = 0;
  always #10 sys_clk = ~sys_clk;
  reg sys_rst = 1;

  // Every half period of DATA_CLK is up to 2 % off.
  reg rfic_clk = 0;
  real khz = 0;
  integer seed = 1;
  always begin
    if (khz > 0) #(500000.0 / khz * (1.0 + $dist_uniform(seed, -20, 20) / 1000.0))
      rfic_clk = ~rfic_clk;
    else #100;
  end

  reg enable = 1, hold = 0;
  wire reset, ready, alive;
  wire [1:0] state;
  wire [15:0] epoch, resets;
  wire [23:0] rate;
  // The supervisor resets the domain that it measures, and has to go on counting.
  supervisor_top dut(
    .sys_clk(sys_clk), .sys_rst(sys_rst), .rfic_clk(rfic_clk), .rfic_rst(reset),
    .enable(enable), .hold(hold), .o_reset(reset), .o_ready(ready), .o_alive(alive),
    .o_state(state), .o_epoch(epoch), .o_resets(resets), .o_rate(rate));

  reg [1:0] last_state = 0;
  integer releases = 0;
  integer released_min = 0, released_max = 0;
  always @(posedge sys_clk) begin
    last_state <= state;
    if (state == 2) begin
      if (last_state != 2) releases = releases + 1;
      if (released_max == 0 || rate < released_min) released_min = rate;
      if (rate > released_max) released_max = rate;
    end
  end

  task windows(input integer count);
    repeat (count * WINDOW) @(posedge sys_clk);
  endtask

  task noise(input integer low, input integer high, input integer count);
    repeat (2 * count) begin
      khz = $dist_uniform(seed, low, high);
      repeat (WINDOW / 2) @(posedge sys_clk);
    end
  endtask

  task show;
    $display("SEEN %0d %0d %0d %0d %0d %0d %0d %0d %0d %0d", state, reset, ready, alive,
             rate, epoch, resets, releases, released_min, released_max);
  endtask

  initial begin
    repeat (5) @(posedge sys_clk);
    sys_rst = 0;
    // Look a little after the end of a window, when its result has settled.
    repeat (WINDOW / 10) @(posedge sys_clk);
STEPS
    $finish;
  end
endmodule
"""


def generate(path, window_cycles):
    from migen import ClockDomain, Module, Signal
    from migen.fhdl.verilog import convert

    from soc.cores.clock_supervisor import ClockSupervisor

    class Top(Module):
        def __init__(self):
            self.clock_domains.cd_sys = ClockDomain("sys")
            self.clock_domains.cd_rfic = ClockDomain("rfic")
            self.submodules.dut = dut = ClockSupervisor(clk_freq=50e6,
                                                        window_cycles=window_cycles)
            self.enable = Signal(name="enable")
            self.hold = Signal(name="hold")
            # The CSRs' storage is only driven once a CSR bank finalises them.
            self.comb += [
                dut._supervisor_enable.storage.eq(self.enable),
                dut._force_hold.storage.eq(self.hold),
            ]
            self.outputs = []
            for name, value in [
                ("reset", dut.supervisor_reset), ("ready", dut.domain_ready),
                ("alive", dut.domain_alive), ("state", dut._state.status),
                ("epoch", dut._epoch.status), ("resets", dut._resets.status),
                ("rate", dut._rate.status),
            ]:
                output = Signal(len(value), name=f"o_{name}")
                self.comb += output.eq(value)
                self.outputs.append(output)

    top = Top()
    ios = {top.cd_sys.clk, top.cd_sys.rst, top.cd_rfic.clk, top.cd_rfic.rst,
           top.enable, top.hold, *top.outputs}
    path.write_text(str(convert(top, ios=ios, name="supervisor_top")))


def simulate(path, steps, window_cycles=SHORT_WINDOW):
    """Runs the steps one after the other and returns what was seen after each."""
    body = []
    for step in steps:
        body.append(f"    hold = {step.hold}; enable = {step.enable};")
        if isinstance(step.khz, tuple):
            body.append(f"    noise({step.khz[0]}, {step.khz[1]}, {step.windows});")
        else:
            body.append(f"    khz = {float(step.khz)}; windows({step.windows});")
        body.append("    show;")
    generate(path / "supervisor_top.v", window_cycles)
    bench = TESTBENCH.replace("STEPS", "\n".join(body))
    (path / "tb.v").write_text(bench.replace("WINDOW", str(window_cycles)))
    subprocess.run(["iverilog", "-g2005", "-o", "tb.vvp", "tb.v", "supervisor_top.v"],
                   check=True, capture_output=True, text=True, cwd=path)
    result = subprocess.run(["vvp", "tb.vvp"], check=True, capture_output=True,
                            text=True, cwd=path)
    seen = [Seen(*map(int, line.split()[1:])) for line in result.stdout.splitlines()
            if line.startswith("SEEN ")]
    assert len(seen) == len(steps), result.stdout
    return seen


def assert_held(seen):
    assert (seen.state, seen.reset, seen.ready) == (HELD, 1, 0), seen


def assert_released(seen, khz, tolerance=0.02):
    assert (seen.state, seen.reset, seen.ready, seen.alive) == (RELEASED, 0, 1, 1), seen
    assert abs(seen.rate - khz) <= khz * tolerance, seen


@pytest.mark.parametrize("khz", [0, 500, FASTEST_KHZ * 1.1, POWER_ON_KHZ])
def test_a_missing_or_out_of_band_clock_stays_held(tmp_path, khz):
    seen, = simulate(tmp_path, [Step(khz, 30)])
    assert_held(seen)
    assert (seen.releases, seen.epoch) == (0, 0), seen
    assert seen.alive == (khz > 0), seen


def test_a_full_window_can_count_the_fastest_clock(tmp_path):
    # If the count wrapped around, such a clock could read as a valid rate.
    seen, = simulate(tmp_path, [Step(POWER_ON_KHZ, 3)], WINDOW)
    assert abs(seen.rate - POWER_ON_KHZ) <= POWER_ON_KHZ * 0.01, seen


@pytest.mark.parametrize("khz", [4_000, 40_000, FASTEST_KHZ])
def test_the_release_waits_for_eight_steady_windows(tmp_path, khz):
    early, late = simulate(tmp_path, [Step(khz, WINDOWS_TO_RELEASE - 1), Step(khz, 1)])
    # Counting system clock cycles in place of windows lets go once two windows agree.
    assert early.releases == 0, early
    assert early.reset == 1, early
    assert_released(late, khz)
    assert (late.releases, late.epoch) == (1, 0), late


# The window in which the clock stops still reads as a valid rate at 40 MHz, but not at 4.
@pytest.mark.parametrize("khz", [4_000, 40_000])
def test_a_lost_clock_is_held_again_until_it_is_steady(tmp_path, khz):
    running, lost, early, late = simulate(tmp_path, [
        Step(khz, 20), Step(0, 3), Step(khz, 8), Step(khz, 12)])
    assert_released(running, khz)
    assert_held(lost)
    assert (lost.epoch, lost.resets, lost.alive) == (1, 1, 0), lost
    assert early.releases == 1, early
    assert_released(late, khz)
    assert (late.releases, late.epoch) == (2, 1), late


@pytest.mark.parametrize("before,after", [(40_000, 20_000), (40_000, 41_000)])
def test_a_new_rate_is_held_until_it_is_steady(tmp_path, before, after):
    running, early, late = simulate(tmp_path, [
        Step(before, 20), Step(after, 8), Step(after, 12)])
    assert_released(running, before)
    assert (early.reset, early.releases, early.epoch) == (1, 1, 1), early
    assert_released(late, after)
    assert (late.releases, late.epoch) == (2, 1), late


def test_a_slow_drift_away_from_the_released_rate_is_held(tmp_path):
    # Each step is small enough, but the second one is too far from where it started.
    running, near, far = simulate(tmp_path, [
        Step(40_000, 20), Step(40_200, 3), Step(40_400, 3)])
    assert_released(running, 40_000)
    assert_released(near, 40_200, tolerance=0.002)
    assert (far.reset, far.releases, far.epoch) == (1, 1, 1), far


# The chip's clock changes a few times like this while the daemon sets it up.
CHIP_START = [(POWER_ON_KHZ, 15), (20_000, 20), (30_000, 20), (40_000, 20)]


def test_the_software_hold_covers_the_clock_steps_of_the_chip_start(tmp_path):
    *starting, held, running = simulate(
        tmp_path, [Step(khz, windows, hold=1) for khz, windows in CHIP_START]
        + [Step(40_000, 5, hold=1), Step(40_000, 20)])
    for seen in [*starting, held]:
        assert_held(seen)
    assert_released(running, 40_000)
    assert (running.releases, running.epoch) == (1, 0), running


def test_without_the_software_hold_every_steady_step_is_released(tmp_path):
    # This is why the daemon holds the domain while it sets the chip up.
    seen = simulate(tmp_path, [Step(khz, windows) for khz, windows in CHIP_START])
    assert [step.releases for step in seen] == [0, 1, 2, 3], seen


def test_the_software_hold_resets_a_running_domain(tmp_path):
    running, held, again = simulate(tmp_path, [
        Step(40_000, 20), Step(40_000, 3, hold=1), Step(40_000, 20)])
    assert_released(running, 40_000)
    assert_held(held)
    assert_released(again, 40_000)
    # It is no fault of the clock, so it does not count as one.
    assert again.epoch == 0, again


def test_the_bypass_frees_the_domain_and_can_be_taken_back(tmp_path):
    bypassed, held, running = simulate(tmp_path, [
        Step(0, 3, enable=0), Step(0, 3), Step(40_000, 20)])
    assert (bypassed.reset, bypassed.ready) == (0, 1), bypassed
    assert_held(held)
    assert_released(running, 40_000)


@pytest.mark.parametrize("khz", [SLOWEST_2R2T_KHZ, SLOWEST_1R1T_KHZ])
def test_the_slowest_radio_rate_is_released_once_and_stays(tmp_path, khz):
    seen, = simulate(tmp_path, [Step(khz, 25)], WINDOW)
    assert_released(seen, khz, tolerance=0.005)
    assert (seen.releases, seen.epoch) == (1, 0), seen
    # A window may miss an edge or two. That has to stay well inside what it tolerates.
    assert khz - 3 <= seen.released_min <= seen.released_max <= khz + 3, seen


def test_noise_just_above_the_lowest_rate_is_never_released(tmp_path):
    # Two windows of noise agree by chance now and then, but not eight in a row.
    seen, = simulate(tmp_path, [Step((800, 900), 40)], WINDOW)
    assert (seen.releases, seen.epoch, seen.reset) == (0, 0, 1), seen
