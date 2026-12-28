//! A small model of the gateware behind a [`FakeBus`], so `--fake` runs the
//! whole daemon on a host with no board.
//!
//! It answers the identity registers, runs the timebase off the host clock at
//! the rate the fake radio is set to, advances each enabled packetizer's
//! `produced` counter at the rate its packets would come out, and echoes
//! submitted slots back through the depacketizer's consumed FIFO. It models
//! timing, not samples: nothing writes a frame into the slot pool.

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Instant;

use parking_lot::Mutex;

use crate::csr::{CsrMap, FakeBus, MapError, Reg, SOC_MAGIC};
use crate::radio::SampleRates;
use crate::stream::regs::{CTRL_CHANNEL_MASK_SHIFT, CTRL_ENABLE, MAX_STREAMS};
use crate::time::{self, Timebase};

/// CSR layout version the model reports.
const FAKE_SOC_VERSION: u32 = 3;

/// The sample clock between the fake radio, which sets its rates, and the
/// model, whose timebase counts it.
#[derive(Clone)]
pub struct FakeClock(Arc<Mutex<ClockState>>);

struct ClockState {
    tick_rate_hz: u32,
    rx_hz: u32,
    /// The count at `since`.
    count: u64,
    since: Instant,
    resets: u32,
}

impl ClockState {
    fn now(&self) -> u64 {
        let elapsed = self.since.elapsed().as_nanos() as u64;
        self.count
            .wrapping_add(time::nanos_to_ticks(elapsed, self.tick_rate_hz))
    }

    fn load(&mut self, ticks: u64) {
        self.count = ticks;
        self.since = Instant::now();
    }
}

impl FakeClock {
    pub fn new(rates: &SampleRates) -> Self {
        Self(Arc::new(Mutex::new(ClockState {
            tick_rate_hz: rates.tick_rate_hz,
            rx_hz: rates.rx_hz,
            count: 0,
            since: Instant::now(),
            resets: 0,
        })))
    }

    /// Changes the rates. The count goes on from where it is.
    pub fn set_rates(&self, rates: &SampleRates) {
        let mut state = self.0.lock();
        let now = state.now();
        state.load(now);
        state.tick_rate_hz = rates.tick_rate_hz;
        state.rx_hz = rates.rx_hz;
    }

    /// Loses the clock for a moment, after which the count starts again from 0.
    pub fn drop_out(&self) {
        let mut state = self.0.lock();
        state.load(0);
        state.resets += 1;
    }

    /// How often the clock dropped out.
    pub fn resets(&self) -> u32 {
        self.0.lock().resets
    }
}

struct Packetizer {
    ctrl: Reg,
    produced: Reg,
    samples_per_packet: Reg,
    /// When the core was enabled, or `None` while it is stopped.
    running_since: Option<Instant>,
    /// Channels of the current run.
    channels: u32,
    /// Packets produced before the current run started.
    produced_base: u64,
}

struct Depacketizer {
    submit: Reg,
    consumed: Reg,
    consumed_count: Reg,
    /// Slots handed over and not yet reported consumed.
    in_flight: Vec<u16>,
}

struct Model {
    clock: FakeClock,
    timebase: Timebase,
    packetizers: Vec<Packetizer>,
    depacketizers: Vec<Depacketizer>,
}

/// Installs the model's hooks on `bus`.
pub fn install(bus: &FakeBus, map: &CsrMap, clock: FakeClock) -> Result<(), MapError> {
    let timebase = Timebase::resolve(map)?;
    // Model only the instances this register map exports, the same way the
    // stream manager counts them.
    let mut packetizers = Vec::with_capacity(MAX_STREAMS);
    let mut depacketizers = Vec::with_capacity(MAX_STREAMS);
    for index in 0..MAX_STREAMS {
        let Ok(ctrl) = map.reg(&format!("rxpkt{index}_ctrl"), 1) else {
            break;
        };
        packetizers.push(Packetizer {
            ctrl,
            produced: map.reg(&format!("rxpkt{index}_produced"), 1)?,
            samples_per_packet: map.reg(&format!("rxpkt{index}_samples_per_packet"), 1)?,
            running_since: None,
            channels: 0,
            produced_base: 0,
        });
        depacketizers.push(Depacketizer {
            submit: map.reg(&format!("txpkt{index}_submit"), 1)?,
            consumed: map.reg(&format!("txpkt{index}_consumed"), 1)?,
            consumed_count: map.reg(&format!("txpkt{index}_consumed_count"), 1)?,
            in_flight: Vec::new(),
        });
    }

    bus.set(map.reg(crate::csr::REG_SOC_MAGIC, 1)?.addr, SOC_MAGIC);
    bus.set(
        map.reg(crate::csr::REG_SOC_VERSION, 1)?.addr,
        FAKE_SOC_VERSION,
    );
    for packetizer in &packetizers {
        bus.set(packetizer.produced.addr, 0);
    }

    let model = Arc::new(Mutex::new(Model {
        clock,
        timebase,
        packetizers,
        depacketizers,
    }));

    bus.set_write_hook(Box::new({
        let model = model.clone();
        move |addr, value, mem| on_write(&mut model.lock(), addr, value, mem)
    }));
    bus.set_read_hook(Box::new({
        let model = model.clone();
        move |addr, mem| on_read(&mut model.lock(), addr, mem)
    }));
    Ok(())
}

fn on_write(model: &mut Model, addr: u64, value: u32, mem: &mut HashMap<u64, u32>) {
    if addr == model.timebase.ctrl.addr {
        let bits = u64::from(value);
        if bits & time::CTRL_LOAD != 0 {
            let loaded = wide(mem, model.timebase.load_hi, model.timebase.load_lo);
            model.clock.0.lock().load(loaded);
        }
        if bits & time::CTRL_LATCH != 0 {
            let now = model.clock.0.lock().now();
            mem.insert(model.timebase.now_hi.addr, (now >> 32) as u32);
            mem.insert(model.timebase.now_lo.addr, now as u32);
        }
        return;
    }
    for index in 0..model.packetizers.len() {
        if addr == model.packetizers[index].ctrl.addr {
            let enabled = value & CTRL_ENABLE != 0;
            let running = model.packetizers[index].running_since.is_some();
            if enabled && !running {
                let packetizer = &mut model.packetizers[index];
                packetizer.running_since = Some(Instant::now());
                packetizer.channels = (value >> CTRL_CHANNEL_MASK_SHIFT).count_ones();
            } else if !enabled && running {
                let produced = produced_now(model, index, mem);
                let packetizer = &mut model.packetizers[index];
                packetizer.produced_base = produced;
                packetizer.running_since = None;
            }
            return;
        }
        if addr == model.depacketizers[index].submit.addr {
            model.depacketizers[index].in_flight.push(value as u16);
            return;
        }
    }
}

fn on_read(model: &mut Model, addr: u64, mem: &mut HashMap<u64, u32>) -> Option<u32> {
    for index in 0..model.packetizers.len() {
        if addr == model.packetizers[index].produced.addr {
            return Some(produced_now(model, index, mem) as u32);
        }
        if addr == model.depacketizers[index].consumed_count.addr {
            return Some(model.depacketizers[index].in_flight.len() as u32);
        }
        if addr == model.depacketizers[index].consumed.addr {
            let queue = &mut model.depacketizers[index].in_flight;
            return Some(if queue.is_empty() {
                0
            } else {
                u32::from(queue.remove(0))
            });
        }
    }
    None
}

/// Packets an enabled packetizer would have produced by now.
fn produced_now(model: &Model, index: usize, mem: &HashMap<u64, u32>) -> u64 {
    let packetizer = &model.packetizers[index];
    let Some(since) = packetizer.running_since else {
        return packetizer.produced_base;
    };
    let samples_per_packet = mem
        .get(&packetizer.samples_per_packet.addr)
        .copied()
        .unwrap_or(0);
    if samples_per_packet == 0 {
        return packetizer.produced_base;
    }
    // A packet's sample count is that of all its channels together.
    let rx_hz = model.clock.0.lock().rx_hz;
    let samples = time::nanos_to_ticks(since.elapsed().as_nanos() as u64, rx_hz)
        * u64::from(packetizer.channels);
    packetizer.produced_base + samples / u64::from(samples_per_packet)
}

fn wide(mem: &HashMap<u64, u32>, hi: Reg, lo: Reg) -> u64 {
    let hi = mem.get(&hi.addr).copied().unwrap_or(0);
    let lo = mem.get(&lo.addr).copied().unwrap_or(0);
    (u64::from(hi) << 32) | u64::from(lo)
}

#[cfg(test)]
mod tests {
    use std::time::Duration;

    use super::*;
    use crate::csr::CsrBus;
    use crate::stream::format::WireFormat;
    use crate::stream::regs::{ChannelMask, PacketizerCtrl, RxPacketizerRegs};
    use crate::testing::fixture_csr_map;

    #[test]
    fn two_channels_fill_twice_the_packets() {
        let map = fixture_csr_map();
        let bus = FakeBus::new();
        let clock = FakeClock::new(&SampleRates {
            rx_hz: 10_000_000,
            tx_hz: 10_000_000,
            tick_rate_hz: 10_000_000,
            rx_delay_ticks: 0,
            tx_delay_ticks: 0,
        });
        install(&bus, &map, clock).unwrap();

        // The time is taken on both sides of the start and of the reading, since
        // a busy machine can stop the test between any two lines.
        for channels in [vec![0], vec![0, 1]] {
            let regs = RxPacketizerRegs::resolve(&map, channels.len() - 1).unwrap();
            regs.samples_per_packet.write(&bus, 480);
            let before = Instant::now();
            regs.set_ctrl(
                &bus,
                PacketizerCtrl {
                    enable: true,
                    arm: false,
                    format: WireFormat::Cs12,
                    channels: ChannelMask::from_channels(&channels),
                },
            );
            let enabled = Instant::now();
            std::thread::sleep(Duration::from_millis(20));
            let least = enabled.elapsed();
            let produced = regs.produced.read(&bus as &dyn CsrBus) as f64;
            let most = before.elapsed();
            let packets =
                |time: Duration| time.as_secs_f64() * 10e6 * channels.len() as f64 / 480.0;
            assert!(
                (packets(least) - 1.0..=packets(most)).contains(&produced),
                "{produced} packets of {} channels",
                channels.len()
            );
        }
    }
}
