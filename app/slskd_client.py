"""Search and download through slskd's API."""

import os
from pathlib import Path
from urllib.parse import quote, urlsplit

import requests


TIMEOUT = (5, 10)
# slskd gives this reason to transfers that its own restart cut off, and then starts them again without their batch.
RESTARTED = "Application shut down"


class SlskdUnavailable(RuntimeError):
    """slskd can't take requests now, so nothing was learned about a track."""


class PeerUnavailable(RuntimeError):
    """This peer can't deliver the file."""


class SearchFailed(RuntimeError):
    """slskd stopped this search before it ended, so its results say nothing."""


class UnexpectedStatus(SlskdUnavailable):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"slskd answered with HTTP {status}")


def configured() -> bool:
    return all(os.environ.get(f"BEETLIST_SLSKD_{name}") for name in ("URL", "API_KEY_FILE", "DOWNLOAD_DIR"))


def download_root() -> Path:
    return Path(os.environ["BEETLIST_SLSKD_DOWNLOAD_DIR"])


def destination(folder: str) -> str:
    parent = (os.environ.get("BEETLIST_SLSKD_DESTINATION") or "beetlist").strip("/")
    return f"{parent}/{folder}"


def call(method: str, path: str, body: dict | None = None) -> object:
    base_url = os.environ.get("BEETLIST_SLSKD_URL", "").rstrip("/")
    if urlsplit(base_url).scheme not in ("http", "https"):
        raise SlskdUnavailable("Set BEETLIST_SLSKD_URL to slskd's address, including http://.")
    try:
        # Read the key every time, so a new one works without a restart.
        key = Path(os.environ["BEETLIST_SLSKD_API_KEY_FILE"]).read_text(encoding="utf-8").strip()
    except (OSError, ValueError, KeyError):
        raise SlskdUnavailable("The slskd API key file can't be read.") from None
    with requests.Session() as session:
        session.trust_env = False
        try:
            with session.request(method, f"{base_url}/api/v0{path}", json=body, headers={"X-API-Key": key},
                                 timeout=TIMEOUT, allow_redirects=False) as response:
                if not 200 <= response.status_code < 300:
                    raise UnexpectedStatus(response.status_code)
                return response.json() if response.content else None
        except requests.ReadTimeout:
            raise
        except (requests.RequestException, ValueError) as error:
            raise SlskdUnavailable(f"slskd can't be reached ({type(error).__name__}).") from None


def ask(method: str, path: str, body: dict | None = None) -> object:
    try:
        return call(method, path, body)
    except requests.ReadTimeout:
        raise SlskdUnavailable("slskd did not answer in time.") from None


def find(path: str) -> dict | None:
    try:
        found = ask("GET", path)
    except UnexpectedStatus as error:
        if error.status != 404:
            raise
        return None
    if not isinstance(found, dict):
        raise SlskdUnavailable("slskd sent an unexpected answer.")
    return found


def delete(path: str) -> None:
    try:
        ask("DELETE", path)
    except UnexpectedStatus as error:
        if error.status != 404:
            raise


def start_search(search_id: str, text: str) -> None:
    ask("POST", "/searches", {"id": search_id, "searchText": text})


def search_results(search_id: str) -> list[dict] | None:
    """Return None while the search runs."""
    search = find(f"/searches/{search_id}")
    if search is None:
        raise KeyError(search_id)
    if any(word in str(search.get("state")) for word in ("Errored", "Cancelled")):
        raise SearchFailed("The search did not finish.")
    if not search.get("isComplete"):
        return None
    results = ask("GET", f"/searches/{search_id}/responses")
    return results if isinstance(results, list) else []


def delete_search(search_id: str, *, keep_finished: bool = False) -> None:
    search = find(f"/searches/{search_id}") if keep_finished else None
    if search is not None and search.get("isComplete") and "Errored" not in str(search.get("state")):
        return
    delete(f"/searches/{search_id}")


def logged_in() -> bool:
    state = ask("GET", "/application")
    return isinstance(state, dict) and bool((state.get("server") or {}).get("isLoggedIn"))


def request_download(batch_id: str, pick: dict, folder: str) -> None:
    body = {"id": batch_id, "username": pick["username"], "files": [{"filename": pick["filename"], "size": pick["size"]}],
            "options": {"destination": destination(folder)}}
    try:
        answer = call("POST", "/transfers/downloads/batches", body)
    except requests.ReadTimeout:
        # slskd waits minutes for the peer. It keeps the request, so look for the batch later.
        return
    except UnexpectedStatus as error:
        if error.status == 409 and find(f"/transfers/downloads/batches/{batch_id}") is not None:
            return
        if error.status in (400, 404):
            raise PeerUnavailable("The peer is offline.") from None
        # slskd answers 500 both when it can't connect to the peer and when it isn't logged in itself.
        if error.status == 500 and logged_in():
            raise PeerUnavailable("The peer can't be reached.") from None
        raise
    if isinstance(answer, dict) and answer.get("failures"):
        raise PeerUnavailable("The peer refused the request.")


def transfer(batch_id: str) -> dict | None:
    batch = find(f"/transfers/downloads/batches/{batch_id}") or {}
    for row in batch.get("transfers") or []:
        if not row.get("removed"):
            return {"id": row["id"], "username": row["username"], "state": str(row.get("state")),
                    "bytes": row.get("bytesTransferred") or 0}
    return None


def cut_off_transfer(batch_id: str) -> dict | None:
    """Return our transfer if a restart of slskd ended it."""
    batch = find(f"/transfers/downloads/batches/{batch_id}") or {}
    return next((row for row in batch.get("transfers") or [] if row.get("exception") == RESTARTED), None)


def resumed_transfer(cut_off: dict) -> dict | None:
    """Return the unfinished transfer that slskd started by itself for the same file."""
    user = find(f"/transfers/downloads/{quote(cut_off['username'], safe='')}") or {}
    for folder in user.get("directories") or []:
        for row in folder.get("files") or []:
            if row.get("filename") == cut_off["filename"] and not row.get("batchId") and "Completed" not in str(row.get("state")):
                return row
    return None


def end_transfer(username: str, transfer_id: str, *, keep: bool) -> None:
    """Cancel a transfer if it still runs, and remove it from slskd's history unless that stays."""
    path = f"/transfers/downloads/{quote(username, safe='')}/{quote(transfer_id, safe='')}"
    # Cancel first, because slskd only removes finished transfers.
    delete(path)
    if not keep:
        delete(f"{path}?remove=true")
