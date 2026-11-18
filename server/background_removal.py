"""Background removal with a lazily loaded, memory-conscious rembg session."""

from __future__ import annotations

from io import BytesIO

from PIL import Image

from .artifacts import normalize_source

# Pinned because rembg's default model changes between releases; u2net fits the
# hosted server's memory, while the newer bria-rmbg default needs over 1 GB.
REMBG_MODEL = "u2net"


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
