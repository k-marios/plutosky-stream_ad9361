"""What the command line tools share: a short message in place of a traceback for
what a user can put right, such as a wrong path or a board that is switched off."""

import argparse
import contextlib
import os
import sys

EXIT_ERROR = 2
EXIT_INTERRUPTED = 130
MAX_PORT = 65535
MAX_RATE_HZ = 0xFFFFFFFF  # what the protocol can carry


def fail(message):
    """Ends the program with this message."""
    print("%s: error: %s" % (os.path.basename(sys.argv[0]), message), file=sys.stderr)
    sys.exit(EXIT_ERROR)


@contextlib.contextmanager
def needs(packages):
    """For the imports of a tool that are not in Python's own library."""
    try:
        yield
    except ImportError as error:
        fail("%s. This needs %s, see tools/README.md" % (error, packages))


# The types of arguments. argparse shows the name of such a function: "invalid port
# value: '70000'".


def port(text):
    value = int(text)
    if not 0 <= value <= MAX_PORT:
        raise ValueError
    return value


def endpoint(text):
    """ADDRESS:PORT as the pair that a socket takes."""
    host, _, number_text = text.rpartition(":")
    try:
        return host or "0.0.0.0", port(number_text)
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not of the form ADDRESS:PORT" % text) from None


def number(text):
    """A whole number, decimal or 0x hex."""
    return int(text, 0)


def rate(text):
    """A sample rate in Hz."""
    hz = float(text)
    if not 0 <= hz <= MAX_RATE_HZ:
        raise ValueError
    return hz


def seconds(text):
    """A length of time."""
    value = float(text)
    if not 0 <= value < float("inf"):
        raise ValueError
    return value


def bind(sock, address):
    try:
        sock.bind(address)
    except OSError as error:
        raise OSError("cannot listen on %s:%d: %s" % (*address, error.strerror)) from None


def _finish_output():
    """Writes out what print() still holds. Where that fails, it is thrown away, or
    Python would try again at its end and complain."""
    try:
        if sys.stdout is not None:
            sys.stdout.flush()
    except OSError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def run(main, *expected):
    """Runs main() and ends the program with what it returns. A text given to
    sys.exit(), OSError and the exceptions named here end it with a message."""
    code = message = None
    try:
        try:
            code = main()
        except SystemExit as end:
            code = end.code
            if isinstance(code, str):
                message = code
        if sys.stdout is not None:
            sys.stdout.flush()
    except KeyboardInterrupt:
        code = EXIT_INTERRUPTED
    except BrokenPipeError:
        # Whatever read the output, such as head, has seen enough.
        code = 1
    except (OSError, *expected) as error:
        message = str(error)
        if isinstance(error, OSError) and error.filename is not None:
            message = "%s: %s" % (error.filename, error.strerror)
    _finish_output()
    if message is not None:
        fail(message)
    sys.exit(code)
