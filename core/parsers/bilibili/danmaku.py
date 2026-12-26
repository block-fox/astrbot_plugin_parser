"""Burn Bilibili timeline comments into a separate, QQ-compatible MP4."""

import asyncio
import json
from contextlib import suppress
from math import ceil, isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import east_asian_width
from weakref import WeakValueDictionary

from bilibili_api.video import Video

from ...downloaders.progress import current_download
from ...exception import DownloadException, SizeLimitException


def _timestamp(seconds: float) -> str:
    minutes, fraction = divmod(round(seconds * 100), 6000)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02}:{fraction // 100:02}.{fraction % 100:02}"


class _Timeline:
    """Place fixed comments and constant-speed scrolling comments on free rows."""

    def __init__(self, width: int, height: int):
        scale = 720 / min(width, height)
        self.width = round(width * scale)
        self.height = round(height * scale)
        self.rows = [(0.0, 0.0, 0)] * (self.height // 48)
        self.header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {self.width}
PlayResY: {self.height}
ScaledBorderAndShadow: yes
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Noto Sans CJK SC,36,&H08FFFFFF,&H08FFFFFF,&H30000000,&H80000000,0,0,0,0,100,100,0,0,1,2,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

    def line(self, item, duration: float) -> str:
        start = item.dm_time
        if not 0 <= start < duration or item.mode not in (1, 2, 3, 4, 5, 6):
            return ""
        # A comment must never introduce an ASS override, newline or extra event.
        text = " ".join(item.text.replace("\x00", "").split())
        text = text.replace("\\", "＼").replace("{", "｛").replace("}", "｝")
        if not text:
            return ""
        size = min(40, max(25, round(item.font_size * 1.44)))
        length = ceil(sum(1 if east_asian_width(c) in "WFA" else 0.68 for c in text) * size) + 12
        direction = {4: 0, 5: 0, 6: 1}.get(item.mode, -1)
        rows = range(len(self.rows))
        if item.mode == 4:
            rows = rows[::-1]
        for row in rows:
            clear, end, previous = self.rows[row]
            if start >= end or (direction and direction == previous and start >= clear):
                break
        else:
            return ""
        y = 4 + row * 48
        if direction:
            speed = self.width / 6
            end = start + (self.width + length) / speed
            clear = start + (length + 20) / speed
            x1, x2 = (self.width, -length) if direction < 0 else (-length, self.width)
            position = rf"\move({x1},{y},{x2},{y})"
        else:
            end = clear = start + 4
            size = min(size, max(14, int(size * self.width / length)))
            # Both fixed modes anchor to the top centre of their allocated row.
            position = rf"\an8\pos({self.width // 2},{y})"
        self.rows[row] = (clear, end, direction)
        try:
            rgb = int(item.color, 16) & 0xFFFFFF
        except (TypeError, ValueError):
            rgb = 0xFFFFFF
        bgr = rgb.to_bytes(3, "little").hex()
        outline = "FFFFFF" if max(rgb.to_bytes(3, "little")) < 90 else "000000"
        tags = rf"{position}\fs{size}\1c&H{bgr}&\3c&H{outline}&"
        return (
            f"Dialogue: 0,{_timestamp(start)},{_timestamp(end)},Default,,0,0,0,,{{{tags}}}{text}\n"
        )


async def _run(*args: str, cwd: Path, timeout: float) -> bytes:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        raise DownloadException("弹幕压制需要 FFmpeg 和 ffprobe。") from exc
    try:
        async with asyncio.timeout(timeout):
            progress = current_download.get()
            if progress and args[0] == "ffmpeg" and proc.stdout is not None:
                async for line in proc.stdout:
                    key, _, value = line.strip().partition(b"=")
                    # Both fields are microseconds, including FFmpeg 4's out_time_ms.
                    if key in (b"out_time_us", b"out_time_ms") and value.isdigit():
                        progress.encoded_seconds = int(value) / 1_000_000
            output, _ = await proc.communicate()
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
            await proc.communicate()
    if proc.returncode:
        raise DownloadException("压制弹幕失败，请检查 FFmpeg 的 libass 和 H.264 支持。")
    return output


class DanmakuRenderer:
    def __init__(self, concurrency: int = 1):
        self._slot = asyncio.Semaphore(max(1, concurrency))
        self._output_locks: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()

    async def _write_timeline(self, video: Video, cid: int, folder: Path, source: Path) -> float:
        info = json.loads(
            await _run(
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height:format=duration",
                "-of",
                "json",
                str(source),
                cwd=folder,
                timeout=20,
            )
        )
        stream = info["streams"][0]
        timeline = _Timeline(stream["width"], stream["height"])
        duration = float(info["format"]["duration"])
        if not isfinite(duration) or duration <= 0:
            raise DownloadException("无法读取视频时长。")
        found = False
        with (folder / "timeline.ass").open("w", encoding="utf-8") as script:
            script.write(timeline.header)
            count = ceil(duration / 360)
            for index in range(count):
                if progress := current_download.get():
                    await progress.wait()
                    progress.stage = f"获取弹幕 {index + 1}/{count}"
                try:
                    async with asyncio.timeout(15):
                        items = await video.get_danmakus(cid=cid, from_seg=index, to_seg=index)
                except Exception as exc:
                    raise DownloadException(
                        "暂时无法获取弹幕，可能已关闭弹幕，请稍后重试。"
                    ) from exc
                for item in sorted(items, key=lambda dm: dm.dm_time):
                    if line := timeline.line(item, duration):
                        script.write(line)
                        found = True
        if not found:
            raise DownloadException("这个视频暂无可显示的弹幕。")
        return duration

    async def render(self, video: Video, cid: int, source: Path, max_size: int) -> Path:
        if not cid:
            raise DownloadException("无法获取本集或分 P 的弹幕编号。")
        source = source.resolve()
        target = source.with_name(f"{source.stem}-{cid}-danmaku.mp4")
        progress = current_download.get()
        if progress:
            progress.begin_variant("等待压制弹幕")
        lock = self._output_locks.setdefault(target, asyncio.Lock())
        async with lock, self._slot:
            if target.is_file() and 0 < target.stat().st_size <= max_size:
                if progress:
                    progress.stage = "弹幕版已就绪，正在准备发送"
                return target
            if source.stat().st_size > max_size:
                raise SizeLimitException
            with TemporaryDirectory(dir=source.parent) as temp:
                folder = Path(temp)
                duration = await self._write_timeline(video, cid, folder, source)
                if progress:
                    await progress.wait()
                    progress.stage = "正在压制弹幕"
                    progress.encoding_duration = duration
                # Keep the subtitle filter path independent of the source filename and OS.
                output = folder / "output.mp4"
                bitrate = min(60000, max(128, int(max_size * 8 * 0.94 / duration / 1000) - 128))
                await _run(
                    "ffmpeg",
                    "-nostdin",
                    "-nostats",
                    "-progress",
                    "pipe:1",
                    "-v",
                    "error",
                    "-threads",
                    "2",
                    "-i",
                    str(source),
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a:0?",
                    "-vf",
                    "ass=timeline.ass",
                    "-c:v",
                    "libx264",
                    "-threads",
                    "2",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "20",
                    "-maxrate",
                    f"{bitrate}k",
                    "-bufsize",
                    f"{bitrate * 2}k",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "128k",
                    "-movflags",
                    "+faststart",
                    "-fs",
                    str(max_size + 1),
                    output.name,
                    cwd=folder,
                    timeout=max(120, duration * 4),
                )
                if output.stat().st_size > max_size:
                    raise SizeLimitException
                output.replace(target)
                if progress:
                    progress.encoding_duration = 0
                    progress.stage = "弹幕压制完成，正在准备发送"
        return target
