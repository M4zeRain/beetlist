#!/usr/bin/env python3
"""Embed verified release artwork into one library track."""

import argparse
from base64 import b64decode, b64encode
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from io import BytesIO
import json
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
from spotiflac_download import duration_matches
from state_store import ReconciliationBusy, _read_json, _write_json, reconciliation_lock


AGENT = "BeetList/1.0 (https://github.com/M4zeRain/beetlist)"
MAX_IMAGE_BYTES = 5 * 1024 * 1024


def artist_credit(credits: list[dict]) -> str:
    return "".join(credit["name"] + credit.get("joinphrase", "") for credit in credits)


def matches_alternate_recording(audio: MediaFile, recording: dict, title: str, credits: list[dict], length) -> bool:
    if normalize(artist_credit(credits)) != normalize(audio.artist):
        return False
    saved_id = normalize(audio.mb_trackid)
    if saved_id:
        return saved_id == normalize(recording.get("id"))
    saved_isrc = normalize(audio.isrc)
    release_isrcs = {normalize(code) for code in recording.get("isrcs", []) if code}
    if saved_isrc and release_isrcs:
        return saved_isrc in release_isrcs
    if normalize(title) != normalize(audio.title):
        return False
    duration = audio.length or 0
    return type(length) is int and length > 0 and duration > 0 and duration_matches(duration, length / 1000, minimum_seconds=5)


def find_releases(
    session: requests.Session, audio: MediaFile, *, alternate_release_cover: bool = False,
) -> list[dict]:
    title, artist, album = map(normalize, (audio.title, audio.artist, audio.album))
    if not all((title, artist, album)):
        raise ValueError("The file needs title, artist, and album tags for release discovery.")
    text_match = f"recording:{json.dumps(audio.title, ensure_ascii=False)} AND artist:{json.dumps(audio.artist, ensure_ascii=False)}"
    isrc = normalize(audio.isrc)
    recording_match = f"(isrc:{json.dumps(isrc)} OR ({text_match}))" if isrc else f"({text_match})"
    query = recording_match
    if not alternate_release_cover:
        query += f" AND release:{json.dumps(audio.album, ensure_ascii=False)}"
    url = "https://musicbrainz.org/ws/2/recording"
    params = {"query": query, "fmt": "json", "limit": 50}
    lookup = alternate_release_cover and audio.mb_trackid
    if lookup:
        url += f"/{UUID(audio.mb_trackid)}"
        params = {"inc": "artist-credits+isrcs+releases", "fmt": "json"}
    with session.get(url, params=params, timeout=(5, 15), allow_redirects=False) as response:
        response.raise_for_status()
        result = response.json()
        recordings = [result] if lookup else result.get("recordings", [])

    matches = {}
    for recording in recordings:
        actual = normalize(recording.get("title")), normalize(artist_credit(recording.get("artist-credit") or []))
        isrc_matches = isrc and isrc in {normalize(code) for code in recording.get("isrcs", [])}
        strict_match = actual == (title, artist) or (isrc_matches and actual[1] == artist)
        alternate_match = alternate_release_cover and matches_alternate_recording(
            audio, recording, recording.get("title") or "", recording.get("artist-credit") or [], recording.get("length"),
        )
        for release in recording.get("releases", []):
            same_album = normalize(release.get("title")) == album
            if not (strict_match if same_album else alternate_match):
                continue
            release_id = str(UUID(release["id"]))
            recording_id = str(UUID(recording["id"]))
            matches[(release_id, recording_id)] = {
                "release_id": release_id, "recording_id": recording_id, "title": recording["title"],
                "album": release["title"], "country": release.get("country"), "date": release.get("date"),
                "isrc_match": bool(isrc_matches), "album_matches": same_album,
            }
    return sorted(matches.values(), key=lambda match: not match["album_matches"])


def verify_release(
    session: requests.Session, release_id: UUID, audio: MediaFile, *,
    alternate_release_cover: bool = False, allow_release_group_cover: bool = False,
) -> tuple[str | None, str, UUID | None]:
    includes = "recordings+artist-credits"
    if alternate_release_cover:
        includes += "+isrcs"
    if allow_release_group_cover:
        includes += "+release-groups"
    with session.get(
        f"https://musicbrainz.org/ws/2/release/{release_id}?inc={includes}&fmt=json",
        timeout=(5, 25), allow_redirects=False,
    ) as response:
        response.raise_for_status()
        release = response.json()
    release_title = release["title"]
    album = normalize(audio.album)
    if not album or (album != normalize(release_title) and not alternate_release_cover):
        raise ValueError("The MusicBrainz release title does not match the file's album.")
    expected = normalize(audio.title), normalize(audio.artist)
    if not all(expected):
        raise ValueError("The file needs title and artist tags for release verification.")
    tracks = (track for medium in release.get("media", []) for track in medium.get("tracks", []))
    matches = set()
    for track in tracks:
        recording = track["recording"]
        title = track.get("title") or recording["title"]
        credits = track.get("artist-credit") or recording.get("artist-credit") or release["artist-credit"]
        if alternate_release_cover:
            matches_file = matches_alternate_recording(audio, recording, title, credits, track.get("length") or recording.get("length"))
        else:
            matches_file = (normalize(title), normalize(artist_credit(credits))) == expected
        if matches_file:
            matches.add(recording["id"])
    if not matches:
        raise ValueError("The release does not list a matching recording.")
    if alternate_release_cover and len(matches) != 1:
        raise ValueError("Several recordings on this alternate release match the file. Choose a more specific release.")
    recording_id = str(UUID(next(iter(matches)))) if len(matches) == 1 else None
    group_id = (release.get("release-group") or {}).get("id") if allow_release_group_cover else None
    return recording_id, release_title, UUID(group_id) if group_id else None


def fetch_front_cover(
    session: requests.Session, release_id: UUID, release_group_id: UUID | None = None,
) -> bytes:
    base = "https://coverartarchive.org"
    try:
        return fetch_archive_image(session, f"{base}/release/{release_id}/front-500")
    except requests.HTTPError as error:
        if release_group_id is None or error.response is None or error.response.status_code != 404:
            raise

    image = fetch_archive_image(session, f"{base}/release-group/{release_group_id}/front-500")
    print("The verified edition has no front cover in the archive. Using its release group's cover.")
    return image


def fetch_archive_image(session: requests.Session, url: str) -> bytes:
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


def load_prepared_cover(receipt: Path, expected: dict) -> tuple[bytes, str | None]:
    try:
        if receipt.stat().st_size > 4 * ((MAX_IMAGE_BYTES + 2) // 3) + 4096:
            raise ValueError("The prepared cover receipt exceeds the size limit.")
    except FileNotFoundError:
        raise ValueError("No prepared cover. Run the rehearsal first.") from None
    prepared = _read_json(receipt)
    if (not isinstance(prepared, dict)
            or any(prepared.get(flag, False) != expected.get(flag, False)
                   for flag in ("alternate_release_cover", "allow_release_group_cover"))
            or any(prepared.get(key) != value for key, value in expected.items())):
        raise ValueError("The prepared cover belongs to a different file or release. Run the rehearsal again.")
    if not isinstance(prepared.get("image"), str):
        raise ValueError("The prepared cover is missing its image. Run the rehearsal again.")
    return validated_cover(b64decode(prepared["image"], validate=True)), prepared.get("recording_id")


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


def embed_cover(
    path: Path, image: bytes, backup_dir: Path, verified_signature: tuple[int, int, int, int], *,
    musicbrainz_ids: tuple[str, str] | None = None, replace_ytptube_cover: bool = False,
) -> Path:
    with wait_for_reconciliation():
        before = path.stat()
        if path.resolve() != path or before.st_nlink != 1:
            raise ValueError("The audio file is a symlink or has additional hard links.")
        if file_signature(before) != verified_signature:
            raise ValueError("The library file changed after release verification.")
        existing = MediaFile(path)
        if existing.images:
            from library_artwork import has_ytptube_artwork
            if not replace_ytptube_cover or not has_ytptube_artwork(existing):
                raise ValueError("The file already contains embedded artwork.")
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup = backup_dir / path.name
        with TemporaryDirectory(prefix=".artwork-", dir=path.parent) as temp:
            candidate = Path(temp) / path.name
            shutil.copy2(path, candidate)
            staged = MediaFile(candidate)
            staged.images = [Image(image, type=ImageType.front)]
            from library_artwork import set_artwork_source
            set_artwork_source(staged, "verified")
            if musicbrainz_ids is not None:
                staged.mb_albumid, staged.mb_trackid = musicbrainz_ids
            staged.save()
            verified_audio = MediaFile(candidate)
            [verified] = verified_audio.images
            if verified.type != ImageType.front or verified.data != image:
                raise ValueError("Verification of the embedded front cover failed.")
            if musicbrainz_ids is not None and (verified_audio.mb_albumid, verified_audio.mb_trackid) != musicbrainz_ids:
                raise ValueError("Verification of the saved MusicBrainz IDs failed.")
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
    source.add_argument("--find-release", action="store_true", help="List plausible releases and recordings without writing tags.")
    source.add_argument("--image-file", type=Path, help="Local album cover from a verified release")
    parser.add_argument("--expect", nargs=3, metavar=("TITLE", "ARTIST", "ALBUM"), help="Exact tags required with --image-file")
    parser.add_argument("--media-dir", type=Path, default=MEDIA_DIR)
    parser.add_argument("--apply", action="store_true", help="Embed the image after backing up the exact file")
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--receipt", type=Path, help="Save the verified cover during rehearsal and reuse it during apply")
    parser.add_argument("--write-musicbrainz-ids", action="store_true",
                        help="Also write verified release and recording IDs to the audio file.")
    parser.add_argument("--replace-ytptube-cover", action="store_true",
                        help="Allow verified artwork to replace a YTPTube thumbnail.")
    parser.add_argument("--alternate-release-cover", action="store_true",
                        help="Allow cover art from another verified release of the recording without retagging it.")
    parser.add_argument("--allow-release-group-cover", action="store_true",
                        help="Use the verified edition's release group cover if the edition has no front cover.")
    args = parser.parse_args()
    if args.allow_release_group_cover and args.release is None:
        parser.error("--allow-release-group-cover requires --release.")
    if args.alternate_release_cover and (args.image_file is not None or args.write_musicbrainz_ids):
        parser.error("--alternate-release-cover is for MusicBrainz artwork only and cannot write MusicBrainz IDs.")
    if (args.image_file is None) != (args.expect is None):
        parser.error("--image-file and --expect must be used together.")
    if args.write_musicbrainz_ids and args.release is None:
        parser.error("--write-musicbrainz-ids requires --release.")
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
    if args.find_release:
        if args.apply or args.receipt is not None or args.backup_dir is not None or args.replace_ytptube_cover:
            parser.error("--find-release is read-only and cannot prepare or apply artwork.")
        with requests.Session() as session:
            session.headers["User-Agent"] = AGENT
            print(json.dumps(find_releases(session, audio, alternate_release_cover=args.alternate_release_cover),
                             ensure_ascii=False, indent=2))
        return
    if audio.images:
        from library_artwork import has_ytptube_artwork
        if not args.replace_ytptube_cover or not has_ytptube_artwork(audio):
            print("The file already contains embedded artwork.")
            return
    expected = {"track": str(path), "release": str(args.release), "file_signature": list(signature)}
    if args.replace_ytptube_cover:
        expected["replace_ytptube_cover"] = True
    if args.alternate_release_cover:
        expected["alternate_release_cover"] = True
    if args.allow_release_group_cover:
        expected["allow_release_group_cover"] = True
    image = None
    recording_id = None
    if args.image_file is not None:
        identity = (audio.title, audio.artist, audio.album)
        expected_tags = tuple(normalize(tag) for tag in args.expect)
        if not all(expected_tags) or tuple(normalize(tag) for tag in identity) != expected_tags:
            raise ValueError("The tag values differ from the title, artist, and album specified for this cover.")
        with args.image_file.open("rb") as source_file:
            image = validated_cover(source_file.read(MAX_IMAGE_BYTES + 1))
        expected["image_sha256"] = sha256(image).hexdigest()

    if args.apply and args.receipt is not None:
        image, recording_id = load_prepared_cover(args.receipt, expected)
        if "image_sha256" in expected and sha256(image).hexdigest() != expected["image_sha256"]:
            raise ValueError("The prepared cover differs from the verified local image.")
        print(f"Using the prepared front cover for {audio.artist} · {audio.album} · {audio.title}.")
    elif image is None:
        with requests.Session() as session:
            session.headers["User-Agent"] = AGENT
            session.mount("https://musicbrainz.org/", requests.adapters.HTTPAdapter(max_retries=Retry(
                total=2, status_forcelist=(429, 502, 503, 504), backoff_factor=1, respect_retry_after_header=False,
            )))
            recording_id, release_title, release_group_id = verify_release(
                session, args.release, audio, alternate_release_cover=args.alternate_release_cover,
                allow_release_group_cover=args.allow_release_group_cover,
            )
            if args.alternate_release_cover:
                print(f"Verified the recording on {release_title}. The file's album and MusicBrainz IDs stay as tagged.")
            image = fetch_front_cover(session, args.release, release_group_id)
    musicbrainz_ids = None
    if args.write_musicbrainz_ids:
        if recording_id is None:
            raise ValueError("A unique recording ID is required. Rehearse again if this is an older receipt.")
        musicbrainz_ids = str(args.release), str(UUID(recording_id))
        existing = audio.mb_albumid, audio.mb_trackid
        if any(value and value.casefold() != verified for value, verified in zip(existing, musicbrainz_ids)):
            raise ValueError("The verified MusicBrainz IDs conflict with existing audio tags.")
    if not (args.apply and args.receipt is not None):
        if args.receipt is not None:
            _write_json(args.receipt, {**expected, "image": b64encode(image).decode("ascii"), "recording_id": recording_id})
        print(f"Verified the front cover for {audio.artist} · {audio.album} · {audio.title}.")
    if args.apply:
        backup = embed_cover(path, image, args.backup_dir, signature, musicbrainz_ids=musicbrainz_ids,
                             replace_ytptube_cover=args.replace_ytptube_cover)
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
