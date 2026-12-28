//! The AD9361-family transceiver through ADI's no-OS driver, with SPI and GPIO
//! routed over the SoC's CSRs.
//!
//! The daemon is the single owner of the chip. It brings the part up in 2R2T
//! LVDS FDD mode with the transmitters at maximum attenuation, aligns both
//! LVDS directions with the PRBS sweep in [`interface_calibration`], and then
//! serves the control protocol's radio calls.

mod baseband_fir;
mod ffi;
mod interface_calibration;
mod platform;

use std::ffi::c_void;
use std::sync::Arc;
use std::time::Duration;

pub use platform::{
    Ad9361Regs, CONFIG_ENABLE, CONFIG_RST_N, CONFIG_TXNRX, PHY_CONTROL_2R2T, PHY_CONTROL_LOOPBACK,
    PHY_CONTROL_MODE_1R1T,
};

use crate::chip::Chip;
use crate::csr::{CsrBus, Reg};
use crate::radio::{
    CHANNEL_COUNT, DEFAULT_SAMPLE_RATE_HZ, Direction, GainControlMode, HALFBAND_MIN_HZ,
    HARDWARE_FIR_TAPS, HardwareState, Radio, RadioError, RateGovernor, RatePlan,
    SAMPLE_RATE_MIN_HZ, SampleClock, SampleRates, Sensors, TX_ATTENUATION_MAX_MDB, check_bandwidth,
    check_channel, check_frequency, check_gain_control, check_sample_rate, fir_delay_ticks,
    fir_factor, max_sample_rate, plan_rates, rate_failure_error, resolve_antenna,
    tx_gain_attenuation_mdb, tx_gain_db_from_attenuation, with_tx_muted,
};
use crate::rate_filter::BYPASS_RATIO;

/// Reference clock the driver is told about: the board's 40 MHz XO.
pub const DEFAULT_REF_CLK_HZ: u32 = 40_000_000;
/// LO both synthesizers come up on, in the middle of either model's range.
pub const DEFAULT_FREQUENCY_HZ: u64 = 2_400_000_000;
/// Analog filter corner the part comes up on, inside both models' caps.
pub const DEFAULT_BANDWIDTH_HZ: u32 = 18_000_000;
pub const DEFAULT_RX_GAIN_DB: i32 = 30;
pub const DEFAULT_GAIN_CONTROL_MODE: GainControlMode = GainControlMode::SlowAttack;

// The AD9361 receive-gain calls take whole dB. The usable range comes from the
// gain table selected by the current LO, not from a fixed constant.
/// The temperature call reports millidegrees Celsius.
const MILLIDEGREES_PER_DEGREE: f64 = 1000.0;

/// RF port codes the no-OS port-select calls take for the board's single
/// balanced receive port and single transmit port.
const RX_PORT_A_BALANCED: u32 = 0;
const TX_PORT_A: u32 = 0;

/// `ad9361_test` values: the stream samples (normal) or the fabric PRBS
/// generator used while the transmit LVDS eye is measured.
const TX_TEST_SOURCE_NORMAL: u64 = 0;
const TX_TEST_SOURCE_PRBS: u64 = 1;
const TX_TEST_SOURCE_PATTERN: u64 = 2;

const INTERFACE_DELAY_DATA_MASK: u8 = 0x0f;
const INTERFACE_DELAY_CLOCK_SHIFT: u32 = 4;
const PRBS_SYNCED: u64 = 1;
const PRBS_SETTLE_TIME: Duration = Duration::from_millis(2);
const PRBS_POLL_INTERVAL: Duration = Duration::from_micros(50);
const PRBS_LOCK_OBSERVATIONS: usize = 64;
const TX_CHAIN_SETTLE: Duration = Duration::from_millis(1);
const TX_CHAIN_FLUSH: Duration = Duration::from_millis(1);
const LO_LOCK_TIMEOUT: Duration = Duration::from_millis(100);
const LO_LOCK_POLL_INTERVAL: Duration = Duration::from_millis(1);
/// How long the daemon waits for the clock supervisor to release the rfic
/// domain at a stable rate before giving up.
const SUPERVISOR_TIMEOUT: Duration = Duration::from_secs(2);
/// Low half of the `rx_activity` status word: the RX_FRAME rising-edge count.
/// The bits above it are sticky per-pin seen-low/seen-high flags, not a counter.
const RX_ACTIVITY_FRAME_EDGES_MASK: u64 = 0xFFFF;
const CAP_ACTIVITY_COUNTER_BITS: usize = 16;
const CAP_ACTIVITY_COUNTER_MASK: u64 = (1 << CAP_ACTIVITY_COUNTER_BITS) - 1;

fn nonzero_samples_advance(before: u64, after: u64) -> bool {
    (0..CHANNEL_COUNT).all(|channel| {
        let shift = channel * CAP_ACTIVITY_COUNTER_BITS;
        ((before >> shift) & CAP_ACTIVITY_COUNTER_MASK)
            != ((after >> shift) & CAP_ACTIVITY_COUNTER_MASK)
    })
}

/// Gain-control mode codes as the no-OS `rf_gain_ctrl_mode` enum orders them.
const GC_MODE_MANUAL: u8 = 0;
const GC_MODE_FAST_ATTACK: u8 = 1;
const GC_MODE_SLOW_ATTACK: u8 = 2;

fn gc_mode_code(mode: GainControlMode) -> u8 {
    match mode {
        GainControlMode::Manual => GC_MODE_MANUAL,
        GainControlMode::FastAttack => GC_MODE_FAST_ATTACK,
        GainControlMode::SlowAttack => GC_MODE_SLOW_ATTACK,
    }
}

fn gc_mode_from_code(code: u8) -> Result<GainControlMode, RadioError> {
    match code {
        GC_MODE_MANUAL => Ok(GainControlMode::Manual),
        GC_MODE_FAST_ATTACK => Ok(GainControlMode::FastAttack),
        GC_MODE_SLOW_ATTACK => Ok(GainControlMode::SlowAttack),
        other => Err(RadioError::Unavailable(format!(
            "AD9361 reported gain-control mode {other}, which the daemon does not name"
        ))),
    }
}

fn channel_count(two_channels: bool) -> usize {
    if two_channels { CHANNEL_COUNT } else { 1 }
}

#[derive(Clone, Copy, Debug)]
pub struct Ad9361Params {
    /// RFIC model the board carries. It sets the driver's `dev_sel`, and with
    /// it the tuning and analog-bandwidth ranges the part accepts.
    pub chip: Chip,
    pub ref_clk_hz: u32,
    pub tx_lo_hz: u64,
    pub rx_lo_hz: u64,
    pub sample_rate_hz: u32,
    pub bandwidth_hz: u32,
    pub tx_attenuation_mdb: u32,
    pub rx_gain_db: i32,
    pub gain_control_mode: GainControlMode,
    /// 2R2T when set, 1R1T otherwise. The fabric PHY follows the same choice.
    pub two_channels: bool,
    /// Bit-mapped digital interface options passed to the driver's init
    /// parameters, for aligning the chip's LVDS conventions with the PHY.
    pub interface_flags: u32,
    /// Allow transmit streams even when the TX LVDS sweep found no usable eye.
    /// Diagnostic only: unverified TX timing can garble the interface.
    pub allow_uncalibrated_tx: bool,
    /// Leave the TX analog chain powered while the TX LVDS sweep runs.
    /// Diagnostic: the sweep normally powers it down so no test pattern can
    /// radiate; if the part gates its digital TX path with the analog one this
    /// shows it.
    pub tx_analog_on_during_calibration: bool,
}

impl Default for Ad9361Params {
    fn default() -> Self {
        Self {
            chip: Chip::default(),
            ref_clk_hz: DEFAULT_REF_CLK_HZ,
            tx_lo_hz: DEFAULT_FREQUENCY_HZ,
            rx_lo_hz: DEFAULT_FREQUENCY_HZ,
            sample_rate_hz: DEFAULT_SAMPLE_RATE_HZ,
            bandwidth_hz: DEFAULT_BANDWIDTH_HZ,
            // As little as the part allows until the host asks for gain.
            tx_attenuation_mdb: TX_ATTENUATION_MAX_MDB,
            rx_gain_db: DEFAULT_RX_GAIN_DB,
            gain_control_mode: DEFAULT_GAIN_CONTROL_MODE,
            two_channels: true,
            interface_flags: 0,
            allow_uncalibrated_tx: false,
            tx_analog_on_during_calibration: false,
        }
    }
}

/// The state the part runs in, both ways at once.
const ENSM_STATE_FDD: u8 = 0x0A;

/// What a change of the channel mode puts back to its start-up value.
#[derive(Clone, Copy)]
struct ModeSettings {
    rx_lo: u64,
    tx_lo: u64,
    rx_bandwidth: u32,
    tx_bandwidth: u32,
    rx_gain: [(GainControlMode, f64); CHANNEL_COUNT],
    hardware: HardwareState,
}

pub struct Ad9361 {
    chip: Chip,
    tx_enabled: bool,
    /// Whether the TX LVDS sweep found an eye. Until it does, transmit timing
    /// is unverified and TX streams are refused unless the daemon was started
    /// with the diagnostic override.
    tx_calibrated: bool,
    allow_uncalibrated_tx: bool,
    tx_analog_on_during_calibration: bool,
    phy: *mut c_void,
    antenna: [&'static str; 2],
    /// The mode the part and the fabric PHY run in now.
    two_channels: bool,
    /// Whether the bitstream streams two channels. Only then does the mode
    /// follow the sample rate.
    two_channel_build: bool,
    ref_clk_hz: u32,
    interface_flags: u32,
    /// Receive gain settings of the channels 1R1T leaves off. Applying them
    /// to the part in 1R1T stops its receive data port.
    parked_rx_gain: [(GainControlMode, f64); CHANNEL_COUNT],
    /// Settings that the last change of the channel mode put back to their
    /// start-up values and that are not in the part again yet. Until they are,
    /// the receive gains are parked as well.
    unrestored: Option<ModeSettings>,
    bus: Arc<dyn CsrBus>,
    regs: Ad9361Regs,
    /// Re-run LVDS calibration after every sample-rate change. The eye is
    /// measured in delay taps of fixed size, so its position depends on the
    /// DATA_CLK period. Off while the PRBS is held or calibration is skipped.
    recalibrate_on_rate_change: bool,
    /// Only align RX, leaving TX alone. Used for receive-only operation on a
    /// board whose TX loopback does not produce a usable PRBS eye.
    rx_only_calibration: bool,
    /// Keep the chip's RX PRBS generator on after every calibration. A
    /// diagnostic mode: a sample-rate change re-runs the calibration, whose
    /// cleanup would otherwise switch the test pattern off.
    hold_prbs: bool,
    /// Receive and transmit rates of the last request that settled.
    last_sample_rate_request_hz: Option<(u32, u32)>,
    /// The radio rate the last request settled on, as the driver reads it back.
    /// The driver truncates, so it can sit just below the rate requested.
    settled_radio_hz: u32,
    /// The radio rate that request asked the part for.
    planned_radio_hz: u32,
    /// Directions whose last frequency change failed. The driver takes the
    /// frequency for set all the same, so it has to be told to set it again.
    lo_failed: [bool; 2],
    /// Radio samples per receive and per transmit stream sample in the fabric
    /// rate filter.
    fabric_ratios: (u32, u32),
    /// 1 while the driver has the FIR bypassed.
    fir_factor: u32,
    /// The receive FIR taps the rate planner last loaded, for read-back.
    rx_fir_taps: [i16; HARDWARE_FIR_TAPS],
    /// True while `phy` is a live driver handle. A failed channel-mode
    /// re-initialisation frees the old handle and clears this, so no later call
    /// drives the reset part through stale driver state.
    driver_ready: bool,
    /// Why the last sample-rate change failed, when it left the rate, FIR or
    /// rate-filter state not known to be consistent. While set, calls that
    /// depend on that state fail cleanly; the next rate request redoes the
    /// whole change and clears it.
    rate_failure: Option<String>,
}

// The driver state is only ever touched through this handle.
unsafe impl Send for Ad9361 {}

fn check(op: &'static str, code: i32) -> Result<(), RadioError> {
    if code < 0 {
        Err(RadioError::Driver { op, code })
    } else {
        Ok(())
    }
}

/// Releases the software hold on the rfic domain when it goes out of scope, so
/// a failed chip re-init cannot leave the domain held for the daemon's life.
struct SupervisorHold;

impl SupervisorHold {
    fn assert() -> Self {
        platform::force_hold(true);
        Self
    }
}

impl Drop for SupervisorHold {
    fn drop(&mut self) {
        platform::force_hold(false);
    }
}

/// Waits for the clock supervisor to release the rfic domain at a stable rate
/// within 1/64 of `expected_khz`. Returns the rate the supervisor released on.
fn await_supervisor(
    bus: &dyn CsrBus,
    ready: Reg,
    rate: Reg,
    epoch: Reg,
    expected_khz: u32,
    timeout: Duration,
) -> Result<u64, RadioError> {
    let expected = u64::from(expected_khz);
    let deadline = std::time::Instant::now() + timeout;
    let mut last = 0u64;
    let mut rejections = 0u32;
    let mut last_report = std::time::Instant::now();
    while std::time::Instant::now() < deadline {
        if ready.read(bus) != 0 {
            let e0 = epoch.read(bus);
            let r0 = rate.read(bus);
            std::thread::sleep(Duration::from_millis(5));
            let e1 = epoch.read(bus);
            let r1 = rate.read(bus);
            if e0 == e1 && r0 == r1 && (expected == 0 || r1.abs_diff(expected) <= expected / 64) {
                log::info!(
                    "clock supervisor gate: released, rate {r1} kHz, epoch {e1} (rejections {rejections})"
                );
                return Ok(r1);
            }
            last = r1;
        }
        rejections = rejections.saturating_add(1);
        if last_report.elapsed() > Duration::from_secs(1) {
            let ready_now = ready.read(bus);
            let epoch_now = epoch.read(bus);
            log::info!(
                "clock supervisor gate: waiting (ready={ready_now} rate={last} kHz expected={expected_khz} kHz epoch={epoch_now} rejections={rejections})"
            );
            last_report = std::time::Instant::now();
        }
        std::thread::sleep(Duration::from_millis(1));
    }
    Err(RadioError::Unavailable(format!(
        "clock supervisor never became ready (last {last} kHz, expected {expected_khz} kHz)"
    )))
}

impl Ad9361 {
    /// Pulses RESETB, selects 2R2T on the fabric PHY, brings the part up
    /// through the driver, and leaves it in FDD.
    pub fn init(
        bus: Arc<dyn CsrBus>,
        regs: Ad9361Regs,
        params: &Ad9361Params,
    ) -> Result<Self, RadioError> {
        check_sample_rate(
            params.sample_rate_hz,
            SAMPLE_RATE_MIN_HZ,
            channel_count(params.two_channels),
        )?;
        if params.sample_rate_hz < HALFBAND_MIN_HZ {
            return Err(RadioError::Unavailable(format!(
                "start-up sample rate must be at least {HALFBAND_MIN_HZ} Hz, \
                 lower rates are set after start-up"
            )));
        }
        let phy_mode = if params.two_channels {
            PHY_CONTROL_2R2T
        } else {
            PHY_CONTROL_MODE_1R1T
        };
        regs.phy_control.write(&*bus, u64::from(phy_mode));
        platform::install(bus.clone(), regs.clone());
        if regs.sup_domain_ready.is_none() || regs.sup_force_hold.is_none() {
            log::warn!(
                "the bitstream exports no clock supervisor registers; the cold-boot \
                 DATA_CLK interlock is not active"
            );
        }
        // Hold the rfic domain through the chip init; the supervisor brings it
        // up once the clock is stable.
        platform::force_hold(true);
        platform::reset_pulse();
        let mut phy: *mut c_void = std::ptr::null_mut();
        // SAFETY: phy is a live local the shim fills only on success, and every
        // other argument is a scalar.
        let rc = unsafe {
            ffi::psks_ad9361_init(
                &mut phy,
                params.ref_clk_hz,
                params.tx_lo_hz,
                params.rx_lo_hz,
                params.sample_rate_hz,
                params.bandwidth_hz,
                params.tx_attenuation_mdb as i32,
                params.rx_gain_db,
                gc_mode_code(params.gain_control_mode),
                u8::from(params.two_channels),
                params.interface_flags,
                params.chip.dev_sel_code(),
            )
        };
        check("ad9361_init", rc)?;
        let mut radio = Self {
            chip: params.chip,
            tx_enabled: false,
            tx_calibrated: false,
            allow_uncalibrated_tx: params.allow_uncalibrated_tx,
            tx_analog_on_during_calibration: params.tx_analog_on_during_calibration,
            phy,
            antenna: [crate::radio::RX_ANTENNAS[0], crate::radio::TX_ANTENNAS[0]],
            two_channels: params.two_channels,
            two_channel_build: params.two_channels,
            ref_clk_hz: params.ref_clk_hz,
            interface_flags: params.interface_flags,
            unrestored: None,
            parked_rx_gain: [(params.gain_control_mode, f64::from(params.rx_gain_db));
                CHANNEL_COUNT],
            bus,
            regs,
            recalibrate_on_rate_change: false,
            rx_only_calibration: false,
            hold_prbs: false,
            last_sample_rate_request_hz: None,
            settled_radio_hz: 0,
            planned_radio_hz: 0,
            lo_failed: [false; 2],
            fabric_ratios: (BYPASS_RATIO, BYPASS_RATIO),
            fir_factor: 1,
            rx_fir_taps: [0; HARDWARE_FIR_TAPS],
            driver_ready: true,
            rate_failure: None,
        };
        // A previous daemon may have left the filter decimating.
        if let Some(filter) = &radio.regs.rate_filter {
            filter.configure(&*radio.bus, BYPASS_RATIO, BYPASS_RATIO)?;
        }
        // SAFETY: init above returned a live driver allocation owned by radio.
        check("set FDD", unsafe { ffi::psks_ad9361_set_fdd(phy) })?;
        // The driver comes up with the FIR bypassed.
        let request = (params.sample_rate_hz, params.sample_rate_hz);
        let plan = radio.plan_rates(request.0, request.1)?;
        radio.set_sample_rates_muted(request, plan)?;
        let rate = radio.read_sample_rate()?;
        log::info!(
            "{} up in {} FDD: sample_rate={rate} requested={} ensm_state={:#x}",
            radio.chip,
            if params.two_channels { "2R2T" } else { "1R1T" },
            params.sample_rate_hz,
            radio.ensm_state()
        );
        // The chip is configured, so let the supervisor bring the rfic domain
        // up. Diagnostic modes that skip calibration still get a running
        // domain and timebase; calibration waits for the supervisor itself.
        platform::force_hold(false);
        Ok(radio)
    }

    pub fn ensm_state(&self) -> u8 {
        // SAFETY: self owns the live driver allocation for its lifetime.
        unsafe { ffi::psks_ad9361_ensm_state(self.phy) }
    }

    /// Diagnostic: separates the FPGA's transmit path from the chip's. The
    /// fabric loopback routes the PRBS the TX PHY would send back into the
    /// PRBS checker without touching the RFIC, so a sync there proves the
    /// generator, serializer and checker work. The chip loopback then puts the
    /// same pattern through the LVDS pins and the part's internal TX-to-RX
    /// path.
    ///
    /// Use only with dummy loads on every TX port: the transmit chain is
    /// enabled and its analog side is left powered.
    pub fn probe_interface(&mut self) -> Result<(), RadioError> {
        self.require_driver()?;
        // The probes read logic in the rfic domain, so wait for the supervisor
        // to release it before looking at anything.
        self.wait_for_supervisor()?;
        use interface_calibration::InterfaceIo as _;
        let bus = self.bus.clone();
        let regs = self.regs.clone();
        let bus: &dyn CsrBus = &*bus;
        let saved_control = regs.phy_control.read(bus) as u32;
        // Load a distinctive constant first: if the PRBS arm were decoded as
        // the pattern arm, the PRBS loopback below would deliver this instead
        // of zeros, which separates a source-mux problem from a dead PRBS
        // generator.
        if let Some(pattern) = regs.tx_pattern {
            pattern.write(bus, (0x456u64 << 16) | 0x123);
        }
        regs.test.write(bus, TX_TEST_SOURCE_PRBS);
        let underrun_before = regs.tx_underrun.map(|reg| reg.read(bus));
        std::thread::sleep(PRBS_SETTLE_TIME);
        let underrun_after = regs.tx_underrun.map(|reg| reg.read(bus));
        log::warn!(
            "fabric TX source: test={:#x} underrun={underrun_before:?}->{underrun_after:?} \
             stream_source_still_selected={}",
            regs.test.read(bus),
            underrun_before != underrun_after
        );
        regs.phy_control
            .write(bus, u64::from(saved_control | PHY_CONTROL_LOOPBACK));
        std::thread::sleep(PRBS_SETTLE_TIME);
        let test_readback = regs.test.read(bus);
        let control_readback = regs.phy_control.read(bus);
        let synced = regs.prbs_rx.read(bus) & PRBS_SYNCED;
        let before = regs.rx_activity.read(bus) & RX_ACTIVITY_FRAME_EDGES_MASK;
        let samples_before = regs.cap_activity.map(|reg| reg.read(bus));
        std::thread::sleep(PRBS_SETTLE_TIME);
        let after = regs.rx_activity.read(bus) & RX_ACTIVITY_FRAME_EDGES_MASK;
        let samples_after = regs.cap_activity.map(|reg| reg.read(bus));
        log::warn!(
            "fabric TX->RX loopback: test={test_readback:#x} control={control_readback:#x} \
             prbs_synced={} frame_edges={before}->{after} advancing={} samples={samples_before:?}->{samples_after:?}",
            synced != 0,
            before != after
        );
        regs.phy_control.write(bus, u64::from(saved_control));
        regs.test.write(bus, TX_TEST_SOURCE_NORMAL);

        // A constant, nonzero pattern tells apart "the TX test source never
        // reaches the serializer" from "the PRBS coding does not match".
        if let Some(pattern) = regs.tx_pattern {
            pattern.write(bus, (0x456u64 << 16) | 0x123);
            regs.test.write(bus, TX_TEST_SOURCE_PATTERN);
            regs.phy_control
                .write(bus, u64::from(saved_control | PHY_CONTROL_LOOPBACK));
            std::thread::sleep(PRBS_SETTLE_TIME);
            let samples_before = regs.cap_activity.map(|reg| reg.read(bus));
            std::thread::sleep(PRBS_SETTLE_TIME);
            let samples_after = regs.cap_activity.map(|reg| reg.read(bus));
            log::warn!(
                "fabric pattern loopback: test={:#x} samples={samples_before:?}->{samples_after:?} advancing={}",
                regs.test.read(bus),
                samples_before != samples_after
            );
            regs.phy_control.write(bus, u64::from(saved_control));
            regs.test.write(bus, TX_TEST_SOURCE_NORMAL);
            pattern.write(bus, 0);
        }

        let regs = self.regs.clone();
        let mut io = InterfaceCalibrationIo {
            radio: self,
            bus,
            prbs_rx: regs.prbs_rx,
            tx_test: regs.test,
            rx_activity: regs.rx_activity,
            cap_activity: regs.cap_activity.ok_or_else(|| {
                RadioError::Unavailable("interface probing requires sample counters".into())
            })?,
            saved_power_down: None,
        };
        let probed = io.probe_tx_loopback();
        // Also after an error, so that the transmitter does not stay on.
        let cleanup = io.set_test_mode(interface_calibration::TestMode::Normal);
        probed.and(cleanup)
    }

    /// Diagnostic: switches the chip's RX PRBS generator on and leaves it on.
    pub fn hold_rx_prbs(&mut self) -> Result<(), RadioError> {
        self.require_driver()?;
        self.hold_prbs = true;
        self.bist_prbs_rx(true)
    }

    fn bist_prbs_rx(&self, on: bool) -> Result<(), RadioError> {
        // SAFETY: self owns the live driver allocation for its lifetime.
        check("bist_prbs_rx", unsafe {
            ffi::psks_ad9361_bist_prbs_rx(self.phy, u8::from(on))
        })
    }

    /// AD9361 internal TX-to-RX digital loopback. This drives the real RX data
    /// pins from the TX side, so a sync in loopback separates a non-delivering
    /// RX pin path from an unaligned interface.
    fn bist_loopback(&self, on: bool) -> Result<(), RadioError> {
        // SAFETY: self owns the live driver allocation for its lifetime.
        check("bist_loopback", unsafe {
            ffi::psks_ad9361_bist_loopback(self.phy, i32::from(on))
        })
    }

    /// Aligns RX and TX LVDS timing with PRBS at the current sample rate and
    /// keeps doing so after each rate change. Both transmitters sit at full
    /// attenuation throughout.
    pub fn calibrate_interface(&mut self) -> Result<(), RadioError> {
        self.last_sample_rate_request_hz = None;
        self.recalibrate_on_rate_change = true;
        self.rx_only_calibration = false;
        self.run_interface_calibration()
    }

    /// Aligns only the receive LVDS delay, for receive-only operation on a
    /// board whose TX loopback does not produce a usable PRBS eye.
    pub fn calibrate_rx_interface(&mut self) -> Result<(), RadioError> {
        self.last_sample_rate_request_hz = None;
        self.recalibrate_on_rate_change = true;
        self.rx_only_calibration = true;
        self.run_interface_calibration()
    }

    fn run_interface_calibration(&mut self) -> Result<(), RadioError> {
        self.wait_for_supervisor()?;
        if self.rx_only_calibration {
            with_tx_muted(self, Self::run_muted_rx_calibration)?;
        } else {
            with_tx_muted(self, Self::run_muted_interface_calibration)?;
        }
        if self.hold_prbs {
            self.bist_prbs_rx(true)?;
        }
        Ok(())
    }

    fn wait_for_supervisor(&mut self) -> Result<(), RadioError> {
        let (Some(ready), Some(rate), Some(epoch)) = (
            self.regs.sup_domain_ready,
            self.regs.sup_rate_khz,
            self.regs.sup_epoch,
        ) else {
            return Ok(());
        };
        platform::force_hold(false);
        let bus = self.bus.clone();
        let bus: &dyn CsrBus = &*bus;
        let channels = channel_count(self.two_channels) as u32;
        let expected_khz = self.settled_radio_hz.saturating_mul(2 * channels) / 1000;
        await_supervisor(bus, ready, rate, epoch, expected_khz, SUPERVISOR_TIMEOUT)?;
        Ok(())
    }

    fn run_muted_rx_calibration(&mut self) -> Result<(), RadioError> {
        let bus = self.bus.clone();
        let regs = self.regs.clone();
        let bus: &dyn CsrBus = &*bus;
        let regs = &regs;
        let result = interface_calibration::calibrate_rx(&mut InterfaceCalibrationIo {
            radio: self,
            bus,
            prbs_rx: regs.prbs_rx,
            tx_test: regs.test,
            rx_activity: regs.rx_activity,
            cap_activity: regs.cap_activity.ok_or_else(|| {
                RadioError::Unavailable("PRBS calibration requires nonzero sample counters".into())
            })?,
            saved_power_down: None,
        });
        let eye = result?;
        self.tx_calibrated = false;
        log::info!(
            "{} RX LVDS aligned: clock_taps={} data_taps={} eye_taps={}",
            self.chip,
            eye.delay.clock_taps,
            eye.delay.data_taps,
            eye.width_taps,
        );
        Ok(())
    }

    fn run_muted_interface_calibration(&mut self) -> Result<(), RadioError> {
        let bus = self.bus.clone();
        let regs = self.regs.clone();
        let bus: &dyn CsrBus = &*bus;
        let regs = &regs;
        let result = interface_calibration::calibrate(&mut InterfaceCalibrationIo {
            radio: self,
            bus,
            prbs_rx: regs.prbs_rx,
            tx_test: regs.test,
            rx_activity: regs.rx_activity,
            cap_activity: regs.cap_activity.ok_or_else(|| {
                RadioError::Unavailable("PRBS calibration requires nonzero sample counters".into())
            })?,
            saved_power_down: None,
        });
        let calibration = result?;
        self.tx_calibrated = calibration.tx.is_some();
        match calibration.tx {
            Some(tx) => log::info!(
                "{} LVDS aligned: rx_clock_taps={} rx_data_taps={} rx_eye_taps={} \
                 tx_clock_taps={} tx_data_taps={} tx_eye_taps={}",
                self.chip,
                calibration.rx.delay.clock_taps,
                calibration.rx.delay.data_taps,
                calibration.rx.width_taps,
                tx.delay.clock_taps,
                tx.delay.data_taps,
                tx.width_taps,
            ),
            None => log::warn!(
                "{} RX LVDS aligned: clock_taps={} data_taps={} eye_taps={}; \
                 TX LVDS found no eye, transmit streams are refused",
                self.chip,
                calibration.rx.delay.clock_taps,
                calibration.rx.delay.data_taps,
                calibration.rx.width_taps,
            ),
        }
        Ok(())
    }

    fn set_tx_attenuation_mdb(&mut self, channel: u8, mdb: u32) -> Result<(), RadioError> {
        // SAFETY: self owns the live driver allocation for its lifetime.
        check("set_tx_attenuation", unsafe {
            ffi::psks_ad9361_set_tx_atten(self.phy, channel, mdb)
        })
    }

    fn tx_attenuation_mdb(&self, channel: u8) -> Result<u32, RadioError> {
        let mut mdb = 0u32;
        // SAFETY: self owns the live driver allocation and mdb is a live local.
        check("get_tx_attenuation", unsafe {
            ffi::psks_ad9361_get_tx_atten(self.phy, channel, &mut mdb)
        })?;
        Ok(mdb)
    }

    /// The manual gain range of the gain table selected for the current LO.
    fn rx_gain_range(&self) -> Result<(i32, i32), RadioError> {
        let (mut min_db, mut max_db) = (0i32, 0i32);
        // SAFETY: self owns the live driver allocation and both out parameters
        // are live locals.
        check("rx_gain_range", unsafe {
            ffi::psks_ad9361_rx_gain_range(self.phy, &mut min_db, &mut max_db)
        })?;
        Ok((min_db, max_db))
    }

    /// A new factor takes effect on the next sample-rate call.
    fn load_fir(
        &mut self,
        direction: Direction,
        factor: u32,
        radio_hz: u32,
    ) -> Result<(), RadioError> {
        let bandwidth = self.read_bandwidth(direction)?;
        let coef = baseband_fir::design(factor, radio_hz, bandwidth);
        let (passband, stopband) = baseband_fir::band_edges(factor, radio_hz, bandwidth);
        // SAFETY: self owns the live driver allocation, and the shim copies the
        // coefficients before returning.
        check("load_fir", unsafe {
            ffi::psks_ad9361_load_fir(
                self.phy,
                u8::from(direction == Direction::Rx),
                factor,
                coef.as_ptr(),
                baseband_fir::TAPS as u8,
            )
        })?;
        if direction == Direction::Rx {
            self.rx_fir_taps = coef;
        }
        log::info!(
            "{} {} FIR x{factor} at {radio_hz} Hz for {bandwidth} Hz bandwidth: \
             passband to {:.0} Hz, stopband from {:.0} Hz",
            self.chip,
            direction.as_str(),
            passband * f64::from(radio_hz),
            stopband * f64::from(radio_hz)
        );
        Ok(())
    }

    fn verify_fir(&self, factor: u32) -> Result<(), RadioError> {
        let (mut rx, mut tx) = (0u32, 0u32);
        // SAFETY: self owns the live driver allocation and both out parameters are live locals.
        check("read FIR enable", unsafe {
            ffi::psks_ad9361_fir_factors(self.phy, &mut rx, &mut tx)
        })?;
        if rx != factor || tx != factor {
            return Err(RadioError::Unavailable(format!(
                "{} FIR settled at RX x{rx} and TX x{tx}, expected x{factor}",
                self.chip
            )));
        }
        log::info!(
            "{} FIR at x{factor} decimation and interpolation",
            self.chip
        );
        Ok(())
    }
}

struct InterfaceCalibrationIo<'a> {
    radio: &'a Ad9361,
    bus: &'a dyn CsrBus,
    prbs_rx: Reg,
    tx_test: Reg,
    rx_activity: Reg,
    cap_activity: Reg,
    saved_power_down: Option<u16>,
}

impl interface_calibration::InterfaceIo for InterfaceCalibrationIo<'_> {
    fn delay(
        &mut self,
        direction: interface_calibration::Direction,
    ) -> Result<interface_calibration::Delay, RadioError> {
        let tx = u8::from(direction == interface_calibration::Direction::Tx);
        // SAFETY: radio owns the live driver allocation throughout this borrow.
        let value = unsafe { ffi::psks_ad9361_get_interface_delay(self.radio.phy, tx) };
        check("get_interface_delay", value)?;
        Ok(interface_calibration::Delay {
            clock_taps: (value as u8) >> INTERFACE_DELAY_CLOCK_SHIFT,
            data_taps: (value as u8) & INTERFACE_DELAY_DATA_MASK,
        })
    }

    fn set_delay(
        &mut self,
        direction: interface_calibration::Direction,
        delay: interface_calibration::Delay,
    ) -> Result<(), RadioError> {
        let tx = u8::from(direction == interface_calibration::Direction::Tx);
        // SAFETY: radio owns the live driver allocation and the sweep bounds both delays.
        check("set_interface_delay", unsafe {
            ffi::psks_ad9361_set_interface_delay(
                self.radio.phy,
                tx,
                delay.clock_taps,
                delay.data_taps,
            )
        })
    }

    fn set_test_mode(&mut self, mode: interface_calibration::TestMode) -> Result<(), RadioError> {
        use interface_calibration::TestMode;
        self.tx_test.write(self.bus, TX_TEST_SOURCE_NORMAL);
        platform::set_tx_enabled(false);
        if let Some(saved) = self.saved_power_down.take() {
            // SAFETY: the driver is live and saved came from this calibration.
            check("restore_tx_analog", unsafe {
                ffi::psks_ad9361_restore_tx_analog(self.radio.phy, saved)
            })?;
        }
        let bist_off = self.radio.bist_prbs_rx(false);
        let loopback_off = self.radio.bist_loopback(false);
        bist_off?;
        loopback_off?;
        match mode {
            TestMode::Normal => Ok(()),
            TestMode::RxPrbs => self.radio.bist_prbs_rx(true),
            TestMode::TxLoopback => {
                self.radio.bist_loopback(true)?;
                if !self.radio.tx_analog_on_during_calibration {
                    let mut saved = 0;
                    // SAFETY: the driver and output value remain live throughout the call.
                    check("tx_analog_off", unsafe {
                        ffi::psks_ad9361_tx_analog_off(self.radio.phy, &mut saved)
                    })?;
                    self.saved_power_down = Some(saved);
                }
                platform::set_tx_enabled(true);
                self.tx_test.write(self.bus, TX_TEST_SOURCE_PRBS);
                Ok(())
            }
        }
    }

    fn prbs_locked(&mut self) -> bool {
        std::thread::sleep(PRBS_SETTLE_TIME);
        let nonzero_before = self.cap_activity.read(self.bus);
        let mut previous = self.rx_activity.read(self.bus) & RX_ACTIVITY_FRAME_EDGES_MASK;
        for _ in 0..PRBS_LOCK_OBSERVATIONS {
            std::thread::sleep(PRBS_POLL_INTERVAL);
            let current = self.rx_activity.read(self.bus) & RX_ACTIVITY_FRAME_EDGES_MASK;
            let frames_advance = current != previous;
            if self.prbs_rx.read(self.bus) & PRBS_SYNCED == 0 || !frames_advance {
                return false;
            }
            previous = current;
        }
        nonzero_samples_advance(nonzero_before, self.cap_activity.read(self.bus))
    }
}

impl InterfaceCalibrationIo<'_> {
    /// Logs what comes back through the chip loopback at a few transmit delays.
    /// Leaves the loopback on.
    fn probe_tx_loopback(&mut self) -> Result<(), RadioError> {
        use interface_calibration::InterfaceIo as _;
        self.set_test_mode(interface_calibration::TestMode::TxLoopback)?;
        for &(clock_taps, data_taps) in &[(0u8, 0u8), (0, 9), (7, 9), (7, 10), (15, 15)] {
            self.set_delay(
                interface_calibration::Direction::Tx,
                interface_calibration::Delay {
                    clock_taps,
                    data_taps,
                },
            )?;
            let (prbs, frames, samples) = self.observe();
            log::warn!(
                "chip TX->RX loopback clock_taps={clock_taps} data_taps={data_taps}: \
                 prbs_rx={prbs:#x} frame_advance={frames} sample_advance={samples}"
            );
        }
        Ok(())
    }

    /// One diagnostic reading of everything the checker and the pin counters
    /// report, with the reasons kept apart.
    fn observe(&mut self) -> (u64, bool, bool) {
        std::thread::sleep(PRBS_SETTLE_TIME);
        let prbs = self.prbs_rx.read(self.bus);
        let nonzero_before = self.cap_activity.read(self.bus);
        let mut previous = self.rx_activity.read(self.bus) & RX_ACTIVITY_FRAME_EDGES_MASK;
        let mut frames = false;
        for _ in 0..PRBS_LOCK_OBSERVATIONS {
            std::thread::sleep(PRBS_POLL_INTERVAL);
            let current = self.rx_activity.read(self.bus) & RX_ACTIVITY_FRAME_EDGES_MASK;
            frames |= current != previous;
            previous = current;
        }
        let samples = nonzero_samples_advance(nonzero_before, self.cap_activity.read(self.bus));
        (prbs, frames, samples)
    }
}

impl Ad9361 {
    fn retune(&mut self, direction: Direction, hz: u64) -> Result<u64, RadioError> {
        let index = direction_index(direction);
        if std::mem::replace(&mut self.lo_failed[index], true) {
            // SAFETY: self owns the live driver allocation for its lifetime.
            unsafe {
                ffi::psks_ad9361_forget_lo(self.phy, u8::from(direction == Direction::Tx));
            }
        }
        match direction {
            // SAFETY: self owns the live driver allocation for its lifetime.
            Direction::Rx => check("set_rx_lo_freq", unsafe {
                ffi::psks_ad9361_set_rx_lo(self.phy, hz)
            })?,
            Direction::Tx => {
                // SAFETY: self owns the live driver allocation for its lifetime.
                check("set_tx_lo_freq", unsafe {
                    ffi::psks_ad9361_set_tx_lo(self.phy, hz)
                })?;
            }
        }
        self.await_lo_lock(direction, hz)?;
        self.lo_failed[index] = false;
        self.frequency(direction)
    }

    /// Fails if the synthesizer has not locked. The driver has waited seconds
    /// for it by now, but does not report it. The transmit calibration comes
    /// after that, so the lock gets a moment to come back.
    fn await_lo_lock(&self, direction: Direction, hz: u64) -> Result<(), RadioError> {
        let deadline = std::time::Instant::now() + LO_LOCK_TIMEOUT;
        loop {
            // SAFETY: self owns the live driver allocation for its lifetime.
            let locked = unsafe {
                match direction {
                    Direction::Rx => ffi::psks_ad9361_rx_lo_locked(self.phy),
                    Direction::Tx => ffi::psks_ad9361_tx_lo_locked(self.phy),
                }
            };
            check("read VCO lock", locked)?;
            if locked == 1 {
                return Ok(());
            }
            if std::time::Instant::now() >= deadline {
                return Err(RadioError::Unavailable(format!(
                    "the {} synthesizer did not lock at {hz} Hz: set the frequency again",
                    direction.as_str()
                )));
            }
            std::thread::sleep(LO_LOCK_POLL_INTERVAL);
        }
    }

    fn read_hardware(&self) -> Result<HardwareState, RadioError> {
        let (mut rfdc, mut bbdc, mut quad) = (0u8, 0u8, 0u8);
        // SAFETY: self owns the live driver allocation and the out parameters
        // are live locals.
        check("get_rx_tracking", unsafe {
            ffi::psks_ad9361_get_rx_tracking(self.phy, &mut rfdc, &mut bbdc, &mut quad)
        })?;
        let mut tx_auto = 0u8;
        // SAFETY: self owns the live driver allocation and tx_auto is a live local.
        check("get_tx_auto_cal", unsafe {
            ffi::psks_ad9361_get_tx_auto_cal(self.phy, &mut tx_auto)
        })?;
        let mut rate_gov = 0u32;
        // SAFETY: self owns the live driver allocation and rate_gov is a live local.
        check("get_rate_gov", unsafe {
            ffi::psks_ad9361_get_rate_gov(self.phy, &mut rate_gov)
        })?;
        let (mut rx_factor, mut tx_factor) = (0u32, 0u32);
        // SAFETY: self owns the live driver allocation and both out parameters
        // are live locals.
        check("read FIR enable", unsafe {
            ffi::psks_ad9361_fir_factors(self.phy, &mut rx_factor, &mut tx_factor)
        })?;
        Ok(HardwareState {
            rfdc_tracking: rfdc != 0,
            bbdc_tracking: bbdc != 0,
            quadrature_tracking: quad != 0,
            tx_auto_cal: tx_auto != 0,
            rate_governor: if rate_gov == 0 {
                RateGovernor::Highest
            } else {
                RateGovernor::Nominal
            },
            fir_factor: rx_factor,
            fir_taps: self.rx_fir_taps,
        })
    }

    /// Applies the writable fields of `state`. The rate planner owns the FIR
    /// factor and taps.
    fn write_hardware(&mut self, state: &HardwareState) -> Result<(), RadioError> {
        // Only touch the fields that differ: a tracking toggle should not
        // rewrite the TX auto-cal or governor registers while a stream runs.
        let current = self.read_hardware()?;
        if state.rfdc_tracking != current.rfdc_tracking
            || state.bbdc_tracking != current.bbdc_tracking
            || state.quadrature_tracking != current.quadrature_tracking
        {
            // SAFETY: self owns the live driver allocation for its lifetime.
            check("set_rx_tracking", unsafe {
                ffi::psks_ad9361_set_rx_tracking(
                    self.phy,
                    u8::from(state.rfdc_tracking),
                    u8::from(state.bbdc_tracking),
                    u8::from(state.quadrature_tracking),
                )
            })?;
        }
        if state.tx_auto_cal != current.tx_auto_cal {
            // SAFETY: self owns the live driver allocation for its lifetime.
            check("set_tx_auto_cal", unsafe {
                ffi::psks_ad9361_set_tx_auto_cal(self.phy, u8::from(state.tx_auto_cal))
            })?;
        }
        if state.rate_governor != current.rate_governor {
            let rate_gov = match state.rate_governor {
                RateGovernor::Highest => 0,
                RateGovernor::Nominal => 1,
            };
            // SAFETY: self owns the live driver allocation for its lifetime.
            check("set_rate_gov", unsafe {
                ffi::psks_ad9361_set_rate_gov(self.phy, rate_gov)
            })?;
            // The driver uses it when a rate is set. So the next request has to
            // go to the part even if it is for the same rates.
            self.last_sample_rate_request_hz = None;
        }
        Ok(())
    }

    fn read_frequency(&self, direction: Direction) -> Result<u64, RadioError> {
        let mut hz = 0u64;
        // SAFETY: self owns the live driver allocation and hz is a live local.
        let rc = unsafe {
            match direction {
                Direction::Rx => ffi::psks_ad9361_get_rx_lo(self.phy, &mut hz),
                Direction::Tx => ffi::psks_ad9361_get_tx_lo(self.phy, &mut hz),
            }
        };
        check("get_lo_freq", rc)?;
        Ok(hz)
    }

    /// Largest fabric ratio available: the rate filter needs 2R2T.
    fn fabric_ratio_max(&self) -> u32 {
        match &self.regs.rate_filter {
            Some(filter) if self.two_channel_build => filter.ratio_max(),
            _ => BYPASS_RATIO,
        }
    }

    /// Whether `channel`'s receive gain is held aside, because 1R1T has it off
    /// or the part has yet to get it back.
    fn rx_parked(&self, direction: Direction, channel: usize) -> bool {
        direction == Direction::Rx
            && (channel >= channel_count(self.two_channels) || self.unrestored.is_some())
    }

    /// 2R2T up to its ceiling on a two-channel bitstream, 1R1T otherwise.
    fn mode_for_rate(&self, hz: u32) -> bool {
        self.two_channel_build && hz <= max_sample_rate(CHANNEL_COUNT)
    }

    /// Reads what a change of the channel mode puts back to its start-up value.
    fn mode_settings(&self) -> Result<ModeSettings, RadioError> {
        // Channels off in the current mode read back from where they are parked.
        // An automatic gain is not put back, so it does not matter if it cannot
        // be read.
        let mut rx_gain = self.parked_rx_gain;
        for (channel, slot) in rx_gain.iter_mut().enumerate() {
            slot.0 = self.gain_mode(Direction::Rx, channel)?;
            match self.gain(Direction::Rx, channel) {
                Ok(db) => slot.1 = db,
                Err(error) if slot.0 == GainControlMode::Manual => return Err(error),
                Err(_) => {}
            }
        }
        // After a change that stopped half-way the part has start-up values.
        let (tx_bandwidth, hardware) = match &self.unrestored {
            Some(settings) => (settings.tx_bandwidth, settings.hardware),
            None => (self.read_bandwidth(Direction::Tx)?, self.read_hardware()?),
        };
        // An LO can read back outside the range of the part: a little from the
        // rounding of the synthesizer, and by far after a retune that failed.
        // The part would not start up with that.
        let (min_hz, max_hz) = self.frequency_range();
        let lo = |direction| Ok(self.read_frequency(direction)?.clamp(min_hz, max_hz));
        Ok(ModeSettings {
            rx_lo: lo(Direction::Rx)?,
            tx_lo: lo(Direction::Tx)?,
            rx_bandwidth: self.read_bandwidth(Direction::Rx)?,
            tx_bandwidth,
            rx_gain,
            hardware,
        })
    }

    /// Puts back what the last change of the channel mode left at its start-up
    /// value. If this fails, the next sample-rate change does it.
    fn restore_mode_settings(&mut self) -> Result<(), RadioError> {
        let Some(settings) = self.unrestored else {
            return Ok(());
        };
        self.write_hardware(&settings.hardware)?;
        self.set_bandwidth_muted(Direction::Tx, settings.tx_bandwidth)?;
        // From here on, gains go to the part again.
        self.unrestored = None;
        let gains = self.parked_rx_gain;
        let restored = restore_rx_gain(self, gains);
        if restored.is_err() {
            self.unrestored = Some(settings);
        }
        restored
    }

    /// Puts the part back to work if an earlier change left it in ALERT, which
    /// happens when the write that ends ALERT is lost. The next change would
    /// keep it there.
    fn leave_alert(&mut self) -> Result<(), RadioError> {
        if self.ensm_state() == ENSM_STATE_FDD {
            return Ok(());
        }
        // SAFETY: self owns the live driver allocation for its lifetime.
        check("set FDD", unsafe { ffi::psks_ad9361_set_fdd(self.phy) })
    }

    /// Brings the part up again in the other channel mode, as at start-up. The
    /// caller puts `settings` back and sets the sample rate.
    ///
    /// The driver's own mode switch keeps state it cached in the previous
    /// mode and leaves the data port idle in 1R1T.
    fn switch_channel_mode_muted(
        &mut self,
        two_channels: bool,
        settings: ModeSettings,
    ) -> Result<(), RadioError> {
        let phy_control = self.regs.phy_control.read(&*self.bus) as u32;
        let phy_control = if two_channels {
            phy_control & !PHY_CONTROL_MODE_1R1T
        } else {
            phy_control | PHY_CONTROL_MODE_1R1T
        };
        self.regs
            .phy_control
            .write(&*self.bus, u64::from(phy_control));
        self.last_sample_rate_request_hz = None;
        // Hold the rfic domain in reset through the chip re-init, and release
        // it on every path out of this function.
        let _hold = SupervisorHold::assert();
        let mut phy: *mut c_void = std::ptr::null_mut();
        let mut start_up = || {
            platform::reset_pulse();
            // SAFETY: phy is a live local the shim fills only on success, and
            // every other argument is a scalar.
            unsafe {
                ffi::psks_ad9361_init(
                    &mut phy,
                    self.ref_clk_hz,
                    settings.tx_lo,
                    settings.rx_lo,
                    DEFAULT_SAMPLE_RATE_HZ,
                    settings.rx_bandwidth,
                    TX_ATTENUATION_MAX_MDB as i32,
                    DEFAULT_RX_GAIN_DB,
                    gc_mode_code(DEFAULT_GAIN_CONTROL_MODE),
                    u8::from(two_channels),
                    self.interface_flags,
                    self.chip.dev_sel_code(),
                )
            }
        };
        let mut rc = start_up();
        if rc < 0 {
            log::warn!(
                "{} re-init failed with driver code {rc}, trying once more",
                self.chip
            );
            rc = start_up();
        }
        if rc < 0 {
            // The part was reset and the new init did not complete, so the old
            // handle describes a chip state that no longer exists. Free it and
            // leave the radio unavailable instead of driving the reset part
            // through stale driver state; only a daemon restart can recover.
            // SAFETY: self owns the old live driver allocation and it is not
            // used again.
            unsafe { ffi::psks_ad9361_free(self.phy) };
            self.phy = std::ptr::null_mut();
            self.driver_ready = false;
            self.tx_calibrated = false;
            self.two_channels = two_channels;
            log::error!(
                "{} re-init in {} mode failed with driver code {rc}; restart the daemon to recover",
                self.chip,
                if two_channels { "2R2T" } else { "1R1T" }
            );
            return Err(RadioError::Driver {
                op: "ad9361_init",
                code: rc,
            });
        }
        // SAFETY: the previous allocation is replaced here and never used again.
        unsafe { ffi::psks_ad9361_free(self.phy) };
        self.phy = phy;
        self.two_channels = two_channels;
        self.fir_factor = 1;
        self.parked_rx_gain = settings.rx_gain;
        self.unrestored = Some(settings);
        // SAFETY: self owns the live driver allocation for its lifetime.
        check("set FDD", unsafe { ffi::psks_ad9361_set_fdd(self.phy) })?;
        log::info!(
            "{} switched to {} FDD",
            self.chip,
            if two_channels { "2R2T" } else { "1R1T" }
        );
        Ok(())
    }

    fn plan_rates(&self, rx_hz: u32, tx_hz: u32) -> Result<RatePlan, RadioError> {
        let (min_hz, max_hz) = (self.min_sample_rate(), self.max_sample_rate());
        for hz in [rx_hz, tx_hz] {
            if !(min_hz..=max_hz).contains(&hz) {
                return Err(RadioError::SampleRateRange { hz, min_hz, max_hz });
            }
        }
        let plan = plan_rates(
            rx_hz,
            tx_hz,
            self.fabric_ratio_max(),
            max_sample_rate(CHANNEL_COUNT),
        )?;
        check_sample_rate(
            plan.radio_hz,
            SAMPLE_RATE_MIN_HZ,
            channel_count(self.mode_for_rate(plan.radio_hz)),
        )?;
        Ok(plan)
    }

    fn filter_delay(&self, direction: Direction, ratio: u32) -> u32 {
        match &self.regs.rate_filter {
            Some(filter) => filter.delay_ticks(direction, ratio),
            None => 0,
        }
    }

    /// The rates to report for the radio rate that the driver reads back. It
    /// truncates, and a host that converts ticks at 2399999 Hz drifts by a
    /// sample a second against one that counts at the 2.4 MHz it asked for.
    fn rates_at(&self, read_back_hz: u32, ratios: (u32, u32)) -> SampleRates {
        let radio_hz = if read_back_hz.abs_diff(self.planned_radio_hz) <= 1 {
            self.planned_radio_hz
        } else {
            read_back_hz
        };
        SampleRates {
            rx_hz: stream_rate(radio_hz, ratios.0),
            tx_hz: stream_rate(radio_hz, ratios.1),
            tick_rate_hz: radio_hz,
            rx_delay_ticks: self.filter_delay(Direction::Rx, ratios.0)
                + fir_delay_ticks(Direction::Rx, radio_hz),
            tx_delay_ticks: self.filter_delay(Direction::Tx, ratios.1)
                + fir_delay_ticks(Direction::Tx, radio_hz),
        }
    }

    fn set_sample_rates_muted(
        &mut self,
        request: (u32, u32),
        plan: RatePlan,
    ) -> Result<SampleRates, RadioError> {
        let ratios = (plan.rx_ratio, plan.tx_ratio);
        if self.rate_failure.is_none()
            && self.last_sample_rate_request_hz == Some(request)
            && self.fabric_ratios == ratios
            && self.read_sample_rate()? == self.settled_radio_hz
            && self.read_tx_sample_rate()? == self.settled_radio_hz
        {
            log::debug!(
                "{} sample rates remain {request:?} Hz, retaining calibrated interface",
                self.chip
            );
            return Ok(self.rates_at(self.settled_radio_hz, ratios));
        }
        let two_channels = self.mode_for_rate(plan.radio_hz);
        let switch = if two_channels != self.two_channels {
            Some(self.mode_settings()?)
        } else {
            None
        };
        self.last_sample_rate_request_hz = None;
        self.rate_failure = None;
        match self.apply_sample_rates(request, plan, switch) {
            Ok(rates) => Ok(rates),
            Err(error) => {
                // The change may have stopped with only some of the new rate,
                // FIR and filter in place. Flag the interface invalid so
                // rate-dependent calls fail cleanly instead of using a mix,
                // and clear the cached request so the next rate request redoes
                // everything, calibration included.
                log::error!(
                    "{} sample-rate change to {request:?} Hz failed: {error}",
                    self.chip
                );
                self.rate_failure = Some(error.to_string());
                self.tx_calibrated = false;
                self.last_sample_rate_request_hz = None;
                Err(error)
            }
        }
    }

    /// Loads the new rate, FIR and rate filter and records what the part
    /// settled on, then recalibrates the LVDS interface for the new rate. With
    /// `switch`, the settings to keep, it changes the channel mode first.
    ///
    /// The rate-dependent state is committed before calibration so the
    /// supervisor gate expects the new DATA_CLK rate and the state is
    /// consistent; a failure is reported by [`Self::set_sample_rates_muted`],
    /// which marks the interface invalid.
    fn apply_sample_rates(
        &mut self,
        request: (u32, u32),
        plan: RatePlan,
        switch: Option<ModeSettings>,
    ) -> Result<SampleRates, RadioError> {
        let ratios = (plan.rx_ratio, plan.tx_ratio);
        let radio_hz = plan.radio_hz;
        if let Some(settings) = switch {
            self.switch_channel_mode_muted(!self.two_channels, settings)?;
        }
        // The rate governor has to be in place before the rate is set.
        self.restore_mode_settings()?;
        let factor = fir_factor(radio_hz);
        self.load_fir(Direction::Rx, factor, radio_hz)?;
        self.load_fir(Direction::Tx, factor, radio_hz)?;
        // SAFETY: self owns the live driver allocation for its lifetime.
        check("set_rx_sampling_freq", unsafe {
            ffi::psks_ad9361_set_rx_rate(self.phy, radio_hz)
        })?;
        // SAFETY: self owns the live driver allocation for its lifetime.
        check("set_tx_sampling_freq", unsafe {
            ffi::psks_ad9361_set_tx_rate(self.phy, radio_hz)
        })?;
        self.verify_fir(factor)?;
        self.fir_factor = factor;
        if let Some(filter) = &self.regs.rate_filter {
            filter.configure(&*self.bus, ratios.0, ratios.1)?;
            self.fabric_ratios = ratios;
            if ratios != (BYPASS_RATIO, BYPASS_RATIO) {
                log::info!(
                    "fabric rate filter at rx x{} tx x{}, {} at {radio_hz} Hz",
                    ratios.0,
                    ratios.1,
                    self.chip
                );
            }
        }
        let radio_rate = self.read_sample_rate()?;
        let tx_hz = self.read_tx_sample_rate()?;
        // The supervisor gate, the timebase and read-backs all describe the
        // rate the part settled on, so record it before calibration runs.
        self.settled_radio_hz = radio_rate;
        self.planned_radio_hz = radio_hz;
        // The timebase counts one radio sample period for both directions, so a
        // part that rounded them apart would drift transmit against receive.
        if tx_hz != radio_rate {
            log::warn!(
                "{} settled on rx {radio_rate} Hz but tx {tx_hz} Hz for a requested {radio_hz} Hz",
                self.chip
            );
        } else {
            self.last_sample_rate_request_hz = Some(request);
        }
        if self.recalibrate_on_rate_change {
            self.run_interface_calibration()?;
        } else if self.hold_prbs {
            // A change of the channel mode restarts the part.
            self.bist_prbs_rx(true)?;
        }
        Ok(self.rates_at(radio_rate, ratios))
    }

    /// Fails while a failed sample-rate change has left the rate-dependent
    /// state unknown; the next rate request redoes the whole change.
    fn check_rate_valid(&self) -> Result<(), RadioError> {
        match &self.rate_failure {
            None => Ok(()),
            Some(reason) => Err(rate_failure_error(reason)),
        }
    }

    /// Fails while there is no live driver handle to call through.
    fn require_driver(&self) -> Result<(), RadioError> {
        if self.driver_ready && !self.phy.is_null() {
            Ok(())
        } else {
            Err(RadioError::Unavailable(
                "the radio re-initialisation failed; restart the daemon to recover".to_string(),
            ))
        }
    }

    fn read_tx_sample_rate(&self) -> Result<u32, RadioError> {
        let mut hz = 0u32;
        // SAFETY: self owns the live driver allocation and hz is a live local.
        check("get_tx_sampling_freq", unsafe {
            ffi::psks_ad9361_get_tx_rate(self.phy, &mut hz)
        })?;
        Ok(hz)
    }

    fn read_sample_rate(&self) -> Result<u32, RadioError> {
        let mut hz = 0u32;
        // SAFETY: self owns the live driver allocation and hz is a live local.
        check("get_rx_sampling_freq", unsafe {
            ffi::psks_ad9361_get_rx_rate(self.phy, &mut hz)
        })?;
        Ok(hz)
    }

    fn set_bandwidth_muted(&mut self, direction: Direction, hz: u32) -> Result<u32, RadioError> {
        // SAFETY: self owns the live driver allocation for its lifetime.
        let rc = unsafe {
            match direction {
                Direction::Rx => ffi::psks_ad9361_set_rx_bw(self.phy, hz),
                Direction::Tx => ffi::psks_ad9361_set_tx_bw(self.phy, hz),
            }
        };
        check("set_rf_bandwidth", rc)?;
        if self.fir_factor > 1 {
            self.load_fir(direction, self.fir_factor, self.read_sample_rate()?)?;
        }
        self.bandwidth(direction)
    }

    fn read_bandwidth(&self, direction: Direction) -> Result<u32, RadioError> {
        let mut hz = 0u32;
        // SAFETY: self owns the live driver allocation and hz is a live local.
        let rc = unsafe {
            match direction {
                Direction::Rx => ffi::psks_ad9361_get_rx_bw(self.phy, &mut hz),
                Direction::Tx => ffi::psks_ad9361_get_tx_bw(self.phy, &mut hz),
            }
        };
        check("get_rf_bandwidth", rc)?;
        Ok(hz)
    }
}

impl Radio for Ad9361 {
    fn chip(&self) -> Chip {
        self.chip
    }

    fn tx_calibrated(&self) -> bool {
        self.driver_ready && self.tx_calibrated
    }

    fn tx_available(&self) -> bool {
        self.driver_ready && (self.tx_calibrated || self.allow_uncalibrated_tx)
    }

    fn interface_ready(&self) -> Result<(), RadioError> {
        self.require_driver()?;
        self.check_rate_valid()
    }

    fn set_tx_enabled(&mut self, enabled: bool) -> Result<(), RadioError> {
        if self.tx_enabled == enabled {
            return Ok(());
        }
        if enabled {
            self.require_driver()?;
        }
        if !enabled {
            std::thread::sleep(TX_CHAIN_FLUSH);
        }
        platform::set_tx_enabled(enabled);
        self.tx_enabled = enabled;
        if enabled {
            std::thread::sleep(TX_CHAIN_SETTLE);
        }
        Ok(())
    }

    fn tx_enabled(&self) -> bool {
        self.tx_enabled
    }

    fn set_frequency(&mut self, direction: Direction, hz: u64) -> Result<u64, RadioError> {
        self.require_driver()?;
        check_frequency(hz, self.chip)?;
        match direction {
            // Moving the receive LO leaves the transmitter as it is.
            Direction::Rx => self.retune(direction, hz),
            // Moving the transmit LO reruns the transmit calibration.
            Direction::Tx => with_tx_muted(self, |radio| {
                radio.leave_alert()?;
                radio.retune(direction, hz)
            }),
        }
    }

    fn frequency(&self, direction: Direction) -> Result<u64, RadioError> {
        self.require_driver()?;
        self.read_frequency(direction)
    }

    fn set_sample_rates(&mut self, rx_hz: u32, tx_hz: u32) -> Result<SampleRates, RadioError> {
        self.require_driver()?;
        let plan = self.plan_rates(rx_hz, tx_hz)?;
        with_tx_muted(self, |radio| {
            radio.leave_alert()?;
            radio.set_sample_rates_muted((rx_hz, tx_hz), plan)
        })
    }

    fn active_channels(&self) -> usize {
        channel_count(self.two_channels)
    }

    fn min_sample_rate(&self) -> u32 {
        SAMPLE_RATE_MIN_HZ.div_ceil(self.fabric_ratio_max())
    }

    fn sample_rates(&self) -> Result<SampleRates, RadioError> {
        self.require_driver()?;
        self.check_rate_valid()?;
        Ok(self.rates_at(self.read_sample_rate()?, self.fabric_ratios))
    }

    fn sample_clock(&self) -> Option<SampleClock> {
        let read = |reg: Option<Reg>| reg.map(|reg| reg.read(&*self.bus) as u32);
        Some(SampleClock {
            rate_khz: read(self.regs.sup_rate_khz)?,
            resets: read(self.regs.sup_epoch)?,
            wild_windows: read(self.regs.sup_wild_released)?,
        })
    }

    fn set_bandwidth(&mut self, direction: Direction, hz: u32) -> Result<u32, RadioError> {
        self.require_driver()?;
        self.check_rate_valid()?;
        check_bandwidth(hz, self.chip)?;
        with_tx_muted(self, |radio| {
            radio.leave_alert()?;
            radio.set_bandwidth_muted(direction, hz)
        })
    }

    fn bandwidth(&self, direction: Direction) -> Result<u32, RadioError> {
        self.require_driver()?;
        self.read_bandwidth(direction)
    }

    fn set_gain(
        &mut self,
        direction: Direction,
        channel: usize,
        db: f64,
    ) -> Result<f64, RadioError> {
        self.require_driver()?;
        let channel = check_channel(channel)?;
        if self.rx_parked(direction, channel as usize) {
            // A parked channel in AGC keeps its mode; a gain request must not
            // silently turn it back to manual.
            if self.parked_rx_gain[channel as usize].0 != GainControlMode::Manual {
                return Ok(self.parked_rx_gain[channel as usize].1);
            }
            let (min_db, max_db) = self.rx_gain_range()?;
            // By way of i32, as below, which makes 0 of a NaN.
            let whole_db = db.clamp(f64::from(min_db), f64::from(max_db)).round() as i32;
            let whole_db = f64::from(whole_db);
            self.parked_rx_gain[channel as usize] = (GainControlMode::Manual, whole_db);
            return Ok(whole_db);
        }
        match direction {
            Direction::Rx => {
                // Automatic gain control owns the gain while it runs. A stray
                // set_gain (some clients re-apply the global gain slider on many
                // settings changes) must not silently switch the channel back
                // to manual; the host selects manual explicitly with
                // SetGainMode.
                if self.gain_mode(direction, channel as usize)? != GainControlMode::Manual {
                    return self.gain(direction, channel as usize);
                }
                // The gain table is chosen by LO band, and its top gain differs
                // between bands. Clamp to the table in use so a request at the
                // advertised maximum never reaches the driver as EINVAL.
                let (min_db, max_db) = self.rx_gain_range()?;
                let whole_db = db.clamp(f64::from(min_db), f64::from(max_db)).round() as i32;
                // SAFETY: self owns the live driver allocation for its lifetime.
                check("set_rx_rf_gain", unsafe {
                    ffi::psks_ad9361_set_rx_gain(self.phy, channel, whole_db)
                })?;
            }
            Direction::Tx => {
                let mdb = tx_gain_attenuation_mdb(db)?;
                self.set_tx_attenuation_mdb(channel, mdb)?;
            }
        }
        self.gain(direction, channel as usize)
    }

    fn gain(&self, direction: Direction, channel: usize) -> Result<f64, RadioError> {
        self.require_driver()?;
        let channel = check_channel(channel)?;
        if self.rx_parked(direction, channel as usize) {
            return Ok(self.parked_rx_gain[channel as usize].1);
        }
        match direction {
            Direction::Rx => {
                let mut db = 0i32;
                // SAFETY: self owns the live driver allocation and db is a live local.
                check("get_rx_rf_gain", unsafe {
                    ffi::psks_ad9361_get_rx_gain(self.phy, channel, &mut db)
                })?;
                Ok(f64::from(db))
            }
            Direction::Tx => Ok(tx_gain_db_from_attenuation(
                self.tx_attenuation_mdb(channel)?,
            )),
        }
    }

    fn set_gain_mode(
        &mut self,
        direction: Direction,
        channel: usize,
        mode: GainControlMode,
    ) -> Result<GainControlMode, RadioError> {
        self.require_driver()?;
        let channel = check_channel(channel)?;
        check_gain_control(direction)?;
        if self.rx_parked(direction, channel as usize) {
            self.parked_rx_gain[channel as usize].0 = mode;
            return Ok(mode);
        }
        // SAFETY: self owns the live driver allocation for its lifetime.
        let set = check("set_rx_gain_control_mode", unsafe {
            ffi::psks_ad9361_set_gain_control_mode(self.phy, channel, gc_mode_code(mode))
        });
        // The driver does not report if the radio stays paused.
        set.and(self.leave_alert())?;
        self.gain_mode(direction, channel as usize)
    }

    fn gain_mode(
        &self,
        direction: Direction,
        channel: usize,
    ) -> Result<GainControlMode, RadioError> {
        self.require_driver()?;
        let channel = check_channel(channel)?;
        if direction == Direction::Tx {
            return Ok(GainControlMode::Manual);
        }
        if self.rx_parked(direction, channel as usize) {
            return Ok(self.parked_rx_gain[channel as usize].0);
        }
        let mut code = 0u8;
        // SAFETY: self owns the live driver allocation and code is a live local.
        check("get_rx_gain_control_mode", unsafe {
            ffi::psks_ad9361_get_gain_control_mode(self.phy, channel, &mut code)
        })?;
        gc_mode_from_code(code)
    }

    fn set_antenna(
        &mut self,
        direction: Direction,
        channel: usize,
        name: &str,
    ) -> Result<&'static str, RadioError> {
        self.require_driver()?;
        check_channel(channel)?;
        let resolved = resolve_antenna(direction, name)?;
        // SAFETY: self owns the live driver allocation for its lifetime.
        let rc = unsafe {
            match direction {
                Direction::Rx => ffi::psks_ad9361_set_rx_port(self.phy, RX_PORT_A_BALANCED),
                Direction::Tx => ffi::psks_ad9361_set_tx_port(self.phy, TX_PORT_A),
            }
        };
        check("set_rf_port", rc)?;
        self.antenna[direction_index(direction)] = resolved;
        Ok(resolved)
    }

    fn antenna(&self, direction: Direction, channel: usize) -> Result<&'static str, RadioError> {
        self.require_driver()?;
        check_channel(channel)?;
        Ok(self.antenna[direction_index(direction)])
    }

    fn sensors(&mut self) -> Result<Sensors, RadioError> {
        self.require_driver()?;
        let mut millidegrees = 0i32;
        // SAFETY: self owns the live driver allocation and the out parameter is a live local.
        check("get_temperature", unsafe {
            ffi::psks_ad9361_get_temperature(self.phy, &mut millidegrees)
        })?;
        let mut rssi_dbfs = [0.0; CHANNEL_COUNT];
        for (channel, slot) in rssi_dbfs.iter_mut().enumerate() {
            let (mut symbol, mut multiplier) = (0i32, 0i32);
            // SAFETY: self owns the live driver allocation and both out parameters are live locals.
            check("get_rx_rssi", unsafe {
                ffi::psks_ad9361_get_rx_rssi(self.phy, channel as u8, &mut symbol, &mut multiplier)
            })?;
            *slot = if multiplier == 0 {
                0.0
            } else {
                f64::from(symbol) / f64::from(multiplier)
            };
        }
        // SAFETY: self owns the live driver allocation for its lifetime.
        let rx_lock = unsafe { ffi::psks_ad9361_rx_lo_locked(self.phy) };
        check("read RX VCO lock", rx_lock)?;
        // SAFETY: self owns the live driver allocation for its lifetime.
        let tx_lock = unsafe { ffi::psks_ad9361_tx_lo_locked(self.phy) };
        check("read TX VCO lock", tx_lock)?;
        let mut tx_rssi_db = [0.0; CHANNEL_COUNT];
        for (channel, slot) in tx_rssi_db.iter_mut().enumerate() {
            let mut rssi = 0u32;
            // The transmit chain may be muted; a failed read is not a sensor
            // failure, it just leaves the level at zero.
            // SAFETY: self owns the live driver allocation and rssi is a live local.
            let code = unsafe { ffi::psks_ad9361_get_tx_rssi(self.phy, channel as u8, &mut rssi) };
            if code >= 0 {
                *slot = f64::from(rssi) / 1000.0;
            }
        }
        Ok(Sensors {
            temperature_c: f64::from(millidegrees) / MILLIDEGREES_PER_DEGREE,
            rssi_dbfs,
            rx_lo_locked: rx_lock == 1,
            tx_lo_locked: tx_lock == 1,
            tx_rssi_db,
        })
    }

    fn hardware(&mut self) -> Result<HardwareState, RadioError> {
        self.require_driver()?;
        self.check_rate_valid()?;
        self.read_hardware()
    }

    fn set_hardware(&mut self, state: &HardwareState) -> Result<HardwareState, RadioError> {
        self.require_driver()?;
        self.check_rate_valid()?;
        self.write_hardware(state)?;
        self.hardware()
    }

    fn set_loopback(&mut self, on: bool) -> Result<(), RadioError> {
        self.require_driver()?;
        self.bist_loopback(on)
    }

    fn describe(&self) -> String {
        if !self.driver_ready {
            return format!(
                "{} via the no-OS driver: unavailable after a failed re-initialisation",
                self.chip
            );
        }
        format!(
            "{} via the no-OS driver, {} FDD, ENSM state {:#x}",
            self.chip,
            if self.two_channels { "2R2T" } else { "1R1T" },
            self.ensm_state()
        )
    }
}

/// Puts each receive channel's gain mode and manual gain back after a re-init,
/// which leaves every channel in the start-up mode. The mode goes first, because
/// a gain is ignored while automatic gain control runs.
fn restore_rx_gain(
    radio: &mut dyn Radio,
    gains: [(GainControlMode, f64); CHANNEL_COUNT],
) -> Result<(), RadioError> {
    for (channel, (mode, db)) in gains.into_iter().enumerate() {
        radio.set_gain_mode(Direction::Rx, channel, mode)?;
        if mode == GainControlMode::Manual {
            radio.set_gain(Direction::Rx, channel, db)?;
        }
    }
    Ok(())
}

/// The driver truncates the rate it reads back, so a radio rate of 777599 Hz
/// for a requested 777600 Hz is a 388800 Hz stream, not 388799 Hz.
fn stream_rate(radio_hz: u32, ratio: u32) -> u32 {
    (radio_hz + ratio / 2) / ratio
}

fn direction_index(direction: Direction) -> usize {
    match direction {
        Direction::Rx => 0,
        Direction::Tx => 1,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::csr::FakeBus;

    #[test]
    fn prbs_activity_requires_nonzero_samples_on_both_channels() {
        assert!(!nonzero_samples_advance(0, 0));
        assert!(!nonzero_samples_advance(0, 1));
        assert!(!nonzero_samples_advance(0, 1 << CAP_ACTIVITY_COUNTER_BITS));
        assert!(nonzero_samples_advance(
            0,
            1 | (1 << CAP_ACTIVITY_COUNTER_BITS)
        ));
        assert!(nonzero_samples_advance(u32::MAX as u64, 0));
    }

    #[test]
    fn gain_control_mode_codes_round_trip_through_the_no_os_enum() {
        for mode in [
            GainControlMode::Manual,
            GainControlMode::SlowAttack,
            GainControlMode::FastAttack,
        ] {
            assert_eq!(gc_mode_from_code(gc_mode_code(mode)).unwrap(), mode);
        }
        assert!(gc_mode_from_code(9).is_err());
    }

    #[test]
    fn a_reinitialised_part_gets_its_gain_modes_and_manual_gains_back() {
        for gains in [
            [
                (GainControlMode::Manual, 50.0),
                (GainControlMode::Manual, 12.0),
            ],
            [
                (GainControlMode::Manual, 50.0),
                (GainControlMode::FastAttack, 30.0),
            ],
        ] {
            // The fake starts as the part does: in automatic gain control,
            // which ignores a gain.
            let mut radio = crate::radio::FakeRadio::new();
            assert_ne!(
                radio.gain_mode(Direction::Rx, 0).unwrap(),
                GainControlMode::Manual
            );
            restore_rx_gain(&mut radio, gains).unwrap();
            for (channel, (mode, db)) in gains.into_iter().enumerate() {
                assert_eq!(radio.gain_mode(Direction::Rx, channel).unwrap(), mode);
                assert_eq!(radio.gain(Direction::Rx, channel).unwrap(), db);
            }
        }
    }

    #[test]
    fn the_stream_rate_rounds_the_truncated_radio_rate() {
        assert_eq!(stream_rate(777_599, 2), 388_800);
        assert_eq!(stream_rate(599_999, 6), 100_000);
        assert_eq!(stream_rate(520_864, 32), 16_277);
        assert_eq!(stream_rate(2_500_000, 1), 2_500_000);
    }

    #[test]
    fn the_default_rate_is_inside_the_advertised_range() {
        let min_hz = SAMPLE_RATE_MIN_HZ;
        assert!(check_sample_rate(DEFAULT_SAMPLE_RATE_HZ, min_hz, CHANNEL_COUNT).is_ok());
        assert!(check_sample_rate(min_hz, min_hz, CHANNEL_COUNT).is_ok());
    }

    fn supervisor_fake(
        ready_value: u32,
        rate_khz: u32,
        epoch_value: u32,
    ) -> (FakeBus, Reg, Reg, Reg) {
        let map = crate::testing::fixture_csr_map();
        let regs = Ad9361Regs::resolve(&map).expect("fixture resolves");
        let ready = regs.sup_domain_ready.expect("domain_ready register");
        let rate = regs.sup_rate_khz.expect("rate register");
        let epoch = regs.sup_epoch.expect("epoch register");
        let bus = FakeBus::new();
        bus.set(ready.addr, ready_value);
        bus.set(rate.addr, rate_khz);
        bus.set(epoch.addr, epoch_value);
        (bus, ready, rate, epoch)
    }

    #[test]
    fn supervisor_gate_accepts_a_stable_rate_within_tolerance() {
        let (bus, ready, rate, epoch) = supervisor_fake(1, 61_440, 7);
        let released =
            await_supervisor(&bus, ready, rate, epoch, 61_440, Duration::from_millis(100))
                .expect("a ready domain at the expected rate releases the gate");
        assert_eq!(released, 61_440);
    }

    #[test]
    fn supervisor_gate_rejects_a_rate_outside_the_expected_band() {
        let (bus, ready, rate, epoch) = supervisor_fake(1, 50_000, 7);
        let error = await_supervisor(&bus, ready, rate, epoch, 61_440, Duration::from_millis(30))
            .expect_err("a rate outside 1/64 of the expected rate must not release the gate");
        assert!(
            matches!(error, RadioError::Unavailable(ref message)
                if message.contains("never became ready")),
            "{error}"
        );
    }

    #[test]
    fn supervisor_gate_waits_while_the_domain_is_not_ready() {
        let (bus, ready, rate, epoch) = supervisor_fake(0, 61_440, 7);
        let error = await_supervisor(&bus, ready, rate, epoch, 61_440, Duration::from_millis(30))
            .expect_err("a domain still in reset must not release the gate");
        assert!(
            matches!(error, RadioError::Unavailable(ref message)
                if message.contains("never became ready")),
            "{error}"
        );
    }

    /// A radio left by a failed channel-mode re-init: no driver handle.
    fn unavailable_radio() -> Ad9361 {
        let map = crate::testing::fixture_csr_map();
        let regs = Ad9361Regs::resolve(&map).expect("fixture resolves");
        Ad9361 {
            chip: Chip::Ad9361,
            tx_enabled: false,
            tx_calibrated: true,
            allow_uncalibrated_tx: true,
            tx_analog_on_during_calibration: false,
            phy: std::ptr::null_mut(),
            antenna: [crate::radio::RX_ANTENNAS[0], crate::radio::TX_ANTENNAS[0]],
            two_channels: true,
            two_channel_build: true,
            ref_clk_hz: DEFAULT_REF_CLK_HZ,
            interface_flags: 0,
            parked_rx_gain: [(GainControlMode::SlowAttack, 30.0); CHANNEL_COUNT],
            unrestored: None,
            bus: Arc::new(FakeBus::new()),
            regs,
            recalibrate_on_rate_change: false,
            rx_only_calibration: false,
            hold_prbs: false,
            last_sample_rate_request_hz: None,
            settled_radio_hz: 0,
            planned_radio_hz: 0,
            lo_failed: [false; 2],
            fabric_ratios: (BYPASS_RATIO, BYPASS_RATIO),
            fir_factor: 1,
            rx_fir_taps: [0; HARDWARE_FIR_TAPS],
            driver_ready: false,
            rate_failure: None,
        }
    }

    #[test]
    fn the_sample_clock_is_what_the_supervisor_measured() {
        let mut radio = unavailable_radio();
        let bus = Arc::new(FakeBus::new());
        radio.bus = bus.clone();
        let regs = radio.regs.clone();
        for (reg, value) in [
            (regs.sup_rate_khz, 61_440),
            (regs.sup_epoch, 3),
            (regs.sup_wild_released, 2),
        ] {
            bus.set(reg.expect("supervisor register").addr, value);
        }
        let clock = SampleClock {
            rate_khz: 61_440,
            resets: 3,
            wild_windows: 2,
        };
        assert_eq!(radio.sample_clock(), Some(clock));

        radio.regs.sup_epoch = None;
        assert_eq!(radio.sample_clock(), None, "a bitstream without it");
    }

    #[test]
    fn an_unavailable_driver_handle_is_never_dereferenced() {
        let mut radio = unavailable_radio();
        assert!(!radio.tx_calibrated());
        assert!(!radio.tx_available());
        assert!(radio.interface_ready().is_err());
        assert!(radio.frequency(Direction::Rx).is_err());
        assert!(radio.set_frequency(Direction::Rx, 915_000_000).is_err());
        assert!(radio.sample_rates().is_err());
        assert!(radio.set_sample_rates(1_000_000, 1_000_000).is_err());
        assert!(radio.bandwidth(Direction::Rx).is_err());
        assert!(radio.set_bandwidth(Direction::Rx, 5_000_000).is_err());
        assert!(radio.gain(Direction::Rx, 0).is_err());
        assert!(radio.set_gain(Direction::Rx, 0, 30.0).is_err());
        assert!(radio.gain_mode(Direction::Rx, 0).is_err());
        assert!(
            radio
                .set_gain_mode(Direction::Rx, 0, GainControlMode::Manual)
                .is_err()
        );
        assert!(radio.antenna(Direction::Rx, 0).is_err());
        assert!(radio.set_antenna(Direction::Rx, 0, "A_BALANCED").is_err());
        assert!(radio.sensors().is_err());
        assert!(radio.hardware().is_err());
        let state = HardwareState {
            rfdc_tracking: false,
            bbdc_tracking: false,
            quadrature_tracking: false,
            tx_auto_cal: false,
            rate_governor: RateGovernor::Highest,
            fir_factor: 1,
            fir_taps: [0; HARDWARE_FIR_TAPS],
        };
        assert!(radio.set_hardware(&state).is_err());
        assert!(radio.set_loopback(true).is_err());
        assert!(radio.set_tx_enabled(true).is_err());
        assert!(radio.describe().contains("unavailable"));
        // Turning the transmitter off stays allowed, so shutdown paths are safe.
        assert!(radio.set_tx_enabled(false).is_ok());
    }
}
