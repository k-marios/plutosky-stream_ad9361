//! The radio code and its vendored driver against a model of the part's registers.
//!
//! The test tone of the transmitter calibration reaches the transmit ports, whose
//! amplifiers are always on, so every run has to happen at maximum attenuation.
#![cfg(feature = "hardware")]

use std::collections::HashMap;
use std::path::Path;
use std::sync::Arc;

use parking_lot::Mutex;
use plutosky_streamd::ad9361::{Ad9361, Ad9361Params, Ad9361Regs, CONFIG_RST_N, CONFIG_TXNRX};
use plutosky_streamd::csr::{CsrBus, CsrMap};
use plutosky_streamd::radio::{
    Direction, GainControlMode, HardwareState, Radio, RadioError, RateGovernor,
};

const REG_STATE: u16 = 0x017;
const STATE_FDD: u8 = 0xA;
const STATE_ALERT: u8 = 0x5;
const REG_CALIBRATION_CTRL: u16 = 0x016;
const REG_ENSM_CONFIG_1: u16 = 0x014;
const REG_ENSM_MODE: u16 = 0x013;
const REG_PRODUCT_ID: u16 = 0x037;
const REG_TX1_ATTEN_0: u16 = 0x073;
const REG_TX_ATTEN_OFFSET: u16 = 0x077;
const REG_TX_ATTEN_UPDATE: u16 = 0x07C;
const REG_RX_ENABLE: u16 = 0x003;
const REG_RX_DELAY: u16 = 0x006;
const REG_TX_DELAY: u16 = 0x007;
const REG_TEMPERATURE: u16 = 0x00E;
const REG_TX1_RSSI: u16 = 0x06B;
const REG_TX2_RSSI: u16 = 0x06C;
const REG_TX_RSSI_LSB: u16 = 0x06D;
const REG_QUAD_CAL_PHASE: u16 = 0x0A0;
const REG_QUAD_CAL_STATUS_TX1: u16 = 0x0A7;
const REG_QUAD_CAL_STATUS_TX2: u16 = 0x0A8;
const REG_AGC_CONFIG_1: u16 = 0x0FA;
/// The gain mode of the first channel, which is zero for the manual one.
const GAIN_MODE: u8 = 0b11;
const REG_RX1_FULL_GAIN: u16 = 0x109;
const REG_RX1_LPF_GAIN: u16 = 0x10A;
const REG_FAST_CONFIG_1: u16 = 0x110;
const REG_FAST_SETTLING_DELAY: u16 = 0x111;
const REG_FAST_ENERGY_LOST: u16 = 0x112;
const GOTO_OPT_GAIN_IF_ENERGY_LOST: u8 = 1 << 6;
const REG_POWER_DURATION: u16 = 0x15C;
const USE_HB1_OUT: u8 = 1 << 6;
const REG_RX1_GAIN: u16 = 0x2B0;
const REG_FAST_ATTACK_STATE: u16 = 0x2B3;
const REG_BIST_CONFIG: u16 = 0x3F4;
const REG_OBSERVE_CONFIG: u16 = 0x3F5;
const BOTH_RECEIVERS: u8 = 0xC0;
const TX_QUAD_CAL: u8 = 1 << 4;
const RX_BB_TUNE_CAL: u8 = 1 << 7;
const MASK_CLR_ATTEN_UPDATE: u8 = 1 << 6;
const IMMEDIATELY_UPDATE_TPC_ATTEN: u8 = 1 << 6;
/// 89.75 dB in steps of 0.25 dB, low byte first, for both transmitters.
const MAX_ATTENUATION: [u8; 4] = [103, 1, 103, 1];

/// The registers behind the SoC's SPI master, with the status bits that the
/// driver waits for already set.
struct Part {
    regs: [u8; 0x400],
    csrs: HashMap<u64, u32>,
    mosi: u32,
    miso: u8,
    in_reset: bool,
    /// The attenuation in effect, which follows its registers only when told to.
    attenuation: [u8; 4],
    /// The attenuation in effect at the start of each transmitter calibration.
    calibrations: Vec<[u8; 4]>,
    /// How often the transmitter was switched off or its attenuation changed.
    interruptions: usize,
    /// The state in which the gain mode was written each time.
    gain_mode_states: Vec<u8>,
    /// How often a receiver was switched off.
    receivers_off: usize,
    /// How often a receiver with an automatic gain was switched on while the
    /// radio ran.
    agc_starts_while_running: usize,
    /// The commands of all transfers, each with the address and a bit for writes.
    commands: Vec<u16>,
    /// A register that no write reaches, for which the SPI master never reports
    /// the transfer as done.
    broken: Option<u16>,
    /// The same for reads.
    silent: Option<u16>,
    /// The same for a single transfer, by its place in `commands`.
    lost: Option<usize>,
    /// How many more after that one are lost.
    lost_after: usize,
    /// How many writes go through before one does not and is never reported as
    /// done.
    fault_after: Option<usize>,
    writes: usize,
    /// Writes before the last one of the duplex mode, which is the first after
    /// the start-up of the part.
    started_up: usize,
    done: bool,
    /// Whether the synthesizers lock.
    locks: bool,
    /// The phases at which the calibration of each transmitter converges, one
    /// bit each.
    converging_phases: [u32; 2],
    /// What the filter tune finds, which the driver divides by.
    tuned: u8,
    /// Counts the samples from the part, for the checker of the test pattern.
    samples: u32,
}

/// The driver reaches its SPI master through a global, so one test at a time.
static DRIVER: Mutex<()> = Mutex::new(());

struct Bus {
    csrs: Ad9361Regs,
    part: Mutex<Part>,
}

impl Part {
    fn reset(&mut self) {
        self.regs = [0; 0x400];
        self.regs[usize::from(REG_TX_ATTEN_OFFSET)] = MASK_CLR_ATTEN_UPDATE;
        self.attenuation = [0; 4];
    }

    fn transfer(&mut self) {
        let command = (self.mosi >> 8) as u16;
        let address = command & 0x3FF;
        let register = usize::from(address);
        let write = command & 0x8000 != 0;
        let unreachable = if write { self.broken } else { self.silent };
        self.done = unreachable != Some(address)
            && !self.lost.is_some_and(|first| {
                (first..=first + self.lost_after).contains(&self.commands.len())
            });
        self.commands.push(command);
        if write {
            self.writes += 1;
            match &mut self.fault_after {
                Some(0) => (self.done, self.fault_after) = (false, None),
                Some(left) => *left -= 1,
                None => {}
            }
        }
        if !self.done {
            return;
        }
        if self.in_reset {
            self.miso = 0;
        } else if write {
            self.write(address, self.mosi as u8);
        } else {
            self.miso = match address {
                REG_CALIBRATION_CTRL => 0,
                REG_PRODUCT_ID => 0x0A,
                REG_QUAD_CAL_STATUS_TX1 | REG_QUAD_CAL_STATUS_TX2 => {
                    let transmitter = usize::from(address - REG_QUAD_CAL_STATUS_TX1);
                    let converged = self.converging_phases[transmitter] >> self.phase() & 1 != 0;
                    // The convergence count is in the other bits.
                    0xA0 | (u8::from(converged) * 0x03)
                }
                0x05E | 0x244 | 0x284 => self.regs[register] | 0x80,
                0x247 | 0x287 => self.regs[register] | (u8::from(self.locks) << 1),
                // The gain in use, which is the one set by hand.
                0x2B0 => self.regs[0x109],
                0x2B5 => self.regs[0x10C],
                _ => self.regs[register],
            };
        }
    }

    /// The phase of the last transmitter calibration.
    fn phase(&self) -> u8 {
        self.regs[usize::from(REG_QUAD_CAL_PHASE)] & 0x1F
    }

    /// Whether the test pattern comes back whole, which takes delays near the
    /// middle of their range.
    fn pattern_locked(&self) -> bool {
        let reg = |address: u16| self.regs[usize::from(address)];
        let pattern = reg(REG_BIST_CONFIG) != 0 || reg(REG_OBSERVE_CONFIG) & 1 != 0;
        pattern
            && (0x03..=0x09).contains(&reg(REG_RX_DELAY))
            && (0x75..=0x7B).contains(&reg(REG_TX_DELAY))
    }

    fn write(&mut self, address: u16, value: u8) {
        if address == REG_RX_ENABLE && value & BOTH_RECEIVERS != BOTH_RECEIVERS {
            self.receivers_off += 1;
        }
        if address == REG_RX_ENABLE && self.regs[usize::from(REG_STATE)] == STATE_FDD {
            let modes = self.regs[usize::from(REG_AGC_CONFIG_1)];
            let switched_on = value & !self.regs[usize::from(address)];
            for channel in 0..2 {
                if switched_on & (0x40 << channel) != 0 && modes & (GAIN_MODE << (2 * channel)) != 0
                {
                    self.agc_starts_while_running += 1;
                }
            }
        }
        self.regs[usize::from(address)] = value;
        if address == REG_ENSM_MODE {
            self.started_up = self.writes - 1;
        }
        if address == REG_AGC_CONFIG_1 {
            self.gain_mode_states
                .push(self.regs[usize::from(REG_STATE)]);
        }
        if address == REG_CALIBRATION_CTRL && value & RX_BB_TUNE_CAL != 0 {
            self.regs[0x1E6] = self.tuned;
            (self.regs[0x1EB], self.regs[0x1EC]) = (6, 16);
        }
        let masked = self.regs[usize::from(REG_TX_ATTEN_OFFSET)] & MASK_CLR_ATTEN_UPDATE != 0;
        if address == REG_TX_ATTEN_UPDATE && value & IMMEDIATELY_UPDATE_TPC_ATTEN != 0 && !masked {
            let first = usize::from(REG_TX1_ATTEN_0);
            if self.attenuation != self.regs[first..first + 4] {
                self.interruptions += 1;
            }
            self.attenuation
                .copy_from_slice(&self.regs[first..first + 4]);
        }
        if address == REG_CALIBRATION_CTRL && value & TX_QUAD_CAL != 0 {
            self.calibrations.push(self.attenuation);
        }
        if address == REG_ENSM_CONFIG_1 {
            self.interruptions += 1;
            let fdd = self.regs[usize::from(REG_ENSM_MODE)] & 1 != 0;
            self.regs[usize::from(REG_STATE)] = match value {
                v if v & 0x04 != 0 => 0x5,
                v if v & 0x20 != 0 => [0x6, 0xA][usize::from(fdd)],
                v if v & 0x40 != 0 => 0x8,
                v if v & 0x01 != 0 => 0x5,
                _ => 0x0,
            };
        }
    }
}

impl Bus {
    /// Whether the pin that switches the transmitter on is high.
    fn transmitter_on(&self) -> bool {
        let config = self.part.lock().csrs.get(&self.csrs.config.addr).copied();
        config.unwrap_or(0) & CONFIG_TXNRX != 0
    }

    fn reg(&self, address: u16) -> u8 {
        self.part.lock().regs[usize::from(address)]
    }
}

impl CsrBus for Bus {
    fn read32(&self, address: u64) -> u32 {
        let mut part = self.part.lock();
        if address == self.csrs.spi_status.addr {
            u32::from(part.done)
        } else if address == self.csrs.spi_miso.addr {
            u32::from(part.miso)
        } else if address == self.csrs.prbs_rx.addr {
            u32::from(part.pattern_locked())
        } else if address == self.csrs.rx_activity.addr
            || self
                .csrs
                .cap_activity
                .is_some_and(|reg| reg.addr == address)
        {
            part.samples = (part.samples + 1) & 0xFFFF;
            part.samples << 16 | part.samples
        } else {
            part.csrs.get(&address).copied().unwrap_or(0)
        }
    }

    fn write32(&self, address: u64, value: u32) {
        let mut part = self.part.lock();
        if address == self.csrs.config.addr {
            part.in_reset = value & CONFIG_RST_N == 0;
            if value & CONFIG_TXNRX == 0 {
                part.interruptions += 1;
            }
            if part.in_reset {
                part.reset();
            }
        } else if address == self.csrs.spi_mosi.addr {
            part.mosi = value;
        } else if address == self.csrs.spi_control.addr && value & 1 != 0 {
            part.transfer();
        }
        part.csrs.insert(address, value);
    }
}

fn model(broken: Option<u16>) -> (Arc<Bus>, Ad9361Regs) {
    let map =
        CsrMap::from_path(Path::new("tests/fixtures/gateware_csr.json")).expect("register map");
    let mut csrs = Ad9361Regs::resolve(&map).expect("registers");
    // The model has no clocks to supervise.
    csrs.sup_domain_ready = None;
    csrs.sup_rate_khz = None;
    csrs.sup_epoch = None;
    csrs.sup_force_hold = None;
    let bus = Arc::new(Bus {
        csrs: csrs.clone(),
        part: Mutex::new(Part {
            regs: [0; 0x400],
            csrs: HashMap::new(),
            mosi: 0,
            miso: 0,
            in_reset: false,
            attenuation: [0; 4],
            calibrations: Vec::new(),
            interruptions: 0,
            gain_mode_states: Vec::new(),
            receivers_off: 0,
            agc_starts_while_running: 0,
            commands: Vec::new(),
            broken,
            silent: None,
            lost: None,
            lost_after: 0,
            fault_after: None,
            writes: 0,
            started_up: 0,
            done: true,
            locks: true,
            converging_phases: [u32::MAX; 2],
            tuned: 1,
            samples: 0,
        }),
    });
    (bus, csrs)
}

#[test]
fn the_transmitter_calibrates_only_at_maximum_attenuation() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let check = |step: &str| {
        let runs = std::mem::take(&mut bus.part.lock().calibrations);
        assert!(!runs.is_empty(), "no calibration ran at {step}");
        for run in runs {
            assert_eq!(run, MAX_ATTENUATION, "at {step}");
        }
    };

    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    check("start-up");
    // A transmit gain in use must neither be heard in the calibrations nor get
    // lost over an LO move.
    radio.set_gain(Direction::Tx, 0, 60.0).unwrap();
    radio.set_frequency(Direction::Tx, 900_000_000).unwrap();
    check("an LO move");
    assert_eq!(radio.gain(Direction::Tx, 0).unwrap(), 60.0);
    radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
    check("the switch to 1R1T");
    radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
    check("the switch to 2R2T");
}

#[test]
fn start_up_ends_before_the_calibration_if_the_attenuation_cannot_be_set() {
    let _alone = DRIVER.lock();
    for register in (REG_TX1_ATTEN_0..=REG_TX_ATTEN_OFFSET).chain([REG_TX_ATTEN_UPDATE]) {
        let (bus, csrs) = model(Some(register));
        let radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default());
        assert!(radio.is_err(), "register {register:#x}");
        let runs = &bus.part.lock().calibrations;
        assert!(runs.is_empty(), "register {register:#x}: {runs:?}");
    }
}

#[test]
fn a_transmit_gain_that_cannot_be_read_leaves_the_transmitter_muted() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    for channel in 0..2 {
        radio.set_gain(Direction::Tx, channel, 60.0).unwrap();
    }
    radio.set_tx_enabled(true).unwrap();
    assert_ne!(bus.part.lock().attenuation, MAX_ATTENUATION);
    bus.part.lock().silent = Some(REG_TX1_ATTEN_0);
    assert!(radio.set_frequency(Direction::Tx, 915_000_000).is_err());
    assert_eq!(bus.part.lock().attenuation, MAX_ATTENUATION);
    assert!(!radio.tx_enabled());
}

#[test]
fn a_receive_gain_set_while_the_channel_is_off_is_a_whole_number() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus, csrs, &Ad9361Params::default()).expect("start-up");
    let rx = Direction::Rx;
    radio.set_gain_mode(rx, 1, GainControlMode::Manual).unwrap();
    radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
    for (asked, applied) in [(30.5, 31.0), (f64::NAN, 0.0)] {
        assert_eq!(radio.set_gain(rx, 1, asked).unwrap(), applied);
        assert_eq!(radio.gain(rx, 1).unwrap(), applied);
    }
    radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
    assert_eq!(radio.gain(rx, 1).unwrap(), 0.0);
}

#[test]
fn only_moving_the_transmit_lo_interrupts_the_transmitter() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_gain(Direction::Tx, 0, 60.0).unwrap();
    radio.set_tx_enabled(true).unwrap();
    let retune = |radio: &mut Ad9361, direction, hz| {
        let mut part = bus.part.lock();
        (part.interruptions, part.calibrations) = (0, Vec::new());
        drop(part);
        radio.set_frequency(direction, hz).unwrap();
        assert!(radio.tx_enabled());
        assert_eq!(radio.gain(Direction::Tx, 0).unwrap(), 60.0);
        let part = bus.part.lock();
        (part.interruptions, part.calibrations.len())
    };
    // Each step also moves to another band of the receive gain table.
    for hz in [900_000_000, 2_400_000_000, 5_500_000_000, 100_000_000] {
        assert_eq!(retune(&mut radio, Direction::Rx, hz), (0, 0), "to {hz} Hz");
    }
    let (interruptions, calibrations) = retune(&mut radio, Direction::Tx, 900_000_000);
    assert!(interruptions > 0 && calibrations > 0);
}

/// The settings in `state` that a program can change.
fn modes(state: HardwareState) -> (bool, bool, bool, bool, RateGovernor) {
    (
        state.rfdc_tracking,
        state.bbdc_tracking,
        state.quadrature_tracking,
        state.tx_auto_cal,
        state.rate_governor,
    )
}

#[test]
fn hardware_settings_outlast_a_switch_of_the_channel_mode() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus, csrs, &Ad9361Params::default()).expect("start-up");
    let start = radio.hardware().unwrap();
    let mut wanted = start;
    wanted.rfdc_tracking = !start.rfdc_tracking;
    wanted.quadrature_tracking = !start.quadrature_tracking;
    wanted.tx_auto_cal = !start.tx_auto_cal;
    wanted.rate_governor = RateGovernor::Highest;
    assert_ne!(start.rate_governor, wanted.rate_governor);
    for bbdc_tracking in [!start.bbdc_tracking, start.bbdc_tracking] {
        wanted.bbdc_tracking = bbdc_tracking;
        radio.set_hardware(&wanted).unwrap();
        for hz in [20_000_000, 5_000_000] {
            radio.set_sample_rates(hz, hz).unwrap();
            let now = radio.hardware().unwrap();
            assert_eq!(modes(now), modes(wanted), "at {hz} Hz");
        }
    }
}

#[test]
fn a_switch_of_the_channel_mode_that_fails_is_made_up_for_by_the_next_change() {
    let _alone = DRIVER.lock();
    let settings = |radio: &mut Ad9361| {
        (
            modes(radio.hardware().unwrap()),
            radio.bandwidth(Direction::Rx).unwrap(),
            radio.bandwidth(Direction::Tx).unwrap(),
            [0, 1].map(|channel| {
                (
                    radio.gain_mode(Direction::Rx, channel).unwrap(),
                    radio.gain(Direction::Rx, channel).unwrap(),
                )
            }),
        )
    };
    let start_up = || {
        let (bus, csrs) = model(None);
        let mut radio =
            Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
        radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
        let mut hardware = radio.hardware().unwrap();
        hardware.rfdc_tracking = !hardware.rfdc_tracking;
        hardware.tx_auto_cal = !hardware.tx_auto_cal;
        hardware.rate_governor = RateGovernor::Highest;
        radio.set_hardware(&hardware).unwrap();
        radio.set_bandwidth(Direction::Rx, 3_000_000).unwrap();
        radio.set_bandwidth(Direction::Tx, 2_000_000).unwrap();
        for channel in [0, 1] {
            radio
                .set_gain_mode(Direction::Rx, channel, GainControlMode::Manual)
                .unwrap();
            let db = [20.0, 35.0][channel];
            assert_eq!(radio.set_gain(Direction::Rx, channel, db).unwrap(), db);
        }
        bus.part.lock().writes = 0;
        (bus, radio)
    };
    let (bus, mut radio) = start_up();
    let before = settings(&mut radio);
    bus.part.lock().writes = 0;
    radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
    let started_up = bus.part.lock().started_up;
    drop(radio);

    let mut failures = Vec::new();
    for (run, fault) in (started_up + 1..started_up + 110).enumerate() {
        let (bus, mut radio) = start_up();
        bus.part.lock().fault_after = Some(fault);
        let first = radio.set_sample_rates(20_000_000, 20_000_000);
        assert!(bus.part.lock().fault_after.is_none());
        // The driver does not report every fault.
        let Err(error) = first else {
            continue;
        };
        let message = error.to_string();
        assert!(!radio.tx_calibrated(), "{fault}: {message}");
        assert!(radio.sample_rates().is_err(), "{fault}: {message}");
        // Either the same change again or one back to the mode before.
        let hz = if run % 2 == 0 { 20_000_000 } else { 5_000_000 };
        radio.set_sample_rates(hz, hz).unwrap();
        assert_eq!(
            settings(&mut radio),
            before,
            "{fault}: {message}, then {hz} Hz"
        );
        assert_eq!(radio.ensm_state(), STATE_FDD, "{fault}: {message}");
        failures.push(message);
    }
    for step in [
        "set_rf_bandwidth",
        "set_rx_gain_control_mode",
        "set_rx_rf_gain",
    ] {
        assert!(
            failures
                .iter()
                .any(|message: &String| message.contains(step)),
            "no fault hit {step}: {failures:?}"
        );
    }
}

/// Loses a write now and then in a change that `change` makes from the settings
/// that `back` sets.
fn lose_writes(
    bus: &Bus,
    radio: &mut Ad9361,
    faults: impl Fn(usize) -> Vec<usize>,
    back: impl Fn(&mut Ad9361),
    change: impl Fn(&mut Ad9361) -> bool,
) {
    back(radio);
    bus.part.lock().commands.clear();
    assert!(change(radio));
    let mut writes = std::mem::take(&mut bus.part.lock().commands);
    writes.retain(|command| command & 0x8000 != 0);
    // The write that ends the calibration state is the one that a failed change
    // cannot make up for.
    let last = writes
        .iter()
        .rposition(|command| command & 0x3FF == REG_ENSM_CONFIG_1)
        .unwrap();
    let mut idle = 0;
    for fault in faults(writes.len()).into_iter().chain([last]) {
        back(radio);
        assert_eq!(radio.ensm_state(), STATE_FDD, "{fault}");
        bus.part.lock().fault_after = Some(fault);
        let changed = change(radio);
        bus.part.lock().fault_after = None;
        // Streams go on during a change of the bandwidth, so an error must not
        // stop them.
        let runs = radio.ensm_state() == STATE_FDD;
        assert!(changed || runs, "{fault}");
        idle += usize::from(!runs);
    }
    assert!(idle > 0, "no fault left the part idle");
    back(radio);
    assert_eq!(radio.ensm_state(), STATE_FDD);
}

#[test]
fn the_radio_runs_again_after_a_change_that_failed() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    // The channel mode stays the same, so the part is not started up again. The
    // new clocks and filters come at the end of the change.
    lose_writes(
        &bus,
        &mut radio,
        |writes| (writes - 200..writes).step_by(8).collect(),
        |radio| assert!(radio.set_sample_rates(5_000_000, 5_000_000).is_ok()),
        |radio| radio.set_sample_rates(8_000_000, 8_000_000).is_ok(),
    );
    lose_writes(
        &bus,
        &mut radio,
        // The filters are tuned first. The rest loads coefficients.
        |writes| {
            let load = (200..writes).step_by(24);
            (0..200).step_by(4).chain(load).collect()
        },
        |radio| assert!(radio.set_bandwidth(Direction::Rx, 3_000_000).is_ok()),
        |radio| radio.set_bandwidth(Direction::Rx, 2_000_000).is_ok(),
    );
    lose_writes(
        &bus,
        &mut radio,
        |writes| (0..writes).step_by(8).collect(),
        |radio| assert!(radio.set_frequency(Direction::Tx, 900_000_000).is_ok()),
        |radio| radio.set_frequency(Direction::Tx, 2_400_000_000).is_ok(),
    );
}

#[test]
fn a_read_without_an_answer_does_not_end_the_daemon() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    type Change = fn(&mut Ad9361, bool) -> Result<(), RadioError>;
    // The driver divides by what it reads, and looks gains up with it.
    let changes: [(&str, Change); 5] = [
        ("rate", |radio, other| {
            let hz = [5_000_000, 8_000_000][usize::from(other)];
            radio.set_sample_rates(hz, hz).map(drop)
        }),
        ("bandwidth", |radio, other| {
            let hz = [3_000_000, 2_000_000][usize::from(other)];
            radio.set_bandwidth(Direction::Rx, hz).map(drop)
        }),
        ("receive LO", |radio, other| {
            let hz = [2_400_000_000, 900_000_000][usize::from(other)];
            radio.set_frequency(Direction::Rx, hz).map(drop)
        }),
        ("transmit LO", |radio, other| {
            let hz = [2_400_000_000, 900_000_000][usize::from(other)];
            radio.set_frequency(Direction::Tx, hz).map(drop)
        }),
        ("gain mode", |radio, other| {
            let mode = [GainControlMode::Manual, GainControlMode::FastAttack][usize::from(other)];
            radio.set_gain_mode(Direction::Rx, 0, mode).map(drop)
        }),
    ];
    let configuration = bus.reg(REG_ENSM_CONFIG_1);
    for (name, change) in changes {
        change(&mut radio, false).unwrap();
        bus.part.lock().commands.clear();
        change(&mut radio, true).unwrap();
        let commands = std::mem::take(&mut bus.part.lock().commands);
        // The last read of each register: the driver goes by what it read last.
        // Of the state, any read, because the driver goes back to what it read.
        let places = (0..commands.len()).filter(|&place| {
            let command = commands[place];
            let last = !commands[place + 1..].contains(&command);
            command & 0x8000 == 0 && (last || [REG_STATE, REG_ENSM_CONFIG_1].contains(&command))
        });
        for place in places {
            change(&mut radio, false).unwrap();
            let mut part = bus.part.lock();
            part.commands.clear();
            part.lost = Some(place);
            drop(part);
            // Whether it reports the fault depends on what the read was for.
            let _ = change(&mut radio, true);
            bus.part.lock().lost = None;
            let step = format!("{name}, read {place} of {:#x}", commands[place]);
            assert_eq!(bus.part.lock().commands[place], commands[place], "{step}");
            assert_eq!(radio.ensm_state(), STATE_FDD, "{step}");
            assert_eq!(bus.reg(REG_ENSM_CONFIG_1), configuration, "{step}");
            let receivers = bus.reg(REG_RX_ENABLE) & BOTH_RECEIVERS;
            assert_eq!(receivers, BOTH_RECEIVERS, "{step}");
        }
    }
}

#[test]
fn a_read_without_an_answer_does_not_move_an_lo() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    let set = [(Direction::Rx, 900_000_000), (Direction::Tx, 1_000_000_000)];
    for (direction, hz) in set {
        radio.set_frequency(direction, hz).unwrap();
    }
    // A switch of the channel mode reads the LOs and sets the part up with them.
    let mut switch = |lost| {
        radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
        let mut part = bus.part.lock();
        part.commands.clear();
        part.lost = lost;
        drop(part);
        let result = radio.set_sample_rates(20_000_000, 20_000_000);
        bus.part.lock().lost = None;
        let frequencies = set.map(|(direction, _)| radio.frequency(direction).unwrap());
        (result.is_ok(), frequencies)
    };
    assert_eq!(switch(None), (true, set.map(|(_, hz)| hz)));
    let commands = std::mem::take(&mut bus.part.lock().commands);
    for register in [0x005, 0x231, 0x235, 0x271, 0x275] {
        // Each transfer names the highest address of what it reads.
        let places = commands
            .iter()
            .enumerate()
            .filter(|&(_, &command)| command & 0x8000 == 0 && command & 0x3FF == register);
        for (place, _) in places.take(4) {
            let (accepted, frequencies) = switch(Some(place));
            assert!(
                !accepted || frequencies == set.map(|(_, hz)| hz),
                "read {place} of {register:#x}: {frequencies:?}"
            );
        }
    }
}

#[test]
fn a_transfer_lost_while_an_lo_is_set_is_an_error() {
    const REG_RFPLL_DIVIDERS: u16 = 0x005;
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    for (direction, first) in [(Direction::Rx, 0x231), (Direction::Tx, 0x271)] {
        // The dividers, and the settings of the VCO and its loop.
        let synthesizer: Vec<u16> = (first..first + 0x21).chain([REG_RFPLL_DIVIDERS]).collect();
        let mut retune = |lost| {
            radio.set_frequency(direction, 900_000_000).unwrap();
            let mut part = bus.part.lock();
            part.commands.clear();
            part.lost = lost;
            drop(part);
            let result = radio.set_frequency(direction, 2_400_000_000);
            bus.part.lock().lost = None;
            let registers: Vec<u8> = synthesizer.iter().map(|&reg| bus.reg(reg)).collect();
            (result.is_ok(), registers)
        };
        let (accepted, tuned) = retune(None);
        assert!(accepted);
        let commands = std::mem::take(&mut bus.part.lock().commands);
        let places = (0..commands.len())
            .filter(|&place| synthesizer.contains(&(commands[place] & 0x3FF)))
            .collect::<Vec<_>>();
        assert!(places.len() > 20, "{places:?}");
        for place in places {
            let (accepted, registers) = retune(Some(place));
            assert!(
                !accepted || registers == tuned,
                "{direction:?}, transfer {place}, {:#06x}: {registers:x?} for {tuned:x?}",
                commands[place]
            );
        }
        assert_eq!(retune(None), (true, tuned), "the next request sets it");
    }
}

#[test]
fn a_switch_of_the_channel_mode_after_a_failed_retune_succeeds() {
    const REG_RFPLL_DIVIDERS: u16 = 0x005;
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    for (direction, from, to) in [
        (Direction::Rx, 88_000_000, 433_920_000),
        (Direction::Tx, 75_000_000, 900_000_000),
    ] {
        radio.set_frequency(direction, to).unwrap();
        for access in [REG_RFPLL_DIVIDERS, 0x8000 | REG_RFPLL_DIVIDERS] {
            radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
            radio.set_frequency(direction, from).unwrap();
            bus.part.lock().commands.clear();
            radio.set_frequency(direction, to).unwrap();
            let mut part = bus.part.lock();
            let place = part.commands.iter().position(|&command| command == access);
            part.commands.clear();
            drop(part);
            radio.set_frequency(direction, from).unwrap();
            let mut part = bus.part.lock();
            part.commands.clear();
            part.lost = Some(place.unwrap());
            drop(part);
            assert!(radio.set_frequency(direction, to).is_err());
            bus.part.lock().lost = None;
            // The new word with the old divider is no LO the part can have.
            let left_at = radio.frequency(direction).unwrap();
            assert!(left_at < 70_000_000, "{left_at}");

            radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
            assert_eq!(radio.set_frequency(direction, to).unwrap(), to);
        }
    }
}

#[test]
fn a_switch_of_the_channel_mode_at_an_lo_that_reads_back_below_the_range_succeeds() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let params = Ad9361Params {
        ref_clk_hz: 40_000_100,
        ..Ad9361Params::default()
    };
    let mut radio = Ad9361::init(bus, csrs, &params).expect("start-up");
    let (lowest, _) = radio.frequency_range();
    assert!(radio.set_frequency(Direction::Rx, lowest).unwrap() < lowest);
    radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
    let hz = radio.frequency(Direction::Rx).unwrap();
    assert!(hz.abs_diff(lowest) < 10, "{hz}");
}

#[test]
fn a_switch_of_the_channel_mode_starts_the_part_again_if_that_fails_once() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_frequency(Direction::Rx, 433_920_000).unwrap();
    radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
    bus.part.lock().commands.clear();
    radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
    let commands = std::mem::take(&mut bus.part.lock().commands);
    // The first write of the synthesizers' dividers, without which it fails.
    let place = commands.iter().position(|&command| command == 0x8005);
    radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
    let mut part = bus.part.lock();
    part.commands.clear();
    part.lost = Some(place.unwrap());
    drop(part);
    radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
    assert!(bus.part.lock().commands.len() > commands.len());
    bus.part.lock().lost = None;
    assert_eq!(radio.frequency(Direction::Rx).unwrap(), 433_920_000);

    bus.part.lock().silent = Some(REG_PRODUCT_ID);
    assert!(radio.set_sample_rates(5_000_000, 5_000_000).is_err());
}

#[test]
fn a_switch_of_the_channel_mode_without_a_baseband_pll_does_not_end_the_daemon() {
    // The writes of its four words, which are zero after the reset.
    const WORDS: [u16; 4] = [0x8044, 0x8043, 0x8042, 0x8041];
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
    bus.part.lock().commands.clear();
    radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
    let commands = std::mem::take(&mut bus.part.lock().commands);
    let first = commands.windows(4).position(|four| four == WORDS);
    radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
    let mut part = bus.part.lock();
    part.commands.clear();
    (part.lost, part.lost_after) = (Some(first.unwrap()), WORDS.len() - 1);
    drop(part);
    let rates = radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
    assert_eq!(rates.tx_hz, 20_000_000);
    drop(radio);

    // At start-up, with longer runs of lost transfers right after these, so that
    // the rate cannot be read, or from within them on.
    let start_up = |lost, lost_after| {
        let (bus, csrs) = model(None);
        let mut part = bus.part.lock();
        (part.lost, part.lost_after) = (lost, lost_after);
        drop(part);
        let _ = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default());
        let commands = std::mem::take(&mut bus.part.lock().commands);
        commands.windows(4).position(|four| four == WORDS)
    };
    let first = start_up(None, 0).unwrap();
    for (place, lost_after) in [(8, 4), (9, 4), (10, 4), (11, 4), (3, 11), (4, 11)] {
        start_up(Some(first + place), lost_after);
    }
}

#[test]
fn after_a_failed_bandwidth_change_the_filters_fit_the_reported_bandwidth() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
    // The analog filters of both directions and the ADC settings.
    let filters = || {
        let part = bus.part.lock();
        (
            part.regs[0x0C0..0x0E0].to_vec(),
            part.regs[0x1D0..0x228].to_vec(),
        )
    };
    radio.set_bandwidth(Direction::Rx, 4_000_000).unwrap();
    radio.set_bandwidth(Direction::Tx, 4_000_000).unwrap();
    let before = filters();
    for direction in [Direction::Tx, Direction::Rx] {
        bus.part.lock().commands.clear();
        radio.set_bandwidth(direction, 10_000_000).unwrap();
        let after = filters();
        assert_ne!(after, before);
        let transfers = bus.part.lock().commands.len();
        let mut failures = 0;
        for place in (0..transfers).step_by(11) {
            radio.set_bandwidth(direction, 4_000_000).unwrap();
            assert_eq!(filters(), before, "{direction:?} {place}");
            let mut part = bus.part.lock();
            part.commands.clear();
            part.lost = Some(place);
            drop(part);
            let failed = radio.set_bandwidth(direction, 10_000_000).is_err();
            bus.part.lock().lost = None;
            if failed {
                let reported = radio.bandwidth(direction).unwrap();
                // The digital filter comes last, when the analog ones are set.
                failures += usize::from(reported == 4_000_000);
                let expected = if reported == 4_000_000 {
                    &before
                } else {
                    &after
                };
                assert_eq!(&filters(), expected, "{direction:?} {place}");
            }
        }
        assert!(failures > 3, "{failures}");
        // If they cannot be put back either, the next request does it.
        let divider: u16 = match direction {
            Direction::Tx => 0x0D6,
            Direction::Rx => 0x1F8,
        };
        radio.set_bandwidth(direction, 4_000_000).unwrap();
        bus.part.lock().commands.clear();
        radio.set_bandwidth(direction, 10_000_000).unwrap();
        let commands = bus.part.lock().commands.clone();
        let written = commands
            .iter()
            .position(|command| command & 0x83FF == 0x8000 | divider)
            .unwrap();
        radio.set_bandwidth(direction, 4_000_000).unwrap();
        let mut part = bus.part.lock();
        part.commands.clear();
        (part.lost, part.lost_after) = (Some(written + 1), 100);
        drop(part);
        assert!(radio.set_bandwidth(direction, 10_000_000).is_err());
        let mut part = bus.part.lock();
        (part.lost, part.lost_after) = (None, 0);
        drop(part);
        assert_ne!(filters(), before);
        radio.set_bandwidth(direction, 4_000_000).unwrap();
        assert_eq!(filters(), before);
    }
}

#[test]
fn a_bandwidth_change_keeps_the_filter_at_the_rate_in_force() {
    const REG_TX_ENABLE_FILTER_CTRL: u16 = 0x002;
    const REG_RX_ENABLE_FILTER_CTRL: u16 = 0x003;
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
    for (direction, register) in [
        (Direction::Tx, REG_TX_ENABLE_FILTER_CTRL),
        (Direction::Rx, REG_RX_ENABLE_FILTER_CTRL),
    ] {
        let change = |radio: &mut Ad9361, lost| {
            radio.set_bandwidth(direction, 4_000_000).unwrap();
            let mut part = bus.part.lock();
            part.commands.clear();
            part.lost = lost;
            drop(part);
            let accepted = radio.set_bandwidth(direction, 3_000_000).is_ok();
            let mut part = bus.part.lock();
            part.lost = None;
            let filter = part.regs[usize::from(register)];
            (accepted, filter, std::mem::take(&mut part.commands))
        };
        let (accepted, filter, commands) = change(&mut radio, None);
        assert!(accepted);
        let places: Vec<_> = (0..commands.len())
            .filter(|&place| commands[place] & 0x3FF == register)
            .collect();
        assert!(places.len() >= 4, "{places:?}");
        for place in places {
            let (_, left, _) = change(&mut radio, Some(place));
            assert_eq!(left, filter, "{direction:?}, transfer {place}");
            radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
        }
    }
}

#[test]
fn an_attenuation_that_does_not_take_effect_is_an_error() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    let losing = |radio: &mut Ad9361, lost, change: &dyn Fn(&mut Ad9361) -> bool| {
        for channel in 0..2 {
            radio.set_gain(Direction::Tx, channel, 10.0).unwrap();
        }
        radio.set_frequency(Direction::Tx, 900_000_000).unwrap();
        let mut part = bus.part.lock();
        (part.commands, part.calibrations) = (Vec::new(), Vec::new());
        part.lost = lost;
        drop(part);
        let accepted = change(radio);
        let mut part = bus.part.lock();
        part.lost = None;
        let calibrations = std::mem::take(&mut part.calibrations);
        (accepted, part.attenuation, calibrations)
    };
    let set_gain = |radio: &mut Ad9361| radio.set_gain(Direction::Tx, 1, 60.0).is_ok();
    let retune = |radio: &mut Ad9361| radio.set_frequency(Direction::Tx, 2_400_000_000).is_ok();
    for change in [&set_gain as &dyn Fn(&mut Ad9361) -> bool, &retune] {
        let (accepted, in_effect, _) = losing(&mut radio, None, change);
        assert!(accepted);
        let commands = std::mem::take(&mut bus.part.lock().commands);
        let attenuation = REG_TX1_ATTEN_0..=REG_TX_ATTEN_UPDATE;
        let places = (0..commands.len())
            .filter(|&place| attenuation.contains(&(commands[place] & 0x3FF)))
            .collect::<Vec<_>>();
        assert!(places.len() >= 6, "{places:?}");
        for place in places {
            let (accepted, attenuation, calibrations) = losing(&mut radio, Some(place), change);
            let step = format!("transfer {place}, {:#06x}", commands[place]);
            assert!(
                !accepted || attenuation == in_effect,
                "{step}: {attenuation:?}"
            );
            for run in calibrations {
                assert_eq!(run, MAX_ATTENUATION, "{step}");
            }
        }
    }

    // The attenuation is written even if the access before it is lost, so that
    // a mute gets as far as it can.
    losing(&mut radio, None, &set_gain);
    let commands = std::mem::take(&mut bus.part.lock().commands);
    let first = commands
        .iter()
        .position(|&command| command & 0x3FF == REG_TX_ATTEN_UPDATE);
    let (accepted, attenuation, _) = losing(&mut radio, first, &set_gain);
    assert!(!accepted);
    assert_eq!(attenuation[2..], [119, 0]);
}

#[test]
fn a_start_up_that_loses_a_read_of_a_clock_does_not_end_the_daemon() {
    let _alone = DRIVER.lock();
    let start_up = |lost| {
        let (bus, csrs) = model(None);
        bus.part.lock().lost = lost;
        let radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default());
        let commands = std::mem::take(&mut bus.part.lock().commands);
        (radio.is_ok(), commands)
    };
    let (started, commands) = start_up(None);
    assert!(started);
    for register in [0x002, 0x003, 0x00A, 0x044, 0x045, 0x2AB, 0x2AC] {
        let first = commands.iter().position(|&command| command == register);
        let last = commands.iter().rposition(|&command| command == register);
        for place in [first.unwrap(), last.unwrap()] {
            // It may also start, if what it knows already is right.
            let (_, commands) = start_up(Some(place));
            assert_eq!(commands[place], register);
        }
    }
}

#[test]
fn a_filter_tune_without_a_usable_result_is_an_error() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    let mut set = |hz| radio.set_bandwidth(Direction::Rx, hz).is_ok();
    for register in [0x1E6, 0x1EB, 0x1EC] {
        bus.part.lock().silent = Some(register);
        assert!(!set(3_000_000), "{register:#x}");
    }
    bus.part.lock().silent = None;
    bus.part.lock().tuned = 0;
    assert!(!set(3_000_000));
    bus.part.lock().tuned = 1;
    assert!(set(3_000_000));
}

#[test]
fn a_gain_or_temperature_that_cannot_be_read_is_an_error() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    assert!(radio.gain(Direction::Rx, 0).is_ok());
    assert!(radio.sensors().is_ok());
    bus.part.lock().silent = Some(REG_RX1_GAIN);
    assert!(radio.gain(Direction::Rx, 0).is_err());
    bus.part.lock().silent = Some(REG_TEMPERATURE);
    assert!(radio.sensors().is_err());
}

#[test]
fn a_gain_mode_that_cannot_be_set_leaves_the_channel_as_it_was() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    let mode = |radio: &mut Ad9361, mode| radio.set_gain_mode(Direction::Rx, 0, mode);
    mode(&mut radio, GainControlMode::FastAttack).unwrap();
    let before = bus.reg(REG_AGC_CONFIG_1);
    bus.part.lock().commands.clear();
    mode(&mut radio, GainControlMode::SlowAttack).unwrap();
    assert_ne!(bus.reg(REG_AGC_CONFIG_1), before);
    let timing = || {
        [
            REG_POWER_DURATION,
            REG_FAST_SETTLING_DELAY,
            REG_RX1_FULL_GAIN,
            REG_RX1_LPF_GAIN,
        ]
        .map(|register| bus.reg(register))
    };
    let slow = timing();
    let transfers = bus.part.lock().commands.len();
    let mut failures = 0;
    for place in 0..transfers {
        mode(&mut radio, GainControlMode::FastAttack).unwrap();
        let mut part = bus.part.lock();
        // Both modes set the same time after the lock, so spoil it.
        part.regs[usize::from(REG_RX1_FULL_GAIN)] ^= 0x80;
        part.regs[usize::from(REG_RX1_LPF_GAIN)] ^= 0xE0;
        part.commands.clear();
        part.lost = Some(place);
        drop(part);
        let changed = mode(&mut radio, GainControlMode::SlowAttack).is_ok();
        bus.part.lock().lost = None;
        let receivers = bus.reg(REG_RX_ENABLE) & BOTH_RECEIVERS;
        assert_eq!(receivers, BOTH_RECEIVERS, "{place}");
        assert_eq!(radio.ensm_state(), STATE_FDD, "{place}");
        if changed {
            assert_eq!(timing(), slow, "{place}");
        } else {
            failures += 1;
            let now = radio.gain_mode(Direction::Rx, 0).unwrap();
            assert_eq!(now, GainControlMode::FastAttack, "{place}");
            assert_eq!(bus.reg(REG_AGC_CONFIG_1), before, "{place}");
        }
    }
    assert!(failures > transfers / 2, "{failures} of {transfers}");
    // An automatic mode that could not be ended starts again only in the pause.
    for automatic in [GainControlMode::SlowAttack, GainControlMode::FastAttack] {
        mode(&mut radio, automatic).unwrap();
        bus.part.lock().commands.clear();
        mode(&mut radio, GainControlMode::Manual).unwrap();
        let transfers = bus.part.lock().commands.len();
        for place in 0..transfers {
            mode(&mut radio, automatic).unwrap();
            let mut part = bus.part.lock();
            part.commands.clear();
            part.lost = Some(place);
            drop(part);
            let _ = mode(&mut radio, GainControlMode::Manual);
            bus.part.lock().lost = None;
            let receivers = bus.reg(REG_RX_ENABLE) & BOTH_RECEIVERS;
            assert_eq!(receivers, BOTH_RECEIVERS, "{place}");
            assert_eq!(radio.ensm_state(), STATE_FDD, "{place}");
            assert_eq!(bus.part.lock().agc_starts_while_running, 0, "{place}");
        }
    }
    // An error does not leave the radio paused.
    mode(&mut radio, GainControlMode::FastAttack).unwrap();
    bus.part.lock().broken = Some(REG_AGC_CONFIG_1);
    bus.part.lock().regs[usize::from(REG_STATE)] = STATE_ALERT;
    assert!(mode(&mut radio, GainControlMode::Manual).is_err());
    assert_eq!(radio.ensm_state(), STATE_FDD);
    assert!(mode(&mut radio, GainControlMode::SlowAttack).is_err());
    assert_eq!(radio.ensm_state(), STATE_FDD);
    assert_eq!(bus.reg(REG_RX_ENABLE) & BOTH_RECEIVERS, BOTH_RECEIVERS);
}

#[test]
fn an_automatic_gain_starts_only_while_the_radio_is_paused() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    let configuration = bus.reg(REG_ENSM_CONFIG_1);
    for channel in [0, 1] {
        for mode in [
            GainControlMode::Manual,
            GainControlMode::FastAttack,
            GainControlMode::SlowAttack,
            GainControlMode::Manual,
        ] {
            let before = bus.part.lock().interruptions;
            bus.part.lock().gain_mode_states.clear();
            radio.set_gain_mode(Direction::Rx, channel, mode).unwrap();
            assert_eq!(radio.ensm_state(), STATE_FDD);
            assert_eq!(bus.reg(REG_ENSM_CONFIG_1), configuration);
            // The pause also stops the transmitter, so the manual gain does
            // without it.
            let after = bus.part.lock().interruptions;
            if mode != GainControlMode::Manual {
                assert_eq!(bus.part.lock().gain_mode_states, [STATE_ALERT]);
            } else {
                assert_eq!(after, before, "{mode:?}");
            }
            // The receiver stays on when the mode is set again.
            bus.part.lock().receivers_off = 0;
            radio.set_gain_mode(Direction::Rx, channel, mode).unwrap();
            assert_eq!(bus.part.lock().interruptions, after, "{mode:?}");
            assert_eq!(bus.part.lock().receivers_off, 0, "{mode:?}");
            // An error can have left the radio paused.
            bus.part.lock().regs[usize::from(REG_STATE)] = STATE_ALERT;
            radio.set_gain_mode(Direction::Rx, channel, mode).unwrap();
            assert_eq!(radio.ensm_state(), STATE_FDD, "{mode:?}");
        }
    }
    assert_eq!(bus.part.lock().agc_starts_while_running, 0);
}

#[test]
fn fast_attack_goes_back_to_the_highest_gain_when_a_signal_ends() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    assert_eq!(bus.reg(REG_FAST_CONFIG_1) & GOTO_OPT_GAIN_IF_ENERGY_LOST, 0);
    // The part notices the end only in the power after the FIR filter. Its
    // choice is one for both channels.
    let mut after_fir = |channel, mode| {
        radio.set_gain_mode(Direction::Rx, channel, mode).unwrap();
        bus.reg(REG_POWER_DURATION) & USE_HB1_OUT == 0
    };
    assert!(!after_fir(0, GainControlMode::Manual));
    assert!(!after_fir(1, GainControlMode::SlowAttack));
    assert!(after_fir(0, GainControlMode::FastAttack));
    assert!(after_fir(1, GainControlMode::Manual));
    assert!(!after_fir(0, GainControlMode::SlowAttack));
    assert!(after_fir(1, GainControlMode::FastAttack));
    // A new sample rate sets the gain control up again.
    radio.set_sample_rates(4_000_000, 4_000_000).unwrap();
    assert_eq!(bus.reg(REG_POWER_DURATION) & USE_HB1_OUT, 0);
}

#[test]
fn fast_attack_holds_its_gain_while_the_level_of_a_signal_varies() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio
        .set_gain_mode(Direction::Rx, 0, GainControlMode::FastAttack)
        .unwrap();
    assert_eq!(bus.reg(REG_FAST_ENERGY_LOST) & 0x3f, 15);
    // The filters settle before the part measures, and it compares the power
    // over 0.5 to 1 ms at every sample rate.
    for rate in [600_000_u32, 5_000_000, 10_000_000, 15_360_000] {
        radio.set_sample_rates(rate, rate).unwrap();
        assert_eq!(bus.reg(REG_FAST_SETTLING_DELAY) & 0x1f, 31, "{rate}");
        let code = bus.reg(REG_RX1_LPF_GAIN) >> 5 | bus.reg(REG_RX1_FULL_GAIN) >> 7 << 3;
        let seconds = f64::from(16_u32 << code) / f64::from(rate);
        assert!((0.0005..=0.001).contains(&seconds), "{rate}: {seconds}");
    }
    // Reading and setting the gain leaves the top bit of the duration alone.
    let before = bus.reg(REG_RX1_FULL_GAIN) & 0x80;
    assert_ne!(before, 0);
    radio
        .set_gain_mode(Direction::Rx, 0, GainControlMode::Manual)
        .unwrap();
    radio.set_gain(Direction::Rx, 0, 30.0).unwrap();
    assert_eq!(bus.reg(REG_RX1_FULL_GAIN) & 0x80, before);
}

#[test]
fn a_gain_in_fast_attack_can_always_be_read() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    for channel in [0, 1] {
        let db = [20.0, 35.0][channel];
        let set_mode = |radio: &mut Ad9361, mode| {
            radio.set_gain_mode(Direction::Rx, channel, mode).unwrap();
        };
        set_mode(&mut radio, GainControlMode::Manual);
        radio.set_gain(Direction::Rx, channel, db).unwrap();
        set_mode(&mut radio, GainControlMode::FastAttack);
        for state in [0x55, 0x00] {
            bus.part.lock().regs[usize::from(REG_FAST_ATTACK_STATE)] = state;
            assert_eq!(
                radio.gain(Direction::Rx, channel).unwrap(),
                db,
                "{state:#x}"
            );
            let kept = radio.set_gain(Direction::Rx, channel, 50.0).unwrap();
            assert_eq!(kept, db, "{state:#x}");
        }
    }
}

#[test]
fn an_unsettled_gain_does_not_stop_a_switch_of_the_channel_mode() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_sample_rates(5_000_000, 5_000_000).unwrap();
    radio
        .set_gain_mode(Direction::Rx, 0, GainControlMode::FastAttack)
        .unwrap();
    assert_eq!(bus.reg(REG_FAST_ATTACK_STATE), 0, "the gain has settled");
    for hz in [20_000_000, 5_000_000] {
        radio.set_sample_rates(hz, hz).unwrap();
        let mode = radio.gain_mode(Direction::Rx, 0).unwrap();
        assert_eq!(mode, GainControlMode::FastAttack, "at {hz} Hz");
    }
}

#[test]
fn an_lo_that_does_not_lock_is_an_error_and_is_set_again() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_gain(Direction::Tx, 0, 60.0).unwrap();
    radio.set_tx_enabled(true).unwrap();
    let hz = 915_000_000;
    // The receive LO comes first, and its failure leaves the transmitter on.
    for (direction, transmits) in [(Direction::Rx, true), (Direction::Tx, false)] {
        bus.part.lock().locks = false;
        let error = radio.set_frequency(direction, hz).unwrap_err().to_string();
        assert!(error.contains("did not lock"), "{error}");
        assert_eq!(radio.tx_enabled(), transmits, "{direction:?}");
        assert_eq!(bus.transmitter_on(), transmits, "{direction:?}");
        let gain = radio.gain(Direction::Tx, 0).unwrap();
        assert_eq!(gain, if transmits { 60.0 } else { 0.0 }, "{direction:?}");

        let mut part = bus.part.lock();
        part.locks = true;
        (part.writes, part.calibrations) = (0, Vec::new());
        drop(part);
        assert_eq!(radio.set_frequency(direction, hz).unwrap(), hz);
        let part = bus.part.lock();
        assert!(part.writes > 0, "{direction:?} was not tuned again");
        let calibrated = !part.calibrations.is_empty();
        assert_eq!(calibrated, direction == Direction::Tx);
        drop(part);
        // Now that it is set, the same request changes nothing.
        bus.part.lock().calibrations.clear();
        assert_eq!(radio.set_frequency(direction, hz).unwrap(), hz);
        assert!(bus.part.lock().calibrations.is_empty());
    }
}

#[test]
fn a_transmitter_calibration_that_fails_is_an_error_and_is_repeated() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_tx_enabled(true).unwrap();
    bus.part.lock().broken = Some(REG_CALIBRATION_CTRL);
    assert!(radio.set_frequency(Direction::Tx, 900_000_000).is_err());
    assert!(!bus.transmitter_on());
    let mut part = bus.part.lock();
    part.broken = None;
    part.calibrations.clear();
    drop(part);
    radio.set_frequency(Direction::Tx, 900_000_000).unwrap();
    assert!(!bus.part.lock().calibrations.is_empty());
    // A result that cannot be read is an error too.
    bus.part.lock().silent = Some(REG_QUAD_CAL_STATUS_TX2);
    assert!(radio.set_frequency(Direction::Tx, 1_800_000_000).is_err());
}

#[test]
fn the_transmitter_calibration_searches_for_its_phase_once() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    // The phase is remembered per rate, also beyond the life of a radio.
    radio.set_sample_rates(7_000_000, 7_000_000).unwrap();
    let mut runs = |phases: u32, hz| {
        let mut part = bus.part.lock();
        part.converging_phases = [phases; 2];
        part.calibrations.clear();
        drop(part);
        assert_eq!(radio.set_frequency(Direction::Tx, hz).unwrap(), hz);
        bus.part.lock().calibrations.len()
    };
    for phase in [30, 31] {
        assert!(runs(1 << phase, 900_000_000) > 32, "phase {phase}");
        for hz in [1_500_000_000, 900_000_000, 1_500_000_000] {
            assert_eq!(runs(1 << phase, hz), 2, "phase {phase}");
        }
    }
    // The phase found stays the second to try while the usual one works.
    assert_eq!(runs(u32::MAX, 900_000_000), 1);
    assert_eq!(runs(1 << 31, 1_500_000_000), 2);
    // If no phase converges, the LO is set all the same, and the search does
    // not run for every small step.
    assert!(runs(0, 900_000_000) > 32);
    assert_eq!(runs(0, 950_000_000), 0);
}

#[test]
fn the_transmitter_calibration_settles_on_a_phase_that_suits_both_transmitters() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_sample_rates(4_000_000, 4_000_000).unwrap();
    let range =
        |phases: std::ops::Range<u32>| phases.fold(0, |mask, phase| mask | 1u32.rotate_left(phase));
    // The first phase that the driver tries, 21, suits one transmitter or none.
    // The expected one is in the middle of those that suit both: 27 to 31 and 0,
    // and then 4 to 9.
    for (hz, phases, expected) in [
        (5_200_000_000, [range(20..33), range(27..45)], 30),
        (900_000_000, [range(4..20), range(0..10)], 7),
    ] {
        bus.part.lock().converging_phases = phases;
        radio.set_frequency(Direction::Tx, hz).unwrap();
        assert_eq!(bus.part.lock().phase(), expected, "{phases:x?}");
    }
}

#[test]
fn a_phase_is_remembered_for_its_rate_and_bandwidth() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    let mut hz = 900_000_000;
    let mut settle = |radio: &mut Ad9361, phases: u32| {
        let mut part = bus.part.lock();
        part.converging_phases = [phases; 2];
        part.calibrations.clear();
        drop(part);
        hz = 2_400_000_000 - hz;
        assert_eq!(radio.set_frequency(Direction::Tx, hz).unwrap(), hz);
        let part = bus.part.lock();
        (part.phase(), part.calibrations.len())
    };
    radio.set_sample_rates(3_300_000, 3_300_000).unwrap();
    radio.set_bandwidth(Direction::Tx, 3_000_000).unwrap();
    assert_eq!(settle(&mut radio, 1 << 29).0, 29);
    // At another bandwidth or rate the usual phase converges. If the check then
    // fails everywhere, that phase stays, and not the one from before.
    let change_bandwidth =
        |radio: &mut Ad9361, hz| radio.set_bandwidth(Direction::Tx, hz).map(|_| ());
    let change_rate = |radio: &mut Ad9361, hz| radio.set_sample_rates(hz, hz).map(|_| ());
    change_bandwidth(&mut radio, 1_300_000).unwrap();
    let usual = settle(&mut radio, u32::MAX).0;
    assert_ne!(usual, 29);
    assert_eq!(settle(&mut radio, 0).0, usual);
    change_rate(&mut radio, 3_400_000).unwrap();
    let usual = settle(&mut radio, u32::MAX).0;
    assert_eq!(settle(&mut radio, 0).0, usual);
    // Back at the first ones, the phase found there is the second to try, also
    // after a few more. The receive bandwidth counts too.
    change_rate(&mut radio, 3_300_000).unwrap();
    change_bandwidth(&mut radio, 3_000_000).unwrap();
    let receive = radio.bandwidth(Direction::Rx).unwrap();
    for hz in (0..12).map(|step| 1_000_000 + step * 100_000) {
        radio.set_bandwidth(Direction::Rx, hz).unwrap();
        let usual = settle(&mut radio, u32::MAX).0;
        assert_ne!(usual, 29);
        assert_eq!(settle(&mut radio, 0).0, usual);
    }
    radio.set_bandwidth(Direction::Rx, receive).unwrap();
    assert_eq!(settle(&mut radio, 1 << 29), (29, 2));
}

#[test]
fn a_noisy_check_does_not_spoil_the_choice_of_the_phase() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.set_sample_rates(3_000_000, 3_000_000).unwrap();
    let phases = |list: &[u32]| list.iter().fold(0, |mask, phase| mask | 1u32 << phase);
    let mut hz = 900_000_000;
    let mut settle = |converging: [u32; 2]| {
        bus.part.lock().converging_phases = converging;
        hz += 200_000_000;
        assert_eq!(radio.set_frequency(Direction::Tx, hz).unwrap(), hz);
        bus.part.lock().phase()
    };
    // A chance hit away from the others does not count.
    let first = [phases(&[5, 27, 28, 30, 31]), phases(&[5, 27, 29, 30, 0])];
    assert_eq!(settle(first), 30);
    // Nor does a check that failed in the middle of the others.
    let disturbed = [phases(&[9]), phases(&[9, 10, 11, 12, 13, 14, 15])];
    assert_eq!(settle(disturbed), 12);
    // Without a phase at which both converge, the middle of the two groups.
    let apart = [phases(&[8, 9, 10]), phases(&[11, 12, 13])];
    assert_eq!(settle(apart), 11);
    // Without any, or with a single one, the last good one.
    assert_eq!(settle([0; 2]), 11);
    assert_eq!(settle([phases(&[25]), 0]), 11);
    // With one channel, only its transmitter counts.
    radio.set_sample_rates(20_000_000, 20_000_000).unwrap();
    bus.part.lock().converging_phases = [phases(&[6]), 0];
    radio.set_frequency(Direction::Tx, 3_000_000_000).unwrap();
    assert_eq!(bus.part.lock().phase(), 6);
}

#[test]
fn the_reported_rates_are_the_ones_asked_for() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus, csrs, &Ad9361Params::default()).expect("start-up");
    // The driver reads most of these back a hertz low.
    for hz in [
        600_000, 1_024_000, 1_200_000, 1_920_000, 2_048_000, 2_400_000, 5_000_000, 20_000_000,
    ] {
        let rates = radio.set_sample_rates(hz, hz).unwrap();
        assert_eq!((rates.rx_hz, rates.tx_hz), (hz, hz));
        assert_eq!(rates.tick_rate_hz, hz);
        assert_eq!(radio.sample_rates().unwrap(), rates, "read back at {hz} Hz");
        assert_eq!(
            radio.set_sample_rates(hz, hz).unwrap(),
            rates,
            "{hz} Hz again"
        );
    }
    let rates = radio.set_sample_rates(100_000, 200_000).unwrap();
    assert_eq!((rates.rx_hz, rates.tx_hz), (100_000, 200_000));
    assert_eq!(rates.tick_rate_hz, 600_000);
    assert_eq!(radio.sample_rates().unwrap(), rates);
}

#[test]
fn a_rate_governor_applies_from_the_next_rate_request_on() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    let clocks = || [0x002, 0x003, 0x00A].map(|address| bus.reg(address));
    let set = |radio: &mut Ad9361, hz| radio.set_sample_rates(hz, hz).unwrap();
    let rates = set(&mut radio, 10_000_000);
    let nominal = clocks();
    let mut hardware = radio.hardware().unwrap();
    hardware.rate_governor = RateGovernor::Highest;
    radio.set_hardware(&hardware).unwrap();
    assert_eq!(clocks(), nominal);
    assert_eq!(set(&mut radio, 10_000_000), rates);
    let highest = clocks();
    assert_ne!(highest, nominal);
    set(&mut radio, 8_000_000);
    set(&mut radio, 10_000_000);
    assert_eq!(clocks(), highest);
}

#[test]
fn a_held_test_pattern_outlasts_a_switch_of_the_channel_mode() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    radio.hold_rx_prbs().unwrap();
    let pattern = bus.reg(REG_BIST_CONFIG);
    assert_ne!(pattern, 0);
    for hz in [5_000_000, 20_000_000, 5_000_000] {
        radio.set_sample_rates(hz, hz).unwrap();
        assert_eq!(bus.reg(REG_BIST_CONFIG), pattern, "at {hz} Hz");
    }
}

#[test]
fn an_interface_test_leaves_the_transmitter_off() {
    let _alone = DRIVER.lock();
    for tx_analog_on_during_calibration in [true, false] {
        let (bus, csrs) = model(None);
        let params = Ad9361Params {
            tx_analog_on_during_calibration,
            ..Ad9361Params::default()
        };
        let mut radio = Ad9361::init(bus.clone(), csrs, &params).expect("start-up");
        let check = |step: &str| {
            let step = format!("{step}, analog on: {tx_analog_on_during_calibration}");
            assert!(!bus.transmitter_on(), "after {step}");
            assert_eq!(bus.reg(REG_OBSERVE_CONFIG) & 1, 0, "loopback after {step}");
        };
        radio.calibrate_interface().unwrap();
        assert!(radio.tx_calibrated());
        check("the calibration");
        radio.probe_interface().unwrap();
        check("the probe");
        bus.part.lock().broken = Some(REG_TX_DELAY);
        assert!(radio.probe_interface().is_err());
        check("a probe that failed");
    }
}

#[test]
fn a_transmit_level_has_steps_of_a_quarter_of_a_decibel() {
    let _alone = DRIVER.lock();
    let (bus, csrs) = model(None);
    let mut radio = Ad9361::init(bus.clone(), csrs, &Ad9361Params::default()).expect("start-up");
    for code in [0, 1, 2, 3, 4, 7, 255, 511u16] {
        let mut part = bus.part.lock();
        // Nine bits, the lowest of both channels in a register of its own.
        part.regs[usize::from(REG_TX1_RSSI)] = (code >> 1) as u8;
        part.regs[usize::from(REG_TX2_RSSI)] = (code >> 1) as u8;
        part.regs[usize::from(REG_TX_RSSI_LSB)] = (code & 1) as u8 * 3;
        drop(part);
        let level = f64::from(code) * 0.25;
        assert_eq!(radio.sensors().unwrap().tx_rssi_db, [level; 2], "{code}");
    }
}
