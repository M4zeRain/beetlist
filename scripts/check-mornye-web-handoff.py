"""Exercise the installed Mornye web app without allowing provider traffic."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import soundfile
from mornye.application.download_service import DownloadService
from mornye.webapp import create_app

TOKEN = 'fixture-token-only'
PROVIDER = 'ext:tidal-web'
SUCCESS_TRACK = f'https://open.spotify.com/track/{"1" * 22}'
FAILED_TRACK = f'https://open.spotify.com/track/{"2" * 22}'


async def wait_for_job(client, job_id):
    for _ in range(100):
        response = await client.get(f'/api/v1/downloads/{job_id}')
        response.raise_for_status()
        report = response.json()
        if report['status'] in {'done', 'failed', 'cancelled'}:
            return report
        await asyncio.sleep(.05)
    raise AssertionError('The fixture job did not finish')


async def submit(client, track, output):
    response = await client.post('/api/v1/downloads', json={
        'url': track, 'quality': 'LOSSLESS', 'services': [PROVIDER], 'output_dir': str(output),
    })
    assert response.status_code == 202, response.status_code
    job = response.json()
    assert job['status'] == 'queued' and job['id'] not in {'direct', 'adapter-job'}
    return await wait_for_job(client, job['id'])


async def main():
    with TemporaryDirectory() as directory:
        staging = Path(directory)
        downloaded, rejected = staging / 'success', staging / 'failure'
        seen = []

        async def fixture_download(_service, request):
            [source] = request.sources
            output = request.config.output.directory
            seen.append((source, output))
            assert request.config.download.services == [PROVIDER]
            assert request.config.download.quality == 'LOSSLESS'
            if source == SUCCESS_TRACK:
                assert output == downloaded
                output.mkdir(exist_ok=True)
                candidate = output / 'fixture.flac'
                soundfile.write(candidate, [0.0] * 2205, 44100)
                result = SimpleNamespace(source=source, provider=PROVIDER, file_path=str(candidate))
                return SimpleNamespace(total=1, succeeded=[result], skipped=[], failed=[])
            assert source == FAILED_TRACK and output == rejected
            failure = SimpleNamespace(source=source, provider=PROVIDER, reason='Fixture provider failed', attempts=1)
            return SimpleNamespace(total=1, succeeded=[], skipped=[], failed=[failure])

        with patch.object(DownloadService, 'download', fixture_download):
            app = create_app(token=TOKEN)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url='http://fixture') as client:
                assert (await client.get('/api/v1/info')).status_code == 401
                assert (await client.post('/api/v1/downloads', json={'url': SUCCESS_TRACK})).status_code == 401
                assert not seen
                response = await client.get('/api/v1/info', params={'token': TOKEN})
                assert response.status_code == 200 and response.json()['authenticated'] is True
                successful = await submit(client, SUCCESS_TRACK, downloaded)
                failed = await submit(client, FAILED_TRACK, rejected)

            assert successful['status'] == 'done' and failed['status'] == 'failed', (successful, failed)
            assert seen == [(SUCCESS_TRACK, downloaded), (FAILED_TRACK, rejected)]
            [candidate] = downloaded.rglob('*.flac')
            assert soundfile.info(candidate).format == 'FLAC' and not rejected.exists()
            [successful_item] = successful['payload']['items_detail']
            [failed_item] = failed['payload']['items_detail']
            assert successful_item['provider'] == failed_item['provider'] == PROVIDER
            assert failed_item['error'] == 'Fixture provider failed'
            print('Authenticated REST jobs isolated the FLAC in the requested staging directory.')
            print('The job payload reported the final provider and failure; it had no per-provider attempt list.')
            print(f'Nested result carries a server file path in this build: {successful_item.get("result") == str(candidate)}')

            fresh_app = create_app(token=TOKEN)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fresh_app), base_url='http://fixture') as client:
                response = await client.get(f'/api/v1/downloads/{successful["id"]}', params={'token': TOKEN})
                assert response.status_code == 200 and response.json()['status'] == 'done'
            print('A fresh app instance found the completed job in the same fixture database.')


if __name__ == '__main__':
    asyncio.run(main())
