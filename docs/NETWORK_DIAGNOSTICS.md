# Network diagnostics: did the network stop, or did the app?

A feed that stops delivering frames looks the same in `app.log` whichever
side failed: `source_fps` decays to 0 over five seconds, `qrec` stays near 0,
about 8 s later the feed is declared lost and rebuilt, and it comes back. Two
very different faults hide behind that:

- **Packets stopped arriving.** The camera, its cable, the switch or Wi-Fi.
- **Packets keep arriving but the ingest thread is blocked.** The circular wait
  in [`NDI_OPEN_BUGS.md`](NDI_OPEN_BUGS.md) §1, which has this exact signature
  (frames stop dead, the record queue is empty, a rebuild fixes it).

This feature logs enough about both sides to tell them apart on the next
outage. It was added after session_027 (2026-11-30), where cameras 2 and 3
dropped 1 and 9 times and the existing logs could not say why.

Code: `app/core/network_diagnostics.py`. Settings: `[diagnostics]` in
`app_settings.toml` (on by default, `network = false` turns it off).

## What is logged

All in `C:\SportsReplay\logs\app.log`. Search for `net ` and
`feed_lost diagnostics`.

| Line | When | Example |
|---|---|---|
| `telemetry feed_id=… src_age_ms=… src_gap_max_ms=…` | every second, per feed | `src_age_ms=3012 src_gap_max_ms=0` |
| `net nic …` | every 2 s | `rx_mbps=100.1 tx_mbps=2.1 rx_pps=8750 rx_discards=0 rx_errors=0 tcp_retransmits_per_s=0.0 udp_rx_errors=0` |
| `net ping feed_id=… host=… ip=…` | every 2 s, per NDI feed | `host=POVZOOM-55014 ip=192.168.1.54 last_ms=0.5 avg_ms=0.5 max_ms=0.5 lost=0/10 consecutive_lost=0` |
| `net adapter name=… state=…` | at start, and **WARNING** whenever it changes | `state='Up 1 Gbps'` |
| **`feed_lost diagnostics feed_id=…`** | once, when a feed is declared lost | see below |

Lines with receive errors or discards, two or more consecutive lost pings, or
a link change are logged at WARNING.

### The lost-feed line

When a feed is declared lost (the same moment as the `feed_lost` health event)
one WARNING joins the pipeline's view with the network's:

```
feed_lost diagnostics feed_id=ndi_3 zero_ingest_samples=3 source_fps=0.00
  src_age_ms=8012 src_gap_max_ms=33 qrec=1/256 qrec_s=0.0
  nic_rx_mbps_last8=[100.2,100.1,99.8,50.4,50.1,50.3,50.0,50.2] nic_rx_errors=0
  nic_rx_discards=0 tcp_retransmits_per_s_max=0.0 host=POVZOOM-55014
  ip=192.168.1.54 ping=[2 2 2 3 2 2 2 2 2 2] lost=0/10 avg_ms=2.1 consecutive_lost=0
  link=Ethernet:Up 1 Gbps
```

`nic_rx_mbps_last8` is the last eight 2 s samples, oldest first (16 s), so it
spans the moment the stall began, about 8 s before the line.
`ping=[…]` is the last ten echoes, `x` for a lost one.

## Reading an outage

Compare the frame side with the network side over the ~8 s before the line.

| What you see | Meaning |
|---|---|
| `nic_rx_mbps` **stays at the cameras' total** while `src_age_ms` keeps growing, pings fine | Data is arriving and the app is not consuming it: an **app-side** stall (`NDI_OPEN_BUGS.md` §1). Not the network. |
| `nic_rx_mbps` **drops by one camera's share** (on 2026-12-01 two cameras totalled about 100 Mbps; the rate depends on each camera's NDI mode and bitrate setting, so read the share off your own `nic_rx_mbps_last8` from before the stall) and that camera's **ping is lost** (`x x x`) | The **camera or the path to it** stopped. |
| `nic_rx_mbps` drops by a camera's share but **ping is fine** | The camera is alive but its NDI stream stopped: the camera's encoder or sender. |
| Ping RTT climbing, or losses, **before** the stall; `tcp_retransmits_per_s` up | A congested or flaky link (Wi-Fi, a bad cable, an overloaded switch). |
| `rx_errors` or `rx_discards` non-zero | Link-level damage (cable, port) or the NIC dropping frames. |
| A `net adapter CHANGED` or "below 1 Gbps" warning | The port renegotiated down: check the cable and switch port. |
| Every camera stalls in the same second | A shared point: the switch, the NIC, or the PC. |
| `src_gap_max_ms` of a few hundred ms well before the stall | Micro-stalls the 5 s `source_fps` average hides. The first `telemetry` line after frames resume reports the stall's full length here. |

## Limits

- **The ping target is the machine name in the NDI source name.** For
  `POVZOOM-55014 (POVZoom-55014)` that is `POVZOOM-55014`, which Windows
  resolves by mDNS to the camera's address (`ip=` in the log shows which). If a
  name does not resolve, there is one `ping ended without any reply line`
  warning, the probe retries every 30 s, and the NIC rate is the only network
  signal for that camera. A camera that moves to a new address is followed,
  because ping resolves the name again each time it is restarted (every 25
  minutes).
- **Why NDI discovery is not used to find the address.** It was, at first
  (GStreamer's `ndideviceprovider`), and it made the app hang at exit every
  time (4 of 4 launches, against 0 of 11 without it), the failure described in
  `NDI_OPEN_BUGS.md` §2: one thread stuck inside `Processing.NDI.Lib.x64.dll`
  teardown, and a hung ~450 MB process. A second NDI context in the app's
  process is enough to trigger it. Nothing in this feature may touch NDI.
- **`nic_rx_mbps` is the whole PC's receive rate** (`netstat -e` totals every
  adapter), not one camera's. With two cameras, "one camera's share" is about
  half of the steady rate.
- **The NDI SDK's own receive statistics are not available** (frames its
  receive queue dropped). They belong to the receiver `ndisrc` creates
  internally, and a second receiver would double the load on the camera.
  `ndisrc`'s debug output is per-frame noise with no queue counters.
- **A camera that ignores ping** shows `lost=N/N` from the first line. Then the
  ping lines say nothing about it; rely on the NIC rate.
- **Windows only.** Elsewhere the feature logs one line and does nothing.
- `netstat` is parsed by position where it can be, so a localised Windows
  works; `ping` replies are recognised by `TTL=`.

## Cost and safety

A few short `netstat` calls every 2 s (about 18 ms each), one `ping` child per
camera (one echo per second, 32 bytes), and PowerShell every two minutes, all
on background threads. The Qt thread only reads the latest results. Each
`ping` child is asked for 1800 echoes and restarted before it runs out, so a
crashed app leaves a stray `ping` for at most 30 minutes. Nothing in it can
raise into the app: a probe that fails is disabled with one log line.

`ctypes` is deliberately not used: it is not guaranteed to load on the target
PCs (Windows Smart App Control blocked `_ctypes` on the development PC for a
while). The module needs only the standard library, `netstat`, `ping` and
PowerShell.

## Pulling the evidence for one outage

```powershell
Select-String C:\SportsReplay\logs\app.log -Pattern 'feed_lost diagnostics'
# everything around one outage (adjust the time):
Select-String C:\SportsReplay\logs\app.log -Pattern 'net nic|net ping|feed_lost diagnostics|telemetry feed_id=ndi_3' |
  Where-Object { $_.Line -match '^2026-11-30 20:2[345]' }
```

`app.log` rotates at 10 MB and keeps five backups (`app.log.1` is the most
recent earlier part). With two cameras the log grows by about 50 KB a minute,
including these lines, so one file covers about three hours. Copy the logs out
after an important session anyway.
