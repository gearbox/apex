"""The only ffmpeg arguments of the final cut, as lists (S4c)."""

from __future__ import annotations

import inspect
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.api.services.media_tools import ProcessResult
from src.api.services.studio_final_cuts import encoder as module
from src.api.services.studio_final_cuts.encoder import (
    FfmpegFinalCutEncoder,
    concat_args,
    concat_list,
    probe_args,
    segment_args,
    segment_name,
)

pytestmark = pytest.mark.unit

_SEGMENT_FILTERS = (
    "tpad=stop_mode=clone:stop_duration=30,fps=30,"
    "scale=1280:720:force_original_aspect_ratio=decrease,"
    "pad=1280:720:(ow-iw)/2:(oh-ih)/2:black,setsar=1,format=yuv420p"
)


def test_encoder_arguments_are_service_constants() -> None:
    """Every argument is a constant, a number the service computed or a path it created: the
    builders take nothing else, so no title or prompt can reach a command line."""
    segment = segment_args(
        Path("work/take00000"),
        Path("work/seg00000.mp4"),
        frames=120,
        width=1280,
        height=720,
        maxrate=3_000_000,
        threads=2,
    )
    concat = concat_args(
        Path("work/segments.txt"),
        Path("work/song"),
        Path("work/cut.mp4"),
        duration_ms=60_016,
        threads=2,
    )

    assert Path(segment[0]).name == Path(concat[0]).name == "ffmpeg"
    assert segment[1:] == [
        *("-y", "-hide_banner", "-nostats", "-loglevel", "error"),
        *("-i", "work/take00000", "-an", "-sn", "-dn"),
        *("-vf", _SEGMENT_FILTERS, "-frames:v", "120"),
        *("-c:v", "libx264", "-preset", "veryfast", "-crf", "20"),
        *("-maxrate", "3000000", "-bufsize", "6000000", "-g", "60", "-threads", "2"),
        *("-video_track_timescale", "30000", "-r", "30", "work/seg00000.mp4"),
    ]
    assert concat[1:] == [
        *("-y", "-hide_banner", "-nostats", "-loglevel", "error"),
        *("-f", "concat", "-safe", "0", "-i", "work/segments.txt", "-i", "work/song"),
        *("-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192000"),
        *("-t", "60.016", "-threads", "2", "work/cut.mp4"),
    ]
    assert "-ss" not in segment  # a segment is cut by its frame count, never by time
    assert "-shortest" not in concat  # the song's length decides, not the shortest stream
    for builder in (segment_args, concat_args, probe_args, concat_list, segment_name):
        taken = {
            str(parameter.annotation)
            for parameter in inspect.signature(builder).parameters.values()
        }
        assert taken <= {"Path", "int", "Sequence[str]"}, builder.__name__


def test_the_list_file_names_only_generated_segments() -> None:
    names = [segment_name(index) for index in (0, 1, 299)]

    assert names == ["seg00000.mp4", "seg00001.mp4", "seg00299.mp4"]
    assert concat_list(names) == ("file 'seg00000.mp4'\nfile 'seg00001.mp4'\nfile 'seg00299.mp4'\n")


@pytest.mark.parametrize(
    ("output", "length"),
    [(b"20.000000\n", 20_000), (b"4.5", 4_500), (b"N/A\n", None), (b"", None), (b"0\n", None)],
)
async def test_the_probe_reports_a_length_or_nothing(
    monkeypatch: pytest.MonkeyPatch, output: bytes, length: int | None
) -> None:
    run = AsyncMock(return_value=ProcessResult(stdout=output, stderr=b""))
    monkeypatch.setattr(module, "run_media_command", run)

    probed = await FfmpegFinalCutEncoder(threads=2).probe_duration_ms(
        Path("work/take00000"), timeout_seconds=7.0
    )

    assert probed == length
    run.assert_awaited_once_with(probe_args(Path("work/take00000")), timeout_seconds=7.0)


async def test_each_step_runs_its_builder_with_the_time_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = AsyncMock()
    monkeypatch.setattr(module, "run_media_command", run)
    encoder = FfmpegFinalCutEncoder(threads=3)
    source, target, listing, song = (Path(name) for name in ("a", "b", "c", "d"))

    await encoder.segment(
        source, target, frames=15, width=480, height=480, maxrate=10, timeout_seconds=9.0
    )
    await encoder.concat(listing, song, target, duration_ms=500, timeout_seconds=4.0)

    assert [call.args[0] for call in run.await_args_list] == [
        segment_args(source, target, frames=15, width=480, height=480, maxrate=10, threads=3),
        concat_args(listing, song, target, duration_ms=500, threads=3),
    ]
    assert [call.kwargs for call in run.await_args_list] == [
        {"timeout_seconds": 9.0},
        {"timeout_seconds": 4.0},
    ]
