"""The platform declares each I/O bank at the voltage it can be built with."""

from litex.build.generic_platform import IOStandard, Misc, Pins, Subsignal

from soc.platforms import plutosky_7020

# Bank 35 has no LVDS pairs, so its eight single-ended RFIC pins are LVCMOS18.
BANK_35_LVCMOS18 = {
    "J19", "J20", "K14", "K19", "L19", "L20", "M19", "M20",
}
# Bank 34 carries every LVDS pair (declared LVDS_25/2.5 V), so its single-ended
# pins must stay LVCMOS25 to avoid Vivado's conflicting-VCCO error.
BANK_34_LVCMOS25 = {
    "N18", "R19", "T15", "P18", "P20", "R14", "T14", "P15", "N20",
    "V18", "P16", "V17", "R17", "T19",
}
RX_LVDS_PINS = {
    "U18", "U19", "Y16", "Y17",
    "Y18", "T16", "V20", "T17", "T20", "W18",
    "Y19", "U17", "W20", "R18", "U20", "W19",
}
TX_LVDS_PINS = {
    "U14", "U15", "V16", "W16",
    "V15", "V12", "W14", "T12", "T11", "U13",
    "W15", "W13", "Y14", "U12", "T10", "V13",
}


def io_groups():
    """Yield (name, pins, standard, misc) for each port and subsignal."""
    for entry in plutosky_7020._io:
        name, _, *items = entry
        top_io = [item for item in items if isinstance(item, IOStandard)]
        subsignals = [item for item in items if isinstance(item, Subsignal)]
        if subsignals:
            for sub in subsignals:
                pins = [item for item in sub.constraints if isinstance(item, Pins)]
                misc = [item for item in sub.constraints if isinstance(item, Misc)]
                ios = [item for item in sub.constraints if isinstance(item, IOStandard)]
                ios = ios or top_io
                assert len(ios) == 1, sub.name
                yield sub.name, pins, ios[0].name, misc
        else:
            pins = [item for item in items if isinstance(item, Pins)]
            misc = [item for item in items if isinstance(item, Misc)]
            assert len(top_io) == 1, name
            yield name, pins, top_io[0].name, misc


def pin_tables():
    standards = {}
    misc = {}
    for name, pins, standard, port_misc in io_groups():
        assert len(pins) == 1, name
        for pin in pins[0].identifiers:
            assert pin not in standards, pin
            standards[pin] = standard
            misc[pin] = [item.misc for item in port_misc]
    return standards, misc


def test_each_pin_is_declared_with_its_bank_standard():
    standards, _ = pin_tables()
    assert set(standards) == (BANK_35_LVCMOS18 | BANK_34_LVCMOS25
                              | RX_LVDS_PINS | TX_LVDS_PINS)
    for pin in BANK_35_LVCMOS18:
        assert standards[pin] == "LVCMOS18", pin
    for pin in BANK_34_LVCMOS25:
        assert standards[pin] == "LVCMOS25", pin
    for pin in RX_LVDS_PINS | TX_LVDS_PINS:
        assert standards[pin] == "LVDS_25", pin


def test_the_differential_pairs_keep_lvds_25():
    _, misc = pin_tables()
    for pin in RX_LVDS_PINS:
        assert "DIFF_TERM=TRUE" in misc[pin], pin
    for pin in TX_LVDS_PINS:
        assert not misc[pin], pin
