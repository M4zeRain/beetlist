from __future__ import annotations

from pathlib import Path
from datetime import datetime, timezone
import argparse
import json
import re
import shutil

from audio_formats import AUDIO_EXTS, LYRIC_EXTS, lyrics_sidecar_paths
from kept_songs import kept_songs, requested as songs_to_keep
from local_playlist_tracks import local_library_paths
from orphan_settings import LeavingRule, load_leaving_rule
from own_music import IMPORT_PREFIX
from own_music_library import owned_files
from playlist_config import configured_playlist_id, load_playlists
from state_store import playlist_track_ids, reconciliation_lock
from runtime_paths import MEDIA_DIR, ORPHAN_STATE_FILE, TRASH_DIR
from runtime_paths import PLAYLIST_CONFIG as CONFIG_FILE
from runtime_paths import PLAYLIST_STATE_DIR as STATE_DIR

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat()


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def playlist_states(config_file: Path | None = None) -> list[tuple[bool, dict]] | None:
    states = []
    for playlist in load_playlists(config_file or CONFIG_FILE):
        enabled = playlist.get("enabled", True)
        playlist_id = configured_playlist_id(playlist)
        if not isinstance(playlist_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", playlist_id):
            raise ValueError("Invalid configured playlist ID")
        state = load_json(STATE_DIR / f"{playlist_id}.json")
        local_entries = playlist.get("local_entries", [])
        if not enabled and not state:
            if local_entries:
                states.append((False, {"tracks": [], "configured_local_entries": local_entries}))
            continue
        if not isinstance(state, dict) or not isinstance(state.get("tracks"), list):
            return None
        if "orphan_membership" in state and not isinstance(state["orphan_membership"], list):
            return None
        states.append((enabled, {**state, "configured_local_entries": local_entries}))
    return states


def saved_playlist_paths(states: list[tuple[bool, dict]]) -> set[str]:
    """Return the files that any playlist uses by its saved state, also a disabled one."""
    paths = set()
    for _, state in states:
        for key in ("resolved", "local_tracks"):
            paths.update(track["path"] for track in state.get(key, []) if track.get("path"))
        paths.update(state.get("local_last_seen", {}).values())
    return paths


def orphan_candidates(config_file: Path | None = None) -> dict[str, datetime]:
    states = playlist_states(config_file)
    if not states:
        return {}

    active_ids = set()
    active_paths = saved_playlist_paths(states)
    for _, state in states:
        membership = state.get("orphan_membership")
        active_ids.update(membership if membership is not None else playlist_track_ids(state["tracks"]))
    entries = [entry for _, state in states for entry in state.get("configured_local_entries", [])]
    active_paths.update(map(str, local_library_paths(entries).values()))

    candidates: dict[str, datetime] = {}
    protected = set(active_paths)
    for enabled, state in states:
        if not enabled:
            continue
        for path, track in state.get("resolved_history", {}).items():
            memberships = track.get("memberships", {})
            if active_ids.intersection(memberships):
                protected.add(path)
            for value in memberships.values():
                if not value:
                    continue
                try:
                    removed_at = parse_iso(value)
                    if removed_at.utcoffset() is not None:
                        candidates[path] = max(candidates.get(path, removed_at), removed_at)
                except (TypeError, ValueError):
                    continue
    for _, state in states:
        for path, value in state.get("local_release_history", {}).items():
            if path not in candidates:
                continue
            try:
                released_at = parse_iso(value)
            except (TypeError, ValueError):
                continue
            if released_at.utcoffset() is not None:
                candidates[path] = max(candidates[path], released_at)
    unused = {path: date for path, date in candidates.items() if path not in protected}
    # Music that the user supplied stays, whether or not a playlist uses it.
    own = set(map(str, owned_files())) if unused else set()
    return {path: date for path, date in unused.items() if path not in own}


def leaving_rule(config_file: Path, grace_days: int | None = None) -> LeavingRule:
    """Return the saved rule, or the one of a command that names the days itself."""
    return load_leaving_rule(config_file) if grace_days is None else LeavingRule("days", grace_days) if grace_days else LeavingRule("now")


def leaving_songs(rule: LeavingRule, candidates: dict[str, datetime]) -> dict[str, tuple[datetime, datetime | None]]:
    """Return when each unused song was removed and when it can move to the trash. Songs that the user kept one by one aren't listed."""
    marks, wanted = (kept_songs(), set(songs_to_keep().values())) if candidates else ({}, set())
    return {path: (removed_at, rule.moves_at(removed_at)) for path, removed_at in candidates.items()
            if path not in wanted and not (path in marks and removed_at <= marks[path])
            and not (rule.stays_before and removed_at <= rule.stays_before)}


def library_audio_files() -> list[Path]:
    results: list[Path] = []
    for path in MEDIA_DIR.rglob("*"):
        if path.is_file() and path.suffix.lower() in AUDIO_EXTS and not path.relative_to(MEDIA_DIR).parts[0].startswith(IMPORT_PREFIX):
            results.append(path)
    return results


def sidecar_paths(audio_path: Path) -> list[Path]:
    return [path for path in lyrics_sidecar_paths(audio_path) if path.is_file()]


def rel_to_media(path: Path) -> Path:
    return path.relative_to(MEDIA_DIR)


def rel_to_trash(path: Path) -> Path:
    return TRASH_DIR / rel_to_media(path)


def load_orphan_state() -> dict:
    data = load_json(ORPHAN_STATE_FILE)
    return data if isinstance(data, dict) else {}


def candidate_audio(path: str) -> Path | None:
    audio = Path(path)
    if (not audio.is_relative_to(MEDIA_DIR) or audio.suffix.lower() not in AUDIO_EXTS
            or ".." in audio.parts or audio.is_symlink() or not audio.is_file()):
        return None
    if not audio.resolve().is_relative_to(MEDIA_DIR.resolve()):
        return None
    return audio


def audit_orphans(grace_days: int | None = None) -> dict:
    rule = leaving_rule(CONFIG_FILE, grace_days)
    leaving = leaving_songs(rule, orphan_candidates())
    previous = load_orphan_state()
    orphan_state = {
        path: {"orphaned_at": iso(removed_at)}
        for path, (removed_at, _) in leaving.items()
        if candidate_audio(path) is not None
    }
    save_json(ORPHAN_STATE_FILE, orphan_state)

    referenced = {
        track["path"]
        for _, state in playlist_states() or []
        for track in state.get("resolved", [])
        if track.get("path")
    }
    library_files = set(map(str, library_audio_files()))
    now = now_utc()
    return {
        "referenced": len(referenced),
        "library_audio_files": len(library_files),
        "protected": len(referenced.intersection(library_files)),
        "currently_orphaned": len(orphan_state),
        "newly_orphaned": len(orphan_state.keys() - previous.keys()),
        "expired": sum((moves_at := leaving[path][1]) is not None and moves_at <= now for path in orphan_state),
        "grace_days": rule.grace_days,
    }


def move_with_sidecars_to_trash(audio_path: Path) -> list[Path]:
    moved: list[Path] = []

    targets = [audio_path] + sidecar_paths(audio_path)
    for src in targets:
        dst = rel_to_trash(src)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        moved.append(dst)

    return moved


def trash_expired_orphans(grace_days: int | None = None, dry_run: bool = False) -> dict:
    rule = leaving_rule(CONFIG_FILE, grace_days)
    orphan_state = load_orphan_state()
    leaving, now = leaving_songs(rule, orphan_candidates()), now_utc()
    if dry_run:
        orphan_state = {path: {"orphaned_at": iso(date)} for path, (date, _) in leaving.items()}

    moved_files = 0
    moved_sidecars = 0
    removed_from_state = 0
    to_remove_from_state: list[str] = []

    for path_str, meta in orphan_state.items():
        observed_removal, moves_at = leaving.get(path_str, (None, None))
        if moves_at is None or moves_at > now:
            continue
        if meta.get("orphaned_at") != iso(observed_removal):
            continue

        audio_path = candidate_audio(path_str)
        if audio_path is None:
            continue

        if dry_run:
            print(f"Would move to trash: {audio_path}")
            for sidecar in sidecar_paths(audio_path):
                print(f"Would move sidecar: {sidecar}")
            continue

        moved = move_with_sidecars_to_trash(audio_path)
        for item in moved:
            if item.suffix.lower() in AUDIO_EXTS:
                moved_files += 1
            elif item.suffix.lower() in LYRIC_EXTS:
                moved_sidecars += 1

        to_remove_from_state.append(path_str)
        removed_from_state += 1

    for path_str in to_remove_from_state:
        orphan_state.pop(path_str, None)

    if not dry_run:
        save_json(ORPHAN_STATE_FILE, orphan_state)

    return {
        "moved_audio_files": moved_files,
        "moved_sidecars": moved_sidecars,
        "removed_from_orphan_state": removed_from_state,
        "grace_days": rule.grace_days,
        "dry_run": dry_run,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    audit_parser = subparsers.add_parser("audit")
    audit_parser.add_argument("--grace-days", type=int)

    trash_parser = subparsers.add_parser("trash-expired")
    trash_parser.add_argument("--grace-days", type=int)
    trash_parser.add_argument("--dry-run", action="store_true")

    args = parser.parse_args()
    if args.grace_days is not None and args.grace_days < 0:
        parser.error("--grace-days must be nonnegative")

    if args.command == "audit":
        with reconciliation_lock():
            stats = audit_orphans(grace_days=args.grace_days)
        print(json.dumps(stats, indent=2))
        return

    if args.command == "trash-expired":
        with reconciliation_lock():
            if not args.dry_run:
                audit_orphans(grace_days=args.grace_days)
            stats = trash_expired_orphans(
                grace_days=args.grace_days,
                dry_run=args.dry_run,
            )
        print(json.dumps(stats, indent=2))
        return


if __name__ == "__main__":
    main()
