//! What opening and starting a stream writes to the gateware.
//!
//! The expected frame template is assembled here from `docs/wire-formats.md`
//! rather than from the daemon's own builder, so the two have to agree by
//! construction and not by sharing code.

use std::net::{Ipv4Addr, SocketAddr, UdpSocket};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use plutosky_streamd::control::{ApiError, ErrorCode};
use plutosky_streamd::csr::FakeBus;
use plutosky_streamd::daemon::{Daemon, SessionId, StatusSnapshot};
use plutosky_streamd::gem::{SlotEntry, Slots};
use plutosky_streamd::net::MacAddr;
use plutosky_streamd::radio::Direction;
use plutosky_streamd::stream::StreamRequest;
use plutosky_streamd::stream::format::{Mtu, PacketPlan, WireFormat};
use plutosky_streamd::stream::header::{FrameEndpoints, frame_header};
use plutosky_streamd::stream::regs::{MAX_STREAMS, RxPacketizerRegs, TxDepacketizerRegs};
use plutosky_streamd::testing::{FAKE_SLOT_COUNT, fake_daemon, fake_jumbo_daemon};
use serde_json::{Value, json};

/// The fixed addresses the fake link resolver reports.
const BOARD_MAC: MacAddr = MacAddr([0x00, 0x0a, 0x35, 0x00, 0x11, 0x22]);
const HOST_MAC: MacAddr = MacAddr([0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0x01]);

const CONTROL_PORT: u16 = 30000;
const HOST_PORT: u16 = 40000;

/// Stream address used by the foreign-flood test, unique in this file so the
/// test logger can count only that stream's warnings.
const FLOOD_HOST_IP: &str = "127.0.0.9";
const FLOOD_HOST_PORT: u16 = 40_011;

/// A single test session owns the daemon for the duration of the test.
const TEST_SESSION: SessionId = 1;

/// Runs a stream operation with its parameters as a JSON object, and returns
/// the result the same way, so the tables below stay readable.
fn dispatch(daemon: &Daemon, op: &str, params: Value) -> Result<Value, ApiError> {
    let stream_id = || params["stream_id"].as_u64().expect("`stream_id`") as u32;
    match op {
        "open_stream" => {
            let direction = match params["dir"].as_str() {
                Some("rx") => Direction::Rx,
                Some("tx") => Direction::Tx,
                other => panic!("`dir` {other:?}"),
            };
            let request = StreamRequest {
                direction,
                channels: params["chans"]
                    .as_array()
                    .expect("`chans`")
                    .iter()
                    .map(|chan| chan.as_u64().unwrap() as usize)
                    .collect(),
                format: WireFormat::parse(params["format"].as_str().unwrap()).unwrap(),
                mtu: Mtu::parse(params["mtu"].as_u64().unwrap() as usize).unwrap(),
                host_ip: params["host_ip"].as_str().unwrap().parse().unwrap(),
                host_port: params["host_port"].as_u64().unwrap() as u16,
            };
            let opened = daemon.open_stream(TEST_SESSION, request)?;
            Ok(json!({
                "stream_id": opened.stream_id,
                "data_port": opened.data_port,
                "samples_per_packet": opened.samples_per_packet,
                "window": opened.window,
            }))
        }
        "start_stream" => {
            daemon.start_stream(TEST_SESSION, stream_id(), params["at_ticks"].as_u64())?;
            Ok(json!({"ok": true}))
        }
        "stop_stream" => {
            daemon.stop_stream(TEST_SESSION, stream_id())?;
            Ok(json!({"ok": true}))
        }
        "close_stream" => {
            daemon.close_stream(TEST_SESSION, stream_id())?;
            Ok(json!({"ok": true}))
        }
        other => panic!("no test dispatch for `{other}`"),
    }
}

fn call(daemon: &Daemon, op: &str, params: Value) -> Value {
    dispatch(daemon, op, params).unwrap_or_else(|error| panic!("{op}: {error}"))
}

fn status(daemon: &Daemon) -> StatusSnapshot {
    daemon
        .status(TEST_SESSION)
        .expect("the session has an open stream")
}

/// Sends the packet the host must send before a stream starts, which is what
/// puts it in the neighbour table, and returns the port it was sent from. The
/// daemon addresses frames to that observed port, not to the declared one.
fn send_hello(data_port: u16) -> u16 {
    let socket = UdpSocket::bind(SocketAddr::from(([127, 0, 0, 1], 0))).unwrap();
    socket
        .send_to(&[], SocketAddr::from(([127, 0, 0, 1], data_port)))
        .unwrap();
    socket.local_addr().unwrap().port()
}

/// Sends a hello from an explicit source address, for the source-filter test.
fn send_hello_from(socket: &UdpSocket, data_port: u16) {
    socket
        .send_to(&[], SocketAddr::from(([127, 0, 0, 1], data_port)))
        .unwrap();
}

/// Floods a data port with datagrams from `127.0.0.2` until dropped, from
/// several threads so the receive queue stays busier than one loop can drain.
/// The senders give up after a fixed lifetime so a test that waits too long
/// fails instead of hanging on the flood.
struct ForeignFlood {
    stop: Arc<AtomicBool>,
    sent: Arc<AtomicU64>,
    threads: Vec<JoinHandle<()>>,
}

impl ForeignFlood {
    const LIFETIME: Duration = Duration::from_secs(4);
    const SENDERS: usize = 4;

    fn start(data_port: u16) -> Self {
        let stop = Arc::new(AtomicBool::new(false));
        let sent = Arc::new(AtomicU64::new(0));
        let target = SocketAddr::from(([127, 0, 0, 1], data_port));
        let threads = (0..Self::SENDERS)
            .map(|_| {
                let stop = stop.clone();
                let sent = sent.clone();
                std::thread::spawn(move || {
                    let socket = UdpSocket::bind(SocketAddr::from(([127, 0, 0, 2], 0))).unwrap();
                    socket.connect(target).unwrap();
                    socket.set_nonblocking(true).unwrap();
                    let payload = [0u8; 1];
                    let give_up = Instant::now() + Self::LIFETIME;
                    let mut rounds = 0u32;
                    while !stop.load(Ordering::Relaxed) {
                        if rounds & 0x3ff == 0 && Instant::now() >= give_up {
                            break;
                        }
                        rounds = rounds.wrapping_add(1);
                        match socket.send(&payload) {
                            Ok(_) => {
                                sent.fetch_add(1, Ordering::Relaxed);
                            }
                            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                                std::hint::spin_loop();
                            }
                            Err(_) => {}
                        }
                    }
                })
            })
            .collect();
        Self {
            stop,
            sent,
            threads,
        }
    }

    fn sent(&self) -> u64 {
        self.sent.load(Ordering::Relaxed)
    }

    /// Waits for the flood to build a backlog before the hello wait starts.
    fn fill(&self) {
        let deadline = Instant::now() + Duration::from_secs(1);
        while self.sent() < 100 && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(1));
        }
        assert!(self.sent() > 0, "the foreign flood must be sending");
        std::thread::sleep(Duration::from_millis(50));
    }

    /// Checks that the flood still sends, or the calls before this one were not
    /// made under it.
    fn assert_running(&self) {
        let before = self.sent();
        let deadline = Instant::now() + Duration::from_secs(1);
        while self.sent() == before {
            assert!(Instant::now() < deadline, "the foreign flood has ended");
            std::thread::sleep(Duration::from_millis(1));
        }
    }
}

impl Drop for ForeignFlood {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        for thread in self.threads.drain(..) {
            let _ = thread.join();
        }
    }
}

/// Warnings logged for the flood test's stream. Formatting each warning, like
/// a real logger does, makes a loop that logs every foreign datagram pay for
/// each one; the fixed loop logs the first source and one summary.
struct HelloLog {
    marker: String,
}

impl log::Log for HelloLog {
    fn enabled(&self, metadata: &log::Metadata<'_>) -> bool {
        metadata.level() <= log::Level::Warn
    }

    fn log(&self, record: &log::Record<'_>) {
        if !self.enabled(record.metadata()) {
            return;
        }
        if record.args().to_string().contains(&self.marker) {
            FLOOD_WARNINGS.fetch_add(1, Ordering::Relaxed);
        }
    }

    fn flush(&self) {}
}

static FLOOD_WARNINGS: AtomicU64 = AtomicU64::new(0);

/// Assembles the frame template straight from the spec: 14 Ethernet bytes,
/// 20 IPv4, 8 UDP and 24 VITA, zero-filled out to the register's 72 bytes.
fn expected_template(
    plan: &PacketPlan,
    stream_id: u32,
    board_port: u16,
    host_port: u16,
) -> [u32; 18] {
    let mut frame = [0u8; 72];
    frame[0..6].copy_from_slice(&HOST_MAC.octets());
    frame[6..12].copy_from_slice(&BOARD_MAC.octets());
    frame[12..14].copy_from_slice(&0x0800u16.to_be_bytes());

    let total_length = (plan.frame_len - 14) as u16;
    frame[14] = 0x45;
    frame[16..18].copy_from_slice(&total_length.to_be_bytes());
    frame[20..22].copy_from_slice(&0x4000u16.to_be_bytes());
    frame[22] = 64;
    frame[23] = 17;
    frame[26..30].copy_from_slice(&Ipv4Addr::LOCALHOST.octets());
    frame[30..34].copy_from_slice(&Ipv4Addr::LOCALHOST.octets());
    let checksum = ip_checksum(&frame[14..34]);
    frame[24..26].copy_from_slice(&checksum.to_be_bytes());

    frame[34..36].copy_from_slice(&board_port.to_be_bytes());
    frame[36..38].copy_from_slice(&host_port.to_be_bytes());
    frame[38..40].copy_from_slice(&(total_length - 20).to_be_bytes());

    let vita_header = 0x1000_0000u32 | 0x0800_0000 | 0x0010_0000 | plan.packet_words as u32;
    frame[42..46].copy_from_slice(&vita_header.to_be_bytes());
    frame[46..50].copy_from_slice(&stream_id.to_be_bytes());
    frame[54..58]
        .copy_from_slice(&(0x0001_0000 | u32::from(plan.format.packet_class())).to_be_bytes());

    let mut words = [0u32; 18];
    for (index, word) in words.iter_mut().enumerate() {
        let at = index * 4;
        *word = u32::from_be_bytes([frame[at], frame[at + 1], frame[at + 2], frame[at + 3]]);
    }
    words
}

fn ip_checksum(header: &[u8]) -> u16 {
    let mut sum: u32 = header
        .chunks(2)
        .map(|pair| u32::from(u16::from_be_bytes([pair[0], pair[1]])))
        .sum();
    while sum >> 16 != 0 {
        sum = (sum & 0xffff) + (sum >> 16);
    }
    !(sum as u16)
}

fn words_written(bus: &FakeBus, regs: &RxPacketizerRegs) -> [u32; 18] {
    let mut words = [0u32; 18];
    for (index, word) in words.iter_mut().enumerate() {
        *word = bus.get(regs.header.addr + index as u64 * 4);
    }
    words
}

#[test]
fn opening_and_starting_a_receive_stream_programs_the_packetizer() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "rx",
            "chans": [0, 1],
            "format": "cs12",
            "mtu": 1500,
            "host_ip": "127.0.0.1",
            "host_port": HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    let data_port = opened["data_port"].as_u64().unwrap() as u16;
    assert_eq!(opened["samples_per_packet"], json!(480));
    let slots_per_stream = FAKE_SLOT_COUNT as usize / MAX_STREAMS;
    assert_eq!(opened["window"], json!(slots_per_stream - 64));

    let host_port = send_hello(data_port);
    call(&daemon, "start_stream", json!({"stream_id": stream_id}));

    let regs = RxPacketizerRegs::resolve(&parts.map, 0).unwrap();
    let bus = &*parts.bus;
    assert_eq!(bus.writes_to(regs.samples_per_packet.addr), vec![480]);
    assert_eq!(bus.writes_to(regs.frame_len.addr), vec![1506]);
    assert_eq!(bus.writes_to(regs.slot_first.addr), vec![0]);
    assert_eq!(
        bus.writes_to(regs.slot_count.addr),
        vec![slots_per_stream as u32]
    );
    assert_eq!(bus.writes_to(regs.start_hi.addr), vec![0]);
    assert_eq!(bus.writes_to(regs.start_lo.addr), vec![0]);
    // enable, no arm, cs12 format, both channels.
    assert_eq!(
        bus.writes_to(regs.ctrl.addr).last().copied(),
        Some(0b11_00_01)
    );

    let plan = PacketPlan::for_channels(WireFormat::Cs12, Mtu::Standard, 2);
    assert_eq!(
        words_written(&parts.bus, &regs),
        expected_template(&plan, stream_id, data_port, host_port)
    );

    call(&daemon, "stop_stream", json!({"stream_id": stream_id}));
    call(&daemon, "close_stream", json!({"stream_id": stream_id}));
}

#[test]
fn a_hello_from_another_host_does_not_become_the_stream_path() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "rx",
            "chans": [0, 1],
            "format": "cs12",
            "mtu": 1500,
            "host_ip": "127.0.0.1",
            "host_port": HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    let data_port = opened["data_port"].as_u64().unwrap() as u16;

    // A different loopback address reaches the same data port, but it is not
    // the host the stream was opened for.
    let attacker = UdpSocket::bind(SocketAddr::from(([127, 0, 0, 2], 0))).unwrap();
    send_hello_from(&attacker, data_port);
    std::thread::sleep(Duration::from_millis(20));

    let host = UdpSocket::bind(SocketAddr::from(([127, 0, 0, 1], 0))).unwrap();
    send_hello_from(&host, data_port);
    let host_port = host.local_addr().unwrap().port();
    assert_ne!(
        attacker.local_addr().unwrap().port(),
        host_port,
        "the two sockets must have distinct ports for the check to mean anything"
    );
    call(&daemon, "start_stream", json!({"stream_id": stream_id}));

    let regs = RxPacketizerRegs::resolve(&parts.map, 0).unwrap();
    let plan = PacketPlan::for_channels(WireFormat::Cs12, Mtu::Standard, 2);
    assert_eq!(
        words_written(&parts.bus, &regs),
        expected_template(&plan, stream_id, data_port, host_port),
        "the attacker's datagram must not have set the path"
    );

    call(&daemon, "stop_stream", json!({"stream_id": stream_id}));
    call(&daemon, "close_stream", json!({"stream_id": stream_id}));
}

#[test]
fn a_foreign_hello_flood_cannot_extend_the_hello_deadline() {
    let (daemon, _parts) = fake_daemon(CONTROL_PORT);
    // The daemon runs with logging enabled; counting and formatting the
    // warnings reproduces the cost of the per-datagram warning an unfixed loop
    // emits under a flood.
    FLOOD_WARNINGS.store(0, Ordering::Relaxed);
    if log::set_boxed_logger(Box::new(HelloLog {
        marker: format!("the stream was opened for {FLOOD_HOST_IP}:{FLOOD_HOST_PORT}"),
    }))
    .is_ok()
    {
        log::set_max_level(log::LevelFilter::Warn);
    }
    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "rx",
            "chans": [0, 1],
            "format": "cs12",
            "mtu": 1500,
            "host_ip": FLOOD_HOST_IP,
            "host_port": FLOOD_HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    let data_port = opened["data_port"].as_u64().unwrap() as u16;

    // The stream was opened for 127.0.0.9, so datagrams from 127.0.0.2 are
    // foreign: they keep the hello loop busy without ever setting the path.
    let flood = ForeignFlood::start(data_port);
    flood.fill();

    let started = Instant::now();
    let error = dispatch(&daemon, "start_stream", json!({"stream_id": stream_id})).unwrap_err();
    let elapsed = started.elapsed();
    assert_eq!(error.code, ErrorCode::Stream);
    assert!(
        error.message.contains("no packet to data port"),
        "start_stream must fail with NoHello, got: {error}"
    );
    assert!(
        elapsed >= Duration::from_millis(1_900),
        "the wait must still last the 2 s hello deadline, took {elapsed:?}"
    );
    assert!(
        elapsed < Duration::from_secs(3),
        "a foreign flood must not extend the 2 s hello deadline, took {elapsed:?}"
    );
    flood.assert_running();
    assert_eq!(
        FLOOD_WARNINGS.load(Ordering::Relaxed),
        2,
        "the first foreign source and the timeout summary must be the only warnings"
    );

    // The failed start must release the daemon's locks and leave the stream
    // usable while the flood continues.
    let snapshot = status(&daemon);
    assert_eq!(snapshot.streams.len(), 1);
    assert_eq!(snapshot.streams[0].stream_id, stream_id);
    call(&daemon, "close_stream", json!({"stream_id": stream_id}));
    flood.assert_running();
}

#[test]
fn a_scheduled_start_arms_the_packetizer_at_the_requested_tick() {
    let (daemon, parts) = fake_jumbo_daemon(CONTROL_PORT);
    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "rx",
            "chans": [0],
            "format": "bfp8",
            "mtu": 9000,
            "host_ip": "127.0.0.1",
            "host_port": HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    assert_eq!(opened["samples_per_packet"], json!(4336));
    send_hello(opened["data_port"].as_u64().unwrap() as u16);

    let at_ticks: u64 = 0x0000_0002_1234_5678;
    call(
        &daemon,
        "start_stream",
        json!({"stream_id": stream_id, "at_ticks": at_ticks}),
    );

    let regs = RxPacketizerRegs::resolve(&parts.map, 0).unwrap();
    assert_eq!(parts.bus.writes_to(regs.start_hi.addr), vec![2]);
    assert_eq!(parts.bus.writes_to(regs.start_lo.addr), vec![0x1234_5678]);
    // enable and arm, bfp8 format, channel 0 only.
    assert_eq!(
        parts.bus.writes_to(regs.ctrl.addr).last().copied(),
        Some(0b01_10_11)
    );
    call(&daemon, "stop_stream", json!({"stream_id": stream_id}));
}

#[test]
fn a_transmit_stream_claims_its_stream_id_and_steers_its_port() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "tx",
            "chans": [0, 1],
            "format": "cs8",
            "mtu": 1500,
            "host_ip": "127.0.0.1",
            "host_port": HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    let data_port = opened["data_port"].as_u64().unwrap() as u16;
    assert_eq!(opened["samples_per_packet"], json!(722));
    send_hello(data_port);
    call(&daemon, "start_stream", json!({"stream_id": stream_id}));

    assert_eq!(parts.slots.steered_ports(), vec![data_port]);
    let regs = TxDepacketizerRegs::resolve(&parts.map, 0).unwrap();
    assert_eq!(parts.bus.writes_to(regs.stream_id.addr), vec![stream_id]);
    // enable, no arm, cs8 format, both channels.
    assert_eq!(
        parts.bus.writes_to(regs.ctrl.addr).last().copied(),
        Some(0b11_01_01)
    );

    call(&daemon, "stop_stream", json!({"stream_id": stream_id}));
    assert!(
        parts.slots.steered_ports().is_empty(),
        "stopping a stream stops steering its port"
    );
}

#[test]
fn failed_steering_disable_can_be_retried_on_close() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "tx", "chans": [0], "format": "cs12", "mtu": 1500,
            "host_ip": "127.0.0.1", "host_port": HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    let data_port = opened["data_port"].as_u64().unwrap() as u16;
    send_hello(data_port);
    call(&daemon, "start_stream", json!({"stream_id": stream_id}));

    parts.slots.fail_next_steer_disable();
    let error = dispatch(&daemon, "stop_stream", json!({"stream_id": stream_id})).unwrap_err();
    assert!(error.message.contains("disable steering"));
    assert_eq!(parts.slots.steered_ports(), vec![data_port]);

    call(&daemon, "close_stream", json!({"stream_id": stream_id}));
    assert!(parts.slots.steered_ports().is_empty());
    let regs = TxDepacketizerRegs::resolve(&parts.map, 0).unwrap();
    assert_eq!(parts.bus.get(regs.ctrl.addr) & 1, 0);
}

#[test]
fn a_transmit_stream_takes_no_start_tick() {
    for kernel_mode in [false, true] {
        let (daemon, parts) = fake_daemon(CONTROL_PORT);
        parts.slots.set_kernel_mode(kernel_mode);
        let opened = call(
            &daemon,
            "open_stream",
            json!({
                "dir": "tx",
                "chans": [0],
                "format": "cs12",
                "mtu": 1500,
                "host_ip": "127.0.0.1",
                "host_port": HOST_PORT,
            }),
        );
        let stream_id = opened["stream_id"].as_u64().unwrap();
        send_hello(opened["data_port"].as_u64().unwrap() as u16);

        let refused = dispatch(
            &daemon,
            "start_stream",
            json!({"stream_id": stream_id, "at_ticks": 1_000_000}),
        )
        .expect_err("each transmit packet carries its own time");
        assert_eq!(refused.code, ErrorCode::BadRequest);
        assert!(refused.message.contains("at_ticks"), "{refused}");
        let regs = TxDepacketizerRegs::resolve(&parts.map, 0).unwrap();
        assert_eq!(parts.bus.get(regs.ctrl.addr) & 1, 0);

        call(&daemon, "start_stream", json!({"stream_id": stream_id}));
        assert_eq!(parts.bus.get(regs.ctrl.addr) & 1, 1);
        call(&daemon, "stop_stream", json!({"stream_id": stream_id}));
    }
}

#[test]
fn the_golden_template_matches_the_bytes_the_spec_describes() {
    let plan = PacketPlan::new(WireFormat::Cs12, Mtu::Standard);
    let endpoints = FrameEndpoints {
        board_mac: BOARD_MAC,
        host_mac: HOST_MAC,
        board_ip: Ipv4Addr::new(192, 168, 2, 1),
        host_ip: Ipv4Addr::new(192, 168, 2, 10),
        board_port: 30100,
        host_port: 40000,
    };
    let header = frame_header(&endpoints, &plan, 7);
    // One line per protocol layer, as `docs/wire-formats.md` lays them out:
    // Ethernet to aa:bb:cc:dd:ee:01 from 00:0a:35:00:11:22, IPv4 total 1496
    // with Don't Fragment, TTL 64, UDP, checksum afb9, 192.168.2.1 to
    // 192.168.2.10, UDP 30100 to 40000 of length 1476 with no checksum, and a
    // VITA header of 367 words for stream 7, class 0001/0001, zero timestamp.
    let expected = concat!(
        "aabbccddee01000a350011220800",
        "450005d8000040004011afb9c0a80201c0a8020a",
        "75949c4005c40000",
        "1810016f0000000700000000000100010000000000000000",
    );
    assert_eq!(hex(&header), expected);
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

#[test]
fn every_format_and_mtu_pair_reports_the_documented_samples_per_packet() {
    // Samples per packet for every format and MTU.
    let table = [
        ("cs12", 1500usize, 481usize),
        ("cs8", 1500, 722),
        ("bfp8", 1500, 688),
        ("cs12", 9000, 2981),
        ("cs8", 9000, 4472),
        ("bfp8", 9000, 4336),
    ];
    let (daemon, _parts) = fake_jumbo_daemon(CONTROL_PORT);
    for (format, mtu, expected) in table {
        let opened = call(
            &daemon,
            "open_stream",
            json!({
                "dir": "rx",
                "chans": [0],
                "format": format,
                "mtu": mtu,
                "host_ip": "127.0.0.1",
                "host_port": HOST_PORT,
            }),
        );
        assert_eq!(
            opened["samples_per_packet"],
            json!(expected),
            "{format} at MTU {mtu}"
        );
        let plan = PacketPlan::new(WireFormat::parse(format).unwrap(), Mtu::parse(mtu).unwrap());
        assert!(
            plan.frame_len - 14 <= mtu,
            "{format} at MTU {mtu}: the IP packet is {} bytes",
            plan.frame_len - 14
        );
        call(
            &daemon,
            "close_stream",
            json!({"stream_id": opened["stream_id"]}),
        );
    }
}

#[test]
fn kernel_receive_stream_uses_driver_pump_without_a_daemon_slot_thread() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    parts.slots.set_kernel_mode(true);
    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "rx",
            "chans": [0],
            "format": "cs12",
            "mtu": 1500,
            "host_ip": "127.0.0.1",
            "host_port": HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    send_hello(opened["data_port"].as_u64().unwrap() as u16);
    call(&daemon, "start_stream", json!({"stream_id": stream_id}));

    let config = parts.slots.kernel_config(0).unwrap();
    let regs = RxPacketizerRegs::resolve(&parts.map, 0).unwrap();
    let csr_base = parts.map.io_span().unwrap().start as u32;
    assert_eq!(config.produced, regs.produced.addr as u32 - csr_base);
    assert_eq!(config.observed, regs.observed.addr as u32 - csr_base);
    assert_eq!(config.released, regs.released.addr as u32 - csr_base);
    assert_eq!(
        config.frame_len,
        PacketPlan::new(WireFormat::Cs12, Mtu::Standard).frame_len as u32
    );
    assert_eq!(config.host_ip, 0);
    assert_eq!(config.host_port, 0);
    assert_eq!(config.stream_id, 0);
    assert!(parts.slots.transmits_in_flight().is_empty());

    call(&daemon, "stop_stream", json!({"stream_id": stream_id}));
    assert_eq!(parts.slots.stream_status(0).unwrap().active, 0);
}

#[test]
fn receive_and_transmit_share_an_instance_without_sharing_slots() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    parts.slots.set_kernel_mode(true);
    let open = |dir: &str| {
        call(
            &daemon,
            "open_stream",
            json!({
                "dir": dir,
                "chans": [0],
                "format": "cs12",
                "mtu": 1500,
                "host_ip": "127.0.0.1",
                "host_port": HOST_PORT,
            }),
        )
    };
    let rx = open("rx");
    let tx = open("tx");
    let rx_id = rx["stream_id"].as_u64().unwrap() as u32;
    let tx_id = tx["stream_id"].as_u64().unwrap() as u32;
    send_hello(rx["data_port"].as_u64().unwrap() as u16);
    let tx_host_port = send_hello(tx["data_port"].as_u64().unwrap() as u16);
    call(&daemon, "start_stream", json!({"stream_id": rx_id}));
    call(&daemon, "start_stream", json!({"stream_id": tx_id}));
    let rx_config = parts.slots.kernel_config(0).unwrap();
    let tx_config = parts.slots.kernel_config(1).unwrap();
    assert_eq!(rx_config.instance, 0);
    assert_eq!(tx_config.instance, 0);
    assert_eq!(rx_config.host_ip, 0);
    assert_eq!(rx_config.host_port, 0);
    assert_eq!(rx_config.stream_id, 0);
    assert_eq!(tx_config.host_ip, u32::from_be_bytes([127, 0, 0, 1]));
    assert_eq!(tx_config.host_port, u32::from(tx_host_port));
    assert_eq!(tx_config.stream_id, tx_id);
    call(&daemon, "stop_stream", json!({"stream_id": tx_id}));
    call(&daemon, "stop_stream", json!({"stream_id": rx_id}));
}

#[test]
fn a_second_open_in_the_same_direction_is_refused() {
    for kernel_mode in [false, true] {
        check_second_open(kernel_mode);
    }
}

fn check_second_open(kernel_mode: bool) {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    parts.slots.set_kernel_mode(kernel_mode);
    let open = |dir: &str| {
        dispatch(
            &daemon,
            "open_stream",
            json!({
                "dir": dir,
                "chans": [0],
                "format": "cs12",
                "mtu": 1500,
                "host_ip": "127.0.0.1",
                "host_port": HOST_PORT,
            }),
        )
    };
    let first = open("rx").expect("the first receive stream opens");
    let first_id = first["stream_id"].as_u64().unwrap() as u32;
    let refused = open("rx").expect_err("the board runs one receive stream");
    assert_eq!(refused.code, ErrorCode::Busy);
    assert!(
        refused.message.contains("one rx stream at a time")
            && refused.message.contains(&format!("stream {first_id}"))
            && refused.message.contains("close it first"),
        "unclear error: {refused}"
    );

    // The transmit direction is independent, and closing the receive stream
    // lets another receive stream open.
    let tx = open("tx").expect("a transmit stream is another direction");
    call(&daemon, "close_stream", json!({"stream_id": first_id}));
    let second = open("rx").expect("closing the stream frees the direction");
    assert_ne!(second["stream_id"], first["stream_id"]);
    call(
        &daemon,
        "close_stream",
        json!({"stream_id": tx["stream_id"]}),
    );
    call(
        &daemon,
        "close_stream",
        json!({"stream_id": second["stream_id"]}),
    );
}

#[test]
fn kernel_transmit_stream_steers_its_port_and_stops_with_the_core() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    parts.slots.set_kernel_mode(true);
    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "tx",
            "chans": [0],
            "format": "cs12",
            "mtu": 1500,
            "host_ip": "127.0.0.1",
            "host_port": HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    let data_port = opened["data_port"].as_u64().unwrap() as u16;
    let host_port = send_hello(data_port);
    call(&daemon, "start_stream", json!({"stream_id": stream_id}));

    let config = parts.slots.kernel_config(1).unwrap();
    let regs = TxDepacketizerRegs::resolve(&parts.map, 0).unwrap();
    let csr_base = parts.map.io_span().unwrap().start as u32;
    assert_eq!(config.submit, regs.submit.addr as u32 - csr_base);
    assert_eq!(
        config.tx_irq_threshold,
        regs.irq_threshold.addr as u32 - csr_base
    );
    assert_eq!(config.udp_port, u32::from(data_port));
    assert_eq!(config.host_ip, u32::from_be_bytes([127, 0, 0, 1]));
    assert_eq!(config.host_port, u32::from(host_port));
    assert_eq!(config.stream_id, stream_id);
    assert_eq!(parts.slots.steered_ports(), vec![data_port]);

    call(&daemon, "stop_stream", json!({"stream_id": stream_id}));
    assert!(parts.slots.steered_ports().is_empty());
    assert_eq!(parts.slots.stream_status(1).unwrap().active, 0);
    assert_eq!(parts.bus.get(regs.ctrl.addr), 0b0001_0000);
}

#[test]
fn a_timed_out_kernel_stop_keeps_the_stream_until_a_retry_closes_it() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    parts.slots.set_kernel_mode(true);
    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "tx",
            "chans": [0],
            "format": "cs12",
            "mtu": 1500,
            "host_ip": "127.0.0.1",
            "host_port": HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    send_hello(opened["data_port"].as_u64().unwrap() as u16);
    call(&daemon, "start_stream", json!({"stream_id": stream_id}));

    parts.slots.fail_next_stream_stop();
    let error = dispatch(&daemon, "close_stream", json!({"stream_id": stream_id})).unwrap_err();
    assert!(
        error.message.contains("stop the kernel stream"),
        "close must report the timed-out stop, got: {}",
        error.message
    );
    // The stream and its instance are still held, so it cannot be started
    // again and the daemon has not freed the instance under the driver.
    let error = dispatch(&daemon, "start_stream", json!({"stream_id": stream_id})).unwrap_err();
    assert!(
        error.message.contains("already running"),
        "the stopping stream must stay reserved, got: {}",
        error.message
    );
    assert_eq!(parts.slots.stream_status(1).unwrap().active, 1);

    // Retrying the close stops the drained kernel stream and frees it.
    call(&daemon, "close_stream", json!({"stream_id": stream_id}));
    assert_eq!(parts.slots.stream_status(1).unwrap().active, 0);
    let error = dispatch(&daemon, "start_stream", json!({"stream_id": stream_id})).unwrap_err();
    assert!(
        error.message.contains("no stream"),
        "the closed stream must be gone, got: {}",
        error.message
    );
}

#[test]
fn kernel_transmit_status_excludes_errors_from_previous_streams() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    parts.slots.set_kernel_mode(true);
    let regs = TxDepacketizerRegs::resolve(&parts.map, 0).unwrap();
    parts.bus.set(regs.late.addr, 77);
    parts.bus.set(regs.underrun.addr, 99);
    parts.bus.set(regs.gaps.addr, 11);

    let opened = call(
        &daemon,
        "open_stream",
        json!({
            "dir": "tx",
            "chans": [0],
            "format": "cs12",
            "mtu": 1500,
            "host_ip": "127.0.0.1",
            "host_port": HOST_PORT,
        }),
    );
    let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
    send_hello(opened["data_port"].as_u64().unwrap() as u16);
    call(&daemon, "start_stream", json!({"stream_id": stream_id}));

    let counters = &status(&daemon).streams[0].counters;
    assert_eq!((counters.late, counters.underrun, counters.gaps), (0, 0, 0));

    parts.bus.set(regs.late.addr, 79);
    parts.bus.set(regs.underrun.addr, 100);
    parts.bus.set(regs.gaps.addr, 14);
    let counters = &status(&daemon).streams[0].counters;
    assert_eq!((counters.late, counters.underrun, counters.gaps), (2, 1, 3));

    call(&daemon, "stop_stream", json!({"stream_id": stream_id}));
    call(&daemon, "close_stream", json!({"stream_id": stream_id}));
}

#[test]
fn kernel_stream_counters_go_on_past_32_bits() {
    for dir in ["rx", "tx"] {
        let (daemon, parts) = fake_daemon(CONTROL_PORT);
        parts.slots.set_kernel_mode(true);
        let register = match dir {
            "rx" => RxPacketizerRegs::resolve(&parts.map, 0).unwrap().overflow,
            _ => TxDepacketizerRegs::resolve(&parts.map, 0).unwrap().late,
        };
        let total = || {
            let counters = &status(&daemon).streams[0].counters;
            counters.overflow + counters.late
        };
        parts.bus.set(register.addr, 100);
        let opened = call(
            &daemon,
            "open_stream",
            json!({
                "dir": dir,
                "chans": [0],
                "format": "cs12",
                "mtu": 1500,
                "host_ip": "127.0.0.1",
                "host_port": HOST_PORT,
            }),
        );
        let stream_id = opened["stream_id"].as_u64().unwrap() as u32;
        send_hello(opened["data_port"].as_u64().unwrap() as u16);
        call(&daemon, "start_stream", json!({"stream_id": stream_id}));

        // The register wraps once and passes the value it started at.
        for (raw, expected) in [
            (0x7000_0000, 0x7000_0000 - 100),
            (0xE000_0000, 0xE000_0000 - 100),
            (0, (1 << 32) - 100),
            (300, (1 << 32) + 200),
        ] {
            parts.bus.set(register.addr, raw);
            assert_eq!(total(), expected, "{dir} register at {raw}");
        }
        parts.bus.set(register.addr, 350);
        call(&daemon, "stop_stream", json!({"stream_id": stream_id}));
        assert_eq!(total(), (1 << 32) + 250, "{dir} after the stop");

        // It starts again from 0 when the radio's sample clock drops out.
        call(&daemon, "start_stream", json!({"stream_id": stream_id}));
        for (raw, expected) in [(400, 50), (0, 50), (7, 57)] {
            parts.bus.set(register.addr, raw);
            assert_eq!(total(), expected, "{dir} register at {raw} after a reset");
        }
    }
}

#[test]
fn shutdown_returns_steered_slots_after_a_partial_return() {
    let (daemon, parts) = fake_daemon(CONTROL_PORT);
    let first = SlotEntry { slot: 2, len: 600 };
    let already_returned = SlotEntry { slot: 5, len: 700 };
    let last = SlotEntry { slot: 9, len: 800 };
    for entry in [first, already_returned, last] {
        parts.slots.deliver_steered(entry);
    }
    // Another path returned slot 5 while it was still in the steer ring, so
    // the driver stops a mixed return batch at that entry.
    assert_eq!(parts.slots.rx_return(&[already_returned]).unwrap(), 1);

    daemon.shutdown();
    assert_eq!(
        parts.slots.returned_slots(),
        vec![already_returned, first, last],
        "shutdown reclaim must retry a partial return so no slot is lost"
    );
}
