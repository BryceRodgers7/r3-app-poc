"""Native GStreamer NDI source bin.

Phase 3.A.2 converted NDI ingest from `python_push` (numpy round-trip
through an internal appsink + Python frame loop) to `native` mode: this
class now constructs a `Gst.Bin` whose video and audio src ghost pads are
linked directly into `PipelineManager`'s tees. Frames never enter Python
on the hot path.

The lifecycle pieces (`connect_source` / `disconnect_source` /
`is_connected`) only validate plugin availability and configuration; the
bin's actual playback is owned by the parent pipeline.
"""

from __future__ import annotations

from datetime import datetime
from fractions import Fraction
import importlib
import logging
from pathlib import Path
from typing import Any

from app.core.models import AudioChunk, AudioFormat, IngestTelemetry, MediaFrame
from app.media.frame_spacing import FrameClock, FrameTimingCapture
from app.media.source_interface import PipelineMode, SourceInterface

LOGGER = logging.getLogger(__name__)

# `ndisrc`'s own default (`auto`) resolves to `receive-time-vs-timecode`.
# Senders with coarse NDI timecodes (the Zowietek POV camera) get PTS in
# ~0.5 s clumps under that mode; `videorate` then drops most real frames
# and duplicates the rest, so preview and recording both end up at ~8
# distinct fps. `receive-time-vs-timestamp` keeps PTS evenly spaced for
# those senders. See docs/NDI_LOW_FPS_INVESTIGATION.md.
DEFAULT_NDI_TIMESTAMP_MODE = "receive-time-vs-timestamp"

# Pixel format of the frames the ingest chain hands to the tee (and so to
# the preview sinks and the record branch). NV12 keeps NDI's native
# YUV 4:2:x layout, so no frame is ever expanded to RGB: the d3d11 sinks,
# `jpegenc` and `qsvjpegenc` all take it directly. BGR is the old
# behaviour, kept as an escape hatch (`[media] working_pixel_format`).
# Measured on one 1080p30 feed (2 previews + JPEG recording): 0.78 -> 0.60
# cores with NV12, 0.43 with NV12 + qsvjpegenc. See docs/GSTREAMER_INVARIANTS.md.
VALID_WORKING_FORMATS = ("NV12", "BGR")
DEFAULT_WORKING_FORMAT = "NV12"


class NDIReceiver(SourceInterface):
    """Native NDI source providing a configured `Gst.Bin` to `PipelineManager`."""

    @property
    def pipeline_mode(self) -> PipelineMode:
        return PipelineMode.NATIVE

    def __init__(
        self,
        source_name: str,
        feed_id: str,
        ndi_name: str | None,
        frame_width: int,
        frame_height: int,
        target_fps: float,
        timestamp_mode: str | None = None,
        working_format: str | None = None,
        frame_spacing: bool = True,
        timing_capture_seconds: float = 0.0,
        timing_capture_dir: Path | None = None,
    ) -> None:
        self._source_name = source_name
        self._feed_id = feed_id
        self._ndi_name = ndi_name
        self._timestamp_mode = timestamp_mode or DEFAULT_NDI_TIMESTAMP_MODE
        self._frame_spacing = frame_spacing
        self._timing_capture_seconds = max(0.0, float(timing_capture_seconds))
        self._timing_capture_dir = timing_capture_dir
        normalized_format = (working_format or DEFAULT_WORKING_FORMAT).strip().upper()
        if normalized_format not in VALID_WORKING_FORMATS:
            raise ValueError(
                f"working_format={working_format!r} is not one of "
                f"{list(VALID_WORKING_FORMATS)}"
            )
        if normalized_format == "NV12" and (frame_width % 2 or frame_height % 2):
            # NV12 stores chroma for 2x2 pixel blocks.
            raise ValueError(
                f"working_format NV12 needs an even frame size, got "
                f"{frame_width}x{frame_height}"
            )
        self._working_format = normalized_format
        self._frame_width = frame_width
        self._frame_height = frame_height
        self._target_fps = max(target_fps, 1.0)
        self._connected = False
        self._status_message: str | None = None
        self._audio_format = AudioFormat()
        self._ingest_telemetry: IngestTelemetry | None = None
        self._native_source: Any | None = None
        self._native_demux: Any | None = None
        self._native_video_convert: Any | None = None
        self._native_video_scale: Any | None = None
        self._native_video_rate: Any | None = None
        self._native_video_caps: Any | None = None
        self._native_audio_convert: Any | None = None

    def connect_source(self) -> bool:
        """Verify the `ndisrc` plugin and `ndi_name` are available."""
        if self._connected:
            return True
        try:
            gi = importlib.import_module("gi")
            gi.require_version("Gst", "1.0")
            gst_module = importlib.import_module("gi.repository.Gst")
            gst_module.init(None)
        except Exception as exc:
            self._status_message = f"GStreamer NDI support unavailable: {exc}"
            LOGGER.info(self._status_message)
            return False

        if gst_module.ElementFactory.find("ndisrc") is None:
            self._status_message = "GStreamer plugin 'ndisrc' is not installed."
            LOGGER.info(self._status_message)
            return False

        if not self._ndi_name or not str(self._ndi_name).strip():
            self._status_message = (
                f"NDI feed {self._feed_id!r}: ndi_name is required."
            )
            LOGGER.info(self._status_message)
            return False

        self._connected = True
        self._status_message = None
        self._ingest_telemetry = IngestTelemetry(
            target_width=self._frame_width,
            target_height=self._frame_height,
            target_fps=self._target_fps,
            raw_width=None,
            raw_height=None,
            raw_fps=None,
        )
        return True

    def disconnect_source(self) -> None:
        """Release administrative state. The bin is owned by `PipelineManager`."""
        self._connected = False
        self._ingest_telemetry = None

    def is_connected(self) -> bool:
        return self._connected

    def get_display_name(self) -> str:
        return self._source_name

    def get_feed_id(self) -> str:
        return self._feed_id

    def create_pipeline_fragment(self) -> str:
        return "native-gstreamer-ndi-source"

    def supports_embedded_audio(self) -> bool:
        return True

    def get_audio_format(self) -> AudioFormat | None:
        return self._audio_format

    def read_frame(self) -> MediaFrame | None:
        # Native sources never deliver frames into Python; the parent pipeline
        # links the bin's video src ghost pad straight into the per-feed tee.
        return None

    def read_audio_chunk(self) -> AudioChunk | None:
        return None

    def get_frame_size(self) -> tuple[int, int]:
        return self._frame_width, self._frame_height

    def get_nominal_fps(self) -> float:
        return self._target_fps

    def get_timestamp_mode(self) -> str:
        """Return the `ndisrc` `timestamp-mode` this receiver applies."""
        return self._timestamp_mode

    def get_status_message(self) -> str | None:
        return self._status_message

    def get_ingest_telemetry(self) -> IngestTelemetry | None:
        return self._ingest_telemetry

    def get_working_format(self) -> str:
        """Pixel format this receiver hands to the tee (`NV12` or `BGR`)."""
        return self._working_format

    def working_caps_string(self) -> str:
        """Caps that end the ingest chain: working format, target size and rate.

        Colorimetry is left out on purpose. The record branch pins BT.601 for
        JPEG, and caps negotiation carries that back through the pass-through
        elements, so the one BT.709 -> BT.601 conversion happens in this
        chain's `videoconvert`; the preview sinks then show data tagged BT.601,
        which is correct, and the record branch's own `videoconvert` has
        nothing left to do.
        """
        fps_fraction = self._output_fps()
        return (
            f"video/x-raw,format={self._working_format},"
            f"width={self._frame_width},height={self._frame_height},"
            f"framerate={fps_fraction.numerator}/{fps_fraction.denominator}"
        )

    def build_native_chain(self, gst_module: Any) -> dict | None:
        """Construct the native NDI element chain.

        Returns a dict::

            {
                "elements": [Gst.Element, ...],   # add each to the parent pipeline
                "video_src_pad": Gst.Pad,         # link to source tee.sink
                "audio_src_pad": Gst.Pad,         # link to audio tee.sink
                "ingest_frame_pad": Gst.Pad,      # one buffer per frame NDI delivered
                "rate_element": Gst.Element,      # videorate (drop/duplicate counters)
                "frame_spacer": FrameClock,       # or None; applied at ingest_frame_pad
            }

        or None on failure. Layout (matches the canonical gst-plugins-rs
        `gst-launch` example)::

            ndisrc -> ndisrcdemux name=demux
              demux.video -> videoscale -> videoconvert -> videorate
                          -> capsfilter (working format, size, rate)
                          -> [video_src_pad]
              demux.audio -> audioconvert -> [audio_src_pad]

        The video chain scales first, in the sender's own format (NDI is
        normally UYVY), and converts afterwards, so a 1080p source going to a
        720p target is converted at 720p. Measured at 1080p -> 720p: 0.655 ->
        0.475 cores per feed against converting first. When the sizes match,
        `videoscale` passes frames through untouched.

        Earlier 3.A.2 versions wrapped these elements in a `Gst.Bin` with
        ghost pads for cleanliness. That broke buffer flow on Windows +
        gst-plugins-rs: caps events traversed the ghost pad boundary but
        buffers did not, despite explicit `set_active(True)`. Putting
        elements directly in the parent pipeline matches the working
        gst-launch pattern and avoids the issue entirely. The encapsulation
        cost is small — `disconnect_source()` doesn't need to remove
        elements one-by-one because the parent pipeline tears them all down
        when it transitions to NULL.

        `ndisrcdemux`'s `video` and `audio` pads are "sometimes" pads — they
        appear once the corresponding stream is detected, so the
        `pad-added` handler does the linking.
        """
        if not self._connected:
            return None
        Gst = gst_module
        try:
            source = Gst.ElementFactory.make("ndisrc", f"ndisrc_{self._feed_id}")
            demux = Gst.ElementFactory.make(
                "ndisrcdemux", f"ndidemux_{self._feed_id}"
            )
            # videoscale + videorate downscale the source's native rate/size
            # to the operator-configured target. Without these, NDI Tools
            # Screen Capture pushes 2560x1440@60 raw video (~660 MB/s as
            # BGR) at the sinks, which drowns the Python signal handler and
            # freezes the Qt event loop.
            video_scale = Gst.ElementFactory.make(
                "videoscale", f"ndivscale_{self._feed_id}"
            )
            video_convert = Gst.ElementFactory.make(
                "videoconvert", f"ndivconvert_{self._feed_id}"
            )
            video_rate = Gst.ElementFactory.make(
                "videorate", f"ndivrate_{self._feed_id}"
            )
            video_caps = Gst.ElementFactory.make(
                "capsfilter", f"ndivcaps_{self._feed_id}"
            )
            audio_convert = Gst.ElementFactory.make(
                "audioconvert", f"ndiaconvert_{self._feed_id}"
            )
        except Exception as exc:
            self._status_message = f"Failed to construct NDI elements: {exc}"
            LOGGER.warning(self._status_message)
            return None

        elements = [
            source,
            demux,
            video_scale,
            video_convert,
            video_rate,
            video_caps,
            audio_convert,
        ]
        if any(element is None for element in elements):
            self._status_message = "NDI chain: at least one GStreamer element is missing."
            LOGGER.warning(self._status_message)
            return None

        try:
            source.set_property("ndi-name", self._ndi_name)
        except Exception as exc:
            self._status_message = f"Failed to set ndi-name: {exc}"
            LOGGER.warning(self._status_message)
            return None
        try:
            source.set_property("timestamp-mode", self._timestamp_mode)
        except Exception as exc:
            # Non-fatal: the feed still runs on ndisrc's default, which is
            # only a problem for senders with coarse timecodes.
            LOGGER.warning(
                "NDI feed %s: failed to set timestamp-mode=%r (%s); ndisrc keeps its default.",
                self._feed_id,
                self._timestamp_mode,
                exc,
            )

        video_caps.set_property("caps", Gst.Caps.from_string(self.working_caps_string()))

        # Static-side links (ndisrc → demux, videoscale → videoconvert →
        # videorate → capsfilter). The demux→videoscale.sink and
        # demux→audioconvert.sink links are dynamic via pad-added. Note:
        # source.link / videoscale.link can only succeed AFTER all elements
        # are added to the same parent (the parent pipeline). We therefore
        # defer linking to the caller, who adds the elements first. Return
        # references the caller needs.
        demux.connect(
            "pad-added", self._on_ndisrcdemux_pad_added, (video_scale, audio_convert)
        )

        video_src_pad = video_caps.get_static_pad("src")
        audio_src_pad = audio_convert.get_static_pad("src")
        if video_src_pad is None or audio_src_pad is None:
            self._status_message = "NDI chain: capsfilter / audioconvert src pad is missing."
            return None

        LOGGER.info(
            "NDI chain built for feed_id=%s ndi_name=%r timestamp_mode=%s frame_spacing=%s",
            self._feed_id,
            self._ndi_name,
            self._timestamp_mode,
            self._frame_spacing,
        )
        # Stash references for the caller's `link_native_chain_static`.
        self._native_source = source
        self._native_demux = demux
        self._native_video_convert = video_convert
        self._native_video_scale = video_scale
        self._native_video_rate = video_rate
        self._native_video_caps = video_caps
        self._native_audio_convert = audio_convert
        return {
            "elements": elements,
            "video_src_pad": video_src_pad,
            "audio_src_pad": audio_src_pad,
            # videorate's input sees each frame NDI delivered exactly once
            # (pre drop/duplicate), so it's the honest point for source_fps.
            "ingest_frame_pad": video_rate.get_static_pad("sink"),
            "rate_element": video_rate,
            # New for each build, so a reconnected camera starts afresh.
            "frame_spacer": self._make_frame_spacer(),
        }

    def _make_frame_spacer(self) -> FrameClock | None:
        """A fresh spacer, or None when neither spacing nor a timing capture is on.

        With spacing off but a capture on, the spacer is built switched off: it
        changes no time and only records.
        """
        capture = None
        if self._timing_capture_seconds > 0 and self._timing_capture_dir is not None:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = Path(self._timing_capture_dir) / f"{self._feed_id}_{stamp}.csv"
            capture = FrameTimingCapture(path, self._timing_capture_seconds)
            LOGGER.info(
                "frame timing capture for feed_id=%s: %.0f s to %s",
                self._feed_id,
                self._timing_capture_seconds,
                path,
            )
        if not self._frame_spacing and capture is None:
            return None
        return FrameClock(
            self._feed_id,
            enabled=self._frame_spacing,
            output_fps=float(self._output_fps()),
            capture=capture,
        )

    def _output_fps(self) -> Fraction:
        """The frame rate the chain's `videorate` makes."""
        return Fraction(str(self._target_fps)).limit_denominator(1000)

    def link_native_chain_static(self) -> bool:
        """Link the static-side connections after caller adds elements to pipeline.

        `ndisrc → ndisrcdemux` and `videoscale → videoconvert → videorate →
        capsfilter` can only be linked once both ends share a parent (the
        pipeline). The caller adds the elements to the pipeline, then calls
        this. The dynamic `demux.video → videoscale.sink` link is done by the
        pad-added handler installed in `build_native_chain`.
        """
        if self._native_source is None or self._native_demux is None:
            return False
        if not self._native_source.link(self._native_demux):
            self._status_message = "Failed to link ndisrc into ndisrcdemux."
            return False
        if not (
            self._native_video_scale.link(self._native_video_convert)
            and self._native_video_convert.link(self._native_video_rate)
            and self._native_video_rate.link(self._native_video_caps)
        ):
            self._status_message = "Failed to link the NDI video chain."
            return False
        return True

    def _on_ndisrcdemux_pad_added(
        self, _demux: Any, pad: Any, targets: tuple[Any, Any]
    ) -> None:
        """Link demux.video → video_scale.sink and demux.audio → audio_convert.sink."""
        video_head, audio_convert = targets
        pad_name = pad.get_name() or ""
        caps = pad.get_current_caps() or pad.query_caps(None)
        caps_name = ""
        if caps is not None and caps.get_size() > 0:
            caps_name = caps.get_structure(0).get_name()
        LOGGER.info(
            "NDI demux pad-added: feed_id=%s pad=%r caps=%r",
            self._feed_id,
            pad_name,
            caps_name,
        )
        if pad_name.startswith("video") or caps_name.startswith("video/"):
            target = video_head
            target_label = "video_scale.sink"
        elif pad_name.startswith("audio") or caps_name.startswith("audio/"):
            target = audio_convert
            target_label = "audio_convert.sink"
        else:
            LOGGER.warning(
                "NDI demux pad-added: feed_id=%s unrecognized pad=%r caps=%r",
                self._feed_id,
                pad_name,
                caps_name,
            )
            return
        sink_pad = target.get_static_pad("sink")
        if sink_pad is None:
            LOGGER.warning(
                "NDI demux pad-added: feed_id=%s %s missing", self._feed_id, target_label
            )
            return
        if sink_pad.is_linked():
            return
        link_result = pad.link(sink_pad)
        # When pad-added fires after the parent pipeline is already PLAYING,
        # the freshly-linked downstream element needs to sync state with the
        # parent before it will accept buffers. Without this, videoscale
        # can sit in NULL/READY while everything else runs.
        try:
            target.sync_state_with_parent()
        except Exception as exc:
            LOGGER.warning(
                "NDI demux pad-added: feed_id=%s sync_state_with_parent failed: %s",
                self._feed_id,
                exc,
            )
        LOGGER.info(
            "NDI demux pad-added: feed_id=%s linked pad=%r -> %s result=%s",
            self._feed_id,
            pad_name,
            target_label,
            link_result,
        )
