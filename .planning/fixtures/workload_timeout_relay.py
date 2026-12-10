"""Serve a one-shot timeout for a disposable OpenAI Chat Completions rehearsal."""

import json
import sys
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


class Relay(BaseHTTPRequestHandler):
    """Forward a single fixed API route and audit only outcome and stream mode."""

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        payload = json.loads(raw)
        trace = Path(sys.argv[2])
        signal = trace.with_name(trace.name + ".arm")
        try:
            signal.unlink()
        except FileNotFoundError:
            fault = False
        else:
            fault = True
        with trace.open("a", encoding="utf-8") as audit:
            audit.write(
                json.dumps(
                    {
                        "outcome": "mock_http_408" if fault else "forwarded",
                        "stream": payload.get("stream") is True,
                    }
                )
                + "\n"
            )
        if fault:
            body = json.dumps(
                {
                    "error": {
                        "message": "Synthetic provider request timeout",
                        "type": "request_timeout",
                    }
                }
            ).encode()
            self._write(408, body, "application/json", retry="false")
            return

        upstream = HTTPSConnection("api.openai.com", timeout=20)
        try:
            upstream.request(
                "POST",
                self.path,
                body=raw,
                headers={
                    "Authorization": self.headers["Authorization"],
                    "Content-Type": "application/json",
                    "Accept-Encoding": "identity",
                },
            )
            response = upstream.getresponse()
            self._write(
                response.status, response.read(), response.getheader("Content-Type")
            )
        finally:
            upstream.close()

    def _write(
        self,
        status: int,
        body: bytes,
        content_type: str | None,
        retry: str | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/json")
        self.send_header("Content-Length", str(len(body)))
        if retry is not None:
            self.send_header("x-should-retry", retry)
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Relay).serve_forever()
