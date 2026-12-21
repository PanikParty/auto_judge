"""Loopback HTTP fixture for exercising LambdaBackend without AWS.

Run from the repository after installing the package:
    python scripts/verify_lambda_loopback.py

This starts an HTTP server on 127.0.0.1, configures the Lambda backend endpoint
to point at it, sends an actual signed HTTP request, and validates the headers,
body, and parsed Completion. It does not contact AWS or a model provider.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

from judgebot.lambda_backend import AWSCredentials, LambdaBackend


class Handler(BaseHTTPRequestHandler):
    seen: dict = {}

    def do_POST(self):
        length = int(self.headers.get("content-length", "0"))
        type(self).seen = {
            "path": self.path,
            "authorization": self.headers.get("authorization", ""),
            "security_token": self.headers.get("x-amz-security-token", ""),
            "content_sha256": self.headers.get("x-amz-content-sha256", ""),
            "body": json.loads(self.rfile.read(length)),
        }
        payload = {
            "statusCode": 200,
            "body": json.dumps({
                "model": "claude-haiku-5-5",
                "content": [{"type": "text", "text": "loopback-ok"}],
                "usage": {"input_tokens": 11, "output_tokens": 2},
            }),
        }
        encoded = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format, *args):
        pass


def main():
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    endpoint = f"http://127.0.0.1:{server.server_port}"
    try:
        backend = LambdaBackend(
            model="claude-haiku-5-5",
            function_name="judgebot-model-proxy",
            region="us-east-1",
            endpoint=endpoint,
            credentials=AWSCredentials("AKIDEXAMPLE", "secret", "session-token"),
        )
        result = backend.complete(
            "system",
            [{"role": "user", "content": "loopback test"}],
            max_tokens=64,
        )
        thread.join(timeout=5)
        assert not thread.is_alive(), "loopback server did not receive a request"
        seen = Handler.seen
        assert seen["path"] == "/2015-03-31/functions/judgebot-model-proxy/invocations"
        assert seen["authorization"].startswith(
            "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/"
        )
        assert seen["security_token"] == "session-token"
        assert seen["body"]["messages"] == [{"role": "user", "content": "loopback test"}]
        assert result.text == "loopback-ok"
        assert (result.tokens_in, result.tokens_out) == (11, 2)
        print(json.dumps({
            "status": "pass",
            "path": seen["path"],
            "signed": seen["authorization"].startswith("AWS4-HMAC-SHA256 "),
            "session_token": bool(seen["security_token"]),
            "content_sha256_present": bool(seen["content_sha256"]),
            "text": result.text,
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
        }, indent=2))
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
