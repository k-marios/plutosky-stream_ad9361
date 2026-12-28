//! A transceiver that remembers what it was told, for `--fake` and tests.
//!
//! The rules the daemon relies on from the AD9361 are modelled: transmit gain
//! is quantized to the 0.25 dB attenuation table, receive gain is a whole-dB
//! value clamped to the gain table of the current receive band and only
//! applied in manual gain mode, the channel mode follows the sample rate
//! (above the 2R2T ceiling only channel 0 runs), and sample-rate changes can
//! fail as a failed recalibration does. Everything else is reported as asked,
//! except under [`FakeRadio::settling_low`]. The gateware model counts the
//! clock that the fake runs at.

use super::{
    CHANNEL_COUNT, Direction, GainControlMode, HARDWARE_FIR_TAPS, HardwareState, Radio, RadioError,
    RateGovernor, SAMPLE_RATE_MIN_HZ, SampleClock, SampleRates, Sensors, TX_MUTED_GAIN_DB,
    check_bandwidth, check_channel, check_frequency, check_gain_control, check_sample_rate,
    max_sample_rate, plan_rates, rate_failure_error, resolve_antenna, tx_gain_attenuation_mdb,
    tx_gain_db_from_attenuation,
};
use crate::chip::Chip;
use crate::fake_gateware::FakeClock;

/// Largest fabric ratio the fake stands in for.
const FAKE_RATIO_MAX: u32 = 32;

/// Frequency both synthesizers report before anything tunes them, in the
/// middle of either model's range.
const DEFAULT_FREQUENCY_HZ: u64 = 2_400_000_000;
/// Bandwidth both directions report before anything sets one.
const DEFAULT_BANDWIDTH_HZ: u32 = 18_000_000;
/// Receive gain both channels report before anything sets one.
const DEFAULT_RX_GAIN_DB: f64 = 30.0;
/// Die temperature the fake reports, a plausible idle reading.
const FAKE_TEMPERATURE_C: f64 = 42.0;
/// Receive level the fake reports, well below full scale.
const FAKE_RSSI_DBFS: f64 = 60.0;
/// Transmit level the fake reports, below full scale.
const FAKE_TX_RSSI_DB: f64 = -20.0;

pub struct FakeRadio {
    chip: Chip,
    tx_enabled: bool,
    tx_calibrated: bool,
    frequency_hz: [u64; 2],
    sample_rates: SampleRates,
    bandwidth_hz: [u32; 2],
    rx_gain_db: [f64; CHANNEL_COUNT],
    tx_gain_db: [f64; CHANNEL_COUNT],
    gain_mode: [GainControlMode; CHANNEL_COUNT],
    hardware: HardwareState,
    antenna: [&'static str; 2],
    loopback: bool,
    clock: FakeClock,
    /// Whether a rate change makes the clock drop out.
    disturb_clock: bool,
    settle_low_hz: u32,
    /// Set while a failed sample-rate change has left the interface invalid;
    /// cleared by the next rate change.
    rate_failure: Option<String>,
    /// Fail the next sample-rate change once, as a failed recalibration does.
    fail_next_rate_change: bool,
}

const EXACT_RATE_STEP_HZ: u32 = 1000;

/// Receive gain table limits of the AD9361 in dB, by receive LO band: the
/// full table the driver uses in 2R2T. The driver picks the table by LO.
fn rx_gain_range(frequency_hz: u64) -> (f64, f64) {
    const LOW_BAND_MAX_HZ: u64 = 1_300_000_000;
    const MID_BAND_MAX_HZ: u64 = 4_000_000_000;
    if frequency_hz <= LOW_BAND_MAX_HZ {
        (-1.0, 73.0)
    } else if frequency_hz <= MID_BAND_MAX_HZ {
        (-3.0, 71.0)
    } else {
        (-10.0, 62.0)
    }
}

fn index(direction: Direction) -> usize {
    match direction {
        Direction::Rx => 0,
        Direction::Tx => 1,
    }
}

impl FakeRadio {
    pub fn new() -> Self {
        Self::with_chip(Chip::default())
    }

    /// A fake that reports `chip`'s limits, so capability tests can cover both
    /// board variants.
    pub fn with_chip(chip: Chip) -> Self {
        let sample_rates = SampleRates {
            rx_hz: SAMPLE_RATE_MIN_HZ,
            tx_hz: SAMPLE_RATE_MIN_HZ,
            tick_rate_hz: SAMPLE_RATE_MIN_HZ,
            rx_delay_ticks: 0,
            tx_delay_ticks: 0,
        };
        Self {
            chip,
            tx_enabled: false,
            tx_calibrated: true,
            frequency_hz: [DEFAULT_FREQUENCY_HZ; 2],
            sample_rates,
            bandwidth_hz: [DEFAULT_BANDWIDTH_HZ; 2],
            rx_gain_db: [DEFAULT_RX_GAIN_DB; CHANNEL_COUNT],
            tx_gain_db: [TX_MUTED_GAIN_DB; CHANNEL_COUNT],
            gain_mode: [GainControlMode::SlowAttack; CHANNEL_COUNT],
            hardware: HardwareState {
                rfdc_tracking: true,
                bbdc_tracking: true,
                quadrature_tracking: true,
                tx_auto_cal: false,
                rate_governor: RateGovernor::Nominal,
                fir_factor: 2,
                fir_taps: [0; HARDWARE_FIR_TAPS],
            },
            antenna: [super::RX_ANTENNAS[0], super::TX_ANTENNAS[0]],
            loopback: false,
            clock: FakeClock::new(&sample_rates),
            disturb_clock: false,
            settle_low_hz: 0,
            rate_failure: None,
            fail_next_rate_change: false,
        }
    }

    /// Settles every rate that is not a whole kilohertz `hz` low.
    pub fn settling_low(hz: u32) -> Self {
        Self {
            settle_low_hz: hz,
            ..Self::new()
        }
    }

    /// A fake whose next sample-rate change fails as a failed recalibration
    /// does. The interface then reports itself invalid until a later rate
    /// request succeeds.
    pub fn failing_rate_change_once() -> Self {
        Self {
            fail_next_rate_change: true,
            ..Self::new()
        }
    }

    /// A fake whose clock drops out at each rate change, as the clock can on
    /// the board even if the radio rate stays the same.
    pub fn disturbing_clock() -> Self {
        Self {
            disturb_clock: true,
            ..Self::new()
        }
    }

    /// The clock the fake runs at, for the gateware model and for tests.
    pub fn clock(&self) -> FakeClock {
        self.clock.clone()
    }

    fn check_rate_valid(&self) -> Result<(), RadioError> {
        match &self.rate_failure {
            None => Ok(()),
            Some(reason) => Err(rate_failure_error(reason)),
        }
    }

    /// Reports the TX interface as unaligned, as the hardware radio does when
    /// its PRBS sweep finds no eye.
    pub fn with_tx_unaligned(mut self) -> Self {
        self.tx_calibrated = false;
        self
    }

    fn settled(&self, hz: u32) -> u32 {
        if hz.is_multiple_of(EXACT_RATE_STEP_HZ) {
            hz
        } else {
            hz - self.settle_low_hz
        }
    }
}

impl Default for FakeRadio {
    fn default() -> Self {
        Self::new()
    }
}

impl Radio for FakeRadio {
    fn chip(&self) -> Chip {
        self.chip
    }

    fn tx_calibrated(&self) -> bool {
        self.tx_calibrated
    }

    fn set_tx_enabled(&mut self, enabled: bool) -> Result<(), RadioError> {
        self.tx_enabled = enabled;
        Ok(())
    }

    fn tx_enabled(&self) -> bool {
        self.tx_enabled
    }

    fn set_frequency(&mut self, direction: Direction, hz: u64) -> Result<u64, RadioError> {
        check_frequency(hz, self.chip)?;
        self.frequency_hz[index(direction)] = hz;
        Ok(hz)
    }

    fn frequency(&self, direction: Direction) -> Result<u64, RadioError> {
        Ok(self.frequency_hz[index(direction)])
    }

    fn set_sample_rates(&mut self, rx_hz: u32, tx_hz: u32) -> Result<SampleRates, RadioError> {
        check_sample_rate(rx_hz, SAMPLE_RATE_MIN_HZ, 1)?;
        check_sample_rate(tx_hz, SAMPLE_RATE_MIN_HZ, 1)?;
        let plan = plan_rates(rx_hz, tx_hz, FAKE_RATIO_MAX, max_sample_rate(CHANNEL_COUNT))?;
        if self.fail_next_rate_change {
            self.fail_next_rate_change = false;
            let reason = "fake recalibration failed".to_string();
            self.rate_failure = Some(reason.clone());
            return Err(RadioError::Unavailable(reason));
        }
        self.rate_failure = None;
        self.sample_rates = SampleRates {
            rx_hz: self.settled(rx_hz),
            tx_hz: self.settled(tx_hz),
            tick_rate_hz: self.settled(plan.radio_hz),
            rx_delay_ticks: 0,
            tx_delay_ticks: 0,
        };
        self.clock.set_rates(&self.sample_rates);
        if self.disturb_clock {
            self.clock.drop_out();
        }
        Ok(self.sample_rates)
    }

    fn sample_rates(&self) -> Result<SampleRates, RadioError> {
        self.check_rate_valid()?;
        Ok(self.sample_rates)
    }

    fn sample_clock(&self) -> Option<SampleClock> {
        let cycles = 2 * self.active_channels() as u32;
        Some(SampleClock {
            rate_khz: self.sample_rates.tick_rate_hz * cycles / 1000,
            resets: self.clock.resets(),
            wild_windows: 0,
        })
    }

    fn interface_ready(&self) -> Result<(), RadioError> {
        self.check_rate_valid()
    }

    fn active_channels(&self) -> usize {
        if self.sample_rates.tick_rate_hz > max_sample_rate(CHANNEL_COUNT) {
            1
        } else {
            CHANNEL_COUNT
        }
    }

    fn set_bandwidth(&mut self, direction: Direction, hz: u32) -> Result<u32, RadioError> {
        self.check_rate_valid()?;
        check_bandwidth(hz, self.chip)?;
        self.bandwidth_hz[index(direction)] = hz;
        Ok(hz)
    }

    fn bandwidth(&self, direction: Direction) -> Result<u32, RadioError> {
        Ok(self.bandwidth_hz[index(direction)])
    }

    fn set_gain(
        &mut self,
        direction: Direction,
        channel: usize,
        db: f64,
    ) -> Result<f64, RadioError> {
        check_channel(channel)?;
        match direction {
            Direction::Rx => {
                // Automatic gain control owns the gain while it runs; a stray
                // set_gain reads back the current value, as the part does.
                if self.gain_mode[channel] != GainControlMode::Manual {
                    return Ok(self.rx_gain_db[channel]);
                }
                let (min_db, max_db) = rx_gain_range(self.frequency_hz[index(Direction::Rx)]);
                let whole_db = if db.is_nan() {
                    0.0
                } else {
                    db.clamp(min_db, max_db).round()
                };
                self.rx_gain_db[channel] = whole_db;
                Ok(whole_db)
            }
            Direction::Tx => {
                self.tx_gain_db[channel] =
                    tx_gain_db_from_attenuation(tx_gain_attenuation_mdb(db)?);
                Ok(self.tx_gain_db[channel])
            }
        }
    }

    fn gain(&self, direction: Direction, channel: usize) -> Result<f64, RadioError> {
        check_channel(channel)?;
        Ok(match direction {
            Direction::Rx => self.rx_gain_db[channel],
            Direction::Tx => self.tx_gain_db[channel],
        })
    }

    fn set_gain_mode(
        &mut self,
        direction: Direction,
        channel: usize,
        mode: GainControlMode,
    ) -> Result<GainControlMode, RadioError> {
        check_channel(channel)?;
        check_gain_control(direction)?;
        self.gain_mode[channel] = mode;
        Ok(mode)
    }

    fn gain_mode(
        &self,
        direction: Direction,
        channel: usize,
    ) -> Result<GainControlMode, RadioError> {
        check_channel(channel)?;
        if direction == Direction::Tx {
            return Ok(GainControlMode::Manual);
        }
        Ok(self.gain_mode[channel])
    }

    fn set_antenna(
        &mut self,
        direction: Direction,
        channel: usize,
        name: &str,
    ) -> Result<&'static str, RadioError> {
        check_channel(channel)?;
        let resolved = resolve_antenna(direction, name)?;
        self.antenna[index(direction)] = resolved;
        Ok(resolved)
    }

    fn antenna(&self, direction: Direction, channel: usize) -> Result<&'static str, RadioError> {
        check_channel(channel)?;
        Ok(self.antenna[index(direction)])
    }

    fn sensors(&mut self) -> Result<Sensors, RadioError> {
        Ok(Sensors {
            temperature_c: FAKE_TEMPERATURE_C,
            rssi_dbfs: [FAKE_RSSI_DBFS; CHANNEL_COUNT],
            rx_lo_locked: true,
            tx_lo_locked: true,
            tx_rssi_db: [FAKE_TX_RSSI_DB; CHANNEL_COUNT],
        })
    }

    fn hardware(&mut self) -> Result<HardwareState, RadioError> {
        self.check_rate_valid()?;
        Ok(self.hardware)
    }

    fn set_hardware(&mut self, state: &HardwareState) -> Result<HardwareState, RadioError> {
        self.check_rate_valid()?;
        self.hardware.rfdc_tracking = state.rfdc_tracking;
        self.hardware.bbdc_tracking = state.bbdc_tracking;
        self.hardware.quadrature_tracking = state.quadrature_tracking;
        self.hardware.tx_auto_cal = state.tx_auto_cal;
        self.hardware.rate_governor = state.rate_governor;
        Ok(self.hardware)
    }

    fn set_loopback(&mut self, on: bool) -> Result<(), RadioError> {
        self.loopback = on;
        Ok(())
    }

    fn describe(&self) -> String {
        let loopback = if self.loopback { ", loopback on" } else { "" };
        format!("fake {} radio{loopback}", self.chip)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hardware_roundtrips() {
        let mut radio = FakeRadio::new();
        let mut state = radio.hardware().unwrap();
        state.rfdc_tracking = false;
        state.rate_governor = RateGovernor::Highest;
        let applied = radio.set_hardware(&state).unwrap();
        assert!(!applied.rfdc_tracking);
        assert_eq!(applied.rate_governor, RateGovernor::Highest);
    }

    #[test]
    fn receive_gain_follows_the_gain_table_and_the_gain_mode() {
        let mut radio = FakeRadio::new();
        // The fake starts in automatic gain control, which owns the gain.
        assert_eq!(radio.set_gain(Direction::Rx, 0, 42.0).unwrap(), 30.0);
        radio
            .set_gain_mode(Direction::Rx, 0, GainControlMode::Manual)
            .unwrap();
        // Whole-dB steps, clamped to the 2300 MHz band's table (-3..71 dB).
        assert_eq!(radio.set_gain(Direction::Rx, 0, 42.4).unwrap(), 42.0);
        assert_eq!(radio.gain(Direction::Rx, 0).unwrap(), 42.0);
        assert_eq!(radio.set_gain(Direction::Rx, 0, 99.0).unwrap(), 71.0);
        assert_eq!(radio.set_gain(Direction::Rx, 0, -99.0).unwrap(), -3.0);
        // At 5.8 GHz the table tops out at 62 dB; at 800 MHz it reaches 73.
        radio.set_frequency(Direction::Rx, 5_800_000_000).unwrap();
        assert_eq!(radio.set_gain(Direction::Rx, 0, 71.0).unwrap(), 62.0);
        radio.set_frequency(Direction::Rx, 800_000_000).unwrap();
        assert_eq!(radio.set_gain(Direction::Rx, 0, 73.0).unwrap(), 73.0);

        // Transmit gain is quantized to the 0.25 dB attenuation table, and the
        // transmit path has no automatic gain control.
        assert_eq!(radio.set_gain(Direction::Tx, 0, 69.7).unwrap(), 69.75);
        assert!(
            radio
                .set_gain_mode(Direction::Tx, 0, GainControlMode::SlowAttack)
                .is_err()
        );
        assert_eq!(
            radio.gain_mode(Direction::Tx, 0).unwrap(),
            GainControlMode::Manual
        );
    }

    #[test]
    fn the_channel_mode_follows_the_sample_rate() {
        let mut radio = FakeRadio::new();
        radio.set_sample_rates(7_680_000, 7_680_000).unwrap();
        assert_eq!(radio.active_channels(), 2);
        radio.set_sample_rates(30_720_000, 30_720_000).unwrap();
        assert_eq!(radio.active_channels(), 1);
        radio.set_sample_rates(10_000_000, 10_000_000).unwrap();
        assert_eq!(radio.active_channels(), 2);
    }

    #[test]
    fn a_failed_rate_change_invalidates_rate_dependent_calls_until_a_retry() {
        let mut radio = FakeRadio::failing_rate_change_once();
        assert!(radio.set_sample_rates(7_680_000, 7_680_000).is_err());
        assert!(radio.sample_rates().is_err());
        assert!(radio.set_bandwidth(Direction::Rx, 10_000_000).is_err());
        assert!(radio.hardware().is_err());
        assert!(radio.interface_ready().is_err());

        radio
            .set_sample_rates(7_680_000, 7_680_000)
            .expect("the retry succeeds");
        assert!(radio.sample_rates().is_ok());
        assert!(radio.set_bandwidth(Direction::Rx, 10_000_000).is_ok());
        assert!(radio.hardware().is_ok());
        assert!(radio.interface_ready().is_ok());
    }
}
