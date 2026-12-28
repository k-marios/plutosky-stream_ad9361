//! Hardware time: the PL's 64-bit counter of sample periods.
//!
//! The counter runs in the RFIC clock domain, so the daemon reads it through a
//! latch: pulse `latch`, then read the two halves of the frozen value. The
//! pulse crosses into the RFIC domain and the captured value crosses back
//! through synchronizers, so a read taken in the same bus transaction would see
//! the previous latch; [`Timebase::now`] waits for both crossings first.
//! Writing it is the mirror image, and an armed load lets the counter jump at a
//! future count without the daemon being scheduled at that moment.

use std::time::Duration;

use parking_lot::Mutex;

use crate::csr::{CsrBus, CsrMap, MapError, Reg};

pub const REG_TIMEBASE_CTRL: &str = "timebase_ctrl";
pub const REG_TIMEBASE_NOW_HI: &str = "timebase_now_hi";
pub const REG_TIMEBASE_NOW_LO: &str = "timebase_now_lo";
pub const REG_TIMEBASE_LOAD_HI: &str = "timebase_load_hi";
pub const REG_TIMEBASE_LOAD_LO: &str = "timebase_load_lo";
pub const REG_TIMEBASE_ARM_HI: &str = "timebase_arm_hi";
pub const REG_TIMEBASE_ARM_LO: &str = "timebase_arm_lo";

const REQUIRED_REGISTERS: &[&str] = &[
    REG_TIMEBASE_CTRL,
    REG_TIMEBASE_NOW_HI,
    REG_TIMEBASE_NOW_LO,
    REG_TIMEBASE_LOAD_HI,
    REG_TIMEBASE_LOAD_LO,
    REG_TIMEBASE_ARM_HI,
    REG_TIMEBASE_ARM_LO,
];

/// `timebase_ctrl` bits. Each is a pulse: writing a one starts the action and
/// the gateware clears it.
pub const CTRL_LATCH: u64 = 1 << 0;
pub const CTRL_LOAD: u64 = 1 << 1;
pub const CTRL_ARM_LOAD: u64 = 1 << 2;

/// Long enough for a load or latch pulse to reach the RFIC clock domain and for
/// the captured counter to come back through the bus synchronizer. The RFIC clock
/// is at least the radio rate, well above this even at the slowest stream rate.
const LATCH_SETTLE: Duration = Duration::from_micros(100);

const NANOS_PER_SECOND: u128 = 1_000_000_000;

/// Serializes latch pulses. The capture registers are shared by every reader:
/// two overlapping latches can read the high half of one capture and the low
/// half of the next, a value off by 2^32 ticks. The lock
/// is only held for the pulse, the settle and the two reads, and no other lock
/// is taken while it is held, so it cannot invert the daemon's lock order.
static LATCH: Mutex<()> = Mutex::new(());

/// The timebase CSRs, resolved by name.
#[derive(Clone, Copy, Debug)]
pub struct Timebase {
    pub ctrl: Reg,
    pub now_hi: Reg,
    pub now_lo: Reg,
    pub load_hi: Reg,
    pub load_lo: Reg,
    pub arm_hi: Reg,
    pub arm_lo: Reg,
}

impl Timebase {
    pub fn resolve(map: &CsrMap) -> Result<Self, MapError> {
        map.require_registers(REQUIRED_REGISTERS)?;
        let reg = |name| map.reg(name, 1);
        Ok(Self {
            ctrl: reg(REG_TIMEBASE_CTRL)?,
            now_hi: reg(REG_TIMEBASE_NOW_HI)?,
            now_lo: reg(REG_TIMEBASE_NOW_LO)?,
            load_hi: reg(REG_TIMEBASE_LOAD_HI)?,
            load_lo: reg(REG_TIMEBASE_LOAD_LO)?,
            arm_hi: reg(REG_TIMEBASE_ARM_HI)?,
            arm_lo: reg(REG_TIMEBASE_ARM_LO)?,
        })
    }

    /// Latches the counter and reads the frozen value.
    ///
    /// Concurrent callers take turns: an overlapping latch would replace the
    /// captured value between the two reads.
    pub fn now(&self, bus: &dyn CsrBus) -> u64 {
        let _latch = LATCH.lock();
        self.ctrl.write(bus, CTRL_LATCH);
        std::thread::sleep(LATCH_SETTLE);
        let hi = self.now_hi.read(bus);
        let lo = self.now_lo.read(bus);
        (hi << 32) | (lo & u64::from(u32::MAX))
    }

    /// Sets the counter and waits until it counts from the new value. The load
    /// and the latch cross on their own, so a read right after the load could
    /// still capture the old count.
    pub fn set_now(&self, bus: &dyn CsrBus, ticks: u64) {
        self.write_load(bus, ticks);
        self.ctrl.write(bus, CTRL_LOAD);
        std::thread::sleep(LATCH_SETTLE);
    }

    /// Sets the counter to `value` the moment it reaches `at_ticks`.
    pub fn arm_load(&self, bus: &dyn CsrBus, at_ticks: u64, value: u64) {
        self.write_load(bus, value);
        self.arm_hi.write(bus, at_ticks >> 32);
        self.arm_lo.write(bus, at_ticks & u64::from(u32::MAX));
        self.ctrl.write(bus, CTRL_ARM_LOAD);
    }

    fn write_load(&self, bus: &dyn CsrBus, ticks: u64) {
        self.load_hi.write(bus, ticks >> 32);
        self.load_lo.write(bus, ticks & u64::from(u32::MAX));
    }
}

/// Sample periods as nanoseconds at `sample_rate_hz`, the same conversion
/// `SoapySDR::ticksToTimeNs` makes on the host.
pub fn ticks_to_nanos(ticks: u64, sample_rate_hz: u32) -> u64 {
    if sample_rate_hz == 0 {
        return 0;
    }
    let nanos = u128::from(ticks) * NANOS_PER_SECOND / u128::from(sample_rate_hz);
    nanos.min(u128::from(u64::MAX)) as u64
}

/// Nanoseconds as sample periods at `sample_rate_hz`, rounded to nearest so a
/// round trip through [`ticks_to_nanos`] returns the original count.
pub fn nanos_to_ticks(nanos: u64, sample_rate_hz: u32) -> u64 {
    if sample_rate_hz == 0 {
        return 0;
    }
    let rate = u128::from(sample_rate_hz);
    let ticks = (u128::from(nanos) * rate + NANOS_PER_SECOND / 2) / NANOS_PER_SECOND;
    ticks.min(u128::from(u64::MAX)) as u64
}

/// How long `ticks` sample periods take at `sample_rate_hz`, for deciding how
/// long to wait before a scheduled start.
pub fn ticks_to_duration(ticks: u64, sample_rate_hz: u32) -> Duration {
    Duration::from_nanos(ticks_to_nanos(ticks, sample_rate_hz))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::csr::FakeBus;
    use crate::testing::fixture_csr_map;

    fn timebase() -> (Timebase, FakeBus) {
        let map = fixture_csr_map();
        (Timebase::resolve(&map).unwrap(), FakeBus::new())
    }

    #[test]
    fn reading_the_counter_latches_it_first() {
        let (timebase, bus) = timebase();
        bus.set(timebase.now_hi.addr, 0x0000_0002);
        bus.set(timebase.now_lo.addr, 0xdead_beef);
        assert_eq!(timebase.now(&bus), 0x0000_0002_dead_beef);
        assert_eq!(bus.writes_to(timebase.ctrl.addr), vec![CTRL_LATCH as u32]);
    }

    #[test]
    fn setting_the_counter_writes_both_halves_before_the_load_pulse() {
        let (timebase, bus) = timebase();
        timebase.set_now(&bus, 0x0000_0003_0000_0007);
        assert_eq!(
            bus.take_writes(),
            vec![
                (timebase.load_hi.addr, 3),
                (timebase.load_lo.addr, 7),
                (timebase.ctrl.addr, CTRL_LOAD as u32),
            ]
        );
    }

    #[test]
    fn a_read_after_a_load_waits_for_the_new_count() {
        /// Remembers when each pulse was started.
        struct PulseTimes(u64, Mutex<Vec<(u32, std::time::Instant)>>);
        impl CsrBus for PulseTimes {
            fn read32(&self, _: u64) -> u32 {
                0
            }
            fn write32(&self, addr: u64, value: u32) {
                if addr == self.0 {
                    self.1.lock().push((value, std::time::Instant::now()));
                }
            }
        }
        let (timebase, _) = timebase();
        let bus = PulseTimes(timebase.ctrl.addr, Mutex::new(Vec::new()));
        timebase.set_now(&bus, 7);
        timebase.now(&bus);
        let pulses = bus.1.into_inner();
        assert_eq!(pulses[0].0, CTRL_LOAD as u32);
        assert_eq!(pulses[1].0, CTRL_LATCH as u32);
        assert!(pulses[1].1 - pulses[0].1 >= LATCH_SETTLE);
    }

    #[test]
    fn an_armed_load_carries_both_the_trigger_and_the_value() {
        let (timebase, bus) = timebase();
        timebase.arm_load(&bus, 0x0000_0001_0000_0000, 0);
        assert_eq!(
            bus.take_writes(),
            vec![
                (timebase.load_hi.addr, 0),
                (timebase.load_lo.addr, 0),
                (timebase.arm_hi.addr, 1),
                (timebase.arm_lo.addr, 0),
                (timebase.ctrl.addr, CTRL_ARM_LOAD as u32),
            ]
        );
    }

    #[test]
    fn tick_and_nanosecond_conversions_round_trip_at_every_supported_rate() {
        for rate in [520_833, 1_000_000, 30_720_000, 61_440_000] {
            for ticks in [0u64, 1, 12_345, 61_440_000, 1 << 40] {
                let nanos = ticks_to_nanos(ticks, rate);
                assert_eq!(
                    nanos_to_ticks(nanos, rate),
                    ticks,
                    "rate {rate} ticks {ticks} became {nanos} ns"
                );
            }
        }
    }

    #[test]
    fn one_second_of_ticks_is_one_second_of_nanoseconds() {
        assert_eq!(ticks_to_nanos(61_440_000, 61_440_000), 1_000_000_000);
        assert_eq!(nanos_to_ticks(1_000_000_000, 30_720_000), 30_720_000);
        assert_eq!(
            ticks_to_duration(15_360_000, 30_720_000),
            Duration::from_millis(500)
        );
    }

    #[test]
    fn conversions_report_zero_rather_than_dividing_by_a_zero_rate() {
        assert_eq!(ticks_to_nanos(1_000, 0), 0);
        assert_eq!(nanos_to_ticks(1_000, 0), 0);
    }

    /// Models the shared latch: each pulse captures the next counter value,
    /// and both halves are read from whichever capture was latched last. Two
    /// pulses in flight at once are counted and can mix halves of two values.
    struct LatchBus {
        ctrl: u64,
        now_hi: u64,
        now_lo: u64,
        state: parking_lot::Mutex<LatchState>,
    }

    struct LatchState {
        captured: u64,
        captures: usize,
        open_latches: usize,
        overlaps: usize,
    }

    impl LatchBus {
        fn new(timebase: &Timebase) -> Self {
            Self {
                ctrl: timebase.ctrl.addr,
                now_hi: timebase.now_hi.addr,
                now_lo: timebase.now_lo.addr,
                state: parking_lot::Mutex::new(LatchState {
                    captured: 0,
                    captures: 0,
                    open_latches: 0,
                    overlaps: 0,
                }),
            }
        }

        /// Consecutive captures whose high and low halves are each unique, so
        /// a value mixing halves of two captures is in no capture's value.
        fn snapshot(index: usize) -> u64 {
            if index == 0 {
                0x0000_0001_ffff_fffe
            } else {
                ((index as u64 + 1) << 32) | ((index as u64 - 1) << 1)
            }
        }

        fn overlaps(&self) -> usize {
            self.state.lock().overlaps
        }

        fn captures(&self) -> Vec<u64> {
            let state = self.state.lock();
            (0..state.captures).map(Self::snapshot).collect()
        }
    }

    impl CsrBus for LatchBus {
        fn read32(&self, addr: u64) -> u32 {
            let mut state = self.state.lock();
            if addr == self.now_hi {
                (state.captured >> 32) as u32
            } else if addr == self.now_lo {
                state.open_latches = state.open_latches.saturating_sub(1);
                state.captured as u32
            } else {
                0
            }
        }

        fn write32(&self, addr: u64, value: u32) {
            if addr != self.ctrl || value as u64 & CTRL_LATCH == 0 {
                return;
            }
            let mut state = self.state.lock();
            if state.open_latches > 0 {
                state.overlaps += 1;
            }
            state.open_latches += 1;
            let index = state.captures;
            state.captures += 1;
            state.captured = Self::snapshot(index);
        }
    }

    #[test]
    fn concurrent_latches_do_not_tear_a_read() {
        const THREADS: usize = 8;
        const READS: usize = 10;
        let (timebase, _) = timebase();
        let bus = LatchBus::new(&timebase);
        let barrier = std::sync::Barrier::new(THREADS);
        let reads: Vec<u64> = std::thread::scope(|scope| {
            let handles: Vec<_> = (0..THREADS)
                .map(|_| {
                    let bus = &bus;
                    let barrier = &barrier;
                    scope.spawn(move || {
                        barrier.wait();
                        (0..READS).map(|_| timebase.now(bus)).collect::<Vec<_>>()
                    })
                })
                .collect();
            handles
                .into_iter()
                .flat_map(|handle| handle.join().unwrap())
                .collect()
        });
        assert_eq!(bus.overlaps(), 0, "two latch pulses were in flight at once");
        let captures = bus.captures();
        for value in reads {
            assert!(
                captures.contains(&value),
                "read {value:#x} mixes halves of different captures"
            );
        }
    }
}
