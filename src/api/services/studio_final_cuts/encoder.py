"""The only module that builds ffmpeg arguments for the final cut.

The argument builders are pure and take paths the caller generated itself; the concat list names
only segments this module names (``seg00042.mp4``). No title, prompt or other user text can reach a
command line or the list file.

A cut is one **segment per shot** (the take's own audio dropped, its picture scaled into the cut's
frame, its last frame held when it is short, exactly ``frames`` frames long) followed by a
**stream-copy concat** that adds the song. The copy is only safe because every segment is encoded
with identical parameters: never vary them per shot.
"""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, Final, Protocol

from src.api.services.media_tools import run_media_command
from src.studio.final_cut import FINAL_CUT_AUDIO_BPS, FINAL_CUT_FPS

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

__all__ = [
    "FfmpegFinalCutEncoder",
    "FinalCutEncoder",
    "concat_args",
    "concat_list",
    "probe_args",
    "segment_args",
    "segment_name",
]

_FFMPEG: Final = shutil.which("ffmpeg") or "/usr/bin/ffmpeg"
_FFPROBE: Final = shutil.which("ffprobe") or "/usr/bin/ffprobe"

_TPAD_SECONDS: Final = 30
"""Enough to hold the last frame for any shot (a shot is at most 30 s); ``-frames:v`` cuts."""
_PRESET: Final = "veryfast"
_CRF: Final = 20
_GOP_FRAMES: Final = 2 * FINAL_CUT_FPS
_TIMESCALE: Final = 1000 * FINAL_CUT_FPS


def segment_name(index: int) -> str:
    """The file name of the segment at ``index`` of the plan."""
    return f"seg{index:05d}.mp4"


def concat_list(names: Sequence[str]) -> str:
    """The concat demuxer's list of segments (generated names only)."""
    return "".join(f"file '{name}'\n" for name in names)


def segment_args(
    src: Path,
    dst: Path,
    *,
    frames: int,
    width: int,
    height: int,
    maxrate: int,
    threads: int,
) -> list[str]:
    """Encode one shot of exactly ``frames`` frames at ``width`` x ``height``, without audio."""
    filters = ",".join(
        (
            f"tpad=stop_mode=clone:stop_duration={_TPAD_SECONDS}",
            f"fps={FINAL_CUT_FPS}",
            f"scale={width}:{height}:force_original_aspect_ratio=decrease",
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black",
            "setsar=1",
            "format=yuv420p",
        )
    )
    return [
        _FFMPEG,
        "-y",
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "error",
        "-i",
        str(src),
        "-an",
        "-sn",
        "-dn",
        "-vf",
        filters,
        "-frames:v",
        str(frames),
        "-c:v",
        "libx264",
        "-preset",
        _PRESET,
        "-crf",
        str(_CRF),
        "-maxrate",
        str(maxrate),
        "-bufsize",
        str(2 * maxrate),
        "-g",
        str(_GOP_FRAMES),
        "-threads",
        str(threads),
        "-video_track_timescale",
        str(_TIMESCALE),
        "-r",
        str(FINAL_CUT_FPS),
        str(dst),
    ]


def concat_args(
    list_file: Path, audio: Path, dst: Path, *, duration_ms: int, threads: int
) -> list[str]:
    """Join the segments without re-encoding, lay the song under them and cut at its length."""
    return [
        _FFMPEG,
        "-y",
        "-hide_banner",
        "-nostats",
        "-loglevel",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_file),
        "-i",
        str(audio),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-b:a",
        str(FINAL_CUT_AUDIO_BPS),
        "-t",
        f"{duration_ms / 1000:.3f}",
        "-threads",
        str(threads),
        str(dst),
    ]


def probe_args(src: Path) -> list[str]:
    """Ask for the length of a clip's picture (to report how many frames were held)."""
    return [
        _FFPROBE,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=duration",
        "-of",
        "csv=p=0",
        str(src),
    ]


class FinalCutEncoder(Protocol):
    """What the assembler needs from the encoder."""

    async def probe_duration_ms(self, src: Path, *, timeout_seconds: float) -> int | None:
        """The picture's length, or ``None`` when the file does not say."""
        ...

    async def segment(
        self,
        src: Path,
        dst: Path,
        *,
        frames: int,
        width: int,
        height: int,
        maxrate: int,
        timeout_seconds: float,
    ) -> None:
        """Encode one segment (:func:`segment_args`)."""
        ...

    async def concat(
        self,
        list_file: Path,
        audio: Path,
        dst: Path,
        *,
        duration_ms: int,
        timeout_seconds: float,
    ) -> None:
        """Join the segments and add the song (:func:`concat_args`)."""
        ...


class FfmpegFinalCutEncoder:
    """Runs the builders above; raises ``MediaToolError`` (a timeout is its own subclass)."""

    def __init__(self, *, threads: int) -> None:
        self._threads = threads

    async def probe_duration_ms(self, src: Path, *, timeout_seconds: float) -> int | None:
        result = await run_media_command(probe_args(src), timeout_seconds=timeout_seconds)
        try:
            seconds = float(result.stdout.decode("ascii", errors="replace").strip())
        except ValueError:
            return None
        return round(seconds * 1000) if seconds > 0 else None

    async def segment(
        self,
        src: Path,
        dst: Path,
        *,
        frames: int,
        width: int,
        height: int,
        maxrate: int,
        timeout_seconds: float,
    ) -> None:
        await run_media_command(
            segment_args(
                src,
                dst,
                frames=frames,
                width=width,
                height=height,
                maxrate=maxrate,
                threads=self._threads,
            ),
            timeout_seconds=timeout_seconds,
        )

    async def concat(
        self,
        list_file: Path,
        audio: Path,
        dst: Path,
        *,
        duration_ms: int,
        timeout_seconds: float,
    ) -> None:
        await run_media_command(
            concat_args(list_file, audio, dst, duration_ms=duration_ms, threads=self._threads),
            timeout_seconds=timeout_seconds,
        )
