//! `plutosky-streamd`: brings up the radio and the stream cores, then serves
//! the gRPC control service.

use std::net::{IpAddr, Ipv4Addr};
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;

use clap::Parser;

use plutosky_streamd::chip::Chip;
use plutosky_streamd::control::{
    ControlService, DEFAULT_CONTROL_PORT, DEFAULT_MAX_SESSIONS, DISCOVERY_PORT, DiscoveryResponder,
    serve,
};
use plutosky_streamd::csr::{CsrBus, CsrMap, FakeBus, check_soc_identity};
use plutosky_streamd::daemon::{DAEMON_NAME, Daemon, Identity};
use plutosky_streamd::gem::{DEFAULT_GEMSLOT_PATH, FakeSlotDevice, Slots};
use plutosky_streamd::net::{LinkResolver, MacAddr};
use plutosky_streamd::radio::{DEFAULT_SAMPLE_RATE_HZ, FakeRadio, Radio};
use plutosky_streamd::stream::StreamManager;
use plutosky_streamd::time::Timebase;
use plutosky_streamd::{fake_gateware, testing};

const DEVICE_TREE_SERIAL: &str = "/proc/device-tree/serial-number";
const DEFAULT_INTERFACE: &str = "eth0";
const DEFAULT_LINK_MTU: u32 = 1500;
/// The board has two Cortex-A9 cores. Radio calls run on the blocking pool.
const CONTROL_WORKER_THREADS: usize = 2;
#[cfg(not(feature = "hardware"))]
const BOARD_REF_CLK_HZ: u32 = 40_000_000;

#[derive(Parser, Debug)]
#[command(name = DAEMON_NAME, version, about = "On-board daemon for the plutosky-stream SDR")]
struct Cli {
    /// Register map of the bitstream, the csr.json of the gateware build.
    #[arg(long, value_name = "PATH")]
    csr_json: PathBuf,

    /// Physical address the CSR region was placed at, when it differs from the
    /// one in the register map.
    #[arg(long, value_name = "ADDR", value_parser = parse_address)]
    csr_base: Option<u64>,

    /// Reach the registers through this UIO device instead of `/dev/mem`.
    #[arg(long, value_name = "PATH")]
    uio: Option<String>,

    /// Slot device of the Ethernet driver.
    #[arg(long, value_name = "PATH", default_value = DEFAULT_GEMSLOT_PATH)]
    gemslot: String,

    /// Address the control listener and discovery responder bind to. The
    /// default listens on every interface; bind a specific address to keep the
    /// unauthenticated control plane off other networks.
    #[arg(long, value_name = "ADDR", default_value_t = IpAddr::V4(Ipv4Addr::UNSPECIFIED))]
    bind: IpAddr,

    /// TCP port of the control service.
    #[arg(long, value_name = "PORT", default_value_t = DEFAULT_CONTROL_PORT)]
    control_port: u16,

    /// UDP port of the discovery responder.
    #[arg(long, value_name = "PORT", default_value_t = DISCOVERY_PORT)]
    discovery_port: u16,

    /// Most control sessions the daemon serves at once. Each one runs a status
    /// ticker, so the cap keeps them from starving the radio on the board's two
    /// cores. Zero allows any number.
    #[arg(long, value_name = "N", default_value_t = DEFAULT_MAX_SESSIONS)]
    max_sessions: usize,

    /// Ethernet interface. Its MAC goes into the discovery reply, and its MTU
    /// limits the MTU of a stream.
    #[arg(long, value_name = "NAME", default_value = DEFAULT_INTERFACE)]
    interface: String,

    /// Sample rate the RFIC starts at, before any client sets one. At least
    /// 2083334 on the board; clients can set lower rates later.
    #[arg(long, value_name = "HZ", default_value_t = DEFAULT_SAMPLE_RATE_HZ)]
    sample_rate_hz: u32,

    /// RFIC model fitted to the board. The part cannot be identified in
    /// software, and the model sets the tuning and bandwidth ranges.
    #[arg(long, value_name = "MODEL", value_enum, default_value_t = Chip::default())]
    chip: Chip,

    /// Require this channel count in the bitstream. By default use its CSR map.
    #[arg(long, value_name = "N", value_parser = clap::value_parser!(u8).range(1..=2))]
    channels: Option<u8>,

    /// Diagnostic: skip the LVDS PRBS calibration at start-up. Samples cross
    /// the interface at whatever alignment the chip's default delays give.
    /// Transmit streams are refused.
    #[arg(long)]
    skip_interface_calibration: bool,

    /// Align only the receive LVDS delay, leaving transmit alone. For
    /// receive-only operation when the TX loopback calibration finds no eye.
    /// Transmit streams are refused.
    #[arg(long)]
    rx_only_calibration: bool,

    /// Diagnostic: let transmit streams start even when the TX LVDS sweep found
    /// no eye. Timing is unverified, so use a dummy load and expect corruption.
    #[arg(long)]
    allow_uncalibrated_tx: bool,

    /// Diagnostic: leave the TX analog chain powered during the LVDS sweep
    /// instead of muting it. Only use with dummy loads on every TX port.
    #[arg(long)]
    tx_analog_on_during_calibration: bool,

    /// Diagnostic: run the fabric and chip TX-to-RX loopback probes, print what
    /// each reports and exit. The transmit chain is enabled, so use dummy loads.
    #[arg(long)]
    probe_interface: bool,

    /// Diagnostic AD9361 digital interface options: 1 invert DATA_CLK, 2 frame
    /// level mode, 4 invert RX_FRAME, 8 swap ports, 16 no port swap, 32 invert
    /// data bus
    #[arg(long, value_name = "BITS", default_value_t = 0)]
    ad9361_flags: u32,

    /// Diagnostic: leave the chip's RX PRBS generator on and serve without
    /// calibrating, so the interface can be inspected while PRBS runs.
    /// Transmit streams are refused.
    #[arg(long)]
    hold_rx_prbs: bool,

    /// Diagnostic: calibrate the receive interface, then leave the chip's RX
    /// PRBS generator on. Samples are the test pattern, for checking the whole
    /// receive path end to end. Transmit streams are refused.
    #[arg(long)]
    rx_prbs: bool,

    /// Reference clock of the RFIC.
    #[arg(long, value_name = "HZ", default_value_t = default_ref_clk_hz())]
    ref_clk_hz: u32,

    /// Run every hardware dependency against a fake: no board, no radio, no
    /// slot device. The whole daemon serves the control protocol on the host.
    #[arg(long)]
    fake: bool,
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(error) => {
            log::error!("{error}");
            ExitCode::FAILURE
        }
    }
}

fn run() -> Result<(), Box<dyn std::error::Error>> {
    env_logger::Builder::from_env(env_logger::Env::default().default_filter_or("info")).init();
    let cli = Cli::parse();

    // Block termination signals in every thread so only the shutdown thread
    // below receives them, and it can release the radio's slots before exit.
    block_termination_signals();

    let mut map = CsrMap::from_path(&cli.csr_json)?;
    if let Some(base) = cli.csr_base {
        map.rebase(base);
    }
    let channels = map.channels()? as u8;
    if let Some(requested) = cli.channels
        && requested != channels
    {
        return Err(format!(
            "--channels={requested} does not match the bitstream's {channels} channels"
        )
        .into());
    }

    let (bus, slots, radio, links, board_mac) = if cli.fake {
        build_fake(&map, &cli)?
    } else {
        build_hardware(&cli, &mut map, channels)?
    };

    let timebase = Timebase::resolve(&map)?;
    let streams = StreamManager::new(bus.clone(), slots, links, &map, timebase)?;
    let identity = Identity {
        serial: board_serial(board_mac),
        version: env!("CARGO_PKG_VERSION").to_string(),
        mac: board_mac,
    };
    let link_mtu = if cli.fake {
        DEFAULT_LINK_MTU
    } else {
        interface_mtu(&cli.interface)
    };
    log::info!("Ethernet interface {} MTU {link_mtu}", cli.interface);
    let daemon = Arc::new(Daemon::new(
        radio,
        streams,
        identity,
        cli.control_port,
        link_mtu,
    ));
    daemon.record_start_rate(cli.sample_rate_hz);
    log::info!(
        "{DAEMON_NAME} {} up: serial={} mac={board_mac} radio={}",
        env!("CARGO_PKG_VERSION"),
        daemon.identity().serial,
        daemon.describe_radio(),
    );

    let shutdown_daemon = daemon.clone();
    std::thread::Builder::new()
        .name("shutdown".to_string())
        .spawn(move || {
            wait_for_termination_signal();
            log::info!("termination signal: releasing radio slots before exit");
            shutdown_daemon.shutdown();
            std::process::exit(0);
        })?;

    let discovery = DiscoveryResponder::bind(daemon.clone(), cli.bind, cli.discovery_port)?;
    std::thread::Builder::new()
        .name("discovery".to_string())
        .spawn(move || {
            if let Err(error) = discovery.run() {
                log::error!("discovery responder stopped: {error}");
            }
        })?;

    tokio::runtime::Builder::new_multi_thread()
        .worker_threads(CONTROL_WORKER_THREADS)
        .thread_name("control")
        .enable_all()
        .build()?
        .block_on(serve(
            ControlService::new(daemon).with_max_sessions(cli.max_sessions),
            cli.bind,
            cli.control_port,
        ))
        .map_err(|error| error as Box<dyn std::error::Error>)
}

/// The signals the shutdown thread waits on. SIGTERM is what start-stop-daemon
/// and a plain kill send, and SIGHUP what a daemon started by hand gets when its
/// terminal closes. SIGHUP and SIGQUIT are left out if the daemon was started
/// with them ignored, as under nohup, since `sigwait` would take them anyway.
fn termination_signal_set() -> libc::sigset_t {
    // SAFETY: zeroed is a valid empty sigset_t that sigemptyset then fills in,
    // and a valid sigaction for the call that only reads the current one.
    unsafe {
        let mut set: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&mut set);
        libc::sigaddset(&mut set, libc::SIGTERM);
        libc::sigaddset(&mut set, libc::SIGINT);
        for signal in [libc::SIGHUP, libc::SIGQUIT] {
            let mut current: libc::sigaction = std::mem::zeroed();
            libc::sigaction(signal, std::ptr::null(), &mut current);
            if current.sa_sigaction != libc::SIG_IGN {
                libc::sigaddset(&mut set, signal);
            }
        }
        set
    }
}

/// Blocks the termination signals in the calling thread. Threads spawned after
/// this inherit the mask, so the dedicated shutdown thread is the only one that
/// receives them through `sigwait`.
fn block_termination_signals() {
    let set = termination_signal_set();
    // SAFETY: `set` is a live, initialized sigset_t.
    unsafe {
        libc::pthread_sigmask(libc::SIG_BLOCK, &set, std::ptr::null_mut());
    }
}

fn wait_for_termination_signal() {
    let set = termination_signal_set();
    let mut signal: libc::c_int = 0;
    // SAFETY: `set` is a live, initialized sigset_t and `signal` is a live int.
    unsafe {
        libc::sigwait(&set, &mut signal);
    }
}

type Parts = (
    Arc<dyn CsrBus>,
    Arc<dyn Slots>,
    Box<dyn Radio>,
    Arc<dyn LinkResolver>,
    MacAddr,
);

#[cfg(feature = "hardware")]
fn build_hardware(
    cli: &Cli,
    map: &mut CsrMap,
    channels: u8,
) -> Result<Parts, Box<dyn std::error::Error>> {
    use plutosky_streamd::ad9361::{Ad9361, Ad9361Params, Ad9361Regs};
    use plutosky_streamd::csr::{DevMem, Uio};
    use plutosky_streamd::gem::{KERNEL_STREAM_RX, KERNEL_STREAM_TX, SlotDevice};
    use plutosky_streamd::net::KernelLinkResolver;

    let span = map
        .io_span()
        .ok_or("the register map has no registers to map")?;
    let bus: Arc<dyn CsrBus> = match &cli.uio {
        Some(path) => {
            // A UIO mapping starts at the region's own base, so the register
            // addresses are offsets into it.
            map.rebase(0);
            let span = map.io_span().ok_or("the register map has no registers")?;
            Arc::new(Uio::open(path, span.end as usize)?)
        }
        None => Arc::new(DevMem::open(span)?),
    };
    let version = check_soc_identity(&*bus, map)?;
    log::info!("SoC magic confirmed, CSR layout version {version}");

    let slots: Arc<dyn Slots> = Arc::new(SlotDevice::open(&cli.gemslot)?);
    // Closing the device ended an earlier daemon's streams, so the driver
    // answers that there is no stream to stop. That includes one it is still
    // draining: starting that direction fails with EBUSY until it has drained.
    for direction in [KERNEL_STREAM_RX, KERNEL_STREAM_TX] {
        match slots.stream_stop(direction) {
            Err(error) if error.kind() != std::io::ErrorKind::NotFound => {
                log::warn!("could not clear kernel stream {direction}: {error}");
            }
            _ => {}
        }
    }
    // Reclaim before radio initialization, which can take several seconds.
    // Ethernet also uses this receive-slot pool and cannot wait for the
    // transceiver calibration after a daemon exits mid stream.
    reclaim_steered_slots(&*slots);

    let regs = Ad9361Regs::resolve(map)?;
    let params = Ad9361Params {
        chip: cli.chip,
        ref_clk_hz: cli.ref_clk_hz,
        sample_rate_hz: cli.sample_rate_hz,
        two_channels: channels == 2,
        interface_flags: cli.ad9361_flags,
        allow_uncalibrated_tx: cli.allow_uncalibrated_tx,
        tx_analog_on_during_calibration: cli.tx_analog_on_during_calibration,
        ..Ad9361Params::default()
    };
    let mut radio = Ad9361::init(bus.clone(), regs.clone(), &params)?;
    if cli.probe_interface {
        log::warn!("interface probe: the transmit chain is enabled; use dummy loads");
        radio.probe_interface()?;
        std::process::exit(0);
    }
    if cli.hold_rx_prbs {
        radio.hold_rx_prbs()?;
        log::warn!(
            "RX PRBS held on, calibration skipped, samples are the test pattern, \
             transmit streams are refused"
        );
    } else if cli.skip_interface_calibration {
        log::warn!(
            "LVDS interface calibration skipped, sample alignment is unverified, \
             transmit streams are refused"
        );
    } else if cli.rx_only_calibration {
        log::warn!(
            "TX LVDS calibration skipped; receive-only alignment, transmit streams are refused"
        );
        radio.calibrate_rx_interface()?;
    } else if cli.rx_prbs {
        log::warn!("RX PRBS enabled after calibration: samples are the test pattern");
        radio.calibrate_rx_interface()?;
        radio.hold_rx_prbs()?;
    } else {
        radio.calibrate_interface()?;
    }
    if !radio.tx_available() {
        log::warn!("transmit streams are refused until the TX LVDS eye is found");
    } else if cli.allow_uncalibrated_tx && !radio.tx_calibrated() {
        log::warn!("transmitting with an uncalibrated LVDS interface: timing is unverified");
    }

    let links = KernelLinkResolver;
    let board_mac = links.interface_mac(&cli.interface).unwrap_or_else(|error| {
        log::warn!("no MAC for {}: {error}", cli.interface);
        MacAddr::default()
    });
    Ok((bus, slots, Box::new(radio), Arc::new(links), board_mac))
}

/// Drains the driver's steer ring at start-up and hands every slot back, so
/// slots leaked by an earlier daemon do not shrink the receive free list.
#[cfg(feature = "hardware")]
fn reclaim_steered_slots(slots: &dyn Slots) {
    use plutosky_streamd::gem::rx_return_all;

    let mut buf = Vec::new();
    let mut total = 0usize;
    loop {
        buf.clear();
        if let Err(error) = slots.rx_poll(&mut buf) {
            log::warn!("reading steered receive slots left by a previous run: {error}");
            break;
        }
        if buf.is_empty() {
            break;
        }
        match rx_return_all(slots, &buf) {
            Ok(returned) => total += returned,
            Err(error) => {
                log::warn!("reclaiming steered receive slots: {error}");
                break;
            }
        }
    }
    if total > 0 {
        log::info!("reclaimed {total} steered receive slots left by a previous run");
    }
}

#[cfg(not(feature = "hardware"))]
fn build_hardware(
    _cli: &Cli,
    _map: &mut CsrMap,
    _channels: u8,
) -> Result<Parts, Box<dyn std::error::Error>> {
    Err("this build has no hardware support: run with --fake".into())
}

fn build_fake(map: &CsrMap, cli: &Cli) -> Result<Parts, Box<dyn std::error::Error>> {
    let bus = Arc::new(FakeBus::new());
    let mut radio = FakeRadio::with_chip(cli.chip);
    radio.set_sample_rates(cli.sample_rate_hz, cli.sample_rate_hz)?;
    fake_gateware::install(&bus, map, radio.clock())?;
    check_soc_identity(&*bus, map)?;
    let slots = Arc::new(FakeSlotDevice::new(
        testing::FAKE_SLOT_SIZE,
        testing::FAKE_SLOT_COUNT,
    ));
    // With no GEM behind it the fake would never report a frame sent, so the
    // ring would fill on the first stream.
    slots.set_auto_complete(true);
    let links = testing::fake_link_resolver();
    let board_mac = links.board_mac;
    Ok((bus, slots, Box::new(radio), Arc::new(links), board_mac))
}

/// The board's serial number, falling back to its MAC when the device tree
/// does not provide one.
fn board_serial(mac: MacAddr) -> String {
    match std::fs::read_to_string(DEVICE_TREE_SERIAL) {
        Ok(text) => {
            let serial = text.trim_end_matches('\0').trim();
            if !serial.is_empty() {
                return serial.to_string();
            }
        }
        Err(error) => log::debug!("no serial in {DEVICE_TREE_SERIAL}: {error}"),
    }
    mac.to_string().replace(':', "")
}

/// The frame size the board's Ethernet interface can send. An MTU larger than
/// this would reach the kernel slot path and fail there with EINVAL.
fn interface_mtu(name: &str) -> u32 {
    let path = format!("/sys/class/net/{name}/mtu");
    match std::fs::read_to_string(&path) {
        Ok(text) => text.trim().parse().unwrap_or_else(|_| {
            log::warn!("no MTU in {path}, assuming {DEFAULT_LINK_MTU}");
            DEFAULT_LINK_MTU
        }),
        Err(error) => {
            log::debug!("no MTU in {path}: {error}, assuming {DEFAULT_LINK_MTU}");
            DEFAULT_LINK_MTU
        }
    }
}

#[cfg(feature = "hardware")]
fn default_ref_clk_hz() -> u32 {
    plutosky_streamd::ad9361::DEFAULT_REF_CLK_HZ
}

#[cfg(not(feature = "hardware"))]
fn default_ref_clk_hz() -> u32 {
    BOARD_REF_CLK_HZ
}

fn parse_address(text: &str) -> Result<u64, String> {
    let trimmed = text.trim();
    let parsed = match trimmed
        .strip_prefix("0x")
        .or_else(|| trimmed.strip_prefix("0X"))
    {
        Some(hex) => u64::from_str_radix(hex, 16),
        None => trimmed.parse(),
    };
    parsed.map_err(|_| format!("`{text}` is not an address"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_control_plane_listens_on_every_interface_unless_bound() {
        let cli = Cli::try_parse_from(["plutosky-streamd", "--csr-json", "csr.json"]).unwrap();
        assert_eq!(cli.bind, IpAddr::V4(Ipv4Addr::UNSPECIFIED));

        let cli = Cli::try_parse_from([
            "plutosky-streamd",
            "--csr-json",
            "csr.json",
            "--bind",
            "127.0.0.1",
        ])
        .unwrap();
        assert_eq!(cli.bind, IpAddr::V4(Ipv4Addr::LOCALHOST));

        assert!(
            Cli::try_parse_from([
                "plutosky-streamd",
                "--csr-json",
                "csr.json",
                "--bind",
                "not-an-address",
            ])
            .is_err()
        );
    }

    #[test]
    fn the_version_needs_no_other_option() {
        let shown = Cli::try_parse_from(["plutosky-streamd", "--version"]).unwrap_err();
        assert_eq!(shown.kind(), clap::error::ErrorKind::DisplayVersion);
        assert_eq!(
            shown.to_string(),
            format!("{DAEMON_NAME} {}\n", env!("CARGO_PKG_VERSION"))
        );
    }

    #[test]
    fn the_session_cap_defaults_to_the_shared_limit_and_accepts_zero() {
        let cli = Cli::try_parse_from(["plutosky-streamd", "--csr-json", "csr.json"]).unwrap();
        assert_eq!(cli.max_sessions, DEFAULT_MAX_SESSIONS);

        let cli = Cli::try_parse_from([
            "plutosky-streamd",
            "--csr-json",
            "csr.json",
            "--max-sessions",
            "0",
        ])
        .unwrap();
        assert_eq!(cli.max_sessions, 0);

        assert!(
            Cli::try_parse_from([
                "plutosky-streamd",
                "--csr-json",
                "csr.json",
                "--max-sessions",
                "-1",
            ])
            .is_err()
        );
    }
}
