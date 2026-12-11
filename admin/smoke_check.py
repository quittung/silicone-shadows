"""Post-deployment smoke checks for a hosted Silicone Shadows instance.

Exercises the pages, data endpoints, authentication boundary, and one real
guest background removal, so a deployment notices a dead API or a model that
no longer fits in memory instead of the next visitor. Uses only the standard
library plus Pillow from the application's virtual environment.

Usage: python admin/smoke_check.py https://shadows.example
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from io import BytesIO
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image

TIMEOUT_SECONDS = 120
# The public site rejects the default Python-urllib agent.
USER_AGENT = "silicone-shadows-smoke-check"
# Keeps the check's guest processing out of the usage counts (server/routes/public.py).
SMOKE_CHECK_HEADER = "X-Smoke-Check"


class SmokeError(Exception):
    pass


def request(
    base_url: str,
    path: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    method = "GET" if data is None else "POST"
    try:
        with urlopen(
            Request(
                f"{base_url}{path}",
                data=data,
                headers={"User-Agent": USER_AGENT, SMOKE_CHECK_HEADER: "1", **(headers or {})},
                method=method,
            ),
            timeout=TIMEOUT_SECONDS,
        ) as response:
            return response.status, dict(response.headers), response.read()
    except HTTPError as error:
        return error.code, dict(error.headers), error.read()


def expect(base_url: str, path: str, status: int = 200, **kwargs) -> bytes:
    actual, _, body = request(base_url, path, **kwargs)
    if actual != status:
        raise SmokeError(f"{path}: expected HTTP {status}, got {actual}")
    return body


def expect_json(base_url: str, path: str, **kwargs):
    body = expect(base_url, path, **kwargs)
    try:
        return json.loads(body)
    except json.JSONDecodeError as error:
        raise SmokeError(f"{path}: response is not JSON") from error


def sample_png() -> bytes:
    image = Image.new("RGB", (64, 48), "white")
    image.paste((40, 40, 40), (16, 12, 48, 36))
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def multipart(fields: dict[str, str], files: dict[str, tuple[str, bytes, str]]):
    boundary = uuid.uuid4().hex
    parts = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
            f"{value}\r\n".encode()
        )
    for name, (filename, content, content_type) in files.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; '
            f'filename="{filename}"\r\nContent-Type: {content_type}\r\n\r\n'.encode()
            + content
            + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), {"Content-Type": f"multipart/form-data; boundary={boundary}"}


def check_background_removal(base_url: str) -> None:
    """Run one real guest background removal; this loads the model if needed."""
    ticket = expect_json(base_url, "/api/public/queue", data=b"")["ticket"]
    status = expect_json(
        base_url,
        "/api/public/queue/status",
        data=json.dumps({"ticket": ticket}).encode(),
        headers={"Content-Type": "application/json"},
    )["status"]
    if status != "ready":
        raise SmokeError(f"guest queue is busy (ticket {status}); retry the check")
    body, headers = multipart(
        {"ticket": ticket}, {"image": ("smoke.png", sample_png(), "image/png")}
    )
    result = expect(base_url, "/api/public/rembg", data=body, headers=headers)
    with Image.open(BytesIO(result)) as image:
        if image.format != "PNG" or image.size != (64, 48):
            raise SmokeError("/api/public/rembg: unexpected result image")


def run(base_url: str) -> list[str]:
    base_url = base_url.rstrip("/")
    results = []

    def check(name: str, action) -> None:
        started = time.monotonic()
        action()
        results.append(f"ok  {name} ({time.monotonic() - started:.1f}s)")

    for page in ("/", "/compare", "/static/nav.js", "/static/account.js"):
        check(page, lambda page=page: expect(base_url, page))

    def session() -> None:
        if not expect_json(base_url, "/api/session").get("hosted"):
            raise SmokeError("/api/session: server is not in hosted mode")

    def comparison() -> None:
        if not expect_json(base_url, "/api/comparison/products"):
            raise SmokeError("/api/comparison/products: no products")

    check("/api/session", session)
    check("/api/comparison/products", comparison)
    check("auth boundary", lambda: expect(base_url, "/api/items", status=401))
    check("background removal", lambda: check_background_removal(base_url))
    return results


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    try:
        for line in run(sys.argv[1]):
            print(line)
    except (SmokeError, OSError) as error:
        print(f"Smoke check failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
