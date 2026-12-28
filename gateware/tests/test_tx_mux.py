"""The SoC TX channel mux routes each active stream by its channel mask."""

from types import SimpleNamespace

from migen import Module, Signal, run_simulation

from soc.targets.plutosky_stream import _tx_channel_mux


class Harness(Module):
    def __init__(self, count=2):
        self.tx_i = [Signal(12, name=f"tx_i{n}") for n in range(2)]
        self.tx_q = [Signal(12, name=f"tx_q{n}") for n in range(2)]
        self.deps = []
        for n in range(count):
            self.deps.append(SimpleNamespace(
                channel_mask_rfic=Signal(2, name=f"mask{n}"),
                active=Signal(name=f"active{n}"),
                ch0_i=Signal(12, name=f"ch0_i{n}"),
                ch0_q=Signal(12, name=f"ch0_q{n}"),
                ch1_i=Signal(12, name=f"ch1_i{n}"),
                ch1_q=Signal(12, name=f"ch1_q{n}"),
            ))
        self.comb += _tx_channel_mux(self.deps, self.tx_i, self.tx_q)


# (name, [(active, mask, (ch0_i, ch0_q), (ch1_i, ch1_q)), ...],
#  (tx_i0, tx_q0, tx_i1, tx_q1))
CASES = [
    ("nothing active",
     [(0, 0b11, (1, 2), (3, 4)), (0, 0b11, (5, 6), (7, 8))],
     (0, 0, 0, 0)),
    ("channel 0 only",
     [(1, 0b01, (1, 2), (3, 4)), (0, 0b11, (5, 6), (7, 8))],
     (1, 2, 0, 0)),
    ("channel 1 only",
     [(1, 0b10, (1, 2), (3, 4)), (0, 0b11, (5, 6), (7, 8))],
     (0, 0, 3, 4)),
    ("both channels",
     [(1, 0b11, (1, 2), (3, 4)), (0, 0b11, (5, 6), (7, 8))],
     (1, 2, 3, 4)),
    ("split streams",
     [(1, 0b01, (1, 2), (3, 4)), (1, 0b10, (5, 6), (7, 8))],
     (1, 2, 7, 8)),
    ("lowest stream wins an overlapping channel",
     [(1, 0b11, (1, 2), (3, 4)), (1, 0b11, (5, 6), (7, 8))],
     (1, 2, 3, 4)),
    ("a lower single-channel stream leaves the other channel to the next",
     [(1, 0b01, (1, 2), (3, 4)), (1, 0b11, (5, 6), (7, 8))],
     (1, 2, 7, 8)),
]


def test_the_tx_mux_routes_by_channel_mask():
    dut = Harness()
    results = []

    def stim():
        for name, dep_states, expected in CASES:
            for dep, (active, mask, ch0, ch1) in zip(dut.deps, dep_states):
                yield dep.active.eq(active)
                yield dep.channel_mask_rfic.eq(mask)
                yield dep.ch0_i.eq(ch0[0])
                yield dep.ch0_q.eq(ch0[1])
                yield dep.ch1_i.eq(ch1[0])
                yield dep.ch1_q.eq(ch1[1])
            yield
            got = ((yield dut.tx_i[0]), (yield dut.tx_q[0]),
                   (yield dut.tx_i[1]), (yield dut.tx_q[1]))
            results.append((name, got, expected))

    run_simulation(dut, [stim()])
    for name, got, expected in results:
        assert got == expected, f"{name}: got {got}, want {expected}"
