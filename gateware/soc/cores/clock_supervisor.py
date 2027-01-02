"""AD9361 TX LVDS clock supervisor.

Windowed DATA_CLK validity detector driving a full rfic-domain reset. The domain
is held in reset while the raw clock is untrusted, and released only when the
measured rate is in band and stable for N windows. The reset is the protection;
the clock path is not gated (plain BUFG).

The rate window is one millisecond of the system clock, so the number of
DATA_CLK edges counted in a window is the measured rate in kHz at whatever
``--sys-clk-freq`` the SoC runs at. Everything in the sys domain except the
reset-less rate counter and the domain_alive toggle, which live in the rfic
domain and are crossed with MultiReg/MultiReg-style synchronisers.
"""
from migen import *
from migen.genlib.cdc import MultiReg
from litex.gen import LiteXModule
from litex.soc.interconnect.csr import CSRStatus, CSRStorage

from cores.cdc import tag_gray_source

# Periodic activity toggle, rfic domain, reset-less by construction (no reset
# branch) so it keeps running through the supervisor's own domain reset.
ACT_BITS = 24
# Fractional bits for rescaling the rate when a caller overrides the window
# length (shortened windows are only used for simulation).
RATE_SCALE_BITS = 16


class _GrayCounter(Module):
    """Reset-less binary counter plus registered Gray, rfic domain."""

    def __init__(self):
        self.gray = Signal(ACT_BITS, reset_less=True)
        bin_r = Signal(ACT_BITS, reset_less=True)
        self.sync.rfic += [
            bin_r.eq(bin_r + 1),
            self.gray.eq(bin_r ^ (bin_r >> 1)),
        ]


def _gray_decode(g):
    """Combinational Gray -> binary decode (bin = g ^ g>>1 ^ g>>2 ...)."""
    expr = g
    for i in range(1, len(g)):
        expr = expr ^ (g >> i)
    return expr


class ClockSupervisor(LiteXModule):
    def __init__(self, clk_freq=50e6, window_cycles=None):
        if clk_freq <= 0:
            raise ValueError("clk_freq must be positive")
        # One millisecond of sys clock: the number of DATA_CLK edges counted in
        # a window then reads directly as the rate in kHz. Derive the window
        # from clk_freq so a different fabric clock keeps the measurement in
        # kHz; an explicit window_cycles (shortened simulations) is rescaled
        # from clk_freq instead.
        default_window = int(round(clk_freq * 1e-3))
        window_cycles = default_window if window_cycles is None else int(window_cycles)
        if window_cycles < 2:
            raise ValueError("the rate window must cover at least two system clocks")
        rate_scale = None
        if window_cycles != default_window:
            rate_scale = int(round(clk_freq * (1 << RATE_SCALE_BITS)
                                   / (window_cycles * 1000)))
            if rate_scale == (1 << RATE_SCALE_BITS):
                rate_scale = None
        self.clk_freq = clk_freq
        self.window_cycles = window_cycles

        self._supervisor_enable = CSRStorage(1, reset=1,
            description="1 = the clock supervisor drives the rfic domain reset "
                        "(shipped default; 0 bypasses the supervisor).")
        self._domain_ready = CSRStatus(1,
            description="1 = the rfic domain is out of reset on a valid clock.")
        self._domain_alive = CSRStatus(1,
            description="1 = the rfic clock toggled in the last window.")
        self._rate = CSRStatus(24, description="Last measured DATA_CLK rate, kHz.")
        self._epoch = CSRStatus(16,
            description="Domain reset epoch (increments on every supervisor reset).")
        self._resets = CSRStatus(16, description="Supervisor domain reset count.")
        self._trusted_rate = CSRStatus(24, description="Trusted rate latched at release, kHz.")
        self._state = CSRStatus(2, description="0 = HELD, 1 = ARMING, 2 = RELEASED.")
        self._wild_held = CSRStatus(32,
            description="Wild windows (delta far beyond MAX) seen while HELD/ARMING.")
        self._wild_released = CSRStatus(32,
            description="Wild windows seen while RELEASED - the alarm, must be zero.")
        self._max_streak = CSRStatus(4,
            description="Longest in-band+stable streak seen while not released.")
        self._force_hold = CSRStorage(1,
            description="Software force-hold: 1 = keep the rfic domain in reset. "
                        "The daemon holds through the chip's init and releases after.")
        self.enable = Signal(reset=1)      # 1 = supervisor active (driven by the CSR)
        self.supervisor_reset = Signal()   # 1 = hold the rfic domain in reset
        self.domain_ready = Signal()
        self.domain_alive = Signal()
        self.rate_khz = Signal(24)
        self.epoch = Signal(16)
        self.resets = Signal(16)
        win_end = Signal()          # window-boundary pulse (sampler -> window logic)
        wild_held = Signal(32)
        wild_released = Signal(32)
        max_streak = Signal(4)

        self.comb += [
            self.enable.eq(self._supervisor_enable.storage),
            self._domain_ready.status.eq(self.domain_ready),
            self._domain_alive.status.eq(self.domain_alive),
            self._rate.status.eq(self.rate_khz),
            self._epoch.status.eq(self.epoch),
            self._resets.status.eq(self.resets),
        ]
        # --- rate counter (rfic, reset-less) and the Gray crossing.
        cnt = _GrayCounter()
        self.submodules += cnt
        gray_s = Signal(ACT_BITS)
        # Tag the Gray counter register for the target's bus-skew constraint.
        tag_gray_source(cnt.gray, "rfic", "sys")
        self.specials += MultiReg(cnt.gray, gray_s, odomain="sys")

        # --- activity toggle (rfic, reset-less) for domain_alive.
        act_r = Signal(reset_less=True)
        self.sync.rfic += act_r.eq(~act_r)
        act_s = Signal()
        act_s_d = Signal()
        self.specials += MultiReg(act_r, act_s, odomain="sys")

        # --- sampler (sys): window boundary, gray decode, delta = rate in kHz
        # for a 1 ms window.
        bin_now = _gray_decode(gray_s)
        window = Signal(max=window_cycles)
        prev = Signal(ACT_BITS)
        rate_prev = Signal(ACT_BITS)
        valid_prev = Signal()
        delta = Signal(ACT_BITS)
        rate_value = delta
        if rate_scale is not None:
            # Verilog would cut a product inside the expression to 24 bits.
            scaled = Signal(ACT_BITS + bits_for(rate_scale))
            self.comb += scaled.eq(delta * rate_scale)
            rate_value = scaled >> RATE_SCALE_BITS
        self.comb += delta.eq(bin_now - prev)
        self.sync += [
            act_s_d.eq(act_s),
            If(window == window_cycles - 1,
                window.eq(0),
                prev.eq(bin_now),
                self.rate_khz.eq(rate_value),
                rate_prev.eq(self.rate_khz),
                valid_prev.eq(1),
                self.domain_alive.eq(act_s != act_s_d),
                win_end.eq(1),
            ).Else(
                window.eq(window + 1),
                self.domain_alive.eq((act_s != act_s_d) | self.domain_alive),
                win_end.eq(0),
            ),
        ]

        # --- validity + reset FSM (sys). Constants fixed here, CSRs later.
        MIN_RATE = 800        # kHz
        MAX_RATE = 64500      # kHz, inclusive
        TOL_SHIFT = 7
        N_STABLE = 8
        state = Signal(2)     # 0 = HELD, 1 = ARMING, 2 = RELEASED
        good = Signal(4)
        rate = self.rate_khz
        in_band = Signal()
        stable = Signal()
        good_win = Signal()
        tol_prev = Signal(ACT_BITS)
        self.comb += [
            in_band.eq((rate >= MIN_RATE) & (rate <= MAX_RATE)),
            # rate-relative tolerance on the previous rate
            stable.eq(Mux(rate > rate_prev, rate - rate_prev, rate_prev - rate)
                      <= (rate_prev >> TOL_SHIFT)),
            good_win.eq(in_band & stable & valid_prev),
        ]
        # trusted rate for the released state
        trusted = Signal(ACT_BITS)
        # comparator in Migen: use explicit arithmetic
        diff = Signal(ACT_BITS + 1)
        self.comb += diff.eq(Mux(rate > trusted, rate - trusted, trusted - rate))
        rate_ok = Signal()
        self.comb += rate_ok.eq(diff <= (trusted >> TOL_SHIFT))
        self.sync += [
            If(self._force_hold.storage,
                # Software force-hold (the daemon holds through the chip init).
                state.eq(0), good.eq(0), self.supervisor_reset.eq(1),
                self.domain_ready.eq(0),
            ).Elif(~self.enable,
                # Bypass: the reset term is inert and the daemon's gate passes
                # (the baseline behaviour exactly).
                state.eq(0), good.eq(0), self.supervisor_reset.eq(0),
                self.domain_ready.eq(1),
            # The window transitions are gated by win_end. Without the gate,
            # good_win is held for the whole window (it only changes at window
            # boundaries) and the FSM would count sys-clock cycles instead of
            # windows: the release happened ~7 sys clocks after the first good
            # window instead of after N_STABLE windows.
            ).Elif(state == 0,  # HELD
                self.supervisor_reset.eq(1),
                self.domain_ready.eq(0),
                good.eq(0),
                If(win_end,
                    If(good_win, state.eq(1), good.eq(1)),
                ),
            ).Elif(state == 1,  # ARMING
                self.supervisor_reset.eq(1),
                self.domain_ready.eq(0),
                If(win_end,
                    If(good_win,
                        good.eq(good + 1),
                        If(good + 1 > max_streak, max_streak.eq(good + 1)),
                        If(good == N_STABLE - 1,
                            state.eq(2),
                            trusted.eq(rate),
                        ),
                    ).Else(good.eq(0), state.eq(0)),
                ),
            ).Else(  # RELEASED
                self.supervisor_reset.eq(0),
                # spec: domain_ready = RELEASED AND domain_alive.
                self.domain_ready.eq(self.domain_alive),
                If(win_end & ~(rate_ok & in_band),
                    state.eq(0),
                    self.epoch.eq(self.epoch + 1),
                    self.resets.eq(self.resets + 1),
                ),
            ),
        ]

        # --- window telemetry: the wild windows split by state, the held streak,
        # the trusted rate and the FSM state.
        wild_win = Signal()
        self.comb += wild_win.eq(self.rate_khz > (4 * MAX_RATE))
        self.sync += [
            If(win_end,
                If(wild_win,
                    If(state == 2,
                        wild_released.eq(wild_released + 1),
                    ).Else(
                        wild_held.eq(wild_held + 1),
                    ),
                ),
            ),
        ]
        self.comb += [
            self._trusted_rate.status.eq(trusted),
            self._state.status.eq(state),
            self._wild_held.status.eq(wild_held),
            self._wild_released.status.eq(wild_released),
            self._max_streak.status.eq(max_streak),
        ]
