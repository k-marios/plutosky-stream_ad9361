"""PS7 fabric clock rounding stays within the 6-bit divisor fields."""

import pytest

from soc.ps7_config import PS7_CONFIG
from soc.targets.plutosky_stream import _ps7_config_fclk


@pytest.mark.parametrize("requested_hz,divisor1,actual_hz", [
    (200_000_000, 1, 200_000_000),
    (100_000_000, 2, 100_000_000),
    (50_000_000, 4, 50_000_000),
    (40_000_000, 5, 40_000_000),
    (33_333_333, 6, 33_333_333),
    (10_000_000, 20, 10_000_000),
    (3_300_000, 61, 3_278_688),
    (1_000_000, 63, 3_174_603),
    (1_000_000_000, 1, 200_000_000),
])
def test_the_second_divisor_stays_in_its_six_bit_range(requested_hz, divisor1,
                                                        actual_hz):
    config, reported_hz = _ps7_config_fclk(PS7_CONFIG, 0, requested_hz)
    assert config["PCW_FCLK0_PERIPHERAL_DIVISOR0"] == "5"
    assert config["PCW_FCLK0_PERIPHERAL_DIVISOR1"] == str(divisor1)
    assert 1 <= int(config["PCW_FCLK0_PERIPHERAL_DIVISOR1"]) <= 63
    assert reported_hz == actual_hz
    actual_mhz = 1000 / (5 * divisor1)
    assert config["PCW_ACT_FPGA0_PERIPHERAL_FREQMHZ"] == f"{actual_mhz:.6f}"
    assert config["PCW_FPGA0_PERIPHERAL_FREQMHZ"] == f"{actual_mhz:.1f}"


def test_fclk1_is_configured_the_same_way():
    config, reported_hz = _ps7_config_fclk(PS7_CONFIG, 1, 100_000_000)
    assert config["PCW_EN_CLK1_PORT"] == "1"
    assert config["PCW_FPGA_FCLK1_ENABLE"] == "1"
    assert config["PCW_FCLK1_PERIPHERAL_CLKSRC"] == "IO PLL"
    assert config["PCW_FCLK1_PERIPHERAL_DIVISOR1"] == "2"
    assert reported_hz == 100_000_000


@pytest.mark.parametrize("n", [0, 1])
def test_a_fabric_clock_that_is_used_has_its_clock_buffer(n):
    config, _ = _ps7_config_fclk(PS7_CONFIG, n, 100_000_000)
    assert config[f"PCW_FCLK_CLK{n}_BUF"] == "TRUE"


@pytest.mark.parametrize("freq_hz", [0, -1])
def test_a_non_positive_fabric_clock_is_rejected(freq_hz):
    with pytest.raises(ValueError):
        _ps7_config_fclk(PS7_CONFIG, 0, freq_hz)
