#!/usr/bin/env python3
"""Embed verified release artwork into one library track."""

import argparse
from base64 import b64decode, b64encode
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import shutil
import stat
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from urllib.parse import urljoin, urlsplit
from uuid import UUID

from mediafile import Image, ImageType, MediaFile
from PIL import Image as PillowImage
import requests
from urllib3.util.retry import Retry

from beets_query import normalize
from runtime_paths import MEDIA_DIR
from state_store import ReconciliationBusy, _read_json, _write_json, reconciliation_lock


AGENT = "BeetList/1.0 (https://github.com/M4zeRain/beetlist)"
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def artist_credit(credits: list[dict]) -> str:
    return "".join(credit["name"] + credit.get("joinphrase", "") for credit in credits)


def verify_release(session: requests.Session, release_id: UUID, audio: MediaFile) -> None:
    with session.get(
        f"https://musicbrainz.org/ws/2/release/{release_id}?inc=recordings+artist-credits&fmt=json",
        timeout=(5, 25), allow_redirects=False,
    ) as response:
        response.raise_for_status()
        release = response.json()
    if normalize(audio.album) != normalize(release["title"]) or not normalize(audio.album):
        raise ValueError("The MusicBrainz release title does not match the file's album.")
    expected = normalize(audio.title), normalize(audio.artist)
    if not all(expected):
        raise ValueError("The file needs title and artist tags for release verification.")
    tracks = (track for medium in release.get("media", []) for track in medium.get("tracks", []))
    if not any((normalize(track.get("title") or track["recording"]["title"]),
                normalize(artist_credit(track.get("artist-credit") or release["artist-credit"]))) == expected
               for track in tracks):
        raise ValueError("The release does not list a recording matching the file's title and artist.")


def fetch_front_cover(session: requests.Session, release_id: UUID) -> bytes:
    url = f"https://coverartarchive.org/release/{release_id}/front-500"
    for _ in range(5):
        endpoint = urlsplit(url)
        host = endpoint.hostname or ""
        if (endpoint.scheme != "https" or endpoint.username is not None or endpoint.port not in (None, 443)
                or not (host in {"coverartarchive.org", "archive.org"} or host.endswith(".archive.org"))):
            raise ValueError("The cover URL left the Cover Art Archive.")
        with session.get(url, timeout=(5, 25), stream=True, allow_redirects=False) as response:
            if response.is_redirect:
                url = urljoin(url, response.headers["Location"])
                continue
            response.raise_for_status()
            image = bytearray()
            for chunk in response.iter_content(chunk_size=65536):
                image.extend(chunk)
                if len(image) > MAX_IMAGE_BYTES:
                    raise ValueError("The cover image exceeds the size limit.")
            break
    else:
        raise ValueError("Too many redirects for the cover image.")

    return validated_cover(bytes(image))


def validated_cover(image: bytes) -> bytes:
    if len(image) > MAX_IMAGE_BYTES:
        raise ValueError("The cover image exceeds the size limit.")
    with PillowImage.open(BytesIO(image)) as cover:
        if cover.format not in {"JPEG", "PNG"} or max(cover.size) > 4000:
            raise ValueError("Expected bounded JPEG or PNG artwork.")
        cover.verify()
    return image


def load_prepared_cover(receipt: Path, expected: dict) -> bytes:
    try:
        if receipt.stat().st_size > 4 * ((MAX_IMAGE_BYTES + 2) // 3) + 4096:
            raise ValueError("The prepared cover receipt exceeds the size limit.")
    except FileNotFoundError:
        raise ValueError("No prepared cover. Run the rehearsal first.") from None
    prepared = _read_json(receipt)
    if not isinstance(prepared, dict) or any(prepared.get(key) != value for key, value in expected.items()):
        raise ValueError("The prepared cover belongs to a different file or release. Run the rehearsal again.")
    if not isinstance(prepared.get("image"), str):
        raise ValueError("The prepared cover is missing its image. Run the rehearsal again.")
    return validated_cover(b64decode(prepared["image"], validate=True))


def file_signature(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


@contextmanager
def wait_for_reconciliation():
    deadline = monotonic() + 120
    announced = False
    with ExitStack() as stack:
        while True:
            try:
                stack.enter_context(reconciliation_lock())
            except ReconciliationBusy:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise ReconciliationBusy("Reconciliation is still running. Apply can retry without a new rehearsal.") from None
                if not announced:
                    print("Waiting for the current reconciliation to finish…", file=sys.stderr)
                    announced = True
                sleep(min(2, remaining))
            else:
                break
        yield


def embed_cover(path: Path, image: bytes, backup_dir: Path, verified_signature: tuple[int, int, int, int]) -> Path:
    with wait_for_reconciliation():
        before = path.stat()
        if path.resolve() != path or before.st_nlink != 1:
            raise ValueError("The audio file is a symlink or has additional hard links.")
        if file_signature(before) != verified_signature:
            raise ValueError("The library file changed after release verification.")
        if MediaFile(path).images:
            raise ValueError("The file already contains embedded artwork.")
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / path.name
        with TemporaryDirectory(prefix=".artwork-", dir=path.parent) as temp:
            candidate = Path(temp) / path.name
            shutil.copy2(path, candidate)
            staged = MediaFile(candidate)
            staged.images = [Image(image, type=ImageType.front)]
            staged.save()
            [verified] = MediaFile(candidate).images
            if verified.type != ImageType.front or verified.data != image:
                raise ValueError("Verification of the embedded front cover failed.")
            os.chmod(candidate, stat.S_IMODE(before.st_mode))
            staged_info = candidate.stat()
            if (staged_info.st_uid, staged_info.st_gid) != (before.st_uid, before.st_gid):
                os.chown(candidate, before.st_uid, before.st_gid)
            current = path.stat()
            if file_signature(current) != verified_signature:
                raise ValueError("The library file changed during artwork staging.")
            with backup.open("xb") as target, path.open("rb") as source:
                shutil.copyfileobj(source, target)
            shutil.copystat(path, backup)
            candidate.replace(path)
    return backup


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("track", type=Path, help="Track path relative to the beets media directory")
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--release", type=UUID, help="Verified MusicBrainz release ID")
    source.add_argument("--image-file", type=Path, help="Local album cover from a verified release")
    parser.add_argument("--expect", nargs=3, metavar=("TITLE", "ARTIST", "ALBUM"), help="Exact tags required with --image-file")
    parser.add_argument("--media-dir", type=Path, default=MEDIA_DIR)
    parser.add_argument("--apply", action="store_true", help="Embed the image after backing up the exact file")
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--receipt", type=Path, help="Save the verified cover during rehearsal and reuse it during apply")
    args = parser.parse_args()
    if (args.image_file is None) != (args.expect is None):
        parser.error("--image-file and --expect must be used together.")
    root = args.media_dir.resolve()
    path = root / args.track
    if args.track.is_absolute() or path.resolve() != path or not path.is_relative_to(root) or not path.is_file():
        parser.error("Choose an existing track by its library-relative path.")
    if args.apply and (args.backup_dir is None or args.backup_dir.resolve().is_relative_to(root)):
        parser.error("--apply requires a backup directory outside the media library.")
    if args.receipt is not None and (args.receipt.resolve() != args.receipt or args.receipt.is_relative_to(root)):
        parser.error("--receipt requires an absolute private-state path outside the media library without symlinks.")
    signature = file_signature(path.stat())
    audio = MediaFile(path)
    if audio.images:
        print("The file already contains embedded artwork.")
        return
    expected = {"track": str(path), "release": str(args.release), "file_signature": list(signature)}
    image = None
    if args.image_file is not None:
        identity = (audio.title, audio.artist, audio.album)
        expected_tags = tuple(normalize(tag) for tag in args.expect)
        if not all(expected_tags) or tuple(normalize(tag) for tag in identity) != expected_tags:
            raise ValueError("The tag values differ from the title, artist, and album specified for this cover.")
        with args.image_file.open("rb") as source_file:
            image = validated_cover(source_file.read(MAX_IMAGE_BYTES + 1))
        expected["image_sha256"] = sha256(image).hexdigest()

    if args.apply and args.receipt is not None:
        image = load_prepared_cover(args.receipt, expected)
        if "image_sha256" in expected and sha256(image).hexdigest() != expected["image_sha256"]:
            raise ValueError("The prepared cover differs from the verified local image.")
        print(f"Using the prepared front cover for {audio.artist} · {audio.album} · {audio.title}.")
    elif image is None:
        with requests.Session() as session:
            session.headers["User-Agent"] = AGENT
            session.mount("https://musicbrainz.org/", requests.adapters.HTTPAdapter(max_retries=Retry(
                total=2, status_forcelist=(429, 502, 503, 504), backoff_factor=1, respect_retry_after_header=False,
            )))
            verify_release(session, args.release, audio)
            image = fetch_front_cover(session, args.release)
    if not (args.apply and args.receipt is not None):
        if args.receipt is not None:
            _write_json(args.receipt, {**expected, "image": b64encode(image).decode("ascii")})
        print(f"Verified the front cover for {audio.artist} · {audio.album} · {audio.title}.")
    if args.apply:
        backup = embed_cover(path, image, args.backup_dir, signature)
        print(f"Embedded front cover. Original saved to {backup}.")
        if args.receipt is not None:
            args.receipt.unlink(missing_ok=True)
    else:
        print("Dry run passed. The library file is unchanged.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, requests.RequestException, ReconciliationBusy) as error:
        raise SystemExit(f"Artwork embedding did not complete: {error}") from None
