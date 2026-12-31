"""Protect the dashboard and its JSON endpoint with BeetList sessions."""

import json
import logging
import os
import sqlite3
from contextlib import suppress
from datetime import datetime, timezone
from html import escape
from pathlib import Path

from yaml import YAMLError

from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView, LogoutView
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.middleware.csrf import get_token
from django.urls import path, re_path, reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from audio_check_worker import saved_check_file
from audio_queue import audio_queue_response
from dashboard_auth.ranged_files import ranged_file
from dashboard_auth.service_events import dashboard_log_directory
from audio_settings import load_audio_settings, save_audio_settings
from fallback_reviews import list_reviews, missing_track, queue_decision, queue_missing_source, review_candidate
import download_sources
from download_history import download_history_response, successful_audio_response
from library_audio import open_song, reported_paths
from library_checks import save_enabled, spectrum_file
from better_copies import save_review_refused
from notices import dismiss, notices_response
from own_music import root as import_folder
import own_music_link
import own_music_page
import own_music_settings
import own_music_upload as own_music_upload_files
import song_edit_page
import lyrics_settings
import song_search
import wanted_songs
from orphan_settings import (
    MAX_GRACE_DAYS, RETENTION_FIELDS, load_leaving_rule, load_trash_retention, next_rule, save_leaving_rule, songs_due_at_once, trash_is_managed,
)
from state_store import load_audio_interval_default
from playlist_config import (
    CONFIG_FILE, configured_playlist_id, is_settings_database, load_playlists, lossless_downloads, playlist_library_only,
    PlaylistAliasConflict, PlaylistRegistrationConflict, register_playlist, save_default_interval,
    save_playlist_interval, save_playlist_settings, starts_downloads,
)
from possible_transcodes import MAX_DECISIONS, decide, possible_transcodes_response
from playlist_activity import recent_playlist_changes
from playlist_additions import change_additions, playlist_version_response
from playlist_cover_cache import cover_details, local_cover_status
from playlist_order import change_order
from playlist_writer import PLAYLIST_DIR
from service_log_view import InvalidFilter, log_text, service_logs_response
from snapshot_requests import (
    audio_request_file, cover_delete_request_file, full_refresh_request_file, missing_search_file, request_pending, request_snapshot,
    snapshot_request_file, upgrade_retry_file,
)
from status_api import (
    FAVICON, is_library_path, lossy_tracks_response, missing_tracks_response, orphan_response, playlist_cover_response,
    playlist_totals_response, review_queue_response,
    status_response, track_file_details_response, tracks_response,
)


from track_files import track_artwork_preview
from track_manager import manager_action, manager_response
from track_names import load_names, save_names, saved_track
from track_replacements import (
    approve_replacement, queue_replacement, reject_replacement, replacement_review, replacement_status, retry_playlist_replacements,
    save_replacement_source,
)
from upgrade_review import ChoiceNeeded, approve_lossless_upgrade, reject_lossless_upgrade, staged_lossless_reviews
from ytptube_fallback import manual_fallback_url, manual_source_help, manual_web_urls_enabled


CHECK_FILE_TYPES = {
    ".png": "image/png", ".flac": "audio/flac", ".mp3": "audio/mpeg", ".opus": "audio/ogg", ".ogg": "audio/ogg",
    ".m4a": "audio/mp4", ".aac": "audio/aac", ".wav": "audio/wav", ".aif": "audio/aiff", ".aiff": "audio/aiff",
}
DASHBOARD = (Path(__file__).resolve().parents[1] / "status.html").read_text(encoding="utf-8")


@never_cache
@require_safe
@login_required
def dashboard(request):
    logout = (
        f'<form class="logout" method="post" action="{escape(reverse("logout"))}">'
        f'<input type="hidden" name="csrfmiddlewaretoken" value="{escape(get_token(request))}">'
        '<button type="submit">Sign out</button></form>'
    )
    controls = '<span id="playlist-actions-enabled" hidden></span>' if snapshot_request_file() else ""
    if manual_web_urls_enabled():
        controls += '<span id="manual-web-urls-enabled" hidden></span>'
    if own_music_upload_files.is_enabled():
        controls += '<span id="music-uploads-enabled" hidden></span>'
    if own_music_link.is_enabled():
        controls += '<span id="music-links-enabled" hidden></span>'
    if import_folder() is not None and snapshot_request_file():
        controls += '<span id="music-songs-enabled" hidden></span>'
    return HttpResponse(DASHBOARD.replace("<!-- account controls -->", controls + logout))


def authenticated_json(request, reader, *args, **kwargs):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    code, data = reader(*args, **kwargs)
    return JsonResponse(data, status=code)


@never_cache
@require_safe
def playlist_totals(request, playlist_id):
    return authenticated_json(request, playlist_totals_response, CONFIG_FILE, playlist_id)


@never_cache
@require_safe
def status(request):
    return authenticated_json(request, status_response, CONFIG_FILE)


@never_cache
@require_safe
def playlist_cover(request, playlist_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    code, data = playlist_cover_response(CONFIG_FILE, playlist_id)
    if code == 200:
        return HttpResponse(data, content_type="image/jpeg")
    return JsonResponse(data, status=code)


@never_cache
@require_safe
def service_logs(request):
    return authenticated_json(request, service_logs_response, CONFIG_FILE, dashboard_log_directory(), request.GET)


@never_cache
@require_safe
def service_logs_download(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        lines = log_text(CONFIG_FILE, dashboard_log_directory(), request.GET)
    except InvalidFilter as error:
        return JsonResponse({"error": str(error)}, status=400)
    return StreamingHttpResponse(lines, content_type="text/plain; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="beetlist-log-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}.txt"'})


@never_cache
@require_safe
def playlist_changes(request, playlist_id):
    return authenticated_json(request, recent_playlist_changes, CONFIG_FILE, playlist_id)


@never_cache
@require_safe
def missing_tracks(request, playlist_id):
    return authenticated_json(request, missing_tracks_response, CONFIG_FILE, playlist_id)


@never_cache
@require_POST
def queue_missing_fallback(request, playlist_id, track_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    if os.environ.get("BEETLIST_LIBRARY_ONLY") == "1":
        return JsonResponse({"error": "Downloads are paused in library-only mode."}, status=409)
    try:
        body = json.loads(request.body)
        source = body.get("source_url") if isinstance(body, dict) else None
        if not isinstance(source, str) or len(source) > 2048:
            raise ValueError
        source = manual_fallback_url(source)
    except (ValueError, RecursionError):
        return JsonResponse({"error": manual_source_help()}, status=400)
    try:
        if not queue_missing_source(CONFIG_FILE, playlist_id, track_id, source):
            return JsonResponse({"error": "This track is unavailable or already has a fallback pending."}, status=409)
    except (OSError, ValueError, TypeError, KeyError, YAMLError):
        return JsonResponse({"error": "Could not queue the fallback download."}, status=503)
    return JsonResponse({"queued": True, "source_url": source}, status=202)


@never_cache
@require_safe
def tracks(request, playlist_id=None):
    return authenticated_json(
        request, tracks_response, CONFIG_FILE, playlist_id,
        request.GET.get("q", ""), request.GET.get("offset", "0"), request.GET.get("limit", "50"), request.GET.get("status", ""),
        artist=request.GET.get("artist", ""), album=request.GET.get("album", ""),
        playlist=request.GET.get("playlist", ""), file_format=request.GET.get("format", ""),
    )


@never_cache
@require_safe
def track_file_details(request):
    def details(path):
        code, data = track_file_details_response(path)
        return code, {**data, "edit": song_edit_page.file_state(CONFIG_FILE, path)} if code == 200 else data
    return authenticated_json(request, details, request.GET.get("path", ""))


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def song_metadata(request):
    """Show the metadata of library songs, or ask the monitor to change it."""
    if request.method != "POST":
        return authenticated_json(request, song_edit_page.edit_response, CONFIG_FILE, request.GET.get("ids", "").split(","))
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return authenticated_json(request, song_edit_page.save_edits, CONFIG_FILE, body)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def song_searches(request):
    """Ask the monitor to look for a song, or show what it found."""
    if request.method != "POST":
        if "known" in request.GET:
            return authenticated_json(request, wanted_songs.known_results, CONFIG_FILE, request.GET.get("id", ""))
        return authenticated_json(request, song_search.search_result, request.GET.get("id", ""))
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return authenticated_json(request, song_search.start_search, body)


@never_cache
@require_POST
def song_cover(request):
    return authenticated_json(request, song_edit_page.receive_cover, request, int(request.META.get("CONTENT_LENGTH") or 0))


@never_cache
@require_safe
def track_audio(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    path = request.GET.get("path", "")
    if not is_library_path(path):
        return JsonResponse({"error": "Choose a saved library copy."}, status=400)
    try:
        file = open_song(path) if path in reported_paths() else None
    except (OSError, ValueError):
        return JsonResponse({"error": "Track file details are unavailable."}, status=503)
    if file is None:
        return JsonResponse({"error": "This library copy is unavailable."}, status=404)
    name = Path(path)
    return ranged_file(request, file, content_type=CHECK_FILE_TYPES.get(name.suffix.casefold(), "application/octet-stream"),
                       filename=name.name, attachment=False)


@never_cache
@require_safe
def track_artwork(request, name):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        artwork = track_artwork_preview(name)
    except OSError:
        artwork = None
    if artwork is None:
        return HttpResponse(status=404)
    return HttpResponse(artwork, content_type="image/jpeg")


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def replace_track(request, track_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    playlist_id = request.GET.get("playlist")
    try:
        if request.method != "POST":
            copies = replacement_status(CONFIG_FILE, track_id, playlist_id)
            if copies is not None:
                return JsonResponse({"copies": copies})
            status = "unavailable"
        else:
            body = json.loads(request.body)
            copy_id = body.get("copy_id") if isinstance(body, dict) else None
            if not isinstance(copy_id, str):
                return JsonResponse({"error": "Select a library copy."}, status=400)
            if body.get("action") == "approve":
                approval = approve_replacement(CONFIG_FILE, track_id, copy_id, playlist_id)
                if approval in ("approved", "applied"):
                    return JsonResponse({"status": approval}, status=202 if approval == "approved" else 200)
                if approval == "stale":
                    return JsonResponse({"error": "The staged replacement is unavailable."}, status=409)
                return JsonResponse({"error": "Replacement requests are unavailable."}, status=503)
            if body.get("action") == "reject":
                rejection = reject_replacement(CONFIG_FILE, track_id, copy_id)
                if rejection == "rejected":
                    return JsonResponse({"status": rejection}, status=202)
                if rejection == "stale":
                    return JsonResponse({"error": "This file is no longer waiting for review."}, status=409)
                return JsonResponse({"error": "Replacement requests are unavailable."}, status=503)
            raw_source = body.get("source_url")
            if raw_source is not None and (not isinstance(raw_source, str) or len(raw_source) > 2048):
                return JsonResponse({"error": manual_source_help()}, status=400)
            try:
                source_url = raw_source
                if raw_source is not None:
                    source_url = manual_fallback_url(raw_source) if raw_source.strip() else ""
            except ValueError:
                return JsonResponse({"error": manual_source_help()}, status=400)
            if body.get("action") == "save_source":
                result = save_replacement_source(CONFIG_FILE, track_id, copy_id, playlist_id, source_url or "")
                if result == "saved":
                    return JsonResponse({"status": result})
                if result == "occupied":
                    return JsonResponse({"error": "Wait for the current replacement attempt to finish."}, status=409)
                status = result
            else:
                status = queue_replacement(CONFIG_FILE, track_id, copy_id, playlist_id, source_url=source_url)
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid replacement request."}, status=400)
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        return JsonResponse({"error": "Replacement requests are unavailable."}, status=503)

    if status in ("queued", "staged"):
        return JsonResponse({"status": status}, status=202 if status == "queued" else 200)
    if status == "rejected":
        return JsonResponse({"error": "BeetList is still discarding the rejected file. Try again in a minute."}, status=409)
    if status == "occupied":
        return JsonResponse({"error": "This copy already has a replacement for another track."}, status=409)
    if status == "stale":
        return JsonResponse({"error": "This copy is no longer available for replacement."}, status=409)
    return JsonResponse({"error": "Replacement requests are unavailable."}, status=503)


@never_cache
@require_safe
def download_replacement_review(request, track_id, copy_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        candidate = replacement_review(CONFIG_FILE, track_id, copy_id)
        if candidate is None:
            return JsonResponse({"error": "The staged replacement is unavailable."}, status=404)
        path, filename = candidate
        content_type = "audio/flac" if path.suffix == ".flac" else "audio/ogg"
        return ranged_file(request, path.open("rb"), content_type=content_type, filename=filename,
                           attachment=request.GET.get("preview") != "1")
    except FileNotFoundError:
        return JsonResponse({"error": "The staged replacement is unavailable."}, status=404)
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        return JsonResponse({"error": "Replacement review is unavailable."}, status=503)


@never_cache
@require_safe
def download_upgrade_review(request, track_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        review = next(staged_lossless_reviews(CONFIG_FILE, track_id=track_id), None)
        if review is not None:
            _, original, candidate = review
            return ranged_file(request, candidate.open("rb"), content_type="audio/flac", filename=f"{original.stem} (upgrade review).flac",
                               attachment=request.GET.get("preview") != "1")
    except FileNotFoundError:
        pass
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        return JsonResponse({"error": "Lossless upgrade review is unavailable."}, status=503)
    return JsonResponse({"error": "No staged lossless upgrade is available."}, status=404)


@never_cache
@require_POST
def approve_upgrade(request, track_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body or b"{}") if request.content_type == "application/json" else {}
        keep_looking = body.get("keep_looking", False)
        if type(keep_looking) is not bool:
            raise TypeError
    except (AttributeError, RecursionError, TypeError, ValueError):
        return JsonResponse({"error": "Invalid approval."}, status=400)
    try:
        if not approve_lossless_upgrade(CONFIG_FILE, track_id, keep_looking=keep_looking, scope=body.get("scope")):
            return JsonResponse({"error": "No enabled playlist uses this staged upgrade."}, status=409)
    except ChoiceNeeded:
        return JsonResponse({"error": "Other songs use this file too. Choose which songs get the new file."}, status=409)
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        return JsonResponse({"error": "Could not queue approval for the upgrade."}, status=503)
    return JsonResponse({"status": "approved"}, status=202)


@never_cache
@require_safe
def review_check_file(request, key, copy, kind):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        path = saved_check_file(key, copy, kind)
        if path is not None:
            return ranged_file(request, path.open("rb"), content_type=CHECK_FILE_TYPES.get(path.suffix, "application/octet-stream"),
                               filename=path.name, attachment=False)
    except FileNotFoundError:
        pass
    except OSError:
        return JsonResponse({"error": "The audio check is unavailable."}, status=503)
    return JsonResponse({"error": "The audio check is unavailable."}, status=404)


@never_cache
@require_POST
def reject_upgrade(request, track_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body or b"{}") if request.content_type == "application/json" else {}
        keep_copy = body.get("keep_copy", False)
        if type(keep_copy) is not bool:
            raise TypeError
    except (AttributeError, RecursionError, TypeError, ValueError):
        return JsonResponse({"error": "Invalid rejection."}, status=400)
    try:
        if not reject_lossless_upgrade(CONFIG_FILE, track_id, keep_copy=keep_copy):
            return JsonResponse({"error": "This file is no longer waiting for review."}, status=409)
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        return JsonResponse({"error": "Could not queue the rejection."}, status=503)
    return JsonResponse({"status": "rejected"}, status=202)


@never_cache
@require_safe
def download_history(request):
    return authenticated_json(request, download_history_response, CONFIG_FILE)


@never_cache
@require_safe
def audio_queue(request):
    return authenticated_json(request, audio_queue_response, CONFIG_FILE)


@never_cache
@require_safe
def successful_audio(request):
    return authenticated_json(request, successful_audio_response, CONFIG_FILE)


@never_cache
@require_safe
def orphans(request):
    return authenticated_json(request, orphan_response)


@never_cache
@require_safe
def lossy_tracks(request, playlist_id=None):
    return authenticated_json(request, lossy_tracks_response, CONFIG_FILE, playlist_id, include_reviews=True)


def refused_search(kind):
    """Answer a request that no source could work on."""
    try:
        reason = download_sources.refusal(CONFIG_FILE, kind)
    except (OSError, ValueError, sqlite3.Error):
        return JsonResponse({"error": "Download settings are unavailable."}, status=503)
    return JsonResponse({"error": reason}, status=409) if reason else None


@never_cache
@require_POST
def queue_upgrade_retry(request, track_id, copy_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    marker = upgrade_retry_file(track_id, copy_id)
    if marker is None:
        return JsonResponse({"error": "Manual upgrade requests are unavailable."}, status=503)
    if refused := refused_search("upgrade"):
        return refused
    code, report = lossy_tracks_response(CONFIG_FILE, include_reviews=True)
    if code != 200:
        return JsonResponse(report, status=code)
    eligible = {row.get("upgrade_retry_url") for row in report["tracks"]}
    if request.path not in eligible:
        code, report = possible_transcodes_response(CONFIG_FILE)
        eligible = {row["retry_url"] for row in report["tracks"]} if code == 200 else set()
    if request.path not in eligible:
        return JsonResponse({"error": "This copy is no longer eligible for a lossless retry."}, status=409)
    try:
        if not request_pending(marker):
            request_snapshot(marker)
    except OSError:
        return JsonResponse({"error": "Could not queue the lossless retry."}, status=503)
    return JsonResponse({"queued": True}, status=202)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def track_names(request, track_id, copy_id=None):
    """Read or save the other names of a library copy, or of a missing track without one."""
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    if not is_settings_database(CONFIG_FILE):
        return JsonResponse({"error": "Other names require SQLite settings."}, status=503)
    try:
        track = saved_track(CONFIG_FILE, track_id, copy_id) if copy_id else missing_track(CONFIG_FILE, track_id)
        if track is None:
            return JsonResponse({"error": "No enabled playlist uses this copy." if copy_id else "This track is no longer missing."}, status=404)
        if request.method != "POST":
            added = load_names(CONFIG_FILE, track)
            return JsonResponse({"title": track.get("title") or "", "artist": (track.get("artists") or [""])[0],
                                 "added_title": added["title"] or "", "added_artist": added["artist"] or ""})
        marker = upgrade_retry_file(track_id, copy_id) if copy_id else missing_search_file(track_id)
        try:
            body = json.loads(request.body)
            title, artist = body["title"], body["artist"]
            save_names(CONFIG_FILE, track, title=title, artist=artist)
        except (KeyError, RecursionError, TypeError, json.JSONDecodeError):
            return JsonResponse({"error": "Invalid names."}, status=400)
        except ValueError as error:
            return JsonResponse({"error": str(error)}, status=400)
        search = bool((title.strip() or artist.strip()) and marker is not None)
        if search:
            # A newer time tells the monitor that a search which already ran didn't know these names.
            marker.touch()
        return JsonResponse({"queued": search})
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, YAMLError):
        return JsonResponse({"error": "Could not read or save the names."}, status=503)


def configured_playlist(playlist_id: str) -> dict | None:
    return next((playlist for playlist in load_playlists(CONFIG_FILE) if configured_playlist_id(playlist) == playlist_id), None)


@never_cache
@require_POST
def queue_playlist_action(request, playlist_id=None, action=None):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    if playlist_id is not None:
        try:
            playlist = configured_playlist(playlist_id)
            if playlist is None:
                return JsonResponse({"error": "Playlist is unavailable"}, status=404)
            if action != "delete-cover" and not playlist.get("enabled", True):
                return JsonResponse({"error": "Playlist is disabled"}, status=409)
            if action == "delete-cover":
                name = playlist.get("m3u_name")
                mtime, _ = cover_details(playlist_id, name)
                cover = local_cover_status(playlist_id, name, mtime is not None)
                if not cover["available"] and cover["deletion"] != "pending":
                    return JsonResponse({"error": "No local playlist cover to delete."}, status=409)
            if action == "download" and playlist_library_only(playlist):
                return JsonResponse({"error": "Downloads are paused in library-only mode"}, status=409)
        except (OSError, KeyError, ValueError, YAMLError):
            return JsonResponse({"error": "Playlist configuration is unavailable"}, status=503)
    if action in ("download", "upgrade") and (refused := refused_search("missing" if action == "download" else "upgrade")):
        return refused
    if action == "retry-replacements":
        try:
            count = retry_playlist_replacements(CONFIG_FILE, playlist_id)
        except (OSError, KeyError, TypeError, ValueError, YAMLError):
            count = None
        if count is None:
            return JsonResponse({"error": "Replacement requests are unavailable."}, status=503)
        return JsonResponse({"queued": count}, status=202)
    if action == "delete-cover":
        marker = cover_delete_request_file(playlist_id)
    elif action == "refresh-spotify":
        marker = full_refresh_request_file(playlist_id)
    elif action is None:
        marker = snapshot_request_file(playlist_id)
    else:
        marker = audio_request_file(action, playlist_id)
    if marker is None:
        return JsonResponse({"error": "Manual playlist actions are disabled"}, status=503)
    try:
        request_snapshot(marker)
    except OSError:
        return JsonResponse({"error": "The monitor request directory is unavailable"}, status=503)
    return JsonResponse({"queued": True}, status=202)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def audio_automation(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    editable = is_settings_database(CONFIG_FILE)
    try:
        if request.method == "POST":
            if not editable:
                return JsonResponse({"error": "Editing audio automation requires SQLite settings."}, status=503)
            settings = save_audio_settings(CONFIG_FILE, json.loads(request.body))
        else:
            settings = load_audio_settings(CONFIG_FILE)
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Enter a valid audio interval, retry limit, and history limits."}, status=400)
    except OSError:
        return JsonResponse({"error": "Audio automation settings are unavailable."}, status=503)
    try:
        default = load_audio_interval_default()
    except (OSError, ValueError):
        default = None
    data = settings.public(default) if default else settings.public()
    return JsonResponse({**data, "editable": editable})


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def download_settings(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    editable = is_settings_database(CONFIG_FILE)
    try:
        if request.method == "POST":
            if not editable:
                return JsonResponse({"error": "Editing download settings requires SQLite settings."}, status=503)
            settings = download_sources.save_settings(CONFIG_FILE, json.loads(request.body))
        else:
            settings = download_sources.reported_settings(CONFIG_FILE)
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid download settings."}, status=400)
    except (OSError, sqlite3.Error):
        return JsonResponse({"error": "Download settings are unavailable."}, status=503)
    return JsonResponse({**download_sources.public_settings(settings), "editable": editable})


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def possible_transcodes(request):
    if request.method != "POST" or not request.user.is_authenticated:
        return authenticated_json(request, possible_transcodes_response, CONFIG_FILE)
    try:
        body = json.loads(request.body)
        action, keys = body["action"], body["ids"]
        if action not in ("look", "fine", "reset", "again") or not isinstance(keys, list) or len(keys) > MAX_DECISIONS or any(
            not isinstance(key, str) for key in keys
        ):
            raise ValueError
    except (KeyError, RecursionError, TypeError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    if action in ("look", "again") and (refused := refused_search("upgrade")):
        return refused
    try:
        return JsonResponse({"statuses": decide(CONFIG_FILE, action, keys)})
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, YAMLError):
        return JsonResponse({"error": "Could not save the change."}, status=503)


@never_cache
@require_safe
def manager_tracks(request):
    return authenticated_json(request, manager_response, CONFIG_FILE, request.GET.dict(), dashboard_log_directory())


@never_cache
@require_POST
def manager_actions(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
        action, ids, playlist = body["action"], body["ids"], body.get("playlist", "")
        choices = {"shared": body.get("shared", False), "delete": body.get("delete")}
    except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    code, result = manager_action(CONFIG_FILE, action, ids, playlist, **choices, accounts=dashboard_log_directory())
    return JsonResponse(result, status=code)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def playlist_version(request, playlist_id):
    """Compare a playlist with its source, or change the operator's own songs in it."""
    if request.method != "POST":
        return authenticated_json(request, playlist_version_response, CONFIG_FILE, playlist_id)
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    code, result = change_additions(CONFIG_FILE, playlist_id, body)
    return JsonResponse(result, status=code)


@never_cache
@require_safe
def own_music(request):
    return authenticated_json(request, own_music_page.page_response, CONFIG_FILE)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def own_music_import(request, key):
    """Show one import, or ask the monitor to do something with it."""
    if request.method != "POST":
        return authenticated_json(request, own_music_page.import_response, CONFIG_FILE, key)
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return authenticated_json(request, own_music_page.act, CONFIG_FILE, key, body)


@never_cache
@require_safe
def own_music_match(request, key, number):
    tracks = [name for name in request.GET.get("tracks", "").split(",") if name]
    return authenticated_json(request, own_music_page.match_response, CONFIG_FILE, key, number, tracks, request.GET.getlist("file"))


@never_cache
@require_safe
def own_music_tracks(request):
    return authenticated_json(request, own_music_page.track_search, CONFIG_FILE, request.GET.get("q", ""))


@never_cache
@require_POST
def own_music_originals(request):
    return authenticated_json(request, own_music_page.delete_originals)


@never_cache
@require_safe
def own_music_audio(request, key, number):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        song = own_music_page.open_import_song(key, number)
    except (OSError, ValueError):
        return JsonResponse({"error": "The import folder can't be read."}, status=503)
    if song is None:
        return JsonResponse({"error": "This song is unavailable."}, status=404)
    file, name = song
    return ranged_file(request, file, content_type=CHECK_FILE_TYPES.get(Path(name).suffix.casefold(), "application/octet-stream"),
                       filename=name, attachment=request.GET.get("preview") != "1")


@never_cache
@require_safe
def track_cover(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    path = request.GET.get("path", "")
    if not is_library_path(path):
        return JsonResponse({"error": "Choose a saved library copy."}, status=400)
    try:
        cover = own_music_page.library_cover(path)
    except (OSError, ValueError):
        return JsonResponse({"error": "This library copy is unavailable."}, status=503)
    if cover is None:
        return JsonResponse({"error": "This song has no cover."}, status=404)
    return HttpResponse(cover[0], content_type=cover[1])


@never_cache
@require_safe
def own_music_cover(request, key, number):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        cover = own_music_page.import_cover(key, number)
    except (OSError, ValueError):
        return JsonResponse({"error": "The import folder can't be read."}, status=503)
    if cover is None:
        return JsonResponse({"error": "This song has no cover."}, status=404)
    return HttpResponse(cover[0], content_type=cover[1])


@never_cache
@require_POST
def own_music_links(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return authenticated_json(request, own_music_page.start_link, body)


@never_cache
@require_POST
def own_music_link_cancel(request, link_id):
    return authenticated_json(request, own_music_page.cancel_link, link_id)


@never_cache
@require_POST
def own_music_songs(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return authenticated_json(request, own_music_page.start_song, CONFIG_FILE, body)


@never_cache
@require_POST
def own_music_song_change(request, name, action):
    return authenticated_json(request, wanted_songs.cancel_song if action == "cancel" else wanted_songs.try_again, name)


@never_cache
@require_POST
def own_music_uploads(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return authenticated_json(request, own_music_page.start_upload, body)


@never_cache
@require_safe
def own_music_upload(request, upload_id):
    return authenticated_json(request, own_music_page.upload_response, upload_id)


@never_cache
@require_POST
def own_music_upload_piece(request, upload_id, number):
    """Take a piece of a file as it arrives, because the dashboard has little memory and no space of its own."""
    length = int(request.META.get("CONTENT_LENGTH") or 0)
    response = authenticated_json(request, own_music_page.receive_piece, upload_id, number, request.GET.get("offset", ""), request, length)
    if response.status_code != 200 and length <= own_music_page.MAX_PIECE:
        # Some proxies lose the answer if the rest of the piece isn't read.
        with suppress(OSError):
            while request.read(256 * 1024):
                pass
    return response


@never_cache
@require_POST
def own_music_upload_end(request, upload_id, action):
    return authenticated_json(request, own_music_page.end_upload, upload_id, action)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def own_music_defaults(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    editable = is_settings_database(CONFIG_FILE)
    try:
        if request.method == "POST":
            if not editable:
                return JsonResponse({"error": "Editing these settings requires SQLite settings."}, status=503)
            own_music_settings.save_settings(CONFIG_FILE, json.loads(request.body))
        settings = own_music_settings.load_settings(CONFIG_FILE)
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Invalid settings."}, status=400)
    except (OSError, sqlite3.Error):
        return JsonResponse({"error": "These settings are unavailable."}, status=503)
    return JsonResponse({**settings, "editable": editable})


@never_cache
@require_safe
def possible_transcode_spectrum(request, key):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        path = spectrum_file(key)
        if path is not None:
            return ranged_file(request, path.open("rb"), content_type="image/png", filename=path.name, attachment=False)
    except OSError:
        pass
    return JsonResponse({"error": "The spectrum is unavailable."}, status=404)


@never_cache
@require_POST
def library_check_setting(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    if not is_settings_database(CONFIG_FILE):
        return JsonResponse({"error": "The library check requires SQLite settings."}, status=503)
    try:
        enabled = json.loads(request.body)["enabled"]
        save_enabled(CONFIG_FILE, enabled)
    except (KeyError, RecursionError, TypeError, ValueError):
        return JsonResponse({"error": "Invalid library check setting."}, status=400)
    except (OSError, sqlite3.Error):
        return JsonResponse({"error": "The library check setting is unavailable."}, status=503)
    return JsonResponse({"enabled": enabled})


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def lyrics_setting(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    editable = is_settings_database(CONFIG_FILE)
    try:
        if request.method == "POST":
            if not editable:
                return JsonResponse({"error": "Lyrics settings require SQLite settings."}, status=503)
            settings = lyrics_settings.save_settings(CONFIG_FILE, json.loads(request.body))
        else:
            settings = lyrics_settings.load_settings(CONFIG_FILE)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid lyrics settings."}, status=400)
    except OSError:
        return JsonResponse({"error": "The lyrics settings are unavailable."}, status=503)
    return JsonResponse({**settings.public(), "editable": editable, "library_only": os.environ.get("BEETLIST_LIBRARY_ONLY") == "1"})


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def song_lyrics(request):
    """Show the lyrics of a library song, or ask the monitor to change them."""
    if request.method != "POST":
        return authenticated_json(request, song_edit_page.lyrics_response, CONFIG_FILE, request.GET.get("id", ""))
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return authenticated_json(request, song_edit_page.save_lyrics, CONFIG_FILE, body)


@never_cache
@require_POST
def better_copy_setting(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    if not is_settings_database(CONFIG_FILE):
        return JsonResponse({"error": "Better copies require SQLite settings."}, status=503)
    try:
        enabled = json.loads(request.body)["review_refused"]
        save_review_refused(CONFIG_FILE, enabled)
    except (KeyError, RecursionError, TypeError, ValueError):
        return JsonResponse({"error": "Invalid better copy setting."}, status=400)
    except (OSError, sqlite3.Error):
        return JsonResponse({"error": "The better copy setting is unavailable."}, status=503)
    return JsonResponse({"review_refused": enabled})


@never_cache
@require_safe
def review_queue(request):
    return authenticated_json(request, review_queue_response, CONFIG_FILE)


@never_cache
@require_safe
def notices(request):
    return authenticated_json(request, notices_response, CONFIG_FILE, dashboard_log_directory())


@never_cache
@require_POST
def dismiss_notices(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        keys = json.loads(request.body)["keys"]
    except (KeyError, RecursionError, TypeError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return authenticated_json(request, dismiss, CONFIG_FILE, dashboard_log_directory(), keys)


@never_cache
@require_safe
def fallback_reviews(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        return JsonResponse({"tracks": list_reviews(CONFIG_FILE)})
    except (OSError, ValueError, KeyError):
        return JsonResponse({"error": "Fallback reviews are unavailable."}, status=503)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def fallback_review(request, track_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        if request.method != "POST":
            candidate = review_candidate(track_id)
            if candidate is None:
                return JsonResponse({"error": "No fallback copy is ready for review."}, status=404)
            return ranged_file(request, candidate.open("rb"), content_type=CHECK_FILE_TYPES[candidate.suffix], filename=track_id + candidate.suffix,
                               attachment=request.GET.get("preview") != "1")
        try:
            values = json.loads(request.body)
            decision = values.get("decision") if isinstance(values, dict) else None
        except (ValueError, RecursionError):
            decision = None
        if decision not in ("approve", "reject"):
            return JsonResponse({"error": "Choose whether to approve or reject the fallback."}, status=400)
        if not queue_decision(CONFIG_FILE, track_id, decision):
            return JsonResponse({"error": "This copy is no longer available for that action."}, status=409)
        return JsonResponse({"queued": True}, status=202)
    except (OSError, ValueError, KeyError):
        return JsonResponse({"error": "The fallback review is unavailable."}, status=503)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def orphan_policy(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    editable = is_settings_database(CONFIG_FILE)
    try:
        if request.method == "POST":
            if not editable:
                return JsonResponse({"error": "Editing the trash settings requires SQLite settings."}, status=503)
            values = json.loads(request.body)
            if not isinstance(values, dict) or values.keys() - {"earlier"} not in (
                    {"grace_days"}, {"grace_days", *RETENTION_FIELDS}, {"choice", "days", *RETENTION_FIELDS}):
                raise ValueError("Enter a grace period and valid retention settings.")
            retention = {key: values[key] for key in RETENTION_FIELDS} if RETENTION_FIELDS[0] in values else None
            saved, earlier = load_leaving_rule(CONFIG_FILE), values.get("earlier")
            if earlier not in (None, "move", "keep"):
                raise ValueError("Choose what happens to the songs that would move now.")
            if "choice" in values:
                choice, days = values["choice"], values["days"]
            else:
                # A page from before the choices sends one number, and 0 means right away.
                at_once = type(values["grace_days"]) is int and values["grace_days"] == 0
                choice, days = ("now", saved.days) if at_once else ("days", values["grace_days"])
            due = songs_due_at_once(CONFIG_FILE, next_rule(saved, choice, days)) if earlier is None else 0
            if due != 0:
                return JsonResponse({"error": "Songs can move to the trash at the next check. Reload the page to choose what happens to them.", "due": due}, status=409)
            save_leaving_rule(CONFIG_FILE, choice, days, retention, keep_due=earlier == "keep")
        rule, retention = load_leaving_rule(CONFIG_FILE), load_trash_retention(CONFIG_FILE)
        try:
            automatic = trash_is_managed()
        except OSError:
            automatic = None
    except ValueError as error:
        return JsonResponse({"error": "Enter valid retention settings." if isinstance(error, json.JSONDecodeError)
                             else str(error)}, status=400)
    except RecursionError:
        return JsonResponse({"error": "Enter valid retention settings."}, status=400)
    except OSError:
        return JsonResponse({"error": "The trash settings are unavailable."}, status=503)
    return JsonResponse({"automatic": automatic, "choice": rule.choice, "days": rule.days, "grace_days": rule.grace_days, **retention, "editable": editable, "max_grace_days": MAX_GRACE_DAYS})


@never_cache
@require_POST
def save_spotify_schedule(request, playlist_id=None):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    if not is_settings_database(CONFIG_FILE):
        return JsonResponse({"error": "Schedule editing requires SQLite settings"}, status=503)
    try:
        seconds = json.loads(request.body)["interval_seconds"]
        if playlist_id is None:
            save_default_interval(CONFIG_FILE, seconds)
        elif not save_playlist_interval(CONFIG_FILE, playlist_id, seconds):
            return JsonResponse({"error": "Playlist is unavailable"}, status=404)
    except (KeyError, TypeError, ValueError, RecursionError):
        return JsonResponse({"error": "Enter a valid metadata refresh interval"}, status=400)
    except OSError:
        return JsonResponse({"error": "Could not save the metadata refresh interval"}, status=503)
    return JsonResponse({"interval_seconds": seconds})


@never_cache
@require_POST
def add_playlist(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    if not is_settings_database(CONFIG_FILE):
        return JsonResponse({"error": "Adding playlists requires SQLite settings."}, status=503)
    try:
        playlist_id = register_playlist(CONFIG_FILE, json.loads(request.body), PLAYLIST_DIR)
    except PlaylistAliasConflict as error:
        return JsonResponse({"error": str(error), "suggested_alias": error.suggested_alias}, status=409)
    except PlaylistRegistrationConflict as error:
        return JsonResponse({"error": str(error)}, status=409)
    except ValueError as error:
        message = "Enter valid playlist details." if isinstance(error, json.JSONDecodeError) else str(error)
        return JsonResponse({"error": message}, status=400)
    except RecursionError:
        return JsonResponse({"error": "Enter valid playlist details."}, status=400)
    except OSError:
        return JsonResponse({"error": "Could not add the playlist. Try again."}, status=503)
    return JsonResponse({"playlist_id": playlist_id}, status=201)


@never_cache
@require_POST
def order_playlists(request):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    try:
        body = json.loads(request.body)
    except (RecursionError, ValueError):
        return JsonResponse({"error": "Invalid request."}, status=400)
    return authenticated_json(request, change_order, CONFIG_FILE, body)


def request_downloads(playlist_id: str, before: dict) -> bool:
    """Start the downloads that the saved settings allow now. Without this, they wait for the next audio check."""
    try:
        after = configured_playlist(playlist_id)
        marker = audio_request_file("download", playlist_id)
        if after is None or marker is None or not starts_downloads(before, after) or not download_sources.usable(
                CONFIG_FILE, "missing", lossless_downloads(after)):
            return False
        request_snapshot(marker)
    except (OSError, ValueError, sqlite3.Error):
        logging.getLogger(__name__).warning("Could not start the downloads for %s. They start with the next audio check.", playlist_id, exc_info=True)
        return False
    return True


@never_cache
@require_POST
def update_playlist_settings(request, playlist_id):
    if not request.user.is_authenticated:
        return JsonResponse({"error": "Sign in required"}, status=401)
    if not is_settings_database(CONFIG_FILE):
        return JsonResponse({"error": "Playlist editing requires SQLite settings"}, status=503)
    try:
        changes = json.loads(request.body)
        before = configured_playlist(playlist_id)
        if before is None or not save_playlist_settings(CONFIG_FILE, playlist_id, changes):
            return JsonResponse({"error": "Playlist is unavailable"}, status=404)
    except PlaylistAliasConflict as error:
        return JsonResponse({"error": str(error), "suggested_alias": error.suggested_alias}, status=409)
    except (ValueError, RecursionError):
        return JsonResponse({"error": "Enter a valid playlist alias, sync mode, quality, or schedule"}, status=400)
    except OSError:
        return JsonResponse({"error": "Could not save the playlist settings"}, status=503)
    return JsonResponse({"saved": True, "downloads_start": request_downloads(playlist_id, before)})


@require_safe
def favicon(request):
    return HttpResponse(FAVICON, content_type="image/svg+xml")


urlpatterns = [
    path("", dashboard, name="dashboard"),
    path("favicon.svg", favicon, name="favicon"),
    path("api/status", status, name="status"),
    path("api/service-logs", service_logs, name="service-logs"),
    path("api/service-logs/download", service_logs_download, name="service-logs-download"),
    path("api/playlists", add_playlist, name="add-playlist"),
    path("api/playlist-order", order_playlists, name="playlist-order"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/delete-cover$",
            queue_playlist_action, {"action": "delete-cover"}, name="delete-playlist-cover"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/cover$", playlist_cover, name="playlist-cover"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/recent-changes$", playlist_changes, name="playlist-changes"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/totals$", playlist_totals, name="playlist-totals"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/version$", playlist_version, name="playlist-version"),
    path("api/settings/audio-automation", audio_automation, name="audio-automation"),
    path("api/settings/orphan-policy", orphan_policy, name="orphan-policy"),
    path("api/settings/spotify-interval", save_spotify_schedule, name="default-spotify-interval"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/spotify-interval$",
            save_spotify_schedule, name="playlist-spotify-interval"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/settings$",
            update_playlist_settings, name="playlist-settings"),
    path("api/check-spotify", queue_playlist_action, name="check-spotify"),
    path("api/refresh-spotify", queue_playlist_action, {"action": "refresh-spotify"}, name="refresh-spotify"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/refresh-spotify$",
            queue_playlist_action, {"action": "refresh-spotify"}, name="refresh-playlist-spotify"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/check-spotify$", queue_playlist_action,
            name="check-playlist-spotify"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/(?P<action>download|upgrade|retry-replacements)$",
            queue_playlist_action, name="queue-playlist-audio"),
    path("api/settings/downloads", download_settings, name="download-settings"),
    path("api/settings/better-copies", better_copy_setting, name="better-copy-setting"),
    path("api/settings/lyrics", lyrics_setting, name="lyrics-setting"),
    path("api/settings/library-check", library_check_setting, name="library-check-setting"),
    path("api/own-music", own_music),
    path("api/own-music/tracks", own_music_tracks),
    path("api/own-music/originals", own_music_originals),
    re_path(r"^api/own-music/(?P<key>[a-f0-9]{32})$", own_music_import),
    path("api/own-music/<str:key>/songs/<int:number>", own_music_match),
    path("api/own-music/<str:key>/songs/<int:number>/audio", own_music_audio),
    path("api/own-music/<str:key>/songs/<int:number>/cover", own_music_cover),
    path("api/own-music/links", own_music_links),
    re_path(r"^api/own-music/links/(?P<link_id>[a-f0-9]{32})/cancel$", own_music_link_cancel),
    path("api/own-music/songs", own_music_songs),
    re_path(r"^api/own-music/songs/(?P<name>[a-f0-9]{32})/(?P<action>cancel|again)$", own_music_song_change),
    path("api/own-music/uploads", own_music_uploads),
    re_path(r"^api/own-music/uploads/(?P<upload_id>[a-f0-9]{32})$", own_music_upload),
    re_path(r"^api/own-music/uploads/(?P<upload_id>[a-f0-9]{32})/(?P<action>finish|cancel)$", own_music_upload_end),
    path("api/own-music/uploads/<str:upload_id>/files/<int:number>", own_music_upload_piece),
    path("api/settings/own-music", own_music_defaults),
    path("api/manager/tracks", manager_tracks, name="manager-tracks"),
    path("api/manager/actions", manager_actions, name="manager-actions"),
    path("api/possible-transcodes", possible_transcodes, name="possible-transcodes"),
    re_path(r"^api/possible-transcodes/(?P<key>[a-f0-9]{64})/spectrum$", possible_transcode_spectrum,
            name="possible-transcode-spectrum"),
    path("api/review-queue", review_queue, name="review-queue"),
    path("api/notices", notices, name="notices"),
    path("api/notices/dismiss", dismiss_notices, name="dismiss-notices"),
    re_path(r"^api/reviews/(?P<key>[a-f0-9]{64})/(?P<copy>candidate|current)/(?P<kind>spectrum|audio)$",
            review_check_file, name="review-check-file"),
    path("api/fallback-reviews", fallback_reviews, name="fallback-reviews"),
    re_path(r"^api/tracks/(?P<track_id>[A-Za-z0-9]{22})/fallback-review$", fallback_review, name="fallback-review"),
    path("api/download-history", download_history, name="download-history"),
    path("api/successful-audio", successful_audio, name="successful-audio"),
    path("api/audio-queue", audio_queue, name="audio-queue"),
    path("api/orphans", orphans, name="orphans"),
    path("api/tracks", tracks, name="track-search"),
    path("api/songs/metadata", song_metadata, name="song-metadata"),
    path("api/songs/cover", song_cover, name="song-cover"),
    path("api/songs/lyrics", song_lyrics, name="song-lyrics"),
    path("api/songs/search", song_searches, name="song-search"),
    path("api/track-file", track_file_details, name="track-file-details"),
    path("api/track-audio", track_audio, name="track-audio"),
    path("api/track-cover", track_cover, name="track-cover"),
    re_path(r"^api/track-artwork/(?P<name>[a-f0-9]{64}\.jpg)$", track_artwork, name="track-artwork"),
    re_path(r"^api/tracks/(?P<track_id>[A-Za-z0-9]{22})/replacement$", replace_track, name="replace-track"),
    re_path(r"^api/tracks/(?P<track_id>[A-Za-z0-9]{22})/replacement/(?P<copy_id>[a-f0-9]{64})/review$",
            download_replacement_review, name="replacement-review"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/tracks$", tracks, name="playlist-tracks"),
    re_path(r"^api/tracks/(?P<track_id>[A-Za-z0-9]{22})/upgrade-review$",
            download_upgrade_review, name="upgrade-review"),
    re_path(r"^api/tracks/(?P<track_id>[A-Za-z0-9]{22})/upgrade-approval$",
            approve_upgrade, name="upgrade-approval"),
    re_path(r"^api/tracks/(?P<track_id>[A-Za-z0-9]{22})/upgrade-rejection$",
            reject_upgrade, name="upgrade-rejection"),
    re_path(r"^api/tracks/(?P<track_id>[A-Za-z0-9]{22})/upgrade-retry/(?P<copy_id>[a-f0-9]{64})$",
            queue_upgrade_retry, name="upgrade-retry"),
    re_path(r"^api/tracks/(?P<track_id>[A-Za-z0-9]{22})/names/(?P<copy_id>[a-f0-9]{64})$", track_names, name="track-names"),
    re_path(r"^api/tracks/(?P<track_id>[A-Za-z0-9]{22})/names$", track_names, name="missing-track-names"),
    path("api/lossy", lossy_tracks, name="lossy-tracks"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/lossy$", lossy_tracks, name="playlist-lossy"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/missing$", missing_tracks, name="missing-tracks"),
    re_path(r"^api/playlists/(?P<playlist_id>[A-Za-z0-9_-]+)/missing/(?P<track_id>[A-Za-z0-9]{22})/fallback$",
            queue_missing_fallback, name="queue-missing-fallback"),
    path("login/", LoginView.as_view(template_name="login.html"), name="login"),
    path("logout/", LogoutView.as_view(), name="logout"),
]
