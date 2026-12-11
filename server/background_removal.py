"""Background removal with a lazily loaded, memory-conscious rembg session."""

from __future__ import annotations

import ctypes
import ctypes.util
from io import BytesIO

from PIL import Image

from .artifacts import normalize_source

# Pinned because rembg's default model changes between releases; u2net fits the
# hosted server's memory, while the newer bria-rmbg default needs over 1 GB.
REMBG_MODEL = "u2net"

# Uploaded photos are downscaled to this longest side before background removal.
# Outlines are saved with a 1000 px longest side, so this keeps twice that detail
# while bounding inference memory: an 18 MP photo otherwise peaks near 1 GB, more
# than the hosted server's RAM. The editor and guest page size their canvases from
# the returned mask, so saved photos and masks follow this size.
MAX_PHOTO_SIDE = 2048


def inference_photo(image: Image.Image) -> bytes:
    """PNG of a decoded, oriented photo downscaled to at most MAX_PHOTO_SIDE."""
    image.thumbnail((MAX_PHOTO_SIDE, MAX_PHOTO_SIDE), Image.LANCZOS)
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


# glibc's mallopt parameter number for the mmap threshold (malloc.h).
_M_MMAP_THRESHOLD = -3


def limit_heap_retention(threshold: int = 1024 * 1024) -> bool:
    """Return large freed buffers to the OS instead of keeping them on the heap.

    glibc raises its mmap threshold (up to 32 MB) whenever a large mapped block
    is freed, so later image buffers land on the heap and stay resident after
    the request. Fixing the threshold disables that, which keeps the server at
    its model-loaded size after full-resolution photos instead of about 200 MB
    above it per worker thread's heap. Returns False where glibc is unavailable.
    """
    library = ctypes.util.find_library("c")
    if not library:
        return False
    mallopt = getattr(ctypes.CDLL(library), "mallopt", None)
    return bool(mallopt and mallopt(_M_MMAP_THRESHOLD, threshold))


def rembg_session_options():
    """ONNX Runtime options that keep u2net's resident memory low.

    The default CPU arena keeps inference's peak allocations (about 500 MB for
    u2net) after every run, and extended graph optimizations duplicate weights.
    Without them a loaded session settles near 250 MB instead of 870 MB, at
    roughly 15% slower inference and masks within 2/255 of the defaults.
    """
    import onnxruntime

    options = onnxruntime.SessionOptions()
    options.enable_cpu_mem_arena = False
    options.enable_mem_pattern = False
    options.graph_optimization_level = (
        onnxruntime.GraphOptimizationLevel.ORT_ENABLE_BASIC
    )
    return options


class BackgroundRemover:
    """Turn an image into an RGBA cutout. Callers serialize access."""

    def __init__(self):
        self._session = None

    def remove(self, data: bytes) -> bytes:
        with Image.open(BytesIO(data)) as image:
            source = normalize_source(image)
            if source.mode == "RGBA" and source.getchannel("A").getextrema()[0] < 255:
                # An existing cutout is already a mask; don't infer its shape again.
                output = BytesIO()
                source.save(output, format="PNG")
                return output.getvalue()
        from rembg import new_session, remove

        if self._session is None:
            self._session = new_session(REMBG_MODEL, sess_opts=rembg_session_options())
        return remove(data, session=self._session)
