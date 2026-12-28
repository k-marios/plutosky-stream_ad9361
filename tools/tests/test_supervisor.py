"""The S99plutosky daemon supervisor against a stub daemon, and its network setup.

The supervisor is run directly, with its paths and restart policy redirected
through the environment, so the tests need neither root nor /opt. A stub daemon
records starts and exits on request; a fake ``logger`` and a stand-in for the
back-off sleep make the log messages and the delays observable.

The shell is the first ``sh`` on ``PATH``. To test under the board's shell, put a
directory with ``sh`` linked to BusyBox in front.

The network setup runs through ``start``, which ends after it on a machine
without ``/dev/gemslot0``, with stand-ins for ``ifconfig`` and the DHCP client.
"""

import os
import shutil
import signal
import subprocess
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
S99 = os.path.join(ROOT, "firmware", "rootfs-overlay", "etc", "init.d", "S99plutosky")

SH = shutil.which("sh")
REAL_SLEEP = shutil.which("sleep")

pytestmark = pytest.mark.skipif(SH is None or REAL_SLEEP is None,
                                reason="needs a POSIX shell and sleep")

WAIT_TIMEOUT_S = 10.0
STOP_TIMEOUT_S = 5.0

# The stub counts its invocations in $TEST_STATE/count and appends events of the
# form "start <n> <pid>", "clean <n> <pid>", "run <n> <pid>" and
# "term <n> <pid>". It fails the first TEST_FAIL_COUNT runs, optionally sleeping
# on one of them to simulate a stable run, then either exits cleanly or runs
# until signalled.
STUB_DAEMON = """#!/bin/sh
state=$TEST_STATE
count=0
[ -f "$state/count" ] && count=$(cat "$state/count")
count=$((count + 1))
echo "$count" > "$state/count"
echo "start $count $$" >> "$state/events"
# Output that nobody reads must not end the run, as in the daemon.
trap '' PIPE
echo "output of run $count"
echo "errors of run $count" >&2
# More than a pipe holds, so that this waits if nobody reads and nobody hung up.
[ -z "${TEST_LOGGER_DIES:-}" ] || head -c 200000 /dev/zero
if [ "$count" -le "${TEST_FAIL_COUNT:-0}" ]; then
    if [ "$count" = "${TEST_LONG_FAIL_RUN:-0}" ]; then
        "$TEST_REAL_SLEEP" "${TEST_LONG_FAIL_SECONDS:-0}"
    fi
    exit "${TEST_FAIL_STATUS:-1}"
fi
if [ "${TEST_EXIT_CLEAN:-0}" = 1 ]; then
    echo "clean $count $$" >> "$state/events"
    exit 0
fi
trap 'echo "stopping run $count"; echo "term $count $$" >> "$state/events"; exit 0' TERM INT
echo "run $count $$" >> "$state/events"
while :; do
    "$TEST_REAL_SLEEP" 0.05
done
"""

FAKE_LOGGER = """#!/bin/sh
[ -z "${TEST_LOGGER_DIES:-}" ] || [ "$1" != -t ] || exit 1
cat >> "$TEST_LOG_FILE"
"""

FAKE_SLEEP = """#!/bin/sh
printf '%s\\n' "$1" >> "$TEST_SLEEP_LOG"
"""

# On SIGTERM, udhcpc -R gives the lease back and has its script clear the address
# before it exits.
# The start script's own client, with -b, goes on in the background. Only what the
# script waits for is played here.
DHCP_CLIENT = """#!/bin/sh
case " $* " in *" -b "*) echo "client asks for an address: $*" >> "$TEST_STATE/network"; exit;; esac
trap '"$TEST_REAL_SLEEP" 0.4; echo "client clears the address" >> "$TEST_STATE/network"; exit' TERM
echo running >> "$TEST_STATE/client"
while :; do
    "$TEST_REAL_SLEEP" 0.05
done
"""

# eth0 with an address, unless a test says otherwise. It is up with an MTU of 1500,
# and like the driver it refuses another one until it is down, and always one above
# 9000.
FAKE_IFCONFIG = """#!/bin/sh
echo "ifconfig $*" >> "$TEST_STATE/network"
case "$2 $3" in
    "down ") touch "$TEST_STATE/down";;
    "up ") rm -f "$TEST_STATE/down";;
    "mtu 1500") ;;
    "mtu "*) [ -e "$TEST_STATE/down" ] && [ "$3" -le 9000 ] || exit 1;;
esac
[ $# != 1 ] || [ -n "${TEST_NO_ADDRESS:-}" ] || echo "          inet addr:10.0.0.7  Bcast:10.0.0.255  Mask:255.255.255.0"
"""

# A wall clock that is an hour further on each time it is read.
STEPPING_DATE = """#!/bin/sh
echo step >> "$TEST_STATE/clock"
echo $(($(wc -l < "$TEST_STATE/clock") * 3600))
"""


def write_executable(path, text):
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def wait_until(predicate, timeout=WAIT_TIMEOUT_S):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


def pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Sandbox:
    """A throwaway prefix, config, state directory and PATH for one supervisor."""

    def __init__(self, tmp_path, config_extra="", fake_sleep=False):
        self.prefix = tmp_path / "prefix"
        self.prefix.mkdir()
        write_executable(self.prefix / "daemon", STUB_DAEMON)
        self.config = self.prefix / "config"
        self.config.write_text("# test config\nDAEMON_OPTS=\n" + config_extra,
                               encoding="utf-8")
        self.state = tmp_path / "state"
        self.state.mkdir()
        self.pidfile = tmp_path / "plutosky.pid"
        # `start` creates the pidfile with start-stop-daemon; the supervisor's
        # job is to remove it when it exits.
        self.pidfile.write_text("0\n", encoding="utf-8")
        self.log_file = tmp_path / "logger.log"
        self.sleep_log = tmp_path / "sleep.log"

        self.bin_dir = bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        write_executable(bin_dir / "logger", FAKE_LOGGER)

        self.env = os.environ.copy()
        for key in list(self.env):
            if key.startswith(("SUPERVISE_", "PLUTOSKY_", "TEST_")):
                del self.env[key]
        self.env.update({
            "PATH": str(bin_dir) + os.pathsep + self.env.get("PATH", ""),
            "PLUTOSKY_PREFIX": str(self.prefix),
            "PLUTOSKY_CONFIG": str(self.config),
            "PLUTOSKY_PIDFILE": str(self.pidfile),
            "TEST_STATE": str(self.state),
            "TEST_REAL_SLEEP": REAL_SLEEP,
            "TEST_LOG_FILE": str(self.log_file),
            "TEST_SLEEP_LOG": str(self.sleep_log),
            "TEST_FAIL_COUNT": "0",
        })
        if fake_sleep:
            # By path: sleep is a builtin in BusyBox ash, so a stub that is only
            # on PATH would never run.
            write_executable(bin_dir / "record-sleep", FAKE_SLEEP)
            self.env["SUPERVISE_SLEEP"] = str(bin_dir / "record-sleep")
        self.proc = None
        self.launched_at = None

    def start(self, **overrides):
        env = dict(self.env)
        env.update({key: str(value) for key, value in overrides.items()})
        self.proc = subprocess.Popen([SH, S99, "supervise"], env=env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True)
        self.launched_at = time.monotonic()
        return self.proc

    @property
    def events(self):
        path = self.state / "events"
        if not path.exists():
            return []
        return [line.split() for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip()]

    @property
    def starts(self):
        return [event for event in self.events if event[0] == "start"]

    @property
    def sleeps(self):
        if not self.sleep_log.exists():
            return []
        return [line.strip() for line in
                self.sleep_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    @property
    def log(self):
        if not self.log_file.exists():
            return ""
        return self.log_file.read_text(encoding="utf-8")

    def cleanup(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
            for stream in (self.proc.stdout, self.proc.stderr):
                if stream is not None:
                    stream.close()
        # Do not leave a stub daemon or supervisor behind if an assertion failed.
        for event in self.events:
            if event[0] in ("start", "run"):
                try:
                    os.kill(int(event[2]), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass


@pytest.fixture
def sandbox(tmp_path):
    boxes = []

    def make(**kwargs):
        box = Sandbox(tmp_path, **kwargs)
        boxes.append(box)
        return box

    yield make
    for box in boxes:
        box.cleanup()


def test_supervisor_gives_up_after_consecutive_fast_failures(sandbox):
    box = sandbox(fake_sleep=True)
    proc = box.start(TEST_FAIL_COUNT=100)
    _, stderr = proc.communicate(timeout=WAIT_TIMEOUT_S)

    assert proc.returncode == 1
    assert len(box.starts) == 5
    assert box.sleeps == ["1", "2", "4", "8"]
    assert box.log.count("restarting in") == 4
    assert "restarting in 8s" in box.log
    assert "giving up after 5 consecutive fast failures" in box.log
    assert "status 1" in box.log
    assert "giving up after 5 consecutive fast failures" in stderr
    assert not box.pidfile.exists()


def test_supervisor_honours_config_limits_and_environment_overrides(sandbox):
    box = sandbox(
        fake_sleep=True,
        config_extra="SUPERVISE_MAX_FAILURES=4\nSUPERVISE_BACKOFF_MAX=8\n"
                     "SUPERVISE_STABLE_SECONDS=30\n",
    )
    # The environment's delay cap wins over the config file's 8 s.
    proc = box.start(TEST_FAIL_COUNT=100, SUPERVISE_BACKOFF_MAX=2)
    proc.communicate(timeout=WAIT_TIMEOUT_S)

    assert proc.returncode == 1
    assert len(box.starts) == 4
    assert box.sleeps == ["1", "2", "2"]
    assert "giving up after 4 consecutive fast failures" in box.log
    assert not box.pidfile.exists()


def test_supervisor_caps_the_backoff_at_sixteen_seconds(sandbox):
    box = sandbox(fake_sleep=True)
    proc = box.start(TEST_FAIL_COUNT=100, SUPERVISE_MAX_FAILURES=7)
    proc.communicate(timeout=WAIT_TIMEOUT_S)

    assert proc.returncode == 1
    assert len(box.starts) == 7
    assert box.sleeps == ["1", "2", "4", "8", "16", "16"]
    assert box.log.count("restarting in") == 6
    assert "giving up after 7 consecutive fast failures" in box.log
    assert not box.pidfile.exists()


def test_supervisor_restarts_a_failing_daemon_and_stops_on_term(sandbox):
    box = sandbox(fake_sleep=True)
    proc = box.start(TEST_FAIL_COUNT=2, SUPERVISE_BACKOFF_MAX=1)

    assert wait_until(lambda: any(event[0] == "run" for event in box.events))
    assert box.sleeps == ["1", "1"]
    assert box.pidfile.exists()
    run = next(event for event in box.events if event[0] == "run")
    daemon_pid = int(run[2])

    proc.send_signal(signal.SIGTERM)
    _, stderr = proc.communicate(timeout=STOP_TIMEOUT_S)

    assert proc.returncode == 0
    assert not box.pidfile.exists()
    assert any(event[0] == "term" and event[2] == run[2] for event in box.events)
    assert not pid_alive(daemon_pid)
    assert box.log.count("restarting in 1s") == 2
    assert "giving up" not in box.log
    assert "giving up" not in stderr


def test_supervisor_stops_promptly_during_backoff(sandbox):
    box = sandbox()
    proc = box.start(TEST_FAIL_COUNT=100, SUPERVISE_MAX_FAILURES=4,
                     SUPERVISE_BACKOFF_MAX=16, SUPERVISE_STABLE_SECONDS=30)

    assert wait_until(lambda: "restarting in 4s" in box.log), box.log
    # Reaching the 4 s back-off means the 1 s and 2 s sleeps really happened.
    assert time.monotonic() - box.launched_at >= 2.5

    started = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    _, stderr = proc.communicate(timeout=STOP_TIMEOUT_S)
    elapsed = time.monotonic() - started

    assert proc.returncode == 0
    assert elapsed < 2.0, "stop waited for the 4 s back-off sleep"
    assert not box.pidfile.exists()
    assert len(box.starts) == 3
    assert box.log.count("restarting in") == 3
    assert "giving up" not in box.log
    assert "giving up" not in stderr


def test_supervisor_resets_failures_after_a_stable_run(sandbox):
    box = sandbox(fake_sleep=True)
    # Run times are whole seconds, so a fast run can count as 1 s but not as 2.
    proc = box.start(TEST_FAIL_COUNT=100, TEST_LONG_FAIL_RUN=2,
                     TEST_LONG_FAIL_SECONDS="2.1", SUPERVISE_MAX_FAILURES=2,
                     SUPERVISE_STABLE_SECONDS=2, SUPERVISE_BACKOFF_MAX=16)
    proc.communicate(timeout=WAIT_TIMEOUT_S)

    assert proc.returncode == 1
    assert len(box.starts) == 4
    assert box.sleeps == ["1", "1", "1"]
    assert box.log.count("restarting in 1s") == 3
    assert "giving up after 2 consecutive fast failures" in box.log
    assert not box.pidfile.exists()


def test_supervisor_sends_what_the_daemon_prints_to_syslog(sandbox):
    box = sandbox(fake_sleep=True)
    proc = box.start(TEST_FAIL_COUNT=2)
    assert wait_until(lambda: any(event[0] == "run" for event in box.events))
    proc.send_signal(signal.SIGTERM)
    # This also waits for the loggers, which hold the same output pipes.
    stdout, stderr = proc.communicate(timeout=STOP_TIMEOUT_S)

    assert proc.returncode == 0
    for run in (1, 2, 3):
        assert "output of run %d" % run in box.log
        assert "errors of run %d" % run in box.log
    assert "stopping run 3" in box.log
    assert (stdout, stderr) == ("", "")
    assert [path.name for path in box.pidfile.parent.glob("*.pid*")] == []


def test_supervisor_keeps_the_daemon_running_without_a_logger(sandbox):
    box = sandbox(fake_sleep=True)
    proc = box.start(TEST_LOGGER_DIES=1)
    assert wait_until(lambda: any(event[0] == "run" for event in box.events))
    time.sleep(0.3)
    assert len(box.starts) == 1
    assert pid_alive(int(box.starts[0][2]))
    proc.send_signal(signal.SIGTERM)
    proc.communicate(timeout=STOP_TIMEOUT_S)
    assert proc.returncode == 0


def test_supervisor_ends_after_a_clean_exit(sandbox):
    box = sandbox(fake_sleep=True)
    proc = box.start(TEST_EXIT_CLEAN=1)
    proc.communicate(timeout=WAIT_TIMEOUT_S)

    assert proc.returncode == 0
    assert len(box.starts) == 1
    assert any(event[0] == "clean" for event in box.events)
    assert box.sleeps == []
    assert "restarting" not in box.log
    assert "giving up" not in box.log
    assert not box.pidfile.exists()


def test_supervisor_does_not_take_a_clock_step_for_a_stable_run(sandbox):
    box = sandbox(fake_sleep=True)
    write_executable(box.bin_dir / "date", STEPPING_DATE)
    proc = box.start(TEST_FAIL_COUNT=100, SUPERVISE_MAX_FAILURES=3)
    proc.communicate(timeout=WAIT_TIMEOUT_S)

    assert proc.returncode == 1
    assert len(box.starts) == 3
    assert box.sleeps == ["1", "2"]


@pytest.mark.parametrize("bad", ["", "five", "-1", "2.5", "08", "9999999999"])
def test_supervisor_replaces_unusable_limits_with_the_defaults(sandbox, bad):
    names = ("SUPERVISE_MAX_FAILURES", "SUPERVISE_BACKOFF_MAX", "SUPERVISE_STABLE_SECONDS")
    box = sandbox(fake_sleep=True, config_extra="".join("%s=%s\n" % (name, bad)
                                                        for name in names))
    proc = box.start(TEST_FAIL_COUNT=100)
    _, stderr = proc.communicate(timeout=WAIT_TIMEOUT_S)

    assert proc.returncode == 1
    assert box.sleeps == ["1", "2", "4", "8"]
    for name, default in zip(names, (5, 16, 30)):
        assert "%s='%s' is not a whole number below 10^9, using %d" % (name, bad, default) \
            in box.log
    # The give-up message is the only output: no complaint from the shell.
    assert stderr.count("\n") == 1 and "giving up after 5" in stderr


def bring_network_up(box, client, **env):
    """Runs the start arm next to a running process and returns what happened to
    eth0, in order, and whether the process is still there."""
    write_executable(box.bin_dir / "ifconfig", FAKE_IFCONFIG)
    write_executable(box.bin_dir / "fw_printenv", "#!/bin/sh\nexit 1\n")
    write_executable(box.bin_dir / client, DHCP_CLIENT)
    pidfile = box.state / "client.pid"
    # Started by a shell that exits, so that the pid is free once it has ended.
    subprocess.run([SH, "-c", '"$0" > /dev/null 2>&1 & echo $! > "$1"',
                    str(box.bin_dir / client), str(pidfile)], env=box.env, check=True)
    pid = int(pidfile.read_text())
    try:
        assert wait_until((box.state / "client").exists)
        subprocess.run([SH, S99, "start"], check=True, capture_output=True, timeout=WAIT_TIMEOUT_S,
                       env=dict(box.env, PLUTOSKY_DHCP_PIDFILE=str(pidfile), **env))
        return (box.state / "network").read_text().splitlines(), pid_alive(pid)
    finally:
        if pid_alive(pid):
            os.kill(pid, signal.SIGKILL)


STATIC_ADDRESS = "ifconfig eth0 192.168.200.10 netmask 255.255.255.0 broadcast 192.168.200.255"


@pytest.mark.skipif(os.path.exists("/dev/gemslot0"), reason="would start the daemon")
def test_the_static_address_is_set_after_the_dhcp_client_has_gone(sandbox):
    box = sandbox(config_extra="ETH_IPADDR=192.168.200.10\n")
    network, running = bring_network_up(box, "udhcpc")
    assert network[-2:] == ["client clears the address", STATIC_ADDRESS]
    assert not running


@pytest.mark.skipif(os.path.exists("/dev/gemslot0"), reason="would start the daemon")
@pytest.mark.parametrize("client, address", [("other", "ETH_IPADDR=192.168.200.10\n"),
                                             ("udhcpc", "")],
                         ids=["stale_pidfile", "no_static_address"])
def test_only_a_dhcp_client_in_the_way_is_stopped(sandbox, client, address):
    network, running = bring_network_up(sandbox(config_extra=address), client)
    assert running
    assert "client clears the address" not in network


@pytest.mark.skipif(os.path.exists("/dev/gemslot0"), reason="would start the daemon")
def test_a_dhcp_client_without_an_address_makes_way_for_the_next(sandbox):
    network, running = bring_network_up(sandbox(), "udhcpc", TEST_NO_ADDRESS="1")
    assert network[-2] == "client clears the address"
    assert network[-1].startswith("client asks for an address: -i eth0 ")
    # It has to go on after it has an address (no -q), to renew the lease, and to
    # clear the address when it is stopped (-R).
    options = network[-1].split()
    assert "-q" not in options and "-R" in options
    assert not running


@pytest.mark.skipif(os.path.exists("/dev/gemslot0"), reason="would start the daemon")
@pytest.mark.parametrize("mtu, changes", [
    (1500, ["ifconfig eth0 mtu 1500", "ifconfig eth0 up"]),
    (3000, ["ifconfig eth0 mtu 3000", "client clears the address", "ifconfig eth0 down",
            "ifconfig eth0 mtu 3000", "ifconfig eth0 up"]),
    (9001, ["ifconfig eth0 mtu 9001", "client clears the address", "ifconfig eth0 down",
            "ifconfig eth0 mtu 9001", "ifconfig eth0 up"])])
def test_the_port_is_taken_down_only_for_another_mtu(sandbox, mtu, changes):
    box = sandbox(config_extra="ETH_IPADDR=192.168.200.10\nETH_MTU=%d\n" % mtu)
    network, _ = bring_network_up(box, "udhcpc")
    # With the MTU it has, the client goes later, before the address is set.
    assert network == changes + ["client clears the address"] * (mtu == 1500) + [STATIC_ADDRESS]
