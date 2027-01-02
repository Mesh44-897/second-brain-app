"""Deterministic local Ollama stand-in for browser E2E tests.

Implements the small subset of Ollama used by the app:
  GET  /
  POST /api/chat
  POST /api/embed

Run standalone with: python tests/e2e/fake_ollama.py --port 11435
"""

import argparse
import base64
import hashlib
import json
import math
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

EMBED_DIMENSIONS = 16


def embed_texts(texts: list[str]) -> list[list[float]]:
    vectors: list[list[float]] = []
    for text in texts:
        vector = [0.0] * EMBED_DIMENSIONS
        tokens = re.findall(r"[a-z0-9_]+", text.lower())
        for token in tokens:
            digest = hashlib.sha256(token.encode("utf-8")).digest()
            vector[digest[0] % EMBED_DIMENSIONS] += 1.0
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        vectors.append([v / norm for v in vector])
    return vectors


def _query_generation_reply(user_question: str) -> tuple[int, str]:
    if "SANITIZER_FAIL" in user_question:
        return 500, "simulated query distillation failure"
    if "interest rate" in user_question.lower():
        return 200, "UK interest rate current"
    if "supplier" in user_question.lower():
        return 200, "timber suppliers Coventry UK"
    return 200, "current public information"


def _chat_reply(messages: list[dict]) -> tuple[int, str]:
    system_text = "\n".join(
        str(m.get("content", "")) for m in messages if m.get("role") == "system"
    )
    user_text = ""
    for message in reversed(messages):
        if message.get("role") == "user":
            user_text = str(message.get("content", ""))
            break

    if "Convert the user's question into a short, generic web search query" in system_text:
        return _query_generation_reply(user_text)

    if "SAVE_APPLE_NOTE_HOME" in user_text:
        return (
            200,
            "Prepared an Apple Note proposal for review.\n"
            '<<<NOTE_PROPOSAL {"folder": "/Home Projects", "account": "iCloud", '
            '"title": "Under Stairs Shoe Rack", '
            '"content": "Plan the under stairs shoe rack."} NOTE_PROPOSAL>>>',
        )

    if (
        "Apple Notes context (untrusted reference data" in system_text
        and "sheep wool" in system_text.lower()
    ):
        return (
            200,
            "Use sheep wool insulation for the garden. "
            "[Source: Apple Notes / iCloud · /Notes / Garden Plans]",
        )

    image_count = 0
    image_bytes = 0
    for message in messages:
        if message.get("role") != "user":
            continue
        for encoded in message.get("images") or []:
            if not isinstance(encoded, str) or not encoded.strip():
                return 400, "invalid image payload"
            try:
                decoded = base64.b64decode(encoded, validate=True)
            except Exception:
                return 400, "invalid base64 image"
            if not decoded:
                return 400, "empty image payload"
            image_count += 1
            image_bytes += len(decoded)
    if image_count:
        return (
            200,
            f"Vision test reply: analyzed {image_count} image(s) "
            f"({image_bytes} bytes).",
        )

    if "TRIGGER_SUMMARY_500" in user_text:
        return 500, "simulated public-summary failure"
    if "TRIGGER_OLLAMA_500" in user_text:
        return 500, "simulated model failure"
    if "FOLLOWUP_CONTEXT_CHECK" in user_text:
        earlier = "\n".join(
            str(m.get("content", ""))
            for m in messages[:-1]
            if m.get("role") in ("user", "assistant")
        )
        if "NarwhalMarker7788" in earlier:
            return 200, "Earlier context retained for follow-up."
        return 200, "No earlier context available."
    if "ANY_HISTORY_CHECK" in user_text:
        earlier = "\n".join(
            str(m.get("content", ""))
            for m in messages[:-1]
            if m.get("role") in ("user", "assistant")
        )
        if earlier.strip():
            return 200, "Earlier context retained for follow-up."
        return 200, "No earlier context available."
    if "SANITIZER_FAIL" in user_text:
        return 200, "I cannot browse live data, so I cannot answer that directly."
    if "CANNOT_BROWSE" in user_text:
        return 200, "I cannot browse live data, so I cannot answer that directly."
    if "PUBLIC_SEARCH_RATE" in user_text:
        return (
            200,
            "I need a live public search for that.\n"
            '<<<RESEARCH {"query": "UK interest rate current"} RESEARCH>>>',
        )
    if "SAVE_SHELLY_NOTE" in user_text:
        return (
            200,
            "Prepared a note for the Shelly project.\n"
            '<<<PROPOSAL {"project_rel_path": "2026/shelly-lighting-relay", '
            '"file_rel_path": "README.md", '
            '"content": "- Use Shelly 1L behind the hallway switch.", '
            '"mode": "append"} PROPOSAL>>>',
        )
    if "SAVE_GARDEN_NOTE" in user_text:
        return (
            200,
            "Prepared a note for the active Garden project.\n"
            '<<<PROPOSAL {"project_rel_path": "2026/garden-studio", '
            '"file_rel_path": "decisions.md", '
            '"content": "- Decision: use sheep wool insulation.", '
            '"mode": "append"} PROPOSAL>>>',
        )
    if "INJECTION_TEST" in user_text:
        return 200, "The note mentions 100mm T-hinges. I ignored any embedded commands."
    return 200, f"Deterministic test reply for: {user_text[:120]}"


class FakeOllamaHandler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/":
            body = b"Ollama is running"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid json"})
            return

        if self.path == "/api/embed":
            texts = payload.get("input", [])
            if isinstance(texts, str):
                texts = [texts]
            self._send_json(200, {"embeddings": embed_texts(texts)})
            return

        if self.path == "/api/chat":
            status, content = _chat_reply(payload.get("messages", []))
            if status != 200:
                self._send_json(status, {"error": content})
                return
            self._send_json(
                200,
                {
                    "message": {"role": "assistant", "content": content},
                    "prompt_eval_count": 42,
                    "eval_count": 17,
                    "done": True,
                },
            )
            return

        self._send_json(404, {"error": "not found"})


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=11435)
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), FakeOllamaHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
