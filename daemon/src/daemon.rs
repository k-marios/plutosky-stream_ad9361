//! The daemon proper: one transceiver, one set of streams, and the control
//! operations on them.

use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use parking_lot::{Mutex, MutexGuard};

use crate::chip::Chip;
use crate::control::proto::DiscoveryReply;
use crate::control::{ApiError, ErrorCode};
use crate::net::MacAddr;
use crate::radio::{
    Direction, GainControlMode, HardwareState, Radio, RadioError, SampleRates, Sensors,
    TX_MUTED_GAIN_DB, antennas, check_bandwidth, check_frequency, check_gain_control,
    max_sample_rate, resolve_antenna, tx_gain_attenuation_mdb,
};
use crate::stream::format::{MTUS, Mtu, WIRE_FORMATS, WireFormat};
use crate::stream::{OpenedStream, StreamCounters, StreamError, StreamManager, StreamRequest};
use crate::time;

pub const DAEMON_NAME: &str = "plutosky-stream";

/// How far the timebase can be from where it should be before it counts as
/// restarted. A restart costs at least the 8 ms that the clock supervisor waits
/// before it lets the timebase run again.
const TIMEBASE_LOST: Duration = Duration::from_millis(5);

/// Identifies a control session for as long as its `Session` call stays open.
pub type SessionId = u64;

#[derive(Clone, Debug)]
pub struct Identity {
    pub serial: String,
    pub version: String,
    pub mac: MacAddr,
}

/// What the bitstream and radio support, for `GetInfo`.
#[derive(Clone, Debug)]
pub struct Capabilities {
    pub chip: Chip,
    pub channels: usize,
    pub min_rate_hz: u32,
    pub max_rate_hz: u32,
    pub min_frequency_hz: u64,
    pub max_frequency_hz: u64,
    pub min_bandwidth_hz: u32,
    pub max_bandwidth_hz: u32,
    pub tx_calibrated: bool,
    pub formats: [WireFormat; WIRE_FORMATS.len()],
    pub mtus: Vec<Mtu>,
}

/// A stream's counters at one status tick, and the reason it stopped if it
/// stopped on its own since the previous tick.
#[derive(Clone, Debug)]
pub struct StreamSnapshot {
    pub stream_id: u32,
    pub counters: StreamCounters,
    pub error: Option<String>,
}

#[derive(Clone, Debug)]
pub struct StatusSnapshot {
    pub ticks: u64,
    pub streams: Vec<StreamSnapshot>,
}

/// Lock order: `control`, then `owner`, then `streams`, then `rate_requests`,
/// then `radio`.
/// `status` takes `owner`, `streams` and `radio` but not `control`, so a long
/// control operation does not stop the status ticks, and it never holds a lock
/// that a control operation waits for while waiting for one of its own.
pub struct Daemon {
    radio: Mutex<Box<dyn Radio>>,
    streams: Mutex<StreamManager>,
    identity: Identity,
    control_port: u16,
    /// Largest frame the board's Ethernet interface can send. Only MTUs up to
    /// this are advertised, and a larger request is refused rather than left to
    /// fail in the kernel with EINVAL.
    link_mtu: u32,
    channel_count: usize,
    /// The session that controls the radio, or none. Any session can read, but
    /// the first one to change the radio or a stream takes control and holds it
    /// until its `Session` call ends.
    owner: Mutex<Option<SessionId>>,
    /// Held for the length of a call that changes the radio or a stream, so a
    /// second session cannot take control, or close streams under the first
    /// session, while its call is still running.
    control: Mutex<()>,
    rate_requests: Mutex<RateRequests>,
    /// Whether the controlling session may have the chip's loopback on. It ends
    /// with the session's control, or the next one would receive its own
    /// transmission.
    loopback: AtomicBool,
    /// The clock supervisor's reset count as last seen, to notice when the
    /// sample clock drops out. `None` if it is to be read afresh. Taken after
    /// `radio`.
    clock_resets: Mutex<Option<u32>>,
}

/// Proof that one session owns the radio for the length of an operation. It
/// holds the control lock, so no other session can claim control or release it
/// until the guard is dropped.
struct ControlGuard<'a> {
    _control: MutexGuard<'a, ()>,
}

/// What the controlling session has asked of each direction's sample rate,
/// indexed receive then transmit.
#[derive(Default)]
struct RateRequests {
    session: Option<SessionId>,
    /// Rates as requested. The part can settle a hertz below a request, so
    /// the other direction is planned against the request.
    set: [Option<u32>; 2],
    /// A rate this session set that a later request for the other direction
    /// replaced, because the two had no common radio rate.
    replaced: [Option<u32>; 2],
    /// What the radio was last asked for, by any session, and the rates the
    /// part settled on for that.
    applied: Option<([u32; 2], SampleRates)>,
}

impl RateRequests {
    /// Forgets what an earlier session asked for.
    fn begin(&mut self, session: SessionId) {
        if self.session != Some(session) {
            *self = Self {
                session: Some(session),
                applied: self.applied,
                ..Self::default()
            };
        }
    }

    /// The rates asked for to get `rates`, or `rates` if that is not known.
    fn applied(&self, rates: &SampleRates) -> [u32; 2] {
        match self.applied {
            Some((asked, settled)) if settled == *rates => asked,
            _ => [rates.rx_hz, rates.tx_hz],
        }
    }

    /// The rate that a request for `hz` means. A client can send back the rate
    /// it read, which may be a hertz below the one that was asked for.
    fn meant(&self, direction: Option<Direction>, hz: u32) -> u32 {
        let Some((asked, settled)) = self.applied else {
            return hz;
        };
        let settled = [settled.rx_hz, settled.tx_hz];
        let index = match direction {
            Some(direction) => direction_index(direction),
            None => usize::from(settled[0] != hz),
        };
        if settled[index] == hz {
            asked[index]
        } else {
            hz
        }
    }

    /// The pairs of rates, best first, that give direction `this` the rate `hz`
    /// and leave the other one at the rate this session set for it. A rate a
    /// client read back can be a hertz below the one that goes with the other
    /// direction, and so can the rate the other direction settled on.
    fn pairs(&self, this: usize, hz: u32, max_hz: u32) -> Vec<[u32; 2]> {
        let that = 1 - this;
        let Some(kept) = self.set[that] else {
            return Vec::new();
        };
        let mut rates = vec![(hz, kept), (max_hz.min(hz + 1), kept)];
        if self.replaced[that].is_none()
            && let Some((_, settled)) = self.applied
        {
            rates.push((hz, [settled.rx_hz, settled.tx_hz][that]));
        }
        rates
            .into_iter()
            .map(|(this_hz, that_hz)| {
                let mut pair = [this_hz; 2];
                pair[that] = that_hz;
                pair
            })
            .collect()
    }

    /// Records a request for the rate `direction`, or both, already has.
    /// Returns false, and records nothing, if it would change a rate.
    fn keep(&mut self, direction: Option<Direction>, hz: u32, rates: &SampleRates) -> bool {
        let indices = match direction {
            Some(direction) => vec![direction_index(direction)],
            None => vec![0, 1],
        };
        let applied = self.applied(rates);
        if indices.iter().any(|&index| applied[index] != hz) {
            return false;
        }
        for index in indices {
            self.set[index] = Some(hz);
            self.replaced[index] = None;
        }
        true
    }
}

fn direction_index(direction: Direction) -> usize {
    match direction {
        Direction::Rx => 0,
        Direction::Tx => 1,
    }
}

fn other(direction: Direction) -> Direction {
    match direction {
        Direction::Rx => Direction::Tx,
        Direction::Tx => Direction::Rx,
    }
}

/// The FIR factor and taps are read-only: the rate planner loads them and
/// `GetHardware` reports what it loaded. A `SetHardware` may leave them unset
/// (factor 0 and all-zero taps, the protobuf defaults) or send back the values
/// it just read, but not change them.
fn check_fir_is_read_only(
    requested: &HardwareState,
    current: &HardwareState,
) -> Result<(), ApiError> {
    let unset = requested.fir_factor == 0 && requested.fir_taps.iter().all(|&tap| tap == 0);
    let unchanged =
        requested.fir_factor == current.fir_factor && requested.fir_taps == current.fir_taps;
    if unset || unchanged {
        return Ok(());
    }
    Err(ApiError::bad_request(format!(
        "`fir_factor` and `fir_taps` are read-only: the rate planner loaded factor x{} \
         and {} taps, and only a sample-rate change replaces them; read them from \
         `GetHardware` and leave them unchanged or unset",
        current.fir_factor,
        current.fir_taps.len()
    )))
}

impl Daemon {
    pub fn new(
        radio: Box<dyn Radio>,
        streams: StreamManager,
        identity: Identity,
        control_port: u16,
        link_mtu: u32,
    ) -> Self {
        let channel_count = streams.channel_count();
        let clock_resets = radio.sample_clock().map(|clock| clock.resets);
        Self {
            radio: Mutex::new(radio),
            streams: Mutex::new(streams),
            identity,
            control_port,
            link_mtu,
            channel_count,
            owner: Mutex::new(None),
            control: Mutex::new(()),
            rate_requests: Mutex::new(RateRequests::default()),
            loopback: AtomicBool::new(false),
            clock_resets: Mutex::new(clock_resets),
        }
    }

    /// Records the rate the radio was started at. The part can settle a hertz
    /// below it, and a client may ask for either.
    pub fn record_start_rate(&self, hz: u32) {
        let mut requests = self.rate_requests.lock();
        if let Ok(rates) = self.radio.lock().sample_rates() {
            requests.applied = Some(([hz; 2], rates));
        }
    }

    /// Grants `session` control of the radio and holds it for the operation
    /// that follows, until the returned guard is dropped.
    ///
    /// Free or already its own: granted. Held by another session that is not
    /// streaming: taken over, closing whatever that session left behind, so a
    /// client whose disconnect the daemon has not seen yet never strands the
    /// radio. Only an owner with a running stream keeps control against a new
    /// claimant. Streams left behind by a session whose release failed are
    /// closed the same way before the next session is granted control.
    fn claim_control(&self, session: SessionId) -> Result<ControlGuard<'_>, ApiError> {
        let control = self.control.lock();
        let mut owner = self.owner.lock();
        if *owner == Some(session) {
            return Ok(ControlGuard { _control: control });
        }
        let mut streams = self.streams.lock();
        if owner.is_some() || !streams.ids().is_empty() {
            if streams.any_running() {
                return Err(in_use_error());
            }
            streams.close_all()?;
            self.disable_tx()?;
        }
        self.end_loopback()?;
        *owner = Some(session);
        drop(streams);
        drop(owner);
        Ok(ControlGuard { _control: control })
    }

    /// Holds the radio for a call on stream `stream_id` of `session`. Only the
    /// session in control has streams, so the call can only be refused for any
    /// other one, and must not take control or close streams for that.
    fn control_own_stream(
        &self,
        session: SessionId,
        stream_id: u32,
    ) -> Result<ControlGuard<'_>, ApiError> {
        let control = self.control.lock();
        let owner = self.owner.lock();
        if *owner != Some(session) {
            if self.streams.lock().any_running() {
                return Err(in_use_error());
            }
            return Err(StreamError::NoSuchStream(stream_id).into());
        }
        drop(owner);
        Ok(ControlGuard { _control: control })
    }

    /// Releases control and closes the streams when the controlling session
    /// ends. A session that never took control leaves everything untouched.
    pub fn release_control(&self, session: SessionId) {
        let _control = self.control.lock();
        let mut owner = self.owner.lock();
        if *owner == Some(session) {
            if let Err(error) = self.close_all_streams() {
                log::error!("could not release control after disconnect: {error}");
            }
            if let Err(error) = self.end_loopback() {
                log::error!("could not turn the loopback off after disconnect: {error}");
            }
            // The session is gone either way: it must not stay the owner of a
            // stream it can no longer close. The next claim retries the cleanup.
            *owner = None;
        }
    }

    /// Turns off a loopback that the session in control had on.
    fn end_loopback(&self) -> Result<(), RadioError> {
        if self.loopback.load(Ordering::Relaxed) {
            self.radio.lock().set_loopback(false)?;
            self.loopback.store(false, Ordering::Relaxed);
        }
        Ok(())
    }

    fn disable_tx(&self) -> Result<(), RadioError> {
        let mut radio = self.radio.lock();
        let mut first_error = radio.set_tx_enabled(false).err();
        for channel in 0..self.channel_count {
            if let Err(error) = radio.set_gain(Direction::Tx, channel, TX_MUTED_GAIN_DB) {
                log::error!("could not mute TX channel {channel}: {error}");
                if first_error.is_none() {
                    first_error = Some(error);
                }
            }
        }
        first_error.map_or(Ok(()), Err)
    }

    pub fn identity(&self) -> &Identity {
        &self.identity
    }

    pub fn discovery_reply(&self) -> DiscoveryReply {
        DiscoveryReply {
            name: DAEMON_NAME.to_string(),
            serial: self.identity.serial.clone(),
            version: self.identity.version.clone(),
            control_port: u32::from(self.control_port),
            mac: self.identity.mac.to_string(),
        }
    }

    pub fn capabilities(&self) -> Capabilities {
        let radio = self.radio.lock();
        let (min_frequency_hz, max_frequency_hz) = radio.frequency_range();
        let (min_bandwidth_hz, max_bandwidth_hz) = radio.bandwidth_range();
        Capabilities {
            chip: radio.chip(),
            channels: self.channel_count,
            min_rate_hz: radio.min_sample_rate(),
            max_rate_hz: radio.max_sample_rate(),
            min_frequency_hz,
            max_frequency_hz,
            min_bandwidth_hz,
            max_bandwidth_hz,
            tx_calibrated: radio.tx_calibrated(),
            formats: WIRE_FORMATS,
            mtus: MTUS
                .into_iter()
                .filter(|mtu| mtu.bytes() <= self.link_mtu as usize)
                .collect(),
        }
    }

    fn check_channel(&self, channel: usize) -> Result<usize, ApiError> {
        if channel >= self.channel_count {
            return Err(ApiError::new(
                ErrorCode::NotFound,
                format!(
                    "no channel {channel}: the bitstream has {}",
                    self.channel_count
                ),
            ));
        }
        Ok(channel)
    }

    pub fn set_frequency(
        &self,
        session: SessionId,
        direction: Direction,
        channel: usize,
        hz: u64,
    ) -> Result<u64, ApiError> {
        self.check_channel(channel)?;
        check_frequency(hz, self.radio.lock().chip())?;
        let _control = self.claim_control(session)?;
        Ok(self.radio.lock().set_frequency(direction, hz)?)
    }

    pub fn frequency(&self, direction: Direction, channel: usize) -> Result<u64, ApiError> {
        self.check_channel(channel)?;
        Ok(self.radio.lock().frequency(direction)?)
    }

    /// Sets the rate of `direction`, or of both when it is `None`.
    ///
    /// The other direction keeps a rate this session set for it when the two
    /// share a radio rate. Otherwise it takes the new rate too, and a stream
    /// in that direction does not start until its rate is set again.
    ///
    /// A rate cannot change while a stream runs. A request for the rate already
    /// in force then changes nothing and succeeds.
    pub fn set_sample_rate(
        &self,
        session: SessionId,
        direction: Option<Direction>,
        hz: u32,
    ) -> Result<SampleRates, ApiError> {
        let (min_hz, max_hz) = {
            let radio = self.radio.lock();
            (radio.min_sample_rate(), radio.max_sample_rate())
        };
        if !(min_hz..=max_hz).contains(&hz) {
            return Err(RadioError::SampleRateRange { hz, min_hz, max_hz }.into());
        }
        let _control = self.claim_control(session)?;
        let streams = self.streams.lock();
        let mut requests = self.rate_requests.lock();
        requests.begin(session);
        let mut radio = self.radio.lock();
        // A failed rate change leaves the radio unable to report a consistent
        // rate. The next rate request is the way back from that, so the
        // timebase is only rewritten when the previous rate is known.
        let before = match radio.sample_rates() {
            Ok(rates) => Some(rates),
            Err(RadioError::Unavailable(_)) => None,
            Err(error) => return Err(error.into()),
        };
        let hz = requests.meant(direction, hz);
        if streams.any_running() {
            if let Some(rates) = before
                && requests.keep(direction, hz, &rates)
            {
                return Ok(rates);
            }
            return Err(ApiError::new(
                ErrorCode::Busy,
                "the sample rate cannot change while a stream is running",
            ));
        }
        // A rate change can disturb the sample clock, which is no loss of it.
        *self.clock_resets.lock() = None;
        let (started, ticks_before) = (Instant::now(), streams.hardware_time());
        let after = match direction {
            None => {
                let after = radio.set_sample_rates(hz, hz)?;
                requests.applied = Some(([hz; 2], after));
                requests.set = [Some(hz); 2];
                requests.replaced = [None; 2];
                after
            }
            Some(direction) => {
                let (this, that) = (
                    direction_index(direction),
                    direction_index(other(direction)),
                );
                let mut accepted = None;
                for pair in requests.pairs(this, hz, max_hz) {
                    match radio.set_sample_rates(pair[0], pair[1]) {
                        Err(RadioError::NoCommonRate { .. }) => {}
                        result => {
                            accepted = Some((pair, result?));
                            break;
                        }
                    }
                }
                // Only record the request once the radio accepted it, so a
                // failed change does not leave the other direction planned
                // against a rate that was never set.
                let (pair, after) = match accepted {
                    // The other direction runs at the rate set for it.
                    Some(accepted) => {
                        requests.replaced[that] = None;
                        accepted
                    }
                    None => {
                        let after = radio.set_sample_rates(hz, hz)?;
                        requests.replaced[that] = requests.set[that];
                        ([hz; 2], after)
                    }
                };
                requests.applied = Some((pair, after));
                requests.set[this] = Some(pair[this]);
                requests.replaced[this] = None;
                after
            }
        };
        *self.clock_resets.lock() = radio.sample_clock().map(|clock| clock.resets);
        if let Some(before) = before {
            let same_tick = after.tick_rate_hz == before.tick_rate_hz;
            let due = || {
                let elapsed = started.elapsed().as_nanos() as u64;
                if same_tick {
                    return ticks_before
                        .saturating_add(time::nanos_to_ticks(elapsed, after.tick_rate_hz));
                }
                let nanos = time::ticks_to_nanos(ticks_before, before.tick_rate_hz);
                time::nanos_to_ticks(nanos.saturating_add(elapsed), after.tick_rate_hz)
            };
            let (expected, ticks) = (due(), streams.hardware_time());
            let off = time::ticks_to_duration(ticks.abs_diff(expected), after.tick_rate_hz);
            // The timebase is rewritten to read the same time of day if a count
            // is a different length of time now, or if the change disturbed the
            // sample clock and the clock supervisor restarted the count. It can
            // do that at the same radio rate too. A count that went on is more
            // exact than the time measured here, so it is left alone.
            if !same_tick || off > TIMEBASE_LOST {
                streams.set_hardware_time(due());
            }
        }
        Ok(after)
    }

    pub fn sample_rates(&self) -> Result<SampleRates, ApiError> {
        Ok(self.radio.lock().sample_rates()?)
    }

    /// Refuses a stream whose rate a request for the other direction replaced.
    /// That is about the rates `session` asked for, not those of an earlier one.
    fn check_rate_request(&self, session: SessionId, direction: Direction) -> Result<(), ApiError> {
        let requests = self.rate_requests.lock();
        if requests.session != Some(session) {
            return Ok(());
        }
        let Some(replaced_hz) = requests.replaced[direction_index(direction)] else {
            return Ok(());
        };
        let rates = self.radio.lock().sample_rates()?;
        let now_hz = [rates.rx_hz, rates.tx_hz][direction_index(direction)];
        Err(ApiError::new(
            ErrorCode::Busy,
            format!(
                "the {} rate {replaced_hz} Hz has no common radio rate with the {} rate \
                 {now_hz} Hz and was replaced by it: set the {} rate again",
                direction.as_str(),
                other(direction).as_str(),
                direction.as_str(),
            ),
        ))
    }

    pub fn set_bandwidth(
        &self,
        session: SessionId,
        direction: Direction,
        channel: usize,
        hz: u32,
    ) -> Result<u32, ApiError> {
        self.check_channel(channel)?;
        check_bandwidth(hz, self.radio.lock().chip())?;
        let _control = self.claim_control(session)?;
        Ok(self.radio.lock().set_bandwidth(direction, hz)?)
    }

    pub fn bandwidth(&self, direction: Direction, channel: usize) -> Result<u32, ApiError> {
        self.check_channel(channel)?;
        Ok(self.radio.lock().bandwidth(direction)?)
    }

    pub fn set_gain(
        &self,
        session: SessionId,
        direction: Direction,
        channel: usize,
        db: f64,
    ) -> Result<f64, ApiError> {
        self.check_channel(channel)?;
        if direction == Direction::Tx {
            tx_gain_attenuation_mdb(db)?;
        }
        let _control = self.claim_control(session)?;
        Ok(self.radio.lock().set_gain(direction, channel, db)?)
    }

    pub fn gain(&self, direction: Direction, channel: usize) -> Result<f64, ApiError> {
        self.check_channel(channel)?;
        Ok(self.radio.lock().gain(direction, channel)?)
    }

    pub fn set_gain_mode(
        &self,
        session: SessionId,
        direction: Direction,
        channel: usize,
        mode: GainControlMode,
    ) -> Result<GainControlMode, ApiError> {
        self.check_channel(channel)?;
        check_gain_control(direction)?;
        let _control = self.claim_control(session)?;
        Ok(self.radio.lock().set_gain_mode(direction, channel, mode)?)
    }

    pub fn gain_mode(
        &self,
        direction: Direction,
        channel: usize,
    ) -> Result<GainControlMode, ApiError> {
        self.check_channel(channel)?;
        Ok(self.radio.lock().gain_mode(direction, channel)?)
    }

    pub fn antennas(&self, direction: Direction) -> &'static [&'static str] {
        antennas(direction)
    }

    pub fn set_antenna(
        &self,
        session: SessionId,
        direction: Direction,
        channel: usize,
        name: &str,
    ) -> Result<String, ApiError> {
        self.check_channel(channel)?;
        resolve_antenna(direction, name)?;
        let _control = self.claim_control(session)?;
        Ok(self
            .radio
            .lock()
            .set_antenna(direction, channel, name)?
            .to_string())
    }

    pub fn set_loopback(&self, session: SessionId, on: bool) -> Result<bool, ApiError> {
        let _control = self.claim_control(session)?;
        // A call that fails can have turned it on all the same.
        self.loopback.fetch_or(on, Ordering::Relaxed);
        self.radio.lock().set_loopback(on)?;
        self.loopback.store(on, Ordering::Relaxed);
        Ok(on)
    }

    pub fn hardware_time(&self) -> u64 {
        self.streams.lock().hardware_time()
    }

    pub fn set_hardware_time(&self, session: SessionId, ticks: u64) -> Result<u64, ApiError> {
        let _control = self.claim_control(session)?;
        Ok(self.streams.lock().set_hardware_time(ticks))
    }

    /// The radio's sensors and whether TX RF is on.
    pub fn sensors(&self) -> Result<(Sensors, bool), ApiError> {
        let mut radio = self.radio.lock();
        let sensors = radio.sensors()?;
        Ok((sensors, radio.tx_enabled()))
    }

    pub fn hardware(&self) -> Result<HardwareState, ApiError> {
        Ok(self.radio.lock().hardware()?)
    }

    pub fn set_hardware(
        &self,
        session: SessionId,
        state: HardwareState,
    ) -> Result<HardwareState, ApiError> {
        // Check before claiming: a request that can only be refused must not
        // take control from another session or close its streams.
        check_fir_is_read_only(&state, &self.radio.lock().hardware()?)?;
        let _control = self.claim_control(session)?;
        let mut radio = self.radio.lock();
        let current = radio.hardware()?;
        check_fir_is_read_only(&state, &current)?;
        Ok(radio.set_hardware(&state)?)
    }

    pub fn open_stream(
        &self,
        session: SessionId,
        request: StreamRequest,
    ) -> Result<OpenedStream, ApiError> {
        self.streams.lock().check_channels(&request.channels)?;
        if request.mtu.bytes() > self.link_mtu as usize {
            return Err(ApiError::new(
                ErrorCode::OutOfRange,
                format!(
                    "MTU {} exceeds the {} byte MTU of the board's Ethernet interface",
                    request.mtu.bytes(),
                    self.link_mtu
                ),
            ));
        }
        let _control = self.claim_control(session)?;
        if request.direction == Direction::Tx && !self.radio.lock().tx_available() {
            return Err(ApiError::new(
                ErrorCode::Radio,
                "the TX LVDS interface is not calibrated: the daemon found no transmit eye, or was \
                 started without the transmit calibration",
            ));
        }
        self.check_active_channels(&request.channels)?;
        self.check_rate_request(session, request.direction)?;
        Ok(self.streams.lock().open(request)?)
    }

    /// Above the two-channel ceiling the radio runs channel 0 alone.
    fn check_active_channels(&self, channels: &[usize]) -> Result<(), ApiError> {
        let radio = self.radio.lock();
        radio.interface_ready()?;
        let active = radio.active_channels();
        match channels.iter().find(|&&channel| channel >= active) {
            Some(channel) if *channel < self.channel_count => Err(ApiError::new(
                ErrorCode::Busy,
                format!(
                    "channel {channel} is off at this sample rate: above {} Hz only channel 0 runs",
                    max_sample_rate(self.channel_count)
                ),
            )),
            _ => Ok(()),
        }
    }

    /// Starts a stream at once, or a receive stream at `at_ticks`.
    pub fn start_stream(
        &self,
        session: SessionId,
        stream_id: u32,
        at_ticks: Option<u64>,
    ) -> Result<(), ApiError> {
        let _control = self.control_own_stream(session, stream_id)?;
        let mut streams = self.streams.lock();
        let direction = streams.direction(stream_id)?;
        if direction == Direction::Tx && at_ticks.is_some() {
            return Err(ApiError::bad_request(
                "`at_ticks` is for receive streams: each transmit packet carries its own time",
            ));
        }
        self.check_active_channels(&streams.channels(stream_id)?)?;
        self.check_rate_request(session, direction)?;
        if direction == Direction::Tx && !streams.any_tx_running() {
            self.radio.lock().set_tx_enabled(true)?;
        }
        if let Err(error) = streams.start(stream_id, at_ticks) {
            self.mute_after(&streams, direction)?;
            return Err(error.into());
        }
        Ok(())
    }

    pub fn stop_stream(&self, session: SessionId, stream_id: u32) -> Result<(), ApiError> {
        let _control = self.control_own_stream(session, stream_id)?;
        let mut streams = self.streams.lock();
        let direction = streams.direction(stream_id)?;
        let result = streams.stop(stream_id);
        self.mute_after(&streams, direction)?;
        Ok(result?)
    }

    pub fn close_stream(&self, session: SessionId, stream_id: u32) -> Result<(), ApiError> {
        let _control = self.control_own_stream(session, stream_id)?;
        let mut streams = self.streams.lock();
        let direction = streams.direction(stream_id)?;
        let result = streams.close(stream_id);
        self.mute_after(&streams, direction)?;
        Ok(result?)
    }

    /// Mutes the transmitter once a stream of `direction` no longer runs. A
    /// receive stream leaves the transmit gain as the client set it.
    fn mute_after(&self, streams: &StreamManager, direction: Direction) -> Result<(), RadioError> {
        if direction == Direction::Rx || streams.any_tx_running() {
            return Ok(());
        }
        self.disable_tx()
    }

    /// Logs, once each time, that the radio's sample clock dropped out. The
    /// timebase and the streams go on from a reset then, which looks like a jump
    /// of the time and like corrupt samples.
    fn report_clock_loss(&self) {
        // Not worth waiting for a radio call in progress: the next tick looks
        // again.
        let Some(radio) = self.radio.try_lock() else {
            return;
        };
        let Some(clock) = radio.sample_clock() else {
            return;
        };
        let known = self.clock_resets.lock().replace(clock.resets);
        if known.is_some_and(|known| known != clock.resets) {
            log::error!(
                "the radio's sample clock dropped out: the board time started again from 0, \
                 and running streams carry wrong samples until they are started again \
                 (DATA_CLK now {} kHz, {} resets, {} wild windows)",
                clock.rate_khz,
                clock.resets,
                clock.wild_windows,
            );
        }
    }

    /// The counters of every open stream, for the controlling session only.
    /// `None` for any other session, or when no stream is open. Also turns TX
    /// RF off when no TX stream runs, and looks for a loss of the sample clock.
    pub fn status(&self, session: SessionId) -> Option<StatusSnapshot> {
        // Holding streams while waiting for owner deadlocks against a claim
        // from another session.
        let owner = self.owner.lock();
        let streams = self.streams.lock();
        if !streams.any_tx_running()
            && let Err(error) = self.radio.lock().set_tx_enabled(false)
        {
            log::error!("could not disable idle TX RF chain: {error}");
        }
        self.report_clock_loss();
        if *owner != Some(session) {
            return None;
        }
        drop(owner);
        let ids = streams.ids();
        if ids.is_empty() {
            return None;
        }
        let ticks = streams.hardware_time();
        let snapshots = ids
            .into_iter()
            .filter_map(|stream_id| {
                let counters = streams.counters(stream_id).ok()?;
                Some(StreamSnapshot {
                    stream_id,
                    counters,
                    error: streams.take_failure(stream_id),
                })
            })
            .collect();
        Some(StatusSnapshot {
            ticks,
            streams: snapshots,
        })
    }

    /// Stops and closes every stream, for a session that ended.
    pub fn close_all_streams(&self) -> Result<(), ApiError> {
        let mut streams = self.streams.lock();
        let close_result = streams.close_all();
        let mute_result = self.disable_tx();
        close_result?;
        mute_result?;
        Ok(())
    }

    /// Releases every receive slot the daemon holds, for a clean exit. Closes
    /// the streams and drains the steer ring so no slot is left out of the free
    /// list when the process goes away. The driver reclaims slots on fd release
    /// and `/dev/gemslot0` is single-open, so this is a safety net: it returns
    /// slots before the process closes the device and also covers a kernel
    /// without the release cleanup, so the shared Ethernet path does not have
    /// to wait for the kernel to restore its free list.
    pub fn shutdown(&self) {
        let mut streams = self.streams.lock();
        if let Err(error) = streams.close_all() {
            log::error!("could not close all streams at shutdown: {error}");
        }
        streams.reclaim_steered();
        if let Err(error) = self.disable_tx() {
            log::error!("could not mute TX at shutdown: {error}");
        }
    }

    pub fn describe_radio(&self) -> String {
        self.radio.lock().describe()
    }
}

fn in_use_error() -> ApiError {
    ApiError::new(ErrorCode::Busy, "the radio is in use by another session")
}

impl From<RadioError> for ApiError {
    fn from(error: RadioError) -> Self {
        let code = match error {
            RadioError::NoSuchChannel { .. } | RadioError::NoSuchAntenna { .. } => {
                ErrorCode::NotFound
            }
            RadioError::SampleRateRange { .. }
            | RadioError::FrequencyRange { .. }
            | RadioError::BandwidthRange { .. }
            | RadioError::NoCommonRate { .. }
            | RadioError::TxGainRange { .. } => ErrorCode::OutOfRange,
            _ => ErrorCode::Radio,
        };
        ApiError::new(code, error.to_string())
    }
}

impl From<StreamError> for ApiError {
    fn from(error: StreamError) -> Self {
        let code = match error {
            StreamError::NoSuchStream(_) | StreamError::NoSuchChannel { .. } => ErrorCode::NotFound,
            StreamError::NoChannels | StreamError::ChannelOrder => ErrorCode::BadRequest,
            StreamError::NoInstanceFree { .. }
            | StreamError::AlreadyRunning(_)
            | StreamError::DirectionBusy { .. } => ErrorCode::Busy,
            _ => ErrorCode::Stream,
        };
        ApiError::new(code, error.to_string())
    }
}

#[cfg(test)]
mod tests {
    use std::net::{Ipv4Addr, SocketAddr, UdpSocket};
    use std::sync::mpsc;

    use super::*;
    use crate::radio::FakeRadio;
    use crate::testing::{fake_daemon, fake_daemon_with_radio};
    use crate::time::Timebase;

    /// Opens a transmit stream for `session` and sends the hello packet its
    /// start waits for.
    fn open_tx_stream(daemon: &Daemon, session: SessionId) -> OpenedStream {
        let opened = daemon
            .open_stream(
                session,
                StreamRequest {
                    direction: Direction::Tx,
                    channels: vec![0],
                    format: WireFormat::Cs12,
                    mtu: Mtu::Standard,
                    host_ip: Ipv4Addr::LOCALHOST,
                    host_port: 40_000,
                },
            )
            .expect("the TX stream opens");
        let hello = UdpSocket::bind(SocketAddr::from(([127, 0, 0, 1], 0))).unwrap();
        hello
            .send_to(&[], SocketAddr::from(([127, 0, 0, 1], opened.data_port)))
            .unwrap();
        opened
    }

    #[test]
    fn control_is_held_for_the_whole_operation() {
        let (daemon, _parts) = fake_daemon(0);
        let first = daemon
            .claim_control(1)
            .expect("the first session takes control");
        // Status ticks do not wait for the control lock.
        assert!(daemon.status(1).is_none());

        let (claimed, result) = mpsc::channel();
        let contender = {
            let daemon = daemon.clone();
            std::thread::spawn(move || {
                let outcome = daemon.claim_control(2).map(|_| ());
                claimed.send(outcome).unwrap();
            })
        };
        assert!(
            result.recv_timeout(Duration::from_millis(100)).is_err(),
            "a second session claimed control while the first operation ran"
        );
        drop(first);
        result
            .recv_timeout(Duration::from_secs(5))
            .expect("the second session claims after the first operation")
            .expect("an idle first session gives way");
        contender.join().unwrap();
    }

    #[test]
    fn a_rate_change_rewrites_only_a_time_that_it_lost() {
        for (radio, lost) in [
            (FakeRadio::new(), false),
            (FakeRadio::disturbing_clock(), true),
        ] {
            let (daemon, parts) = fake_daemon_with_radio(0, radio);
            let set_rate = || daemon.set_sample_rate(1, None, 5_000_000).unwrap();
            let tick_rate = u64::from(set_rate().tick_rate_hz);
            let day = 86_400 * tick_rate;
            daemon.set_hardware_time(1, day).unwrap();

            // The same rate again: the time is written only if it was lost.
            let ctrl = Timebase::resolve(&parts.map).unwrap().ctrl.addr;
            let loads = || {
                let writes = parts.bus.writes_to(ctrl);
                writes
                    .iter()
                    .filter(|&&bits| u64::from(bits) & time::CTRL_LOAD != 0)
                    .count()
            };
            let before = loads();
            set_rate();
            assert_eq!(loads() - before, usize::from(lost));
            let ticks = daemon.hardware_time();
            assert!((day..day + 5 * tick_rate).contains(&ticks), "{ticks}");
        }
    }

    #[test]
    fn a_failed_release_does_not_leave_a_closed_session_in_control() {
        let (daemon, parts) = fake_daemon(0);
        let opened = open_tx_stream(&daemon, 1);
        daemon
            .start_stream(1, opened.stream_id, None)
            .expect("the TX stream starts");

        // A steering-disable failure leaves the stream open with steering
        // still on. The stop absorbs the first injected failure and fails;
        // the release then hits the second and cannot close the stream.
        parts.slots.fail_next_steer_disable();
        assert!(daemon.stop_stream(1, opened.stream_id).is_err());
        parts.slots.fail_next_steer_disable();
        daemon.release_control(1);

        assert!(
            daemon.status(1).is_none(),
            "a session that ended must not still be the controller"
        );
        assert!(
            !parts.slots.steered_ports().is_empty(),
            "the stream the release could not close is still open"
        );

        // The next session takes over, and its claim closes the leftover
        // stream before it is granted control.
        daemon
            .set_loopback(2, false)
            .expect("the next session claims the idle radio");
        assert!(
            parts.slots.steered_ports().is_empty(),
            "the leftover stream is cleaned up at the next claim"
        );
        assert!(daemon.status(2).is_none());
        let reopened = open_tx_stream(&daemon, 2);
        daemon
            .start_stream(2, reopened.stream_id, None)
            .expect("the instance the leftover stream held is free again");
    }
}
