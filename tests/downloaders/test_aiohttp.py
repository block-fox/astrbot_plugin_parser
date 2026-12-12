"""Exercise HTTP downloads against a local server."""

import asyncio
import ssl

import pytest
from aiohttp import ClientConnectorCertificateError, web
from aiohttp.client_reqrep import ConnectionKey

from data.plugins.astrbot_plugin_parser.core.downloaders import (
    AiohttpDownloader,
    CurlCffiDownloader,
)
from data.plugins.astrbot_plugin_parser.core.exception import DownloadException
from data.plugins.astrbot_plugin_parser.core.downloaders.progress import (
    DownloadProgress,
    current_download,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(("parallel", "supports_range"), [(True, True), (False, True), (False, False)])
async def test_pause_closes_transfers_and_resume_preserves_the_media(
    make_parser_config, parallel, supports_range
):
    payload = bytes(range(251)) * 36_000
    requests = []
    active = 0

    async def respond(request):
        nonlocal active
        byte_range = request.headers.get("Range")
        requests.append(byte_range)
        start, end = 0, len(payload) - 1
        headers = {}
        if byte_range and supports_range:
            first, last = byte_range.removeprefix("bytes=").split("-")
            start, end = int(first), int(last) if last else end
            headers["Content-Range"] = f"bytes {start}-{end}/{len(payload)}"
        response = web.StreamResponse(status=206 if headers else 200, headers=headers)
        response.content_length = end - start + 1
        await response.prepare(request)
        active += 1
        try:
            for offset in range(start, end + 1, 64 * 1024):
                await response.write(payload[offset:min(offset + 64 * 1024, end + 1)])
                await asyncio.sleep(.005)
        except ConnectionError:
            pass
        finally:
            active -= 1
        return response

    async def wait_until(predicate):
        async with asyncio.timeout(5):
            while not predicate():
                await asyncio.sleep(.005)

    app = web.Application()
    app.router.add_get("/video", respond)
    runner = web.AppRunner(app)
    await runner.setup()
    downloader = AiohttpDownloader(make_parser_config("bilibili"))
    progress = DownloadProgress("Episode")
    context = current_download.set(progress)
    task = None
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        media = downloader.download(
            f"http://127.0.0.1:{port}/video", file_name="video.mp4", parallel=parallel,
        )
        task = asyncio.create_task(media.get_path())
        await wait_until(lambda: task.done() or (
            (track := progress.tracks.get("video.mp4")) and track.received >= 512 * 1024
        ))
        if task.done():
            await task
            pytest.fail("The download completed before it could be paused")
        original_requests = requests.copy()
        await progress.pause()
        await wait_until(lambda: active == 0)
        received = progress.tracks["video.mp4"].received
        await asyncio.sleep(.025)
        assert progress.paused and not task.done()
        assert progress.tracks["video.mp4"].received == received
        assert requests == original_requests
        progress.resume()
        path = await asyncio.wait_for(task, 8)
        assert path.read_bytes() == payload
        assert progress.tracks["video.mp4"].received == len(payload)
        resumed_requests = requests[len(original_requests):]
        assert resumed_requests and any(value not in original_requests for value in resumed_requests)
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        current_download.reset(context)
        await downloader.close()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_range", [False, True])
async def test_parallel_download_reassembles_ranges_or_falls_back(
    make_parser_config, invalid_range
):
    payload = bytes(range(251)) * 35_000
    requested = []

    async def respond(request):
        header = request.headers.get("Range")
        requested.append(header)
        if header is None:
            return web.Response(body=payload)
        start, end = map(int, header.removeprefix("bytes=").split("-"))
        if invalid_range and start > 0:
            return web.Response(status=206, body=b"wrong range")
        return web.Response(
            status=206,
            body=payload[start : end + 1],
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
        )

    app = web.Application()
    app.router.add_get("/video", respond)
    runner = web.AppRunner(app)
    await runner.setup()
    downloader = AiohttpDownloader(make_parser_config("bilibili"))
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        path = await downloader.download(
            f"http://127.0.0.1:{port}/video", file_name="video.mp4", parallel=True
        )
        assert path.read_bytes() == payload
        assert requested[0] == "bytes=0-0"
        if invalid_range:
            assert requested[-1] is None
        else:
            assert len(requested) == 5 and None not in requested
    finally:
        await downloader.close()
        await runner.cleanup()


@pytest.mark.asyncio
async def test_stream_rotates_nodes_and_only_caches_complete_response(
    tmp_path, monkeypatch, make_parser_config
):
    requested = []

    async def respond(request):
        candidate = request.match_info["candidate"]
        requested.append(candidate)
        if candidate == "busy":
            return web.Response(status=429)
        if candidate == "partial":
            response = web.StreamResponse(headers={"Content-Length": "1024"})
            await response.prepare(request)
            await response.write(b"partial")
            request.transport.close()
            return response
        if candidate == "empty":
            return web.Response(body=b"")
        return web.Response(body=b"complete")

    app = web.Application()
    app.router.add_get("/{candidate}", respond)
    runner = web.AppRunner(app)
    await runner.setup()
    config = make_parser_config("bilibili")
    config.network.download_timeout = 3
    config.network.download_retry_times = 0
    downloader = AiohttpDownloader(config)
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        base = f"http://127.0.0.1:{port}"
        expired = "https://expired.bilivideo.com/video.m4s"
        get = downloader.client.get

        def request(url, **kwargs):
            assert kwargs.get("ssl", True) is True
            if url == expired:
                requested.append("expired")
                connection = ConnectionKey(
                    host="expired.bilivideo.com",
                    port=443,
                    is_ssl=True,
                    ssl=True,
                    proxy=None,
                    proxy_auth=None,
                    proxy_headers_hash=None,
                )
                error = ssl.SSLCertVerificationError(1, "certificate has expired")
                raise ClientConnectorCertificateError(connection, error)
            return get(url, **kwargs)

        monkeypatch.setattr(downloader.client, "get", request)
        path = await downloader.download(
            expired,
            file_name="video.mp4",
            backup_urls=tuple(
                f"{base}/{node}" for node in ("busy", "partial", "empty", "good")
            ),
        )

        assert requested == ["expired", "busy", "partial", "empty", "good"]
        assert path.read_bytes() == b"complete"
        assert list(tmp_path.iterdir()) == [path]

        with pytest.raises(DownloadException):
            await downloader.download(
                f"{base}/partial", file_name="failed.mp4", backup_urls=(f"{base}/busy",)
            )
        assert list(tmp_path.iterdir()) == [path]

        requested.clear()
        await downloader.download(
            f"{base}/good", file_name="healthy.mp4", backup_urls=(f"{base}/busy",)
        )
        assert requested == ["good"]
    finally:
        await downloader.close()
        await runner.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("downloader_type", [AiohttpDownloader, CurlCffiDownloader])
@pytest.mark.parametrize(
    ("resource", "body", "content_type", "default_suffix", "expected_suffix"),
    [
        pytest.param(
            "cover.image",
            b"\x89PNG\r\n\x1a\nimage data",
            "image/jpeg",
            ".jpg",
            ".png",
            id="image",
        ),
        pytest.param(
            "sound",
            b"RIFF\x20\x00\x00\x00WAVE",
            "audio/mpeg",
            ".mp3",
            ".wav",
            id="audio",
        ),
        pytest.param(
            "clip",
            b"\x00\x00\x00\x18ftypisom",
            "video/mp4",
            ".m4a",
            ".mp4",
            id="video-mime",
        ),
        pytest.param(
            "record.bin",
            b"\x00\x00\x00\x18ftypisom",
            "audio/mp4",
            ".mp4",
            ".m4a",
            id="audio-mime",
        ),
        pytest.param(
            "report", b"%PDF-1.7", "application/octet-stream", "", ".pdf", id="pdf"
        ),
        pytest.param(
            "archive", b"PK\x03\x04", "application/zip", "", ".zip", id="archive"
        ),
        pytest.param(
            "signed.mp4", b"opaque data", "image/png", ".jpg", ".mp4", id="url"
        ),
        pytest.param(
            "unknown.blob",
            b"opaque data",
            "application/octet-stream",
            ".dat",
            ".dat",
            id="default",
        ),
        pytest.param(
            "unknown.blob",
            b"opaque data",
            "application/octet-stream",
            "",
            "",
            id="no-suffix",
        ),
    ],
)
async def test_suffix_resolution_and_cache_reuse(
    tmp_path,
    make_parser_config,
    downloader_type,
    resource,
    body,
    content_type,
    default_suffix,
    expected_suffix,
):
    requests = 0

    async def respond(_request):
        nonlocal requests
        requests += 1
        return web.Response(body=body, content_type=content_type)

    app = web.Application()
    app.router.add_get(f"/{resource}", respond)
    runner = web.AppRunner(app)
    await runner.setup()
    config = make_parser_config("fanqie")
    downloader = downloader_type(config)
    other_downloader = AiohttpDownloader(config)
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        url = f"http://127.0.0.1:{port}/{resource}"
        first = downloader.download(url, default_suffix=default_suffix)
        second = other_downloader.download(url, default_suffix=default_suffix)
        assert first.url == second.url == url
        assert first.path is second.path is None
        assert requests == 0
        assert not list(tmp_path.iterdir())

        first_path, second_path = await asyncio.gather(
            first.get_path(), second.get_path()
        )
        assert first_path == second_path
        assert first_path.suffix == expected_suffix
        assert first_path.read_bytes() == body
        assert list(tmp_path.iterdir()) == [first_path]
        assert requests == 1

        raw_path = await downloader.download(url, file_name="explicit.bin")
        assert raw_path.name == "explicit.bin"
        assert raw_path.read_bytes() == body
    finally:
        await downloader.close()
        await other_downloader.close()
        await runner.cleanup()
