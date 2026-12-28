//! What the daemon says when the radio's sample clock drops out. On its own
//! because the logger is global to a test program.

use std::net::Ipv4Addr;
use std::sync::atomic::{AtomicUsize, Ordering};

use plutosky_streamd::radio::{Direction, FakeRadio};
use plutosky_streamd::stream::StreamRequest;
use plutosky_streamd::stream::format::{Mtu, WireFormat};
use plutosky_streamd::testing::fake_daemon_with_radio;

static ERRORS: AtomicUsize = AtomicUsize::new(0);

struct CountClockErrors;

impl log::Log for CountClockErrors {
    fn enabled(&self, metadata: &log::Metadata<'_>) -> bool {
        metadata.level() == log::Level::Error
    }

    fn log(&self, record: &log::Record<'_>) {
        if self.enabled(record.metadata()) && record.args().to_string().contains("sample clock") {
            ERRORS.fetch_add(1, Ordering::Relaxed);
        }
    }

    fn flush(&self) {}
}

#[test]
fn each_loss_of_the_sample_clock_is_logged_once() {
    log::set_logger(&CountClockErrors).unwrap();
    log::set_max_level(log::LevelFilter::Error);
    // A rate change stops this clock too, which is no loss.
    let radio = FakeRadio::disturbing_clock();
    let clock = radio.clock();
    let (daemon, _parts) = fake_daemon_with_radio(0, radio);
    daemon.set_sample_rate(1, None, 5_000_000).unwrap();
    daemon
        .open_stream(
            1,
            StreamRequest {
                direction: Direction::Rx,
                channels: vec![0],
                format: WireFormat::Cs12,
                mtu: Mtu::Standard,
                host_ip: Ipv4Addr::LOCALHOST,
                host_port: 40_000,
            },
        )
        .unwrap();
    let logged_after_ticks = || {
        for _ in 0..3 {
            daemon.status(1).expect("the session has an open stream");
        }
        ERRORS.swap(0, Ordering::Relaxed)
    };

    assert_eq!(logged_after_ticks(), 0);
    clock.drop_out();
    assert_eq!(logged_after_ticks(), 1);
    daemon.set_sample_rate(1, None, 4_000_000).unwrap();
    assert_eq!(logged_after_ticks(), 0);
    clock.drop_out();
    assert_eq!(logged_after_ticks(), 1);
}
