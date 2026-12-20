"""Interrupt a verified Mornye REST fixture job and observe actual restart behavior."""

import argparse
import asyncio
import os
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import soundfile
import uvicorn
from mornye.application.download_service import DownloadService
from mornye.webapp import create_app

TOKEN = 'isolated-restart-fixture'
TRACK = f'https://open.spotify.com/track/{"3" * 22}'
PROVIDER = 'ext:tidal-web'


def serve(root: Path, port: int, mode: str) -> None:
    async def fixture(_service, request):
        assert request.sources == [TRACK]
        assert request.config.download.services == [PROVIDER]
        assert request.config.output.directory == root / 'staging'
        with (root / 'provider-starts').open('a') as starts:
            starts.write(mode + '\n')
        if mode == 'interrupt':
            await asyncio.Event().wait()
        audio = root / 'staging' / 'fixture.flac'
        soundfile.write(audio, [0.0] * 2205, 44100)
        result = SimpleNamespace(source=TRACK, provider=PROVIDER, file_path=str(audio))
        return SimpleNamespace(total=1, succeeded=[result], skipped=[], failed=[])

    with patch.object(DownloadService, 'download', fixture):
        uvicorn.run(create_app(token=TOKEN), host='127.0.0.1', port=port, access_log=False)


def poll(check, *, timeout=4):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = check()
        if result is not None:
            return result
        time.sleep(.1)
    return None


@contextmanager
def running_server(root, mode):
    with socket.socket() as reserve:
        reserve.bind(('127.0.0.1', 0))
        port = reserve.getsockname()[1]
    env = {**os.environ, 'MORNYE_DATA_DIR': str(root / 'mornye'), 'MORNYE_DB_PATH': str(root / 'mornye.db'),
           'MORNYE_DOWNLOAD_DIR': str(root / 'staging'), 'MORNYE_REGISTRIES': ''}
    with (root / f'{mode}.log').open('w+') as log:
        process = subprocess.Popen([sys.executable, __file__, '--serve', str(root), str(port), mode],
                                   env=env, stdout=log, stderr=subprocess.STDOUT)
        with httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=2, trust_env=False) as client:
            try:
                def ready():
                    if process.poll() is not None:
                        raise AssertionError('The fixture web process stopped during startup')
                    try:
                        return True if client.get('/healthz').status_code == 200 else None
                    except httpx.TransportError:
                        return None

                assert poll(ready, timeout=30), 'The fixture web process did not become ready'
                client.get('/api/v1/info', params={'token': TOKEN}).raise_for_status()
                yield client, process
            except Exception:
                log.seek(0)
                print(log.read()[-2500:], file=sys.stderr)
                raise
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)


def run():
    with TemporaryDirectory() as directory:
        root = Path(directory)
        staging = root / 'staging'
        staging.mkdir()
        starts = root / 'provider-starts'
        with running_server(root, 'interrupt') as (client, process):
            queued = client.post('/api/v1/downloads', json={
                'url': TRACK, 'quality': 'LOSSLESS', 'services': [PROVIDER], 'output_dir': str(staging),
            })
            assert queued.status_code == 202, queued.status_code
            url = f'/api/v1/downloads/{queued.json()["id"]}'
            assert poll(lambda: True if starts.exists() else None), 'The synthetic attempt never started'
            assert client.get(url).json()['status'] == 'running'
            assert not list(staging.iterdir())
            process.kill()
            process.wait(timeout=5)

        with running_server(root, 'recover') as (client, _process):
            def status():
                response = client.get(url)
                response.raise_for_status()
                return response.json()['status']

            def finished():
                return current if (current := status()) in {'done', 'failed', 'cancelled'} else None

            initial = status()
            terminal = poll(finished)
            print(f'Interrupted REST job after process restart: initially {initial}, after observation {terminal or status()}.')
            if terminal != 'done':
                response = client.post(f'{url}/retry')
                terminal = poll(finished)
                print(f'Explicit retry returned HTTP {response.status_code}; the original job ended the observation as {terminal or status()}.')
            launches = starts.read_text().splitlines()
            files = list(staging.glob('*.flac'))
            assert launches in (['interrupt'], ['interrupt', 'recover']), launches
            assert len(files) == (terminal == 'done'), (terminal, files)
            if files:
                assert soundfile.info(files[0]).format == 'FLAC'
            print(f'Provider fixture invocations: {len(launches)}. Output FLAC files: {len(files)}.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--serve', nargs=3, metavar=('DIRECTORY', 'PORT', 'MODE'))
    args = parser.parse_args()
    if args.serve:
        directory, port, mode = args.serve
        serve(Path(directory), int(port), mode)
    else:
        run()
