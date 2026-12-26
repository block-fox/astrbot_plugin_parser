"""Package local media for playback."""

import asyncio
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from astrbot.api import logger


async def merge_av(*, v_path: Path, a_path: Path, output_path: Path) -> None:
    """Merge local video and audio streams with FFmpeg.

    Args:
        v_path: Local file containing the video stream.
        a_path: Local file containing the audio stream.
        output_path: Destination for the merged file.

    Raises:
        RuntimeError: FFmpeg is unavailable or fails to merge the streams.
    """
    partial_path = output_path.with_name(f".{uuid4().hex}.part{output_path.suffix}")
    logger.info(f"Merging {v_path.name} and {a_path.name} to {output_path.name}")

    try:
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg",
                "-y",
                "-i",
                str(v_path),
                "-i",
                str(a_path),
                "-c",
                "copy",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                str(partial_path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("ffmpeg 未安装或无法找到可执行文件") from exc
        try:
            _, stderr = await process.communicate()
        except asyncio.CancelledError:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.communicate()
            raise
        if process.returncode != 0:
            raise RuntimeError(
                f"ffmpeg 执行失败: {stderr.decode(errors='replace').strip()}"
            )
        partial_path.replace(output_path)
    finally:
        partial_path.unlink(missing_ok=True)

    size_mb = output_path.stat().st_size / 1024 / 1024
    logger.info(f"Merged {output_path.name}, size: {size_mb:.2f} MB")


async def write_mp4_with_aac_lc(
    source: Path, output: Path, *, stream_maps: tuple[str, ...] = ()
) -> None:
    """Write an MP4 with the original video encoding and AAC-LC audio.

    Args:
        source: Local media file to convert.
        output: Destination MP4 path.
        stream_maps: Explicit FFmpeg stream selectors, or empty for automatic selection.

    Raises:
        OSError: FFmpeg could not be started.
        RuntimeError: FFmpeg could not write the MP4.
    """
    map_args = [arg for stream in stream_maps for arg in ("-map", stream)]
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-i",
        str(source),
        *map_args,
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-profile:a",
        "aac_low",
        "-movflags",
        "+faststart",
        str(output),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await process.communicate()
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
        raise
    if process.returncode != 0 or not output.is_file():
        details = stderr[:500].decode(errors="replace").strip()
        raise RuntimeError(f"FFmpeg could not write {output.name}: {details}")


async def transcode_video_audio_to_lc(path: Path) -> Path:
    """Convert a video's audio to AAC-LC for playback on QQ and similar platforms.

    Args:
        path: Local video file to probe and, if needed, transcode.

    Returns:
        The transcoded file path, or the original path when conversion is skipped
        or fails.
    """
    try:
        probe = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=profile",
            "-of",
            "default=nw=1:nk=1",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await probe.communicate()
        profile = (out or b"").decode(errors="ignore").strip()
    except Exception as e:
        logger.warning(f"Skipping audio conversion because ffprobe failed: {e}")
        return path

    if not profile or profile.lower() in ("lc", "aac_lc", "aac lc"):
        return path

    out_path = path.with_name(f"{path.stem}_lc.mp4")
    # Another request can reuse the converted file as soon as it appears.
    partial_path = path.with_name(f".{uuid4().hex}.part.mp4")
    try:
        await write_mp4_with_aac_lc(path, partial_path)
        partial_path.replace(out_path)
    except Exception as exc:
        logger.warning(
            f"Audio conversion failed for profile {profile}, using the original file: {exc}"
        )
        return path
    finally:
        partial_path.unlink(missing_ok=True)

    logger.info(
        f"Converted audio from {profile} to AAC-LC: {out_path.name} "
        f"({out_path.stat().st_size} bytes)"
    )
    try:
        await asyncio.to_thread(path.unlink, missing_ok=True)
    except OSError as exc:
        logger.warning(f"Failed to remove {path}: {exc}")
    return out_path
