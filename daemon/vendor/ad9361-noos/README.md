# AD9361 no-OS driver

Analog Devices' no-OS AD9361 driver (`ad9361.c`, `ad9361_api.c`,
`ad9361_conv.c`, `util.c` and headers), taken from the copy the LiteX-M2SDR
project includes (commit 8c363ec6), under the license in the file headers. The
daemon compiles it with the `cc` crate and supplies the `platform.h` hooks (SPI
transfer, GPIO, delays) from Rust over the SoC's CSRs.

The copy includes LiteX-M2SDR's changes, among them its `M2SDR_OC_*`
environment overrides, inside `ad9361_enable_oversampling()`. That helper
targets a 122.88 MSPS overclock mode this daemon does not use, and nothing in
this tree calls it, so the variables have no effect on the shipped daemon.
They are kept for provenance and documented here as unsupported and
experimental; if the helper is called (as LiteX-M2SDR does), it reads:

| Variable | Effect |
|---|---|
| `M2SDR_OC_RX_FIR_FILE` | Loads up to 32 integer taps (one per line, a multiple of 16) from the named file as a decimate-by-1 RX FIR equalizer and enables the RX FIR. |
| `M2SDR_OC_TX_FIR_FILE` | Loads up to 16 integer taps from the named file as an interpolate-by-1 TX FIR pre-emphasis equalizer, designed for the helper's 245.76 MHz FIR clock, and enables the TX FIR. |
| `M2SDR_OC_BBF_FORCE` | If set (any value), skips the chip's calibrated wide baseband-filter tune and uses the fixed register force-widening fallback. |
| `M2SDR_OC_BBF_TUNE` | Overrides the calibrated wide baseband-filter tune target in Hz (half the complex bandwidth; default 39 MHz). Ignored when `M2SDR_OC_BBF_FORCE` is set. |
| `M2SDR_OC_RX_DELAY` | Raw register byte for the RX LVDS clock/data delay (clock in bits 7:4, data in bits 3:0), replacing the helper's 0x43. |
| `M2SDR_OC_TX_DELAY` | The same for the TX LVDS delay, replacing the helper's 0x67. |

These overrides are unsupported. They change analog filters and LVDS delays
that the daemon manages itself: sample-rate and bandwidth changes reload the
programmable FIR, and start-up calibration sweeps and writes the LVDS delays.
Do not rely on them with this daemon.

The copy also reads `M2SDR_VERBOSE_AD9361_INIT`, which is separate from
`ad9361_enable_oversampling()` and the table above. The first call to
`ad9361_init` reads it and caches the result for the process. If it is unset,
empty, `0`, `false` or `no`, init tracing is off; any other value enables it.
When enabled, `ad9361_init` prints its main initialisation steps to stderr and
a success line to stdout. It only adds logging and does not change the
initialisation sequence or configuration.

This repository adds two changes in `ad9361.c` that the daemon build enables
with macros. Without them it calibrates as often as upstream, and at the same
attenuation.

- With `AD9361_TX_QUAD_CAL_ON_LO_CHANGE_ONLY`, `ad9361_update_rf_bandwidth`
  does not run the TX quadrature calibration, so rate and bandwidth changes run
  only the filter calibrations. The calibration still runs at initialization
  and when the TX LO moves more than 100 MHz, the schedule in UG-570 Table 1.
- With `AD9361_MUTE_TX_IN_INIT_QUAD_CAL`, `ad9361_setup` sets both transmitters
  to 89.75 dB of attenuation before that calibration. Upstream writes the
  attenuation only after it, so it runs at the 0 dB that a reset leaves.

The other changes are always in force. Most of them are about errors, above all
a register read that times out, which upstream goes on with as if the error code
were the value.

- `ad9361_load_gt`, `ad9361_get_full_table_gain`, `ad9361_get_temp`,
  `ad9361_get_temperature` and `ad9361_rx_adc_setup` return the error. Upstream
  takes it as an index into the gain table or as a divisor.
  `ad9361_rx_adc_setup` also returns an error when the result of the filter tune
  is zero, because it divides by it.
- `ad9361_get_clk_scaler`, `ad9361_bbpll_recalc_rate` and
  `ad9361_rfpll_int_recalc_rate` keep the clocks that they last knew.
  `ad9361_clk_register` starts with a scaler of one for that.
- `ad9361_ensm_force_state` and `ad9361_ensm_restore_state` go by the state and
  the configuration that the driver set last.
- `ad9361_update_rf_bandwidth` turns tracking on again and leaves ALERT after an
  error too. Upstream returns at once and stays in ALERT. It also puts the filters
  back to the bandwidths in force. If that fails as well, the next request sets
  them even if it asks for the same bandwidth.
- `ad9361_set_gain_ctrl_mode` starts the slow and the fast attack in ALERT, and
  leaves the receiver on if the mode stays the same. Upstream turns the receiver
  off and on each time while the radio runs, after which the slow attack can hang
  at the lowest gain and the fast attack can hold the last one.
- `ad9361_gc_update` sets three things for the fast attack, which upstream leaves
  as they are for the slow one or takes from the platform data: it measures the
  power after the FIR filter, waits for the longest settling delay, and compares
  the power over 0.5 to 1 ms after the lock at every sample rate. Before, the
  fast attack did not notice the end of a signal and kept its low gain.
- `ad9361_set_gain_ctrl_mode` turns the receiver on again after an error, and
  `ad9361_set_rx_gain_control_mode` puts the previous mode back and returns the
  error. Upstream reports success. `ad9361_gc_update` returns the error of any of
  its transfers. Upstream leaves out that of the power measurement duration.
- `ad9361_rfpll_vco_init`, `ad9361_rfpll_int_set_rate` and
  `ad9361_rfpll_set_rate` return the error of a transfer that failed while the
  synthesizer was set. Upstream writes the error code into it, or leaves the
  divider or the VCO settings of the LO before. A synthesizer that does not lock
  is still not reported.
- `ad9361_set_tx_atten` returns the error of any of its transfers, and after one
  still goes on with the other transmitter and the update. Upstream returns only
  that of the last attenuation written.
- `ad9361_set_trx_clock_chain` returns an error if the baseband PLL has no usable
  rate, as after a reset when its setting did not arrive or its rate cannot be
  read. Upstream then divides by zero.
- `ad9361_load_fir_filter_coef` returns the error if it cannot read or write back
  the rate change of the filter. Upstream writes the error code there.
- `ad9361_do_calib_run`, `ad9361_rfpll_set_rate` and `clk_set_rate` in `util.c`
  return the error of a TX quadrature calibration that could not run, and the
  LO frequency counts as calibrated only without one.
- `ad9361_tx_quad_calib` takes a calibration that returned an error as not
  converged, where upstream compares an uninitialised value. After one that
  timed out it returns the error and tries no other phase. It also tries the
  last good phase first when that is 31, the highest one.
- `ad9361_tx_quad_calib` judges a phase by both transmitters if both are on.
  Upstream looks at the first one only, so the second can stay uncorrected. The
  search takes the phase with the most that converged around it, so neither one
  at the edge nor one that converged by chance. If none converges, or one
  transmitter at a single phase, it keeps the last good phase if there is one.
  Without any it takes the default phase. A phase that a search found also stays
  the last good one when the default phase converges later.
  `ad9361_tx_quad_converged` is new and reports the result of one transmitter.
- `ad9361_get_tx_rssi` converts the quarters of a decibel correctly.
