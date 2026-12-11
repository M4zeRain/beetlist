"""Rehearse the pinned Mornye CLI with an offline provider result."""

import io
import sys
from contextlib import redirect_stdout
from importlib.metadata import distributions
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


assert find_spec("webview") is None, "pywebview is still importable"
assert find_spec("proxy_tools") is None, "proxy_tools is still importable"
installed = {package.metadata["Name"].lower().replace("-", "_") for package in distributions()}
assert installed.isdisjoint({"pywebview", "proxy_tools"}), "Desktop packages are still installed"

import soundfile
from mornye import launcher
from mornye.core.hooks import run_hooks
from mornye.core.models import DownloadResult
from mornye.extensions import ExtensionManager

from mornye_download import reported_audio, reported_tracks


def main() -> None:
    track_id = "1" * 22
    track_url = f"https://open.spotify.com/track/{track_id}"
    provider = "ext:qobuz-web"
    ExtensionManager(auto_install_downloads=False)
    real_adapter = launcher.LegacyDownloadAdapter.from_options
    hooks = None

    def capture_hooks(options):
        nonlocal hooks
        hooks = options.post_download_hooks
        return real_adapter(options)

    with TemporaryDirectory() as directory:
        staging = Path(directory).resolve()
        destination = staging / "Fixture.flac"

        async def deliver_fixture(_service, request):
            assert request.sources == [track_url], request.sources
            assert hooks, "Mornye did not configure a download report hook"
            soundfile.write(destination, [0.0] * 2205, 44100)
            await run_hooks(
                hooks,
                DownloadResult(success=True, provider=provider, file_path=str(destination), format="flac"),
                SimpleNamespace(id=track_id, title="Fixture", artists="BeetList", album="Fixture", isrc=""),
            )

        command = [
            "mornye", track_url, str(staging), "--service", provider,
            "--quality", "LOSSLESS", "--no-fallback", "--json",
        ]
        stdout = io.StringIO()
        with (
            patch.object(sys, "argv", command),
            patch.object(launcher, "check_for_updates_async", new_callable=AsyncMock),
            patch.object(launcher.LegacyDownloadAdapter, "from_options", side_effect=capture_hooks),
            patch.object(launcher.DownloadService, "download", deliver_fixture),
            redirect_stdout(stdout),
        ):
            launcher.main()

        tracks = reported_tracks(stdout.getvalue(), track_id)
        assert reported_audio(tracks, staging, [provider]) == destination
        assert soundfile.info(destination).format == "FLAC"
        print("Mornye extension manager and JSON download CLI passed without pywebview or proxy_tools.")


if __name__ == "__main__":
    main()
