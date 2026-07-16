"""Generic ffmpeg/ffprobe subprocess wrappers — shared by app/shorts.py
and app/longform.py, neither of which cares about the other's specific
error type. error_cls lets each caller raise its own domain exception
(ShortsAssemblyError, LongformAssemblyError, ...) while sharing the same
subprocess-invocation code, rather than duplicating these three small
functions per module.
"""

import asyncio
from pathlib import Path


class FfmpegError(Exception):
    """Generic ffmpeg/ffprobe subprocess failure — callers typically
    pass their own error_cls instead of catching this directly."""


async def run_ffmpeg(*args: str, cwd: Path, error_cls: type[Exception] = FfmpegError) -> None:
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", *args,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise error_cls(
            f"ffmpeg failed (exit {proc.returncode}): {stderr.decode(errors='replace')[-2000:]}"
        )


async def probe_duration(path: Path, error_cls: type[Exception] = FfmpegError) -> float:
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise error_cls(f"ffprobe failed: {stderr.decode(errors='replace')[-500:]}")
    return float(stdout.decode().strip())


def concat_list(lines: list[str]) -> str:
    return "\n".join(lines)
