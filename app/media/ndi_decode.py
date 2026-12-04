"""Choose which video decoder the NDI library may use.

The NDI library decodes the cameras' H.264 / H.265 itself. With an NVIDIA
card it does so through CUDA (NVDEC), which on the dev PC tops out near
157 frames/s of 1080p per process: five 1080p30 cameras fit, six do not
(`docs/NDI_OPEN_BUGS.md` section 8). With CUDA hidden from the process it
uses the Windows decoder (Media Foundation / DXVA) instead, which keeps up.

`CUDA_VISIBLE_DEVICES` is the only handle there is on that choice, and it
applies to the whole process. Nothing else in the app uses CUDA; `ffmpeg`
does (NVENC), so `app/tools/mp4_encode.py` takes the setting out again for
its child processes.
"""

from __future__ import annotations

import logging
import os

from app.tools.mp4_encode import APP_HID_CUDA_ENV, CUDA_VISIBLE_ENV

LOGGER = logging.getLogger(__name__)


def configure_ndi_decoder(*, use_cuda: bool) -> None:
    """Hide CUDA from this process unless `use_cuda`.

    Call before the first NDI element is created. A `CUDA_VISIBLE_DEVICES`
    that was already set when the app started is left exactly as it is.
    """
    if APP_HID_CUDA_ENV in os.environ:
        return  # already done in this process
    current = os.environ.get(CUDA_VISIBLE_ENV)
    if current is not None:
        LOGGER.warning(
            "NDI decode: %s=%r was already set, so it is left alone. MP4 export "
            "inherits it too; remove it to let the app manage this.",
            CUDA_VISIBLE_ENV,
            current,
        )
        return
    if use_cuda:
        LOGGER.info("NDI decode: CUDA left visible ([media] ndi_cuda_decode = true)")
        return
    os.environ[CUDA_VISIBLE_ENV] = "-1"
    os.environ[APP_HID_CUDA_ENV] = "1"
    LOGGER.info(
        "NDI decode: CUDA hidden from this process, so the NDI library uses the "
        "Windows video decoder ([media] ndi_cuda_decode = false)"
    )
