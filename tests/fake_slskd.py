"""A local HTTP server that answers like slskd 0.26.2, for tests."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


KEY = "fixture-api-key"


class FakeSlskd:
    def __init__(self, root: Path):
        self.downloads = root / "soulseek"
        self.downloads.mkdir()
        self.key_file = root / "slskd.key"
        self.key_file.write_text(KEY + "\n")
        self.requests: list[tuple[str, str]] = []
        self.bodies: list[dict] = []
        self.searches: dict[str, dict] = {}
        self.batches: dict[str, dict] = {}
        self.responses: list[dict] = []
        # Responses for one search text instead.
        self.answers: dict[str, list[dict]] = {}
        self.search_running = False
        self.status_for: dict[tuple[str, str], int] = {}
        self.offline: set[str] = set()
        self.refusing: set[str] = set()
        self.slow: set[str] = set()
        self.unreachable: set[str] = set()
        self.logged_in = True
        # Transfers that slskd starts by itself after a restart. They belong to no batch.
        self.resumed: list[dict] = []
        self.release = threading.Event()

    def __enter__(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                code, payload = fake.answer(self.command, self.path, self.headers.get("X-API-Key"), body)
                data = b"" if payload is None else json.dumps(payload).encode()
                try:
                    self.send_response(code)
                    if code == 302:
                        self.send_header("Location", "/api/v0/elsewhere")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = do_POST = do_DELETE = handle_any

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(self, *_args):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()

    def environment(self) -> dict[str, str]:
        return {"BEETLIST_SLSKD_URL": self.url, "BEETLIST_SLSKD_API_KEY_FILE": str(self.key_file),
                "BEETLIST_SLSKD_DOWNLOAD_DIR": str(self.downloads)}

    def posts(self, part: str) -> int:
        return sum(method == "POST" and part in path for method, path in self.requests)

    def answer(self, method: str, target: str, key: str | None, body: dict | None) -> tuple[int, object]:
        url = urlsplit(target)
        path = url.path.removeprefix("/api/v0")
        self.requests.append((method, target.removeprefix("/api/v0")))
        if key != KEY:
            return 401, None
        for (wanted, prefix), code in self.status_for.items():
            if method == wanted and path.startswith(prefix):
                return code, "fixture error"
        parts = [unquote(part) for part in path.strip("/").split("/")]
        if parts == ["application"]:
            return 200, {"server": {"isLoggedIn": self.logged_in}}
        if body is not None:
            self.bodies.append(body)
        if parts[0] == "searches":
            return self.answer_search(method, parts, body)
        if parts[:3] == ["transfers", "downloads", "batches"]:
            return self.answer_batch(method, parts, body)
        if parts[:2] == ["transfers", "downloads"] and method == "DELETE":
            for transfer in self.transfers():
                if (transfer["username"], transfer["id"]) == (parts[2], parts[3]):
                    if "Completed" not in transfer["state"]:
                        transfer["state"] = "Completed, Cancelled"
                    transfer["removed"] = transfer["removed"] or "remove=true" in url.query
                    return 204, None
        if parts[:2] == ["transfers", "downloads"] and method == "GET" and len(parts) == 3:
            files = [row for row in self.transfers() if row["username"] == parts[2] and not row["removed"]]
            return (200, {"username": parts[2], "directories": [{"files": files}]}) if files else (404, None)
        return 404, None

    def answer_search(self, method, parts, body):
        if method == "POST":
            if body["id"] in self.searches:
                return 500, "duplicate"
            self.searches[body["id"]] = {"id": body["id"], "searchText": body["searchText"]}
            if not self.logged_in:
                # slskd keeps the failed search, and only then answers.
                self.searches[body["id"]]["state"] = "Completed, Errored"
                return 409, "not connected"
            return 200, self.searches[body["id"]]
        if parts[1] not in self.searches:
            return 404, None
        if method == "DELETE":
            del self.searches[parts[1]]
            return 204, None
        if parts[2:] == ["responses"]:
            search = self.searches[parts[1]]
            return 200, [] if "state" in search else self.answers.get(search["searchText"], self.responses)
        state = "InProgress" if self.search_running else "Completed, TimedOut"
        search = {"state": state, **self.searches[parts[1]]}
        return 200, {**search, "isComplete": "Completed" in search["state"]}

    def answer_batch(self, method, parts, body):
        if method == "GET":
            return (200, self.batches[parts[3]]) if parts[3] in self.batches else (404, None)
        username, [file] = body["username"], body["files"]
        if username in self.offline:
            return 404, "offline"
        if not self.logged_in:
            return 500, "not connected"
        if body["id"] in self.batches:
            return 409, "exists"
        batch = self.batches[body["id"]] = {"id": body["id"], "options": body["options"], "transfers": []}
        if username in self.unreachable:
            return 500, "can't connect to the peer"
        if username in self.refusing:
            return 200, {"batch": batch, "failures": [{"filename": file["filename"], "message": "refused"}]}
        batch["transfers"].append({"id": f"transfer-{len(self.batches)}", "username": username, "filename": file["filename"],
                                   "size": file["size"], "state": "Queued, Remotely", "bytesTransferred": 0, "removed": False})
        if username in self.slow:
            self.release.wait(5)
        return 201, {"batch": batch, "failures": []}

    def transfers(self) -> list[dict]:
        return [row for batch in self.batches.values() for row in batch["transfers"]] + self.resumed

    def restart(self, *, resume: bool = True) -> None:
        """Stop the current transfer. After its login, slskd asks for the same file again."""
        transfer = self.current()["transfers"][0]
        transfer.update(state="Completed, Errored", exception="Application shut down")
        if resume:
            self.resume()

    def resume(self) -> None:
        transfer = self.current()["transfers"][0]
        self.resumed.append({**transfer, "id": "resumed", "state": "Queued, Remotely", "removed": False})
        del self.resumed[-1]["exception"]
        transfer["removed"] = True

    def current(self) -> dict:
        return list(self.batches.values())[-1]

    def progress(self, amount: int) -> None:
        self.current()["transfers"][0].update(state="InProgress", bytesTransferred=amount)

    def fail(self, state: str = "Completed, Errored") -> None:
        self.current()["transfers"][0]["state"] = state

    def deliver(self, data: bytes, *, name: str | None = None) -> Path:
        """Finish the current transfer. The file keeps its own name inside the requested folder."""
        batch = self.current()
        transfer = batch["transfers"][0]
        folder = self.downloads / batch["options"]["destination"].split("/", 1)[1]
        folder.mkdir(exist_ok=True)
        path = folder / (name or transfer["filename"].replace("\\", "/").rsplit("/", 1)[-1])
        path.write_bytes(data)
        transfer.update(state="Completed, Succeeded", bytesTransferred=len(data))
        return path


def wait_until(condition, seconds: float = 2) -> None:
    end = time.monotonic() + seconds
    while not condition() and time.monotonic() < end:
        time.sleep(0.01)
