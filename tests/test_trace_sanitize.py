import io
import json
import zipfile

from utils.trace_sanitize import sanitize_trace_zip


def _trace_zip() -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(
            "trace.trace",
            json.dumps({
                "headers": {"Signature-Input": "secret-signature"},
                "url": "https://shop.example/checkouts/cn/checkout-secret-token/c/step",
            }),
        )
        archive.writestr("trace.network", '{"cookie":"secret-cookie"}')
        archive.writestr("trace.stacks", "stack")
        archive.writestr("resources/frame.jpeg", b"binary-image")
    return output.getvalue()


def test_trace_sanitizer_removes_network_and_redacts_sensitive_text() -> None:
    cleaned = sanitize_trace_zip(_trace_zip())
    with zipfile.ZipFile(io.BytesIO(cleaned)) as archive:
        trace = archive.read("trace.trace").decode("utf-8")
        network = archive.read("trace.network")
        assert "secret-signature" not in trace
        assert "checkout-secret-token" not in trace
        assert network == b""
        assert archive.read("resources/frame.jpeg") == b"binary-image"
