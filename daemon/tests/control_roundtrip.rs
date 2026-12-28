//! The gRPC control service end to end, over a real TCP socket against a
//! daemon whose every hardware dependency is a fake.

use std::net::{IpAddr, Ipv4Addr, SocketAddr, UdpSocket};
use std::sync::Arc;
use std::time::{Duration, Instant};

use prost::Message;
use tokio::sync::mpsc;
use tokio_stream::wrappers::ReceiverStream;
use tonic::transport::Channel;
use tonic::{Code, Request, Streaming};

use plutosky_streamd::chip::Chip;
use plutosky_streamd::control::proto::control_client::ControlClient;
use plutosky_streamd::control::proto::session_command::Command;
use plutosky_streamd::control::proto::session_event::Event;
use plutosky_streamd::control::proto::{self as pb, Direction, GainMode, SampleFormat};
use plutosky_streamd::control::{
    ControlService, DEFAULT_MAX_SESSIONS, DISCOVERY_PROBE, DiscoveryResponder,
    SESSION_METADATA_KEY, serve, serve_on,
};
use plutosky_streamd::daemon::{DAEMON_NAME, Daemon};
use plutosky_streamd::radio::{FakeRadio, Radio};
use plutosky_streamd::testing::{fake_daemon, fake_daemon_with_radio};

/// How long a test waits for a reply or an event before failing.
const REPLY_TIMEOUT: Duration = Duration::from_secs(5);
/// How long a test waits for status to report stream progress.
const STATUS_TIMEOUT: Duration = Duration::from_secs(3);
const HOST_PORT: u32 = 40000;

struct Fixture {
    address: SocketAddr,
    daemon: Arc<Daemon>,
}

async fn start_daemon() -> Fixture {
    start_daemon_with(FakeRadio::new()).await
}

async fn start_daemon_with(radio: FakeRadio) -> Fixture {
    let (daemon, _parts) = fake_daemon_with_radio(0, radio);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(serve_on(ControlService::new(daemon.clone()), listener));
    Fixture { address, daemon }
}

async fn connect(fixture: &Fixture) -> ControlClient<Channel> {
    ControlClient::connect(format!("http://{}", fixture.address))
        .await
        .expect("the daemon accepts the connection")
}

/// An open Session call. Dropping it ends the session.
struct Session {
    id: String,
    events: Streaming<pb::SessionEvent>,
    commands: mpsc::Sender<pb::SessionCommand>,
}

impl Session {
    async fn open(client: &mut ControlClient<Channel>) -> Self {
        let (commands, receiver) = mpsc::channel(4);
        commands
            .send(pb::SessionCommand {
                command: Some(Command::Start(pb::SessionStart {
                    client: "test".to_string(),
                })),
            })
            .await
            .unwrap();
        let mut events = client
            .session(ReceiverStream::new(receiver))
            .await
            .expect("the session opens")
            .into_inner();
        let id = match events.message().await.unwrap() {
            Some(pb::SessionEvent {
                event: Some(Event::Opened(opened)),
            }) => {
                assert_eq!(opened.status_interval_ms, 10);
                opened.session_id
            }
            other => panic!("the session did not open: {other:?}"),
        };
        Self {
            id,
            events,
            commands,
        }
    }

    fn req<T>(&self, message: T) -> Request<T> {
        let mut request = Request::new(message);
        request
            .metadata_mut()
            .insert(SESSION_METADATA_KEY, self.id.parse().unwrap());
        request
    }

    /// Waits for a status tick whose stream passes `ready`.
    async fn status_until(
        &mut self,
        stream_id: u32,
        ready: impl Fn(&pb::StreamStatus) -> bool,
    ) -> (u64, pb::StreamStatus) {
        let deadline = Instant::now() + STATUS_TIMEOUT;
        loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            let event = tokio::time::timeout(remaining, self.events.message())
                .await
                .expect("a status tick arrives in time")
                .unwrap()
                .expect("the session stays open");
            if let Some(Event::Status(tick)) = event.event
                && let Some(stream) = tick.streams.iter().find(|s| s.stream_id == stream_id)
                && ready(stream)
            {
                return (tick.ticks, stream.clone());
            }
        }
    }
}

/// Opens a session without panicking on refusal, for the session cap tests.
/// An accepted session's first event is left on the stream.
async fn try_open_session(client: &mut ControlClient<Channel>) -> Result<Session, tonic::Status> {
    let (commands, receiver) = mpsc::channel(4);
    commands
        .send(pb::SessionCommand {
            command: Some(Command::Start(pb::SessionStart {
                client: "test".to_string(),
            })),
        })
        .await
        .unwrap();
    let events = client
        .session(ReceiverStream::new(receiver))
        .await?
        .into_inner();
    Ok(Session {
        id: String::new(),
        events,
        commands,
    })
}

fn send_hello_packet(data_port: u32) {
    let socket = UdpSocket::bind(SocketAddr::from(([127, 0, 0, 1], 0))).unwrap();
    socket
        .send_to(&[], SocketAddr::from(([127, 0, 0, 1], data_port as u16)))
        .unwrap();
}

fn open_request(dir: Direction, chans: Vec<u32>) -> pb::OpenStreamRequest {
    pb::OpenStreamRequest {
        dir: dir as i32,
        chans,
        format: SampleFormat::Cs12 as i32,
        mtu: 1500,
        host_ip: "127.0.0.1".to_string(),
        host_port: HOST_PORT,
    }
}

fn channel(dir: Direction, chan: u32) -> pb::ChannelRef {
    pb::ChannelRef {
        dir: dir as i32,
        chan,
    }
}

async fn tx_rf_enabled(client: &mut ControlClient<Channel>) -> bool {
    client
        .get_sensors(pb::Empty {})
        .await
        .unwrap()
        .into_inner()
        .tx_rf_enabled
}

async fn tx_gain(client: &mut ControlClient<Channel>, chan: u32) -> f64 {
    client
        .get_gain(channel(Direction::Tx, chan))
        .await
        .unwrap()
        .into_inner()
        .db
}

/// Opens and starts a stream, returning its id.
async fn start_stream(
    client: &mut ControlClient<Channel>,
    session: &Session,
    request: pb::OpenStreamRequest,
) -> u32 {
    let opened = client
        .open_stream(session.req(request))
        .await
        .unwrap()
        .into_inner();
    send_hello_packet(opened.data_port);
    client
        .start_stream(session.req(pb::StartStreamRequest {
            stream_id: opened.stream_id,
            at_ticks: None,
        }))
        .await
        .unwrap();
    opened.stream_id
}

#[tokio::test(flavor = "multi_thread")]
async fn get_info_reports_what_the_board_can_do() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let info = client
        .get_info(pb::GetInfoRequest {
            client: "test".to_string(),
        })
        .await
        .unwrap()
        .into_inner();
    assert_eq!(info.channels, 2);
    assert_eq!(info.chip, "ad9361");
    assert_eq!(info.min_rate_hz, 520_834);
    assert_eq!(info.max_rate_hz, 30_720_000);
    assert_eq!(info.min_frequency_hz, 70_000_000);
    assert_eq!(info.max_frequency_hz, 6_000_000_000);
    assert_eq!(info.min_bandwidth_hz, 200_000);
    assert_eq!(info.max_bandwidth_hz, 56_000_000);
    assert!(info.tx_calibrated);
    assert_eq!(
        info.formats,
        vec![
            SampleFormat::Cs12 as i32,
            SampleFormat::Cs8 as i32,
            SampleFormat::Bfp8 as i32
        ]
    );
    assert_eq!(info.mtus, vec![1500]);
    assert_eq!(info.serial, fixture.daemon.identity().serial);
}

#[tokio::test(flavor = "multi_thread")]
async fn get_info_reports_the_ad9363_limits_when_configured_for_one() {
    let fixture = start_daemon_with(FakeRadio::with_chip(Chip::Ad9363)).await;
    let mut client = connect(&fixture).await;
    let info = client
        .get_info(pb::GetInfoRequest {
            client: "test".to_string(),
        })
        .await
        .unwrap()
        .into_inner();
    assert_eq!(info.chip, "ad9363");
    assert_eq!(info.min_frequency_hz, 325_000_000);
    assert_eq!(info.max_frequency_hz, 3_800_000_000);
    assert_eq!(info.min_bandwidth_hz, 200_000);
    assert_eq!(info.max_bandwidth_hz, 20_000_000);
}

#[tokio::test(flavor = "multi_thread")]
async fn transmit_streams_are_refused_until_the_lvds_interface_is_aligned() {
    let fixture = start_daemon_with(FakeRadio::new().with_tx_unaligned()).await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;
    let refused = client
        .open_stream(session.req(open_request(Direction::Tx, vec![0])))
        .await
        .unwrap_err();
    assert_eq!(refused.code(), Code::Unavailable);
    assert!(
        refused.message().contains("TX LVDS"),
        "{}",
        refused.message()
    );
    // Receive never depends on the transmit sweep.
    client
        .open_stream(session.req(open_request(Direction::Rx, vec![0])))
        .await
        .expect("receive opens with an unaligned transmit interface");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_jumbo_mtu_is_refused_on_a_standard_link() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;
    let mut request = open_request(Direction::Rx, vec![0]);
    request.mtu = 9000;
    let refused = client.open_stream(session.req(request)).await.unwrap_err();
    assert_eq!(refused.code(), Code::OutOfRange);
    assert!(
        refused.message().contains("MTU 9000"),
        "{}",
        refused.message()
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn every_radio_call_round_trips_and_reports_the_applied_value() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    let set = client
        .set_frequency(session.req(pb::SetFrequencyRequest {
            dir: Direction::Rx as i32,
            chan: 0,
            hz: 915_000_000,
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(set.hz, 915_000_000);
    let got = client
        .get_frequency(channel(Direction::Rx, 1))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(got.hz, 915_000_000, "one synthesizer per direction");

    let rate = client
        .set_sample_rate(session.req(pb::SetSampleRateRequest {
            hz: 15_360_000,
            dir: 0,
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(rate.hz, 15_360_000);
    assert_eq!(
        client
            .get_sample_rate(pb::Empty {})
            .await
            .unwrap()
            .into_inner()
            .hz,
        15_360_000
    );
    let too_fast = client
        .set_sample_rate(session.req(pb::SetSampleRateRequest {
            hz: 30_720_001,
            dir: 0,
        }))
        .await
        .unwrap_err();
    assert_eq!(too_fast.code(), Code::OutOfRange);

    let bandwidth = client
        .set_bandwidth(session.req(pb::SetBandwidthRequest {
            dir: Direction::Tx as i32,
            chan: 0,
            hz: 18_000_000,
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(bandwidth.hz, 18_000_000);
    assert_eq!(
        client
            .get_bandwidth(channel(Direction::Tx, 0))
            .await
            .unwrap()
            .into_inner()
            .hz,
        18_000_000
    );

    // Receive gain applies only in manual mode; automatic gain control owns
    // the gain while it runs, as on the part.
    let manual = client
        .set_gain_mode(session.req(pb::SetGainModeRequest {
            dir: Direction::Rx as i32,
            chan: 1,
            mode: GainMode::Manual as i32,
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(manual.mode, GainMode::Manual as i32);
    for (dir, chan, db) in [(Direction::Rx, 1, 42.0), (Direction::Tx, 0, 69.75)] {
        let set = client
            .set_gain(session.req(pb::SetGainRequest {
                dir: dir as i32,
                chan,
                db,
            }))
            .await
            .unwrap()
            .into_inner();
        assert_eq!(set.db, db);
        let got = client
            .get_gain(channel(dir, chan))
            .await
            .unwrap()
            .into_inner();
        assert_eq!(got.db, db);
    }
    let negative = client
        .set_gain(session.req(pb::SetGainRequest {
            dir: Direction::Tx as i32,
            chan: 0,
            db: -20.0,
        }))
        .await
        .unwrap_err();
    assert_eq!(negative.code(), Code::OutOfRange);
    assert_eq!(tx_gain(&mut client, 0).await, 69.75);

    let mode = client
        .set_gain_mode(session.req(pb::SetGainModeRequest {
            dir: Direction::Rx as i32,
            chan: 0,
            mode: GainMode::FastAttack as i32,
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(mode.mode, GainMode::FastAttack as i32);
    let antennas = client
        .list_antennas(pb::ListAntennasRequest {
            dir: Direction::Rx as i32,
        })
        .await
        .unwrap()
        .into_inner();
    assert_eq!(antennas.names, vec!["A_BALANCED"]);
    let antenna = client
        .set_antenna(session.req(pb::SetAntennaRequest {
            dir: Direction::Tx as i32,
            chan: 0,
            name: "A".to_string(),
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(antenna.name, "A");

    let sensors = client.get_sensors(pb::Empty {}).await.unwrap().into_inner();
    assert_eq!(sensors.rssi_dbfs.len(), 2);
    assert!(sensors.rx_lo_locked);
    assert!(sensors.tx_lo_locked);
}

#[tokio::test(flavor = "multi_thread")]
async fn hardware_time_is_set_and_read_back() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;
    let target = 1_000_000_000u64;
    let set = client
        .set_hardware_time(session.req(pb::HardwareTime { ticks: target }))
        .await
        .unwrap()
        .into_inner()
        .ticks;
    let read = client
        .get_hardware_time(pb::Empty {})
        .await
        .unwrap()
        .into_inner()
        .ticks;
    assert!(set >= target, "the clock is at or past what was loaded");
    assert!(read >= set, "the clock only moves forward");
    // The fake starts at 520 834 ticks a second, so a read taken a moment later
    // stays well inside that.
    assert!(read - target < 520_834, "read {read} ticks after {target}");
}

#[tokio::test(flavor = "multi_thread")]
async fn hardware_time_counts_at_the_tick_rate() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;
    for hz in [2_000_000, 10_000_000] {
        let rate = set_rate(&mut client, &session, None, hz).await.unwrap();
        let started = Instant::now();
        let first = client.get_hardware_time(pb::Empty {}).await.unwrap();
        tokio::time::sleep(Duration::from_millis(100)).await;
        let last = client.get_hardware_time(pb::Empty {}).await.unwrap();
        let counted = Duration::from_secs_f64(
            (last.into_inner().ticks - first.into_inner().ticks) as f64
                / f64::from(rate.tick_rate_hz),
        );
        assert!(
            (Duration::from_millis(90)..started.elapsed() + Duration::from_millis(10))
                .contains(&counted),
            "counted {counted:?} in 100 ms at {hz} Hz"
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn setting_hardware_accepts_echoed_or_unset_fir_fields_but_refuses_a_change() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    let loaded = client
        .get_hardware(pb::Empty {})
        .await
        .unwrap()
        .into_inner();
    assert_eq!(loaded.fir_taps.len(), 128);
    assert!(loaded.fir_factor > 0, "the rate planner loaded a factor");

    // Echoing what GetHardware returned while changing a writable field works.
    let mut echoed = loaded.clone();
    echoed.rfdc_tracking = !loaded.rfdc_tracking;
    let applied = client
        .set_hardware(session.req(echoed))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(applied.rfdc_tracking, !loaded.rfdc_tracking);
    assert_eq!(applied.fir_factor, loaded.fir_factor);
    assert_eq!(applied.fir_taps, loaded.fir_taps);

    // Leaving the FIR fields at their defaults (factor 0, no taps) means
    // "unset": they are ignored and the loaded FIR stays as it was.
    let applied = client
        .set_hardware(session.req(pb::HardwareState {
            rfdc_tracking: loaded.rfdc_tracking,
            bbdc_tracking: true,
            quadrature_tracking: true,
            tx_auto_cal: false,
            rate_governor: pb::RateGovernor::Nominal as i32,
            fir_factor: 0,
            fir_taps: Vec::new(),
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(applied.rfdc_tracking, loaded.rfdc_tracking);
    assert_eq!(applied.fir_factor, loaded.fir_factor);
    assert_eq!(applied.fir_taps, loaded.fir_taps);

    // Changing either read-only field is refused instead of silently ignored.
    let mut changed_factor = loaded.clone();
    changed_factor.rfdc_tracking = !loaded.rfdc_tracking;
    changed_factor.fir_factor = loaded.fir_factor + 2;
    let refused = client
        .set_hardware(session.req(changed_factor))
        .await
        .unwrap_err();
    assert_eq!(refused.code(), Code::InvalidArgument);
    assert!(
        refused.message().contains("read-only")
            && refused.message().contains("fir_factor")
            && refused.message().contains("fir_taps"),
        "unclear error: {}",
        refused.message()
    );

    let mut changed_taps = loaded.clone();
    changed_taps.fir_taps[0] = if loaded.fir_taps[0] == 0 { 1 } else { 0 };
    let refused = client
        .set_hardware(session.req(changed_taps))
        .await
        .unwrap_err();
    assert_eq!(refused.code(), Code::InvalidArgument);

    // Neither refused call applied its writable field either.
    let after = client
        .get_hardware(pb::Empty {})
        .await
        .unwrap()
        .into_inner();
    assert_eq!(after.rfdc_tracking, loaded.rfdc_tracking);
    assert_eq!(after.fir_factor, loaded.fir_factor);
    assert_eq!(after.fir_taps, loaded.fir_taps);
}

#[tokio::test(flavor = "multi_thread")]
async fn tx_rf_follows_running_streams_and_the_session() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;
    let set_gain = |session: &Session| {
        session.req(pb::SetGainRequest {
            dir: Direction::Tx as i32,
            chan: 0,
            db: 69.75,
        })
    };
    client.set_gain(set_gain(&session)).await.unwrap();
    assert!(!tx_rf_enabled(&mut client).await);

    let rx = start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    assert!(!tx_rf_enabled(&mut client).await);
    let tx = start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
    assert!(tx_rf_enabled(&mut client).await);
    client
        .stop_stream(session.req(pb::StreamRef { stream_id: rx }))
        .await
        .unwrap();
    assert!(tx_rf_enabled(&mut client).await);
    client
        .stop_stream(session.req(pb::StreamRef { stream_id: tx }))
        .await
        .unwrap();
    assert!(!tx_rf_enabled(&mut client).await);
    assert_eq!(tx_gain(&mut client, 0).await, 0.0);

    client.set_gain(set_gain(&session)).await.unwrap();
    client
        .start_stream(session.req(pb::StartStreamRequest {
            stream_id: tx,
            at_ticks: None,
        }))
        .await
        .unwrap();
    assert!(tx_rf_enabled(&mut client).await);

    drop(session);
    let deadline = Instant::now() + STATUS_TIMEOUT;
    while tx_rf_enabled(&mut client).await {
        assert!(
            Instant::now() < deadline,
            "ending the session must turn TX RF off"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert_eq!(tx_gain(&mut client, 0).await, 0.0);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_stream_opens_starts_reports_status_and_closes() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let mut session = Session::open(&mut client).await;

    let opened = client
        .open_stream(session.req(open_request(Direction::Rx, vec![0])))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(opened.samples_per_packet, 481);
    assert!(opened.window > 0);
    send_hello_packet(opened.data_port);
    client
        .start_stream(session.req(pb::StartStreamRequest {
            stream_id: opened.stream_id,
            at_ticks: None,
        }))
        .await
        .unwrap();

    let (ticks, status) = session
        .status_until(opened.stream_id, |status| status.produced > 0)
        .await;
    assert!(ticks > 0);
    assert!(status.error.is_empty());

    client
        .stop_stream(session.req(pb::StreamRef {
            stream_id: opened.stream_id,
        }))
        .await
        .unwrap();
    client
        .close_stream(session.req(pb::StreamRef {
            stream_id: opened.stream_id,
        }))
        .await
        .unwrap();
    let gone = client
        .stop_stream(session.req(pb::StreamRef {
            stream_id: opened.stream_id,
        }))
        .await
        .unwrap_err();
    assert_eq!(gone.code(), Code::NotFound);
}

#[tokio::test(flavor = "multi_thread")]
async fn the_status_interval_is_set_on_the_session() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let mut session = Session::open(&mut client).await;
    let stream_id = start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    session.status_until(stream_id, |_| true).await;

    session
        .commands
        .send(pb::SessionCommand {
            command: Some(Command::SetStatusInterval(pb::SetStatusInterval {
                interval_ms: 0,
            })),
        })
        .await
        .unwrap();
    let error = loop {
        match tokio::time::timeout(REPLY_TIMEOUT, session.events.message())
            .await
            .expect("the daemon answers the command")
        {
            Ok(Some(_)) => continue,
            Ok(None) => panic!("the session ended without an error"),
            Err(status) => break status,
        }
    };
    assert_eq!(error.code(), Code::OutOfRange);
}

#[tokio::test(flavor = "multi_thread")]
async fn above_the_two_channel_ceiling_only_channel_0_streams() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    let opened_before = client
        .open_stream(session.req(open_request(Direction::Rx, vec![0, 1])))
        .await
        .unwrap()
        .into_inner();
    let rate = client
        .set_sample_rate(session.req(pb::SetSampleRateRequest {
            hz: 20_000_000,
            dir: 0,
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(rate.hz, 20_000_000);

    send_hello_packet(opened_before.data_port);
    let start = client
        .start_stream(session.req(pb::StartStreamRequest {
            stream_id: opened_before.stream_id,
            at_ticks: None,
        }))
        .await
        .unwrap_err();
    assert_eq!(start.code(), Code::FailedPrecondition);
    let open = client
        .open_stream(session.req(open_request(Direction::Tx, vec![1])))
        .await
        .unwrap_err();
    assert_eq!(open.code(), Code::FailedPrecondition);
    assert!(open.message().contains("channel 1"), "{}", open.message());
    start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn both_channels_stream_again_at_the_two_channel_ceiling() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;
    for hz in [20_000_000, 15_360_000] {
        client
            .set_sample_rate(session.req(pb::SetSampleRateRequest { hz, dir: 0 }))
            .await
            .unwrap();
    }
    start_stream(
        &mut client,
        &session,
        open_request(Direction::Rx, vec![0, 1]),
    )
    .await;
}

#[tokio::test(flavor = "multi_thread")]
async fn the_sample_rate_cannot_change_while_a_stream_runs() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;
    let mut request = open_request(Direction::Rx, vec![0, 1]);
    request.format = SampleFormat::Cs8 as i32;
    request.mtu = 1500;
    let stream_id = start_stream(&mut client, &session, request).await;

    let busy = client
        .set_sample_rate(session.req(pb::SetSampleRateRequest {
            hz: 5_000_000,
            dir: 0,
        }))
        .await
        .unwrap_err();
    assert_eq!(busy.code(), Code::FailedPrecondition);

    client
        .stop_stream(session.req(pb::StreamRef { stream_id }))
        .await
        .unwrap();
    let rate = client
        .set_sample_rate(session.req(pb::SetSampleRateRequest {
            hz: 5_000_000,
            dir: 0,
        }))
        .await
        .unwrap()
        .into_inner();
    assert_eq!(rate.hz, 5_000_000);
}

#[tokio::test(flavor = "multi_thread")]
async fn the_rate_in_force_can_be_set_again_while_a_stream_runs() {
    for (running, other) in [
        (Direction::Rx, Direction::Tx),
        (Direction::Tx, Direction::Rx),
    ] {
        let fixture = start_daemon().await;
        let mut client = connect(&fixture).await;
        let session = Session::open(&mut client).await;
        set_rate(&mut client, &session, Some(running), 5_000_000)
            .await
            .unwrap();
        start_stream(&mut client, &session, open_request(running, vec![0])).await;

        for dir in [Some(other), Some(running), None] {
            let rate = set_rate(&mut client, &session, dir, 5_000_000)
                .await
                .unwrap();
            assert_eq!((rate.rx_hz, rate.tx_hz), (5_000_000, 5_000_000));
            let busy = set_rate(&mut client, &session, dir, 4_000_000)
                .await
                .unwrap_err();
            assert_eq!(busy.code(), Code::FailedPrecondition);
        }
        start_stream(&mut client, &session, open_request(other, vec![0])).await;
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn setting_the_rate_in_force_counts_as_a_request_for_it() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    // Both directions run at 4 MS/s, which replaced the receive rate.
    for (dir, hz) in [(Direction::Rx, 10_000_000), (Direction::Tx, 4_000_000)] {
        set_rate(&mut client, &session, Some(dir), hz)
            .await
            .unwrap();
    }
    let tx = start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
    let busy = set_rate(&mut client, &session, Some(Direction::Rx), 10_000_000)
        .await
        .unwrap_err();
    assert_eq!(busy.code(), Code::FailedPrecondition);
    set_rate(&mut client, &session, Some(Direction::Rx), 4_000_000)
        .await
        .unwrap();
    let rx = start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;

    // The receive rate stays when only the transmit rate changes later.
    for stream_id in [tx, rx] {
        client
            .stop_stream(session.req(pb::StreamRef { stream_id }))
            .await
            .unwrap();
    }
    let rate = set_rate(&mut client, &session, Some(Direction::Tx), 8_000_000)
        .await
        .unwrap();
    assert_eq!((rate.rx_hz, rate.tx_hz), (4_000_000, 8_000_000));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_rate_the_part_settles_below_can_be_set_again_while_a_stream_runs() {
    let (daemon, _parts) = fake_daemon_with_radio(0, FakeRadio::settling_low(1));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(serve_on(ControlService::new(daemon.clone()), listener));
    let fixture = Fixture { address, daemon };
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    set_rate(&mut client, &session, Some(Direction::Rx), 2_083_340)
        .await
        .unwrap();
    let rx = start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    // As requested, and as read back.
    for (dir, hz) in [
        (None, 2_083_340),
        (None, 2_083_339),
        (Some(Direction::Tx), 2_083_340),
        (Some(Direction::Tx), 2_083_339),
    ] {
        let rate = set_rate(&mut client, &session, dir, hz).await.unwrap();
        assert_eq!((rate.rx_hz, rate.tx_hz), (2_083_339, 2_083_339));
    }
    client
        .stop_stream(session.req(pb::StreamRef { stream_id: rx }))
        .await
        .unwrap();
    // Neither request may leave the directions planned a hertz apart, which
    // has no common radio rate and would replace one of them.
    set_rate(&mut client, &session, Some(Direction::Rx), 2_083_340)
        .await
        .unwrap();
    start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_rate_read_back_goes_with_the_other_direction() {
    // Each case ends with a rate as it was read back, or with one that only
    // goes with the settled rate of the other direction.
    for steps in [
        // Read from the other direction.
        vec![
            (Direction::Rx, 2_083_340),
            (Direction::Tx, 4_166_680),
            (Direction::Rx, 4_166_679),
        ],
        // Saved, changed and restored, twice.
        vec![
            (Direction::Rx, 2_083_340),
            (Direction::Tx, 2_083_340),
            (Direction::Rx, 1_041_670),
            (Direction::Rx, 2_083_339),
            (Direction::Rx, 1_041_670),
            (Direction::Rx, 2_083_339),
        ],
        vec![
            (Direction::Rx, 2_083_340),
            (Direction::Tx, 1_041_670),
            (Direction::Rx, 1_041_670),
            (Direction::Rx, 2_083_339),
        ],
        vec![(Direction::Rx, 2_083_341), (Direction::Tx, 4_166_680)],
        // The directions had different rates before.
        vec![
            (Direction::Tx, 6_250_020),
            (Direction::Rx, 4_166_680),
            (Direction::Tx, 4_166_679),
        ],
    ] {
        let (daemon, _parts) = fake_daemon_with_radio(0, FakeRadio::settling_low(1));
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        tokio::spawn(serve_on(ControlService::new(daemon.clone()), listener));
        let fixture = Fixture { address, daemon };
        let mut client = connect(&fixture).await;
        let session = Session::open(&mut client).await;
        for (dir, hz) in steps {
            let rate = set_rate(&mut client, &session, Some(dir), hz)
                .await
                .unwrap();
            assert!(rate.hz.abs_diff(hz) <= 1, "asked {hz}, got {}", rate.hz);
        }
        start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
        start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_rate_an_earlier_session_set_can_be_set_again_while_a_stream_runs() {
    let (daemon, _parts) = fake_daemon_with_radio(0, FakeRadio::settling_low(1));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(serve_on(ControlService::new(daemon.clone()), listener));
    let fixture = Fixture { address, daemon };
    let mut client = connect(&fixture).await;
    let earlier = Session::open(&mut client).await;
    set_rate(&mut client, &earlier, None, 2_083_340)
        .await
        .unwrap();

    let session = Session::open(&mut client).await;
    start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    set_rate(&mut client, &session, Some(Direction::Tx), 2_083_340)
        .await
        .unwrap();
}

#[tokio::test(flavor = "multi_thread")]
async fn the_start_up_rate_can_be_set_again_while_a_stream_runs() {
    let mut radio = FakeRadio::settling_low(1);
    radio.set_sample_rates(2_083_340, 2_083_340).unwrap();
    let fixture = start_daemon_with(radio).await;
    fixture.daemon.record_start_rate(2_083_340);
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;
    start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    // As on the command line, and as read back.
    for hz in [2_083_340, 2_083_339] {
        let rate = set_rate(&mut client, &session, None, hz).await.unwrap();
        assert_eq!((rate.rx_hz, rate.tx_hz), (2_083_339, 2_083_339));
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_rate_read_back_can_be_set_for_the_other_direction() {
    let (daemon, _parts) = fake_daemon_with_radio(0, FakeRadio::settling_low(1));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(serve_on(ControlService::new(daemon.clone()), listener));
    let fixture = Fixture { address, daemon };
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    let rx = set_rate(&mut client, &session, Some(Direction::Rx), 2_083_340)
        .await
        .unwrap();
    for dir in [Some(Direction::Tx), Some(Direction::Rx), None] {
        let rate = set_rate(&mut client, &session, dir, rx.hz).await.unwrap();
        assert_eq!((rate.rx_hz, rate.tx_hz), (2_083_339, 2_083_339));
    }
    start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
}

async fn set_rate(
    client: &mut ControlClient<Channel>,
    session: &Session,
    dir: Option<Direction>,
    hz: u32,
) -> Result<pb::SampleRateReply, tonic::Status> {
    let dir = dir.map_or(0, |dir| dir as i32);
    client
        .set_sample_rate(session.req(pb::SetSampleRateRequest { hz, dir }))
        .await
        .map(tonic::Response::into_inner)
}

#[tokio::test(flavor = "multi_thread")]
async fn each_direction_takes_its_own_sample_rate() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    // A direction the session has not set follows the one it sets.
    let rx = set_rate(&mut client, &session, Some(Direction::Rx), 7_680_000)
        .await
        .unwrap();
    assert_eq!(
        (rx.hz, rx.rx_hz, rx.tx_hz),
        (7_680_000, 7_680_000, 7_680_000)
    );
    assert_eq!(rx.tick_rate_hz, 7_680_000);

    let tx = set_rate(&mut client, &session, Some(Direction::Tx), 15_360_000)
        .await
        .unwrap();
    assert_eq!(
        (tx.hz, tx.rx_hz, tx.tx_hz),
        (15_360_000, 7_680_000, 15_360_000)
    );
    assert_eq!(tx.tick_rate_hz, 15_360_000);
    assert_eq!((tx.rx_ticks_per_sample, tx.tx_ticks_per_sample), (2, 1));

    // Rates that are not multiples of each other share a faster radio rate.
    let rx = set_rate(&mut client, &session, Some(Direction::Rx), 3_840_000)
        .await
        .unwrap();
    assert_eq!((rx.rx_hz, rx.tx_hz), (3_840_000, 15_360_000));
    let tx = set_rate(&mut client, &session, Some(Direction::Tx), 5_760_000)
        .await
        .unwrap();
    assert_eq!(tx.tick_rate_hz, 11_520_000);
    assert_eq!((tx.rx_ticks_per_sample, tx.tx_ticks_per_sample), (3, 2));

    let got = client
        .get_sample_rate(pb::Empty {})
        .await
        .unwrap()
        .into_inner();
    assert_eq!(
        (got.hz, got.rx_hz, got.tx_hz),
        (3_840_000, 3_840_000, 5_760_000)
    );

    start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_rate_with_no_common_radio_rate_replaces_the_other_direction() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    set_rate(&mut client, &session, Some(Direction::Rx), 10_000_000)
        .await
        .unwrap();
    let tx = set_rate(&mut client, &session, Some(Direction::Tx), 4_000_000)
        .await
        .unwrap();
    assert_eq!((tx.rx_hz, tx.tx_hz), (4_000_000, 4_000_000));

    let refused = client
        .open_stream(session.req(open_request(Direction::Rx, vec![0])))
        .await
        .unwrap_err();
    assert_eq!(refused.code(), Code::FailedPrecondition);
    assert!(
        refused.message().contains("10000000") && refused.message().contains("4000000"),
        "{}",
        refused.message()
    );
    start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_replaced_rate_is_forgotten_once_the_directions_have_rates_that_go_together() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    // The second rate replaces the receive rate, and the third one goes with
    // the receive rate again.
    for (dir, hz) in [
        (Direction::Rx, 10_000_000),
        (Direction::Tx, 4_000_000),
        (Direction::Tx, 5_000_000),
    ] {
        set_rate(&mut client, &session, Some(dir), hz)
            .await
            .unwrap();
    }
    let rate = client.get_sample_rate(pb::Empty {}).await.unwrap();
    let rate = rate.into_inner();
    assert_eq!((rate.rx_hz, rate.tx_hz), (10_000_000, 5_000_000));
    start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_rate_the_part_settles_below_keeps_the_other_direction_on_it() {
    let (daemon, _parts) = fake_daemon_with_radio(0, FakeRadio::settling_low(1));
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(serve_on(ControlService::new(daemon.clone()), listener));
    let fixture = Fixture { address, daemon };
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    for dir in [Direction::Rx, Direction::Tx, Direction::Rx] {
        let rate = set_rate(&mut client, &session, Some(dir), 2_083_340)
            .await
            .unwrap();
        assert_eq!((rate.rx_hz, rate.tx_hz), (2_083_339, 2_083_339));
    }
    start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn setting_a_replaced_rate_again_lets_its_streams_run() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    for (dir, hz) in [
        (Direction::Rx, 7_680_000),
        (Direction::Tx, 15_360_000),
        (Direction::Rx, 10_000_000),
        (Direction::Tx, 10_000_000),
    ] {
        set_rate(&mut client, &session, Some(dir), hz)
            .await
            .unwrap();
    }
    let got = client
        .get_sample_rate(pb::Empty {})
        .await
        .unwrap()
        .into_inner();
    assert_eq!((got.rx_hz, got.tx_hz), (10_000_000, 10_000_000));
    start_stream(&mut client, &session, open_request(Direction::Rx, vec![0])).await;
    start_stream(&mut client, &session, open_request(Direction::Tx, vec![0])).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn hardware_time_keeps_its_time_of_day_across_a_tick_rate_change() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    set_rate(&mut client, &session, None, 5_000_000)
        .await
        .unwrap();
    client
        .set_hardware_time(session.req(pb::HardwareTime { ticks: 50_000_000 }))
        .await
        .unwrap();
    let rate = set_rate(&mut client, &session, None, 10_000_000)
        .await
        .unwrap();
    assert_eq!(rate.tick_rate_hz, 10_000_000);
    let ticks = client
        .get_hardware_time(pb::Empty {})
        .await
        .unwrap()
        .into_inner()
        .ticks;
    // Ten seconds on the old timebase, plus however long the calls took.
    assert!((100_000_000..120_000_000).contains(&ticks), "{ticks}");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_failed_rate_change_invalidates_the_interface_until_the_rate_is_set_again() {
    let fixture = start_daemon_with(FakeRadio::failing_rate_change_once()).await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    let failed = set_rate(&mut client, &session, None, 7_680_000)
        .await
        .unwrap_err();
    assert_eq!(failed.code(), Code::Unavailable);

    // Rate-dependent calls fail cleanly instead of reading a mixed state.
    let rate = client.get_sample_rate(pb::Empty {}).await.unwrap_err();
    assert_eq!(rate.code(), Code::Unavailable);
    let bandwidth = client
        .set_bandwidth(session.req(pb::SetBandwidthRequest {
            dir: Direction::Rx as i32,
            chan: 0,
            hz: 10_000_000,
        }))
        .await
        .unwrap_err();
    assert_eq!(bandwidth.code(), Code::Unavailable);
    let open = client
        .open_stream(session.req(open_request(Direction::Rx, vec![0])))
        .await
        .unwrap_err();
    assert_eq!(open.code(), Code::Unavailable);

    // The next rate request redoes the change and the interface is usable.
    let recovered = set_rate(&mut client, &session, None, 7_680_000)
        .await
        .unwrap();
    assert_eq!((recovered.rx_hz, recovered.tx_hz), (7_680_000, 7_680_000));
    let rate = client
        .get_sample_rate(pb::Empty {})
        .await
        .unwrap()
        .into_inner();
    assert_eq!(rate.rx_hz, 7_680_000);
    let opened = client
        .open_stream(session.req(open_request(Direction::Rx, vec![0])))
        .await
        .unwrap()
        .into_inner();
    assert!(opened.window > 0);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_failed_rate_request_does_not_plan_the_next_request() {
    let fixture = start_daemon_with(FakeRadio::failing_rate_change_once()).await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    assert_eq!(
        set_rate(&mut client, &session, None, 7_680_000)
            .await
            .unwrap_err()
            .code(),
        Code::Unavailable
    );
    // The failed request asked for 7.68 MHz. The retry asks only for receive
    // at 3.84 MHz, so transmit must follow to 3.84 MHz rather than keeping the
    // rate the failed call asked for.
    let rate = set_rate(&mut client, &session, Some(Direction::Rx), 3_840_000)
        .await
        .unwrap();
    assert_eq!((rate.rx_hz, rate.tx_hz), (3_840_000, 3_840_000));
}

#[tokio::test(flavor = "multi_thread")]
async fn bad_requests_say_what_was_wrong() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let session = Session::open(&mut client).await;

    let no_session = client
        .set_frequency(pb::SetFrequencyRequest {
            dir: Direction::Rx as i32,
            chan: 0,
            hz: 915_000_000,
        })
        .await
        .unwrap_err();
    assert_eq!(no_session.code(), Code::FailedPrecondition);
    assert!(no_session.message().contains(SESSION_METADATA_KEY));

    let mut stale = Request::new(pb::SetLoopbackRequest { on: true });
    stale
        .metadata_mut()
        .insert(SESSION_METADATA_KEY, "12345".parse().unwrap());
    let stale = client.set_loopback(stale).await.unwrap_err();
    assert_eq!(stale.code(), Code::FailedPrecondition);

    let missing_channel = client
        .get_gain(channel(Direction::Rx, 7))
        .await
        .unwrap_err();
    assert_eq!(missing_channel.code(), Code::NotFound);

    let no_direction = client
        .get_bandwidth(pb::ChannelRef { dir: 0, chan: 0 })
        .await
        .unwrap_err();
    assert_eq!(no_direction.code(), Code::InvalidArgument);

    let mut no_format = open_request(Direction::Rx, vec![0]);
    no_format.format = SampleFormat::Unspecified as i32;
    let no_format = client
        .open_stream(session.req(no_format))
        .await
        .unwrap_err();
    assert_eq!(no_format.code(), Code::InvalidArgument);

    for chans in [vec![], vec![1, 0], vec![0, 0], vec![1, 1]] {
        let bad_channels = client
            .open_stream(session.req(open_request(Direction::Rx, chans.clone())))
            .await
            .unwrap_err();
        assert_eq!(bad_channels.code(), Code::InvalidArgument, "{chans:?}");
        assert!(bad_channels.message().contains("channel"));
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn the_first_session_message_must_be_session_start() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let (commands, receiver) = mpsc::channel(1);
    commands
        .send(pb::SessionCommand {
            command: Some(Command::SetStatusInterval(pb::SetStatusInterval {
                interval_ms: 10,
            })),
        })
        .await
        .unwrap();
    let error = client
        .session(ReceiverStream::new(receiver))
        .await
        .unwrap_err();
    assert_eq!(error.code(), Code::InvalidArgument);
}

#[tokio::test(flavor = "multi_thread")]
async fn the_session_limit_refuses_extra_sessions_until_one_closes() {
    let (daemon, _parts) = fake_daemon(0);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(serve_on(
        ControlService::new(daemon.clone()).with_max_sessions(2),
        listener,
    ));
    let fixture = Fixture { address, daemon };
    let mut client = connect(&fixture).await;

    let first = Session::open(&mut client).await;
    let second = Session::open(&mut client).await;
    let refused = match try_open_session(&mut client).await {
        Ok(_) => panic!("the third session was accepted"),
        Err(error) => error,
    };
    assert_eq!(refused.code(), Code::ResourceExhausted);
    assert!(
        refused.message().contains("2 control sessions"),
        "unclear error: {}",
        refused.message()
    );

    // Closing one session frees its slot for the next client.
    drop(first);
    let deadline = Instant::now() + REPLY_TIMEOUT;
    let third = loop {
        match try_open_session(&mut client).await {
            Ok(session) => break session,
            Err(error) => {
                assert_eq!(error.code(), Code::ResourceExhausted);
                assert!(
                    Instant::now() < deadline,
                    "the closed session never freed its slot"
                );
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        }
    };
    drop(second);
    drop(third);
}

#[tokio::test(flavor = "multi_thread")]
async fn zero_max_sessions_allows_any_number_of_sessions() {
    let (daemon, _parts) = fake_daemon(0);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    tokio::spawn(serve_on(
        ControlService::new(daemon.clone()).with_max_sessions(0),
        listener,
    ));
    let fixture = Fixture { address, daemon };
    let mut client = connect(&fixture).await;

    let mut sessions = Vec::new();
    for _ in 0..DEFAULT_MAX_SESSIONS + 2 {
        sessions.push(Session::open(&mut client).await);
    }
    assert_eq!(sessions.len(), DEFAULT_MAX_SESSIONS + 2);
    drop(sessions);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_second_session_waits_for_a_running_stream_then_takes_over() {
    let fixture = start_daemon().await;
    let mut client = connect(&fixture).await;
    let first = Session::open(&mut client).await;
    let second = Session::open(&mut client).await;
    let stream_id = start_stream(&mut client, &first, open_request(Direction::Rx, vec![0])).await;

    let busy = client
        .set_loopback(second.req(pb::SetLoopbackRequest { on: true }))
        .await
        .unwrap_err();
    assert_eq!(busy.code(), Code::FailedPrecondition);

    client
        .stop_stream(first.req(pb::StreamRef { stream_id }))
        .await
        .unwrap();
    client
        .set_loopback(second.req(pb::SetLoopbackRequest { on: true }))
        .await
        .expect("an idle controller gives way");
    let gone = client
        .stop_stream(first.req(pb::StreamRef { stream_id }))
        .await
        .unwrap_err();
    assert_eq!(
        gone.code(),
        Code::NotFound,
        "the takeover closed the first session's stream"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn read_only_calls_need_no_session() {
    let fixture = start_daemon().await;
    let mut first = connect(&fixture).await;
    let mut second = connect(&fixture).await;
    assert!(first.get_sample_rate(pb::Empty {}).await.is_ok());
    assert!(second.get_hardware_time(pb::Empty {}).await.is_ok());
}

#[tokio::test(flavor = "multi_thread")]
async fn the_control_service_binds_the_requested_address() {
    let (daemon, _parts) = fake_daemon(0);
    // Reserve an ephemeral port and release it so the test knows where to
    // connect; any other process taking it in between fails the connect.
    let probe = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let port = probe.local_addr().unwrap().port();
    drop(probe);
    tokio::spawn(serve(
        ControlService::new(daemon.clone()),
        IpAddr::V4(Ipv4Addr::LOCALHOST),
        port,
    ));
    let deadline = Instant::now() + REPLY_TIMEOUT;
    let mut client = loop {
        if let Ok(client) = ControlClient::connect(format!("http://127.0.0.1:{port}")).await {
            break client;
        }
        assert!(
            Instant::now() < deadline,
            "the service never listened on 127.0.0.1:{port}"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    };
    let info = client
        .get_info(pb::GetInfoRequest {
            client: "test".to_string(),
        })
        .await
        .unwrap()
        .into_inner();
    assert_eq!(info.serial, daemon.identity().serial);
}

#[test]
fn a_discovery_probe_is_answered_with_the_boards_identity() {
    let (daemon, _parts) = fake_daemon(30000);
    let responder = DiscoveryResponder::bind(daemon.clone(), IpAddr::V4(Ipv4Addr::LOCALHOST), 0)
        .expect("the port binds");
    let address = responder.local_addr().unwrap();
    assert_eq!(address.ip(), IpAddr::V4(Ipv4Addr::LOCALHOST));
    std::thread::spawn(move || {
        let _ = responder.run();
    });

    let probe = UdpSocket::bind(SocketAddr::from(([127, 0, 0, 1], 0))).unwrap();
    probe.set_read_timeout(Some(REPLY_TIMEOUT)).unwrap();
    probe
        .send_to(
            DISCOVERY_PROBE,
            SocketAddr::from(([127, 0, 0, 1], address.port())),
        )
        .unwrap();
    let mut buffer = [0u8; 512];
    let (len, _) = probe.recv_from(&mut buffer).expect("the daemon answers");
    let reply = pb::DiscoveryReply::decode(&buffer[..len]).unwrap();
    assert_eq!(reply.name, DAEMON_NAME);
    assert_eq!(reply.control_port, 30000);
    assert_eq!(reply.serial, daemon.identity().serial);
    assert_eq!(reply.mac, daemon.identity().mac.to_string());
    assert!(!reply.version.is_empty());
}

/// The sockets of this process that are connected to `peer`.
#[cfg(target_os = "linux")]
fn sockets_connected_to(peer: SocketAddr) -> Vec<i32> {
    let is_connected_to = |fd: &i32| {
        // SAFETY: an all-zero address is valid, and the call writes at most
        // `length` bytes of it.
        let (rc, address) = unsafe {
            let mut address: libc::sockaddr_in = std::mem::zeroed();
            let mut length = std::mem::size_of_val(&address) as libc::socklen_t;
            let rc = libc::getpeername(*fd, (&raw mut address).cast(), &mut length);
            (rc, address)
        };
        rc == 0
            && i32::from(address.sin_family) == libc::AF_INET
            && u16::from_be(address.sin_port) == peer.port()
    };
    std::fs::read_dir("/proc/self/fd")
        .unwrap()
        .filter_map(|entry| entry.unwrap().file_name().to_str()?.parse().ok())
        .filter(is_connected_to)
        .collect()
}

#[cfg(target_os = "linux")]
#[tokio::test]
async fn replies_leave_without_waiting_for_an_acknowledgement() {
    // With Nagle's algorithm a reply that follows a status report waits for the
    // client's delayed acknowledgement, about 40 ms.
    let fixture = start_daemon().await;
    let stream = std::net::TcpStream::connect(fixture.address).unwrap();
    let client = stream.local_addr().unwrap();
    let deadline = Instant::now() + REPLY_TIMEOUT;
    loop {
        for fd in sockets_connected_to(client) {
            let mut nodelay: libc::c_int = 0;
            let mut length = std::mem::size_of_val(&nodelay) as libc::socklen_t;
            // SAFETY: nodelay and its length are live locals.
            let rc = unsafe {
                libc::getsockopt(
                    fd,
                    libc::IPPROTO_TCP,
                    libc::TCP_NODELAY,
                    (&raw mut nodelay).cast(),
                    &mut length,
                )
            };
            if rc == 0 && nodelay != 0 {
                return;
            }
        }
        assert!(
            Instant::now() < deadline,
            "the accepted socket has no TCP_NODELAY"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}
