"""Network diagnostics: tell "the network stopped" from "the app stopped".

A feed that stops delivering frames looks the same in `app.log` whichever side
failed: `source_fps` decays to 0, `qrec` stays low, and about 8 s later the feed
is declared lost and rebuilt. There are two very different causes behind it:

  * packets stopped arriving (camera, cable, switch, Wi-Fi), or
  * packets keep arriving but the ingest thread is blocked
    (`docs/NDI_OPEN_BUGS.md` section 1).

This module records what the network looked like, so the next outage can be
sorted into one of those. It samples, on background threads, things that need no
admin rights and no native bindings (`ctypes` is not guaranteed to load on the
target PCs):

  * NIC receive/transmit rate, discards and errors, TCP retransmits and UDP
    receive errors, from `netstat`. If receive traffic stays at the camera's
    bitrate while a feed's frames have stopped, the data is arriving and the
    app is not consuming it.
  * Per-camera round-trip time and loss, from a long-running `ping` child per
    sender. Packet loss or a timeout while the feed stalls points at the
    camera or the path to it. The ping target is the machine name in the NDI
    source name ("MACHINE (SOURCE)"), which Windows resolves by mDNS/LLMNR/DNS.
  * The link speed and state of the physical adapters, from `Get-NetAdapter`,
    logged when it changes (a port that renegotiated down to 100 Mbps is a
    classic cause of bursts of loss).

Everything is written to the log as `net ...` lines, and `context_for()` gives
the one-line summary that `TelemetryHub` logs when it declares a feed lost.

The NDI SDK's own receive statistics (frames its receive queue dropped) are not
available: they belong to the receiver `ndisrc` creates internally, and a second
receiver would double the load on the camera.

Do NOT use NDI from this module, not even GStreamer's `ndideviceprovider` to
look up a sender's address. A second NDI context alive in the app's process made
the process hang at exit every time (4 of 4 runs, against 0 of 11 without it):
one thread stuck in `Processing.NDI.Lib.x64.dll` teardown, the failure in
`docs/NDI_OPEN_BUGS.md` section 2. Everything here goes through child processes.

All blocking work (child processes) runs on background threads; the
Qt thread only ever reads the latest results under a lock. Nothing here may
raise into the caller: a diagnostics failure disables that probe and says so
once.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

LOGGER = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 2.0
LINK_POLL_SECONDS = 120.0
# Each `ping` child is asked for this many echoes (one per second) and is
# restarted by us before it runs out, so a crashed app leaves a stray `ping`
# for at most this long, and ping never prints its (localised) summary block.
_PING_COUNT = 1800
_PING_RESTART_AFTER_SECONDS = 1500.0
_PING_NO_REPLY_RETRY_SECONDS = 30.0
_COMMAND_TIMEOUT_SECONDS = 10.0
_POWERSHELL_TIMEOUT_SECONDS = 30.0
_COUNTER_WRAP = 1 << 32
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

Runner = Callable[[Sequence[str], float], str]


def run_command(argv: Sequence[str], timeout: float) -> str:
    """Run a command and return its stdout ("" on a non-zero exit is not an error)."""
    completed = subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=_CREATE_NO_WINDOW,
    )
    return completed.stdout


# --------------------------------------------------------------------------
# netstat parsing
# --------------------------------------------------------------------------

_NUMBER_ROW = re.compile(r"^\s*\D+?\s+(\d+)(?:\s+(\d+))?\s*$")
_EQUALS_ROW = re.compile(r"^\s*[^=\n]+=\s*(\d+)\s*$")


@dataclass(frozen=True, slots=True)
class NicCounters:
    """One reading of the cumulative interface and protocol counters."""

    at: float
    rx_bytes: int
    tx_bytes: int
    rx_packets: int
    rx_discards: int
    rx_errors: int
    tcp_retransmits: int | None = None
    udp_rx_errors: int | None = None


def parse_netstat_interface(text: str) -> dict[str, int] | None:
    """Parse `netstat -e`: bytes, packets, discards and errors, Received and Sent.

    Rows are matched by position, not by label, so a localised Windows works.
    The rows are Bytes, Unicast packets, Non-unicast packets, Discards, Errors
    and Unknown protocols (the last has one column).
    """
    rows: list[tuple[int, int | None]] = []
    for line in text.splitlines():
        match = _NUMBER_ROW.match(line)
        if match:
            second = match.group(2)
            rows.append((int(match.group(1)), int(second) if second is not None else None))
    two_column = [row for row in rows if row[1] is not None]
    if len(two_column) < 5:
        return None
    (rx_bytes, tx_bytes), (rx_ucast, _), (rx_nucast, _), (rx_disc, tx_disc), (rx_err, tx_err) = (
        (row[0], row[1] or 0) for row in two_column[:5]
    )
    return {
        "rx_bytes": rx_bytes,
        "tx_bytes": tx_bytes,
        "rx_packets": rx_ucast + rx_nucast,
        "rx_discards": rx_disc,
        "rx_errors": rx_err,
    }


def parse_netstat_tcp_retransmits(text: str) -> int | None:
    """`Segments Retransmitted` from `netstat -n -s -p tcp`, or None if absent."""
    match = re.search(r"Segments\s+Retransmitted\s*=\s*(\d+)", text, re.IGNORECASE)
    if match:
        return int(match.group(1))
    # Localised output: the statistics block is a fixed list, and the
    # retransmit count is the eighth entry.
    rows = [int(m.group(1)) for line in text.splitlines() if (m := _EQUALS_ROW.match(line))]
    return rows[7] if len(rows) >= 8 else None


def parse_netstat_udp_errors(text: str) -> int | None:
    """`Receive Errors` from `netstat -n -s -p udp`, or None if absent."""
    match = re.search(r"Receive\s+Errors\s*=\s*(\d+)", text, re.IGNORECASE)
    if match:
        return int(match.group(1))
    # Fixed order: Datagrams Received, No Ports, Receive Errors, Datagrams Sent.
    rows = [int(m.group(1)) for line in text.splitlines() if (m := _EQUALS_ROW.match(line))]
    return rows[2] if len(rows) >= 4 else None


@dataclass(frozen=True, slots=True)
class NicRates:
    """Per-second rates and error deltas between two `NicCounters` readings."""

    interval_s: float
    rx_mbps: float
    tx_mbps: float
    rx_pps: float
    rx_discards: int
    rx_errors: int
    tcp_retransmits_per_s: float | None
    udp_rx_errors: int | None


def _delta(previous: int, current: int) -> int | None:
    """Counter difference, tolerating a 32-bit wrap; None for a reset."""
    if current >= previous:
        return current - previous
    # `netstat` counters can be 32-bit. A drop from near the top is a wrap.
    if previous >= _COUNTER_WRAP - (1 << 30):
        return current + _COUNTER_WRAP - previous
    return None


def compute_nic_rates(previous: NicCounters, current: NicCounters) -> NicRates | None:
    """Rates between two readings, or None when they cannot be compared."""
    interval = current.at - previous.at
    if interval <= 0:
        return None
    rx = _delta(previous.rx_bytes, current.rx_bytes)
    tx = _delta(previous.tx_bytes, current.tx_bytes)
    packets = _delta(previous.rx_packets, current.rx_packets)
    discards = _delta(previous.rx_discards, current.rx_discards)
    errors = _delta(previous.rx_errors, current.rx_errors)
    if None in (rx, tx, packets, discards, errors):
        return None
    retransmits = None
    if previous.tcp_retransmits is not None and current.tcp_retransmits is not None:
        retrans_delta = _delta(previous.tcp_retransmits, current.tcp_retransmits)
        retransmits = None if retrans_delta is None else retrans_delta / interval
    udp_errors = None
    if previous.udp_rx_errors is not None and current.udp_rx_errors is not None:
        udp_errors = _delta(previous.udp_rx_errors, current.udp_rx_errors)
    return NicRates(
        interval_s=interval,
        rx_mbps=rx * 8 / interval / 1e6,
        tx_mbps=tx * 8 / interval / 1e6,
        rx_pps=packets / interval,
        rx_discards=discards,
        rx_errors=errors,
        tcp_retransmits_per_s=retransmits,
        udp_rx_errors=udp_errors,
    )


class NicSampler:
    """Reads the interface and TCP/UDP counters with three short `netstat` calls.

    `-n` is essential on the protocol calls: without it `netstat -s` resolves
    every remote address through DNS and can take minutes.
    """

    def __init__(self, *, run: Runner = run_command, clock: Callable[[], float] = time.monotonic) -> None:
        self._run = run
        self._clock = clock

    def sample(self) -> NicCounters | None:
        interface = parse_netstat_interface(self._run(["netstat", "-e"], _COMMAND_TIMEOUT_SECONDS))
        if interface is None:
            return None
        retransmits = parse_netstat_tcp_retransmits(
            self._run(["netstat", "-n", "-s", "-p", "tcp"], _COMMAND_TIMEOUT_SECONDS)
        )
        udp_errors = parse_netstat_udp_errors(
            self._run(["netstat", "-n", "-s", "-p", "udp"], _COMMAND_TIMEOUT_SECONDS)
        )
        return NicCounters(
            at=self._clock(),
            tcp_retransmits=retransmits,
            udp_rx_errors=udp_errors,
            **interface,
        )


# --------------------------------------------------------------------------
# ping
# --------------------------------------------------------------------------

_PING_TTL = re.compile(r"\bTTL\s*=", re.IGNORECASE)
_PING_TIME = re.compile(r"(=|<)\s*(\d+)\s*ms", re.IGNORECASE)


def parse_ping_line(line: str) -> tuple[bool, float | None] | None:
    """Classify one line of `ping` output.

    Returns `(True, rtt_ms)` for a reply, `(False, None)` for a lost echo, and
    None for a blank line. A reply is a line carrying both `TTL=` and a time;
    "time<1ms" is reported as 0.5 ms. Anything else non-blank ("Request timed
    out.", "Destination host unreachable.") counts as a loss. The header line is
    skipped by the caller, which knows it is the first.
    """
    text = line.strip()
    if not text:
        return None
    if _PING_TTL.search(text):
        match = _PING_TIME.search(text)
        if match:
            return True, 0.5 if match.group(1) == "<" else float(match.group(2))
    return False, None


_HOSTNAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
_PING_RESOLVED = re.compile(r"\[(\d{1,3}(?:\.\d{1,3}){3})\]")
_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")


def ping_host_for(ndi_name: str) -> str | None:
    """The host to ping for an NDI source name, or None if it has no usable one.

    NDI names look like "MACHINE (SOURCE)", and MACHINE is the sender's host
    name, which Windows resolves (mDNS, LLMNR or DNS). The cameras here
    ("POVZOOM-55014 (POVZoom-55014)") answer to it. The result starts with a
    letter or digit, so it can never be read by `ping` as an option.
    """
    text = ndi_name.strip()
    machine = text.split(" (", 1)[0].strip() if " (" in text else text
    return machine if _HOSTNAME.fullmatch(machine) else None


def parse_ping_header(line: str, host: str) -> str | None:
    """The IPv4 address ping resolved `host` to, from "Pinging NAME [1.2.3.4] with ..."."""
    match = _PING_RESOLVED.search(line)
    if match:
        return match.group(1)
    return host if _IPV4.fullmatch(host) else None


@dataclass(frozen=True, slots=True)
class PingSummary:
    """Recent ping results for one camera."""

    sent: int
    lost: int
    last_ms: float | None
    avg_ms: float
    max_ms: float
    consecutive_lost: int


class PingProbe:
    """One long-running `ping` child against one address, read on a thread.

    The child prints a line per second. `spawn(address)` returns a process-like
    object with `stdout` (an iterable of lines), `terminate()` and `wait()`;
    tests inject a fake.
    """

    def __init__(
        self,
        address: str,
        *,
        spawn: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        window_seconds: float = 10.0,
        restart_after_seconds: float = _PING_RESTART_AFTER_SECONDS,
        retry_delay_seconds: float = 2.0,
        no_reply_retry_seconds: float = _PING_NO_REPLY_RETRY_SECONDS,
    ) -> None:
        self.address = address
        # The IPv4 address the host resolved to, once ping has printed it.
        self.resolved: str | None = None
        self._spawn = spawn or _spawn_ping
        self._clock = clock
        self._window = window_seconds
        self._restart_after = restart_after_seconds
        self._retry_delay = retry_delay_seconds
        self._no_reply_retry = no_reply_retry_seconds
        self._warned_no_reply = False
        self._samples: deque[tuple[float, float | None]] = deque(maxlen=600)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: Any = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name=f"net-ping-{self.address}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._terminate()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)

    def record(self, reply: bool, rtt_ms: float | None) -> None:
        with self._lock:
            self._samples.append((self._clock(), rtt_ms if reply else None))

    def summary(self) -> PingSummary:
        now = self._clock()
        with self._lock:
            recent = [rtt for (at, rtt) in self._samples if now - at <= self._window]
            consecutive = 0
            for _, rtt in reversed(self._samples):
                if rtt is not None:
                    break
                consecutive += 1
        replies = [rtt for rtt in recent if rtt is not None]
        return PingSummary(
            sent=len(recent),
            lost=len(recent) - len(replies),
            last_ms=(recent[-1] if recent else None),
            avg_ms=(sum(replies) / len(replies)) if replies else 0.0,
            max_ms=max(replies, default=0.0),
            consecutive_lost=consecutive,
        )

    def history(self, count: int = 10) -> list[float | None]:
        """The last `count` results, oldest first; None is a lost echo."""
        with self._lock:
            return [rtt for (_, rtt) in list(self._samples)[-count:]]

    def _terminate(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        try:
            process.terminate()
            wait = getattr(process, "wait", None)
            if wait is not None:
                wait(timeout=2.0)  # reap it so no zombie handle is left behind
        except Exception:
            LOGGER.debug("ping terminate raised", exc_info=True)

    def _run(self) -> None:
        while not self._stop.is_set():
            echoes = 0
            spawn_failed = False
            try:
                self._process = self._spawn(self.address)
                started = self._clock()
                header_skipped = False
                for line in self._process.stdout:
                    if self._stop.is_set():
                        break
                    if not header_skipped:
                        # First non-blank line is "Pinging <host> [<ip>] with 32 bytes",
                        # or, for a name that does not resolve, ping's complaint.
                        if line.strip():
                            header_skipped = True
                            self.resolved = parse_ping_header(line, self.address) or self.resolved
                        continue
                    parsed = parse_ping_line(line)
                    if parsed is not None:
                        self.record(*parsed)
                        echoes += 1
                    if self._clock() - started > self._restart_after:
                        break
            except Exception:
                spawn_failed = True
                LOGGER.warning("net ping %s: probe failed", self.address, exc_info=True)
            finally:
                self._terminate()
            delay = self._retry_delay
            if echoes == 0 and not self._stop.is_set():
                # ping produced no echo line at all: either it could not start or the
                # name did not resolve. Do not respawn it every two seconds.
                delay = self._no_reply_retry
                if not spawn_failed and not self._warned_no_reply:
                    self._warned_no_reply = True
                    LOGGER.warning(
                        "net ping %s: ping ended without any reply line (does the name "
                        "resolve?); retrying every %.0f s",
                        self.address,
                        delay,
                    )
            if self._stop.wait(delay):
                return


def _spawn_ping(address: str) -> subprocess.Popen:
    # -4: a host name can resolve to an IPv6 address, whose replies carry no
    # "TTL=" and would all be read as lost.
    return subprocess.Popen(
        ["ping", "-4", "-n", str(_PING_COUNT), "-w", "1000", address],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        errors="replace",
        bufsize=1,
        creationflags=_CREATE_NO_WINDOW,
    )


# --------------------------------------------------------------------------
# link speed
# --------------------------------------------------------------------------

_LINK_SPEED = re.compile(r"([\d.]+)\s*([KMGT]?)bps", re.IGNORECASE)
_UNIT_BPS = {"": 1.0, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}
_ADAPTER_COMMAND = (
    "Get-NetAdapter -Physical | Select-Object Name,InterfaceDescription,Status,LinkSpeed "
    "| ConvertTo-Json -Compress"
)


@dataclass(frozen=True, slots=True)
class AdapterInfo:
    name: str
    description: str
    status: str
    link_speed: str

    @property
    def state(self) -> str:
        return f"{self.status} {self.link_speed}".strip()

    @property
    def speed_bps(self) -> float | None:
        match = _LINK_SPEED.search(self.link_speed)
        if not match:
            return None
        return float(match.group(1)) * _UNIT_BPS[match.group(2).upper()]


def parse_adapters_json(text: str) -> list[AdapterInfo]:
    """Parse `Get-NetAdapter ... | ConvertTo-Json`: one object or a list of them."""
    text = text.strip()
    if not text:
        return []
    data = json.loads(text)
    if isinstance(data, dict):
        data = [data]
    return [
        AdapterInfo(
            name=str(item.get("Name", "")),
            description=str(item.get("InterfaceDescription", "")),
            status=str(item.get("Status", "")),
            link_speed=str(item.get("LinkSpeed", "")),
        )
        for item in data
        if isinstance(item, dict)
    ]


class LinkMonitor:
    """Logs the physical adapters' state, and again whenever it changes."""

    def __init__(self, *, run: Runner = run_command, interval_seconds: float = LINK_POLL_SECONDS) -> None:
        self._run = run
        self._interval = interval_seconds
        self._known: dict[str, AdapterInfo] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run_loop, name="net-link", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)

    def summary(self) -> str:
        """`Ethernet:Up 1 Gbps`-style summary of the adapters that are up."""
        with self._lock:
            known = list(self._known.values())
        up = [a for a in known if a.status.lower() == "up"]
        return ",".join(f"{a.name}:{a.state}" for a in up) or "unknown"

    def poll_once(self) -> None:
        adapters = parse_adapters_json(
            self._run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", _ADAPTER_COMMAND],
                _POWERSHELL_TIMEOUT_SECONDS,
            )
        )
        with self._lock:
            previous = self._known
            self._known = {a.name: a for a in adapters}
        first = not previous
        for adapter in adapters:
            if adapter.status.lower() == "not present":
                continue  # stale driver entries (an unplugged USB NIC, a removed Wi-Fi card)
            before = previous.get(adapter.name)
            if first:
                LOGGER.info(
                    "net adapter name=%r state=%r description=%r",
                    adapter.name,
                    adapter.state,
                    adapter.description,
                )
            elif before is None or before.state != adapter.state:
                LOGGER.warning(
                    "net adapter CHANGED name=%r from=%r to=%r",
                    adapter.name,
                    before.state if before else "absent",
                    adapter.state,
                )
            speed = adapter.speed_bps
            if adapter.status.lower() == "up" and speed is not None and speed < 1e9 and (
                first or before is None or before.state != adapter.state
            ):
                LOGGER.warning(
                    "net adapter %r is up at %s, below 1 Gbps: check the cable and switch port",
                    adapter.name,
                    adapter.link_speed,
                )

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.poll_once()
            except Exception:
                LOGGER.warning("net adapter poll failed", exc_info=True)
            if self._stop.wait(self._interval):
                return


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------


class NetworkDiagnostics:
    """Samples the network on background threads and answers `context_for`.

    `ndi_names` maps feed id -> NDI source name; only those feeds are pinged,
    at the machine name inside the source name (`ping_host_for`). The
    collaborators are injectable so the whole thing runs under test with no
    processes or network.
    """

    def __init__(
        self,
        ndi_names: Mapping[str, str],
        *,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        nic: NicSampler | None = None,
        link: LinkMonitor | None = None,
        ping_factory: Callable[[str], PingProbe] | None = None,
        history_samples: int = 40,
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("interval_seconds must be positive")
        self._ndi_names = dict(ndi_names)
        self._interval = float(interval_seconds)
        self._nic = nic or NicSampler()
        self._link = link if link is not None else LinkMonitor()
        self._ping_factory = ping_factory or PingProbe
        self._previous: NicCounters | None = None
        self._history: deque[NicRates] = deque(maxlen=history_samples)
        self._probes: dict[str, PingProbe] = {}
        self._no_host: set[str] = set()
        self._nic_failed = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        if sys.platform != "win32":
            LOGGER.info("net diagnostics are only implemented on Windows; skipping")
            return
        LOGGER.info(
            "net diagnostics started interval_s=%.1f feeds=%s",
            self._interval,
            sorted(self._ndi_names),
        )
        self._link.start()
        self._thread = threading.Thread(target=self._run, name="net-diag", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=3.0)
        with self._lock:
            probes = list(self._probes.values())
            self._probes.clear()
        for probe in probes:
            probe.stop()
        self._link.stop()

    def tick(self) -> None:
        """One sample-and-log pass. Public so tests can drive it directly."""
        self._tick_nic()
        self._tick_pings()

    def context_for(self, feed_id: str) -> str:
        """One line describing the network at this moment, for the lost-feed log."""
        with self._lock:
            history = list(self._history)
            probe = self._probes.get(feed_id)
        parts: list[str] = []
        if history:
            recent = history[-8:]
            parts.append("nic_rx_mbps_last8=[" + ",".join(f"{r.rx_mbps:.1f}" for r in recent) + "]")
            parts.append(f"nic_rx_errors={sum(r.rx_errors for r in history)}")
            parts.append(f"nic_rx_discards={sum(r.rx_discards for r in history)}")
            retrans = [r.tcp_retransmits_per_s for r in history if r.tcp_retransmits_per_s is not None]
            if retrans:
                parts.append(f"tcp_retransmits_per_s_max={max(retrans):.1f}")
        else:
            parts.append("nic=no_samples")
        if probe is not None:
            summary = probe.summary()
            trail = " ".join("x" if v is None else f"{v:.0f}" for v in probe.history(10))
            parts.append(
                f"host={probe.address} ip={probe.resolved or '?'} "
                f"ping=[{trail}] lost={summary.lost}/{summary.sent} "
                f"avg_ms={summary.avg_ms:.1f} consecutive_lost={summary.consecutive_lost}"
            )
        else:
            parts.append("ping=none")
        parts.append(f"link={self._link.summary()}")
        return " ".join(parts)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                LOGGER.warning("net diagnostics tick failed", exc_info=True)
            if self._stop.wait(self._interval):
                return

    def _tick_nic(self) -> None:
        if self._nic_failed:
            return
        try:
            current = self._nic.sample()
        except Exception:
            LOGGER.warning("net nic sampling failed; disabling it", exc_info=True)
            self._nic_failed = True
            return
        if current is None:
            LOGGER.warning("net nic: could not read interface counters; disabling it")
            self._nic_failed = True
            return
        previous, self._previous = self._previous, current
        if previous is None:
            return
        rates = compute_nic_rates(previous, current)
        if rates is None:
            return
        with self._lock:
            self._history.append(rates)
        level = logging.WARNING if (rates.rx_errors or rates.rx_discards) else logging.INFO
        LOGGER.log(
            level,
            "net nic rx_mbps=%.2f tx_mbps=%.2f rx_pps=%.0f rx_discards=%d rx_errors=%d "
            "tcp_retransmits_per_s=%s udp_rx_errors=%s",
            rates.rx_mbps,
            rates.tx_mbps,
            rates.rx_pps,
            rates.rx_discards,
            rates.rx_errors,
            "n/a" if rates.tcp_retransmits_per_s is None else f"{rates.tcp_retransmits_per_s:.1f}",
            "n/a" if rates.udp_rx_errors is None else rates.udp_rx_errors,
        )

    def _tick_pings(self) -> None:
        for feed_id, ndi_name in self._ndi_names.items():
            with self._lock:
                probe = self._probes.get(feed_id)
            if probe is None and feed_id not in self._no_host:
                host = ping_host_for(ndi_name)
                if host is None:
                    self._no_host.add(feed_id)
                    LOGGER.warning(
                        "net ping feed_id=%s: no usable host name in ndi_name=%r; not pinging it",
                        feed_id,
                        ndi_name,
                    )
                    continue
                probe = self._ping_factory(host)
                probe.start()
                with self._lock:
                    self._probes[feed_id] = probe
                LOGGER.info("net ping started feed_id=%s host=%s", feed_id, host)
            if probe is not None:
                self._log_ping(feed_id, probe)

    @staticmethod
    def _log_ping(feed_id: str, probe: PingProbe) -> None:
        summary = probe.summary()
        level = logging.WARNING if summary.consecutive_lost >= 2 else logging.INFO
        LOGGER.log(
            level,
            "net ping feed_id=%s host=%s ip=%s last_ms=%s avg_ms=%.1f max_ms=%.1f lost=%d/%d "
            "consecutive_lost=%d",
            feed_id,
            probe.address,
            probe.resolved or "?",
            "n/a" if summary.sent == 0 else ("lost" if summary.last_ms is None else f"{summary.last_ms:.1f}"),
            summary.avg_ms,
            summary.max_ms,
            summary.lost,
            summary.sent,
            summary.consecutive_lost,
        )


def build_network_diagnostics(
    feeds: Sequence[Any], *, enabled: bool, interval_seconds: float
) -> NetworkDiagnostics | None:
    """Create diagnostics for the NDI feeds in `feeds`, or None when off / no NDI feeds.

    Each feed needs `feed_id`, `source_kind` and `ndi_name` (the shape of the
    `FeedRegistry` entries).
    """
    if not enabled:
        return None
    ndi_names = {
        feed.feed_id: str(feed.ndi_name).strip()
        for feed in feeds
        if getattr(feed, "source_kind", None) == "ndi" and str(getattr(feed, "ndi_name", "") or "").strip()
    }
    if not ndi_names:
        return None
    return NetworkDiagnostics(ndi_names, interval_seconds=interval_seconds)
