//! Radio control between sessions, driven on the daemon directly.

use std::net::{Ipv4Addr, SocketAddr, UdpSocket};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::time::Duration;

use plutosky_streamd::control::ErrorCode;
use plutosky_streamd::daemon::{Daemon, SessionId};
use plutosky_streamd::radio::{Direction, GainControlMode};
use plutosky_streamd::stream::StreamRequest;
use plutosky_streamd::stream::format::{Mtu, WireFormat};
use plutosky_streamd::testing::fake_daemon;

const ROUNDS: usize = 2000;
const DEADLOCK_TIMEOUT: Duration = Duration::from_secs(20);

#[test]
fn status_ticks_and_takeovers_from_two_sessions_do_not_deadlock() {
    let (daemon, _parts) = fake_daemon(0);
    let stop = Arc::new(AtomicBool::new(false));
    let ticker = {
        let daemon = daemon.clone();
        let stop = stop.clone();
        std::thread::spawn(move || {
            while !stop.load(Ordering::Relaxed) {
                let _ = daemon.status(1);
                let _ = daemon.status(2);
            }
        })
    };
    let (done, finished) = mpsc::channel();
    let claimer = {
        let daemon = daemon.clone();
        std::thread::spawn(move || {
            for round in 0..ROUNDS {
                let session = 1 + (round % 2) as u64;
                daemon
                    .set_loopback(session, true)
                    .expect("an idle controller gives way");
            }
            done.send(()).unwrap();
        })
    };
    let result = finished.recv_timeout(DEADLOCK_TIMEOUT);
    stop.store(true, Ordering::Relaxed);
    assert!(result.is_ok(), "status and a takeover deadlocked");
    claimer.join().unwrap();
    ticker.join().unwrap();
}

fn request(direction: Direction, channels: Vec<usize>) -> StreamRequest {
    StreamRequest {
        direction,
        channels,
        format: WireFormat::Cs12,
        mtu: Mtu::Standard,
        host_ip: Ipv4Addr::LOCALHOST,
        host_port: 40_000,
    }
}

/// Opens a stream for `session` and sends the packet its start waits for.
fn open(daemon: &Daemon, session: SessionId, direction: Direction) -> u32 {
    let opened = daemon
        .open_stream(session, request(direction, vec![0]))
        .expect("the stream opens");
    let hello = UdpSocket::bind(SocketAddr::from(([127, 0, 0, 1], 0))).unwrap();
    hello
        .send_to(&[], SocketAddr::from(([127, 0, 0, 1], opened.data_port)))
        .unwrap();
    opened.stream_id
}

#[test]
fn a_call_that_can_only_fail_leaves_another_sessions_streams_open() {
    let (daemon, _parts) = fake_daemon(0);
    let old = open(&daemon, 1, Direction::Rx);
    let current = open(&daemon, 2, Direction::Rx);

    // The first session cleans up late, and asks for things there are not.
    let (rx, missing) = (Direction::Rx, 7);
    for (error, code) in [
        (daemon.start_stream(1, old, None).err(), ErrorCode::NotFound),
        (daemon.stop_stream(1, old).err(), ErrorCode::NotFound),
        (daemon.close_stream(1, old).err(), ErrorCode::NotFound),
        (
            daemon.set_frequency(1, rx, missing, 100_000_000).err(),
            ErrorCode::NotFound,
        ),
        (
            daemon.set_gain(1, rx, missing, 10.0).err(),
            ErrorCode::NotFound,
        ),
        (
            daemon.set_frequency(1, rx, 0, 1).err(),
            ErrorCode::OutOfRange,
        ),
        (
            daemon.set_bandwidth(1, rx, 0, 1).err(),
            ErrorCode::OutOfRange,
        ),
        (
            daemon.set_gain(1, Direction::Tx, 0, 500.0).err(),
            ErrorCode::OutOfRange,
        ),
        (
            daemon
                .set_gain_mode(1, Direction::Tx, 0, GainControlMode::Manual)
                .err(),
            ErrorCode::Radio,
        ),
        (
            daemon.set_antenna(1, rx, 0, "XYZ").err(),
            ErrorCode::NotFound,
        ),
        (
            daemon.set_sample_rate(1, None, 1).err(),
            ErrorCode::OutOfRange,
        ),
        (
            daemon.open_stream(1, request(rx, vec![1, 0])).err(),
            ErrorCode::BadRequest,
        ),
    ] {
        assert_eq!(error.expect("the call fails").code, code);
    }

    daemon
        .start_stream(2, current, None)
        .expect("the second session still has its stream");
    let busy = daemon.stop_stream(1, old).unwrap_err();
    assert_eq!(busy.code, ErrorCode::Busy);
}

#[test]
fn a_rate_request_of_an_earlier_session_refuses_no_stream() {
    let (daemon, _parts) = fake_daemon(0);
    // The two have no common radio rate, so the second replaces the first.
    for (direction, hz) in [(Direction::Rx, 10_000_000), (Direction::Tx, 4_000_000)] {
        daemon.set_sample_rate(1, Some(direction), hz).unwrap();
    }
    let refused = daemon.open_stream(1, request(Direction::Rx, vec![0]));
    assert_eq!(refused.unwrap_err().code, ErrorCode::Busy);
    daemon.release_control(1);

    let stream_id = open(&daemon, 2, Direction::Rx);
    daemon
        .start_stream(2, stream_id, None)
        .expect("the second session set no rate");
}

#[test]
fn the_loopback_ends_with_the_control_of_the_session_that_set_it() {
    let (daemon, _parts) = fake_daemon(0);
    let loopback_on = || daemon.describe_radio().contains("loopback on");

    daemon.set_loopback(1, true).unwrap();
    assert!(loopback_on());
    daemon.release_control(1);
    assert!(!loopback_on(), "the session ended");

    daemon.set_loopback(1, true).unwrap();
    daemon
        .set_frequency(2, Direction::Rx, 0, 100_000_000)
        .unwrap();
    assert!(!loopback_on(), "another session took control");

    daemon.set_loopback(2, true).unwrap();
    daemon
        .set_frequency(2, Direction::Rx, 0, 200_000_000)
        .unwrap();
    daemon.release_control(1);
    assert!(loopback_on(), "the session in control keeps it");
}

#[test]
fn only_a_transmit_stream_that_ends_mutes_the_transmitter() {
    const GAIN_DB: f64 = 60.0;
    let (daemon, parts) = fake_daemon(0);
    let set_gain = || {
        for channel in 0..2 {
            daemon.set_gain(1, Direction::Tx, channel, GAIN_DB).unwrap();
        }
    };
    let gains = || [0, 1].map(|channel| daemon.gain(Direction::Tx, channel).unwrap());

    set_gain();
    let rx = open(&daemon, 1, Direction::Rx);
    daemon.start_stream(1, rx, None).unwrap();
    assert!(daemon.start_stream(1, rx, None).is_err(), "it runs already");
    daemon.stop_stream(1, rx).unwrap();
    daemon.close_stream(1, rx).unwrap();
    for gone in [daemon.stop_stream(1, rx), daemon.close_stream(1, rx)] {
        assert_eq!(gone.unwrap_err().code, ErrorCode::NotFound);
    }
    assert_eq!(gains(), [GAIN_DB; 2]);

    let tx = open(&daemon, 1, Direction::Tx);
    daemon.start_stream(1, tx, None).unwrap();
    assert_eq!(gains(), [GAIN_DB; 2]);
    parts.slots.fail_next_steer_disable();
    assert!(daemon.stop_stream(1, tx).is_err());
    assert_eq!(gains(), [0.0; 2], "after a stop that failed");
    set_gain();
    daemon.close_stream(1, tx).unwrap();
    assert_eq!(gains(), [0.0; 2], "after a close");

    let tx = open(&daemon, 1, Direction::Tx);
    daemon.start_stream(1, tx, None).unwrap();
    set_gain();
    daemon.stop_stream(1, tx).unwrap();
    assert_eq!(gains(), [0.0; 2], "after a stop");
}
