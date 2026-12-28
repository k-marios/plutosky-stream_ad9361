//! How the daemon program ends on a signal, run with every hardware dependency
//! faked.

use std::net::{TcpListener, TcpStream, UdpSocket};
use std::os::unix::process::CommandExt;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::time::{Duration, Instant};

const TIMEOUT: Duration = Duration::from_secs(20);

struct Program(Child);

impl Program {
    /// Starts the daemon and waits until it serves, which is after it set up
    /// its signals. `ignored` is a signal it is started with ignored, as nohup
    /// does.
    fn start(ignored: Option<i32>) -> Self {
        // Ports that were free a moment ago.
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let control = listener.local_addr().unwrap();
        let socket = UdpSocket::bind("127.0.0.1:0").unwrap();
        let discovery = socket.local_addr().unwrap();
        drop((listener, socket));

        let mut command = Command::new(env!("CARGO_BIN_EXE_plutosky-streamd"));
        command
            .args(["--fake", "--bind", "127.0.0.1", "--csr-json"])
            .arg(concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/tests/fixtures/csr.json"
            ))
            .args(["--control-port", &control.port().to_string()])
            .args(["--discovery-port", &discovery.port().to_string()])
            .stderr(Stdio::null());
        // SAFETY: signal() is async-signal-safe. The test program may itself run
        // with these ignored, which a child would inherit.
        unsafe {
            command.pre_exec(move || {
                for signal in [libc::SIGHUP, libc::SIGQUIT] {
                    let action = if ignored == Some(signal) {
                        libc::SIG_IGN
                    } else {
                        libc::SIG_DFL
                    };
                    libc::signal(signal, action);
                }
                Ok(())
            });
        }
        let mut program = Self(command.spawn().unwrap());
        let deadline = Instant::now() + TIMEOUT;
        while TcpStream::connect(control).is_err() {
            assert!(Instant::now() < deadline, "the daemon does not serve");
            assert!(program.0.try_wait().unwrap().is_none(), "it ended");
            std::thread::sleep(Duration::from_millis(10));
        }
        program
    }

    fn signal(&self, signal: i32) {
        // SAFETY: the child was not waited for yet, so the id is still its own.
        assert_eq!(unsafe { libc::kill(self.0.id() as i32, signal) }, 0);
    }

    fn wait(&mut self, timeout: Duration) -> Option<ExitStatus> {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if let Some(status) = self.0.try_wait().unwrap() {
                return Some(status);
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        None
    }
}

impl Drop for Program {
    fn drop(&mut self) {
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

#[test]
fn a_termination_signal_ends_the_daemon_cleanly() {
    for signal in [libc::SIGTERM, libc::SIGINT, libc::SIGHUP, libc::SIGQUIT] {
        let mut program = Program::start(None);
        program.signal(signal);
        let status = program.wait(TIMEOUT).expect("the daemon ends");
        assert_eq!(status.code(), Some(0), "signal {signal}: {status}");
    }
}

#[test]
fn a_hangup_that_was_ignored_at_the_start_stays_ignored() {
    let mut program = Program::start(Some(libc::SIGHUP));
    program.signal(libc::SIGHUP);
    assert!(program.wait(Duration::from_millis(500)).is_none());
    program.signal(libc::SIGTERM);
    let status = program.wait(TIMEOUT).expect("the daemon ends");
    assert_eq!(status.code(), Some(0));
}
