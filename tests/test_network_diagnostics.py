"""Unit tests for `app.core.network_diagnostics`.

Everything runs against canned output and fakes: no `netstat`, `ping`,
PowerShell, GStreamer or network is touched. The netstat samples are real
output from a Windows 11 machine.
"""

from __future__ import annotations

from pathlib import Path
import logging
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest import mock

from app.config.settings import AppSettings
from app.core import network_diagnostics as nd
from app.core.models import FeedDefinition

LOGGER_NAME = "app.core.network_diagnostics"


def setUpModule() -> None:
    # Several tests drive paths that deliberately log warnings; with no handler
    # attached, Python would print each one to stderr. `assertLogs` still works.
    logging.getLogger(LOGGER_NAME).addHandler(logging.NullHandler())

NETSTAT_E = """Interface Statistics

                           Received            Sent

Bytes                     964418692        75336452
Unicast packets              735016          415084
Non-unicast packets           20540             912
Discards                          0               0
Errors                            0               0
Unknown protocols                 0
"""

NETSTAT_TCP = """
TCP Statistics for IPv4

  Active Opens                        = 348
  Passive Opens                       = 0
  Failed Connection Attempts          = 7
  Reset Connections                   = 59
  Current Connections                 = 25
  Segments Received                   = 140438
  Segments Sent                       = 99143
  Segments Retransmitted              = 983

Active Connections

  Proto  Local Address          Foreign Address        State           PID
  TCP    0.0.0.0:135            0.0.0.0:0              LISTENING       2020
"""

NETSTAT_UDP = """
UDP Statistics for IPv4

  Datagrams Received    = 11626
  No Ports              = 872
  Receive Errors        = 3
  Datagrams Sent        = 3429
"""

# Same fixed layout as above with every label translated: only position works.
NETSTAT_TCP_LOCALISED = NETSTAT_TCP.replace("Segments Retransmitted", "Segmente erneut gesendet")
NETSTAT_UDP_LOCALISED = (
    NETSTAT_UDP.replace("Receive Errors", "Empfangsfehler")
    .replace("No Ports", "Keine Ports")
    .replace("Datagrams Received", "Datagramme empfangen")
    .replace("Datagrams Sent", "Datagramme gesendet")
)


def counters(at: float, rx: int, *, tx: int = 0, packets: int = 0, discards: int = 0,
             errors: int = 0, retrans: int | None = 0, udp: int | None = 0) -> nd.NicCounters:
    return nd.NicCounters(
        at=at, rx_bytes=rx, tx_bytes=tx, rx_packets=packets, rx_discards=discards,
        rx_errors=errors, tcp_retransmits=retrans, udp_rx_errors=udp,
    )


class NetstatParsingTests(unittest.TestCase):
    def test_interface_counters(self) -> None:
        parsed = nd.parse_netstat_interface(NETSTAT_E)
        self.assertEqual(
            parsed,
            {
                "rx_bytes": 964418692,
                "tx_bytes": 75336452,
                "rx_packets": 735016 + 20540,
                "rx_discards": 0,
                "rx_errors": 0,
            },
        )

    def test_interface_counters_with_errors(self) -> None:
        text = NETSTAT_E.replace("Discards                          0               0",
                                 "Discards                         12               0")
        self.assertEqual(nd.parse_netstat_interface(text)["rx_discards"], 12)

    def test_interface_counters_reject_garbage(self) -> None:
        self.assertIsNone(nd.parse_netstat_interface(""))
        self.assertIsNone(nd.parse_netstat_interface("The system cannot find the file"))

    def test_tcp_retransmits_by_label_and_position(self) -> None:
        self.assertEqual(nd.parse_netstat_tcp_retransmits(NETSTAT_TCP), 983)
        self.assertEqual(nd.parse_netstat_tcp_retransmits(NETSTAT_TCP_LOCALISED), 983)
        self.assertIsNone(nd.parse_netstat_tcp_retransmits("nothing here"))

    def test_udp_errors_by_label_and_position(self) -> None:
        self.assertEqual(nd.parse_netstat_udp_errors(NETSTAT_UDP), 3)
        self.assertEqual(nd.parse_netstat_udp_errors(NETSTAT_UDP_LOCALISED), 3)
        self.assertIsNone(nd.parse_netstat_udp_errors("nothing here"))


class NicRatesTests(unittest.TestCase):
    def test_rates_over_two_seconds(self) -> None:
        # 8,000,000 bytes in 2 s is 32 Mbit/s.
        previous = counters(100.0, 1_000_000, tx=0, packets=1000, retrans=10, udp=0)
        current = counters(102.0, 9_000_000, tx=500_000, packets=7000, retrans=14, udp=2)
        rates = nd.compute_nic_rates(previous, current)
        assert rates is not None
        self.assertAlmostEqual(rates.rx_mbps, 32.0)
        self.assertAlmostEqual(rates.tx_mbps, 2.0)
        self.assertAlmostEqual(rates.rx_pps, 3000.0)
        self.assertAlmostEqual(rates.tcp_retransmits_per_s, 2.0)
        self.assertEqual(rates.udp_rx_errors, 2)

    def test_error_and_discard_deltas(self) -> None:
        rates = nd.compute_nic_rates(
            counters(0.0, 0, discards=5, errors=1), counters(1.0, 0, discards=9, errors=4)
        )
        assert rates is not None
        self.assertEqual((rates.rx_discards, rates.rx_errors), (4, 3))

    def test_32_bit_wrap_is_tolerated(self) -> None:
        top = (1 << 32) - 1_000_000
        rates = nd.compute_nic_rates(counters(0.0, top), counters(1.0, 1_000_000))
        assert rates is not None
        # 2,000,000 bytes in one second.
        self.assertAlmostEqual(rates.rx_mbps, 16.0)

    def test_a_counter_reset_is_not_a_rate(self) -> None:
        self.assertIsNone(nd.compute_nic_rates(counters(0.0, 5_000_000), counters(1.0, 100)))

    def test_no_time_elapsed_is_not_a_rate(self) -> None:
        self.assertIsNone(nd.compute_nic_rates(counters(5.0, 0), counters(5.0, 100)))

    def test_missing_protocol_counters_are_none(self) -> None:
        rates = nd.compute_nic_rates(
            counters(0.0, 0, retrans=None, udp=None), counters(1.0, 0, retrans=None, udp=None)
        )
        assert rates is not None
        self.assertIsNone(rates.tcp_retransmits_per_s)
        self.assertIsNone(rates.udp_rx_errors)


class NicSamplerTests(unittest.TestCase):
    def test_sample_runs_the_three_netstat_calls_numerically(self) -> None:
        calls: list[list[str]] = []

        def run(argv, timeout):
            calls.append(list(argv))
            if "-e" in argv:
                return NETSTAT_E
            return NETSTAT_TCP if "tcp" in argv else NETSTAT_UDP

        sample = nd.NicSampler(run=run, clock=lambda: 42.0).sample()
        assert sample is not None
        self.assertEqual((sample.at, sample.rx_bytes, sample.tcp_retransmits, sample.udp_rx_errors),
                         (42.0, 964418692, 983, 3))
        # `-n` keeps netstat from resolving every address through DNS, which
        # took over a minute on the development PC.
        protocol_calls = [c for c in calls if "-s" in c]
        self.assertEqual(len(protocol_calls), 2)
        for call in protocol_calls:
            self.assertIn("-n", call)

    def test_unreadable_interface_output_is_none(self) -> None:
        self.assertIsNone(nd.NicSampler(run=lambda argv, timeout: "").sample())


class PingParsingTests(unittest.TestCase):
    def test_reply_with_time(self) -> None:
        self.assertEqual(
            nd.parse_ping_line("Reply from 192.168.1.51: bytes=32 time=12ms TTL=64"), (True, 12.0)
        )

    def test_reply_under_one_ms(self) -> None:
        self.assertEqual(
            nd.parse_ping_line("Reply from 127.0.0.1: bytes=32 time<1ms TTL=128"), (True, 0.5)
        )

    def test_localised_reply_is_still_a_reply(self) -> None:
        self.assertEqual(
            nd.parse_ping_line("Antwort von 192.168.1.51: Bytes=32 Zeit=2ms TTL=64"), (True, 2.0)
        )

    def test_losses(self) -> None:
        for line in (
            "Request timed out.",
            "Reply from 192.168.1.1: Destination host unreachable.",
            "General failure.",
            "Reply from 10.0.0.1: TTL expired in transit.",
        ):
            self.assertEqual(nd.parse_ping_line(line), (False, None), line)

    def test_blank_line_is_ignored(self) -> None:
        self.assertIsNone(nd.parse_ping_line("   \r\n"))


class FakePingProcess:
    """Stands in for a `ping` child: yields scripted lines, then ends."""

    def __init__(self, lines: list[str]) -> None:
        self.stdout = iter(lines)
        self.terminated = False
        self.waited = False

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:
        self.waited = True
        return 0


def wait_until(predicate, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class PingProbeTests(unittest.TestCase):
    HEADER = "Pinging 192.168.1.51 with 32 bytes of data:\r\n"

    def _probe(self, lines: list[str], **kwargs) -> tuple[nd.PingProbe, list[FakePingProcess]]:
        spawned: list[FakePingProcess] = []

        def spawn(address: str) -> FakePingProcess:
            process = FakePingProcess(lines if not spawned else [self.HEADER])
            spawned.append(process)
            return process

        probe = nd.PingProbe("192.168.1.51", spawn=spawn, retry_delay_seconds=0.01, **kwargs)
        return probe, spawned

    def test_records_replies_and_losses_and_skips_the_header(self) -> None:
        probe, _ = self._probe([
            self.HEADER, "\r\n",
            "Reply from 192.168.1.51: bytes=32 time=2ms TTL=64\r\n",
            "Reply from 192.168.1.51: bytes=32 time=4ms TTL=64\r\n",
            "Request timed out.\r\n",
            "Request timed out.\r\n",
        ])
        probe.start()
        try:
            self.assertTrue(wait_until(lambda: probe.summary().sent == 4))
            summary = probe.summary()
            self.assertEqual((summary.sent, summary.lost, summary.consecutive_lost), (4, 2, 2))
            self.assertAlmostEqual(summary.avg_ms, 3.0)
            self.assertEqual(summary.max_ms, 4.0)
            self.assertIsNone(summary.last_ms)
            self.assertEqual(probe.history(3), [4.0, None, None])
        finally:
            probe.stop()

    def test_restarts_the_child_when_it_exits(self) -> None:
        probe, spawned = self._probe([self.HEADER, "Reply from x: bytes=32 time=1ms TTL=64\r\n"])
        probe.start()
        try:
            self.assertTrue(wait_until(lambda: len(spawned) >= 2))
        finally:
            probe.stop()

    def test_stop_terminates_and_reaps_the_child(self) -> None:
        reading = threading.Event()  # the probe is blocked waiting for a line
        release = threading.Event()  # set when the child is terminated

        class Blocking(FakePingProcess):
            def __init__(self) -> None:
                super().__init__([])
                self.stdout = self._lines()

            def _lines(self):
                yield PingProbeTests.HEADER
                reading.set()
                release.wait(2.0)  # a ping waiting for its next second

            def terminate(self) -> None:
                super().terminate()
                release.set()

        process = Blocking()
        probe = nd.PingProbe("192.168.1.51", spawn=lambda address: process)
        probe.start()
        self.assertTrue(reading.wait(2.0))
        probe.stop()
        self.assertTrue(process.terminated)
        self.assertTrue(process.waited)

    def test_a_failing_spawn_does_not_kill_the_thread(self) -> None:
        attempts = []

        def spawn(address: str):
            attempts.append(address)
            raise OSError("no ping.exe")

        probe = nd.PingProbe(
            "192.168.1.51", spawn=spawn, retry_delay_seconds=0.01, no_reply_retry_seconds=0.01
        )
        with self.assertLogs(LOGGER_NAME, level="WARNING") as captured:
            probe.start()
            self.assertTrue(wait_until(lambda: len(attempts) >= 2))
            probe.stop()
        # The cause is "ping would not start", not "the name does not resolve".
        self.assertFalse(any("does the name resolve" in line for line in captured.output))

    def test_summary_only_counts_the_window(self) -> None:
        now = [100.0]
        probe = nd.PingProbe("1.2.3.4", spawn=lambda a: None, clock=lambda: now[0], window_seconds=10.0)
        probe.record(True, 5.0)
        now[0] = 150.0
        probe.record(False, None)
        summary = probe.summary()
        self.assertEqual((summary.sent, summary.lost), (1, 1))

    def test_reads_the_resolved_address_from_the_header(self) -> None:
        probe, _ = self._probe([
            "Pinging POVZoom-55014.local [192.168.1.54] with 32 bytes of data:\r\n",
            "Reply from 192.168.1.54: bytes=32 time<1ms TTL=64\r\n",
        ])
        probe.start()
        try:
            self.assertTrue(wait_until(lambda: probe.summary().sent == 1))
            self.assertEqual(probe.resolved, "192.168.1.54")
        finally:
            probe.stop()

    def test_a_name_that_does_not_resolve_is_retried_slowly_and_warned_once(self) -> None:
        starts: list[float] = []

        def spawn(address: str) -> FakePingProcess:
            starts.append(time.monotonic())
            return FakePingProcess(["Ping request could not find host nope. Please check the name and try again.\r\n"])

        probe = nd.PingProbe(
            "nope", spawn=spawn, retry_delay_seconds=0.001, no_reply_retry_seconds=0.05
        )
        with self.assertLogs(LOGGER_NAME, level="WARNING") as captured:
            probe.start()
            self.assertTrue(wait_until(lambda: len(starts) >= 3))
            probe.stop()
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        self.assertTrue(all(gap >= 0.04 for gap in gaps), gaps)
        self.assertEqual(sum("ended without any reply line" in line for line in captured.output), 1)
        self.assertIsNone(probe.resolved)

    def test_a_down_host_that_times_out_is_not_mistaken_for_an_unresolved_name(self) -> None:
        # "Request timed out." lines are echoes (lost ones): ping did resolve the host.
        spawned: list[FakePingProcess] = []

        def spawn(address: str) -> FakePingProcess:
            process = FakePingProcess([self.HEADER, "Request timed out.\r\n", "Request timed out.\r\n"])
            spawned.append(process)
            return process

        probe = nd.PingProbe("192.168.1.51", spawn=spawn, retry_delay_seconds=0.01)
        with self.assertNoLogs(LOGGER_NAME, level="WARNING"):
            probe.start()
            self.assertTrue(wait_until(lambda: len(spawned) >= 2))
            probe.stop()
        self.assertEqual(probe.summary().lost, probe.summary().sent)

    def test_the_ping_command_forces_ipv4_and_ends_with_the_host(self) -> None:
        with mock.patch.object(nd.subprocess, "Popen") as popen:
            nd._spawn_ping("CAM3")
        argv = popen.call_args.args[0]
        self.assertEqual(argv[:2], ["ping", "-4"])
        self.assertEqual(argv[-1], "CAM3")


class PingHostTests(unittest.TestCase):
    def test_the_machine_name_is_the_host(self) -> None:
        for ndi_name, expected in (
            ("POVZOOM-55014 (POVZoom-55014)", "POVZOOM-55014"),
            ("DAVIDI7U (R3INTEG)", "DAVIDI7U"),
            ("cam.local (Camera 1)", "cam.local"),
            ("  padded  (x) ", "padded"),
            ("plain", "plain"),
            ("192.168.1.5 (x)", "192.168.1.5"),
        ):
            self.assertEqual(nd.ping_host_for(ndi_name), expected, ndi_name)

    def test_unusable_names_have_no_host(self) -> None:
        for ndi_name in ("", "   ", "(x)", "-oops (x)", "bad name (x)", "a;b (x)", "cam$ (x)"):
            self.assertIsNone(nd.ping_host_for(ndi_name), ndi_name)

    def test_header_gives_the_resolved_ipv4_address(self) -> None:
        header = "Pinging POVZoom-55014.local [192.168.1.54] with 32 bytes of data:"
        self.assertEqual(nd.parse_ping_header(header, "POVZOOM-55014"), "192.168.1.54")

    def test_an_ip_literal_resolves_to_itself(self) -> None:
        header = "Pinging 192.168.1.51 with 32 bytes of data:"
        self.assertEqual(nd.parse_ping_header(header, "192.168.1.51"), "192.168.1.51")

    def test_a_complaint_resolves_to_nothing(self) -> None:
        line = "Ping request could not find host nope. Please check the name and try again."
        self.assertIsNone(nd.parse_ping_header(line, "nope"))


ADAPTERS_LIST = (
    '[{"Name":"Ethernet","InterfaceDescription":"Intel(R) Ethernet Connection (19) I219-LM",'
    '"Status":"Up","LinkSpeed":"1 Gbps"},'
    '{"Name":"Wi-Fi","InterfaceDescription":"Wireless","Status":"Disconnected","LinkSpeed":"0 bps"}]'
)
ADAPTERS_WITH_STALE = ADAPTERS_LIST.replace(
    "]", ',{"Name":"Wi-Fi 2","InterfaceDescription":"Old card","Status":"Not Present","LinkSpeed":"0 bps"}]'
)
ADAPTER_SINGLE = (
    '{"Name":"Ethernet","InterfaceDescription":"Intel I219","Status":"Up","LinkSpeed":"100 Mbps"}'
)


class LinkMonitorTests(unittest.TestCase):
    def test_parses_a_list_a_single_object_and_nothing(self) -> None:
        self.assertEqual(len(nd.parse_adapters_json(ADAPTERS_LIST)), 2)
        single = nd.parse_adapters_json(ADAPTER_SINGLE)
        self.assertEqual((single[0].name, single[0].state), ("Ethernet", "Up 100 Mbps"))
        self.assertEqual(nd.parse_adapters_json("  "), [])

    def test_speed_in_bits_per_second(self) -> None:
        speeds = {"1 Gbps": 1e9, "100 Mbps": 1e8, "2.5 Gbps": 2.5e9, "10 Mbps": 1e7, "": None}
        for text, expected in speeds.items():
            self.assertEqual(nd.AdapterInfo("n", "d", "Up", text).speed_bps, expected, text)

    def test_first_poll_logs_adapters_and_summary_lists_up_ones(self) -> None:
        monitor = nd.LinkMonitor(run=lambda argv, timeout: ADAPTERS_LIST)
        with self.assertLogs(LOGGER_NAME, level="INFO") as captured:
            monitor.poll_once()
        self.assertEqual(len(captured.records), 2)
        self.assertEqual(monitor.summary(), "Ethernet:Up 1 Gbps")

    def test_stale_not_present_adapters_are_not_logged(self) -> None:
        monitor = nd.LinkMonitor(run=lambda argv, timeout: ADAPTERS_WITH_STALE)
        with self.assertLogs(LOGGER_NAME, level="INFO") as captured:
            monitor.poll_once()
        self.assertEqual(len(captured.records), 2)
        self.assertFalse(any("Wi-Fi 2" in line for line in captured.output))

    def test_a_link_speed_change_is_a_warning(self) -> None:
        outputs = iter([ADAPTERS_LIST, ADAPTERS_LIST.replace('"1 Gbps"', '"100 Mbps"')])
        monitor = nd.LinkMonitor(run=lambda argv, timeout: next(outputs))
        monitor.poll_once()
        with self.assertLogs(LOGGER_NAME, level="WARNING") as captured:
            monitor.poll_once()
        self.assertTrue(any("CHANGED" in line and "100 Mbps" in line for line in captured.output))
        self.assertTrue(any("below 1 Gbps" in line for line in captured.output))

    def test_an_unchanged_link_is_quiet(self) -> None:
        monitor = nd.LinkMonitor(run=lambda argv, timeout: ADAPTERS_LIST)
        monitor.poll_once()
        with self.assertNoLogs(LOGGER_NAME, level="INFO"):
            monitor.poll_once()

    def test_summary_before_any_poll(self) -> None:
        self.assertEqual(nd.LinkMonitor(run=lambda a, t: "").summary(), "unknown")


class FakeNic:
    def __init__(self, readings: list) -> None:
        self._readings = iter(readings)
        self.calls = 0

    def sample(self):
        self.calls += 1
        reading = next(self._readings)
        if isinstance(reading, Exception):
            raise reading
        return reading


class FakeLink:
    def __init__(self) -> None:
        self.started = False
        self.stopped = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def summary(self) -> str:
        return "Ethernet:Up 1 Gbps"


class FakeProbe:
    def __init__(
        self,
        address: str,
        history: list | None = None,
        consecutive_lost: int = 0,
        resolved: str | None = "192.168.1.53",
    ) -> None:
        self.address = address
        self.resolved = resolved
        self.started = False
        self.stopped = False
        self._history = history if history is not None else [2.0, 3.0, 2.0]
        self._consecutive = consecutive_lost

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def summary(self) -> nd.PingSummary:
        values = [v for v in self._history if v is not None]
        return nd.PingSummary(
            sent=len(self._history),
            lost=len(self._history) - len(values),
            last_ms=self._history[-1] if self._history else None,
            avg_ms=sum(values) / len(values) if values else 0.0,
            max_ms=max(values, default=0.0),
            consecutive_lost=self._consecutive,
        )

    def history(self, count: int = 10) -> list:
        return self._history[-count:]


class NetworkDiagnosticsTests(unittest.TestCase):
    NAMES = {"ndi_3": "CAM3 (CAM3)"}

    def _diag(self, readings, names=None, **kwargs) -> tuple[nd.NetworkDiagnostics, FakeNic, list]:
        nic = FakeNic(readings)
        made: list[FakeProbe] = []

        def factory(address: str) -> FakeProbe:
            probe = FakeProbe(address, **kwargs)
            made.append(probe)
            return probe

        diag = nd.NetworkDiagnostics(
            names if names is not None else self.NAMES,
            interval_seconds=0.01, nic=nic, link=FakeLink(), ping_factory=factory,
        )
        return diag, nic, made

    def test_first_tick_only_baselines_the_nic_counters(self) -> None:
        diag, _, _ = self._diag([counters(0.0, 0), counters(2.0, 8_000_000)])
        with self.assertLogs(LOGGER_NAME, level="INFO") as captured:
            diag.tick()
        self.assertFalse(any("net nic" in line for line in captured.output))
        with self.assertLogs(LOGGER_NAME, level="INFO") as captured:
            diag.tick()
        nic_lines = [line for line in captured.output if "net nic" in line]
        self.assertEqual(len(nic_lines), 1)
        self.assertIn("rx_mbps=32.00", nic_lines[0])

    def test_pings_the_machine_name_in_the_ndi_name_and_logs_each_tick(self) -> None:
        diag, _, made = self._diag([counters(0.0, 0), counters(2.0, 0)])
        with self.assertLogs(LOGGER_NAME, level="INFO") as captured:
            diag.tick()
            diag.tick()
        self.assertEqual([p.address for p in made], ["CAM3"])
        self.assertTrue(made[0].started)
        ping_lines = [line for line in captured.output if "net ping feed_id=ndi_3" in line]
        self.assertEqual(len(ping_lines), 2)
        self.assertIn("host=CAM3 ip=192.168.1.53", ping_lines[0])

    def test_a_feed_keeps_one_probe_for_its_whole_life(self) -> None:
        diag, _, made = self._diag([counters(0.0, 0), counters(2.0, 0), counters(4.0, 0)])
        for _ in range(3):
            diag.tick()
        self.assertEqual(len(made), 1)

    def test_a_name_without_a_usable_host_is_warned_once_and_not_pinged(self) -> None:
        # A leading "-" is also the shape of an option: it must never reach `ping`.
        diag, _, made = self._diag(
            [counters(0.0, 0), counters(2.0, 0)], names={"ndi_9": "-oops (cam)"}
        )
        with self.assertLogs(LOGGER_NAME, level="WARNING") as captured:
            diag.tick()
            diag.tick()
        self.assertEqual(made, [])
        self.assertEqual(sum("no usable host name" in line for line in captured.output), 1)

    def test_the_first_ping_line_says_no_echo_was_sent_yet(self) -> None:
        diag, _, _ = self._diag([counters(0.0, 0)], history=[], resolved=None)
        with self.assertLogs(LOGGER_NAME, level="INFO") as captured:
            diag.tick()
        ping_line = next(line for line in captured.output if "net ping feed_id" in line)
        self.assertIn("last_ms=n/a", ping_line)
        self.assertIn("ip=?", ping_line)

    def test_nic_errors_log_a_warning(self) -> None:
        diag, _, _ = self._diag([counters(0.0, 0), counters(2.0, 0, errors=3)])
        diag.tick()
        with self.assertLogs(LOGGER_NAME, level="WARNING") as captured:
            diag.tick()
        self.assertIn("rx_errors=3", captured.output[0])

    def test_a_sampling_failure_disables_the_nic_probe_once(self) -> None:
        diag, nic, _ = self._diag([RuntimeError("netstat missing")])
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            diag.tick()
        diag.tick()  # no further attempts, and no exception
        self.assertEqual(nic.calls, 1)

    def test_unreadable_counters_disable_the_nic_probe(self) -> None:
        diag, nic, _ = self._diag([None])
        with self.assertLogs(LOGGER_NAME, level="WARNING"):
            diag.tick()
        diag.tick()
        self.assertEqual(nic.calls, 1)

    def test_context_describes_nic_host_ping_and_link(self) -> None:
        diag, _, _ = self._diag(
            [counters(0.0, 0), counters(2.0, 8_000_000), counters(4.0, 8_000_100)],
            history=[2.0, 3.0, None, None, None],
            consecutive_lost=3,
        )
        for _ in range(3):
            diag.tick()
        context = diag.context_for("ndi_3")
        self.assertIn("nic_rx_mbps_last8=[32.0,0.0]", context)
        self.assertIn("host=CAM3 ip=192.168.1.53 ping=[2 3 x x x] lost=3/5", context)
        self.assertIn("consecutive_lost=3", context)
        self.assertIn("link=Ethernet:Up 1 Gbps", context)

    def test_context_before_any_sample_and_for_an_unknown_feed(self) -> None:
        diag, _, _ = self._diag([])
        context = diag.context_for("ndi_9")
        self.assertIn("nic=no_samples", context)
        self.assertIn("ping=none", context)

    def test_start_and_stop_drive_every_collaborator(self) -> None:
        readings = [counters(float(i), i * 1000) for i in range(2000)]
        diag, nic, made = self._diag(readings)
        link = diag._link
        with mock.patch.object(nd.sys, "platform", "win32"):
            diag.start()
        try:
            self.assertTrue(wait_until(lambda: nic.calls >= 3))
        finally:
            diag.stop()
        self.assertTrue(link.started and link.stopped)
        self.assertTrue(made and all(p.stopped for p in made))

    def test_start_is_skipped_off_windows(self) -> None:
        diag, nic, _ = self._diag([])
        with mock.patch.object(nd.sys, "platform", "linux"):
            diag.start()
        self.assertFalse(diag._link.started)
        self.assertEqual(nic.calls, 0)

    def test_rejects_a_non_positive_interval(self) -> None:
        with self.assertRaises(ValueError):
            nd.NetworkDiagnostics({}, interval_seconds=0)


class BuildNetworkDiagnosticsTests(unittest.TestCase):
    FEEDS = [
        FeedDefinition("ndi_1", "A", source_kind="ndi", ndi_name="CAM1 (CAM1)"),
        FeedDefinition("ndi_2", "B", source_kind="ndi", ndi_name="  "),
        FeedDefinition("syn", "S", source_kind="synthetic"),
    ]

    def test_only_ndi_feeds_with_a_name_are_watched(self) -> None:
        diag = nd.build_network_diagnostics(self.FEEDS, enabled=True, interval_seconds=2.0)
        assert diag is not None
        self.assertEqual(diag._ndi_names, {"ndi_1": "CAM1 (CAM1)"})

    def test_disabled_or_no_ndi_feeds_gives_none(self) -> None:
        self.assertIsNone(nd.build_network_diagnostics(self.FEEDS, enabled=False, interval_seconds=2.0))
        self.assertIsNone(nd.build_network_diagnostics(self.FEEDS[2:], enabled=True, interval_seconds=2.0))


class DiagnosticsSettingsTests(unittest.TestCase):
    def _load(self, body: str) -> AppSettings:
        with TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "app_settings.toml"
            path.write_text(body, encoding="utf-8")
            return AppSettings.load(path)

    def test_defaults_are_on_at_two_seconds(self) -> None:
        settings = AppSettings.load(Path("missing_app_settings.toml"))
        self.assertTrue(settings.network_diagnostics)
        self.assertEqual(settings.network_diagnostics_interval_seconds, 2.0)

    def test_diagnostics_block_overrides_both(self) -> None:
        settings = self._load("[diagnostics]\nnetwork = false\nnetwork_interval_seconds = 5\n")
        self.assertFalse(settings.network_diagnostics)
        self.assertEqual(settings.network_diagnostics_interval_seconds, 5.0)

    def test_too_small_an_interval_is_rejected(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "network_interval_seconds"):
            self._load("[diagnostics]\nnetwork_interval_seconds = 0.1\n")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    unittest.main()
