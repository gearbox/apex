"""Beat This! adapter for the pure audio-analysis context.

PyTorch and ``beat_this`` load only when this adapter is constructed. Its result order is
``(beats, downbeats)``: ``beat_this/model/postprocessor.py`` in ``beat-this`` 1.1.0 returns
``beat_time, downbeat_time`` and ``Audio2Beats.__call__`` passes those values through in order.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from pathlib import Path

    from src.audio_analysis.types import DecodedAudio, TrackedBeats

__all__ = ["BeatThisTracker"]


class BeatThisTracker:
    """Loads one local Beat This! checkpoint and keeps its model in memory."""

    def __init__(self, checkpoint: str, *, checkpoint_dir: Path, threads: int) -> None:
        path = checkpoint_dir / f"{checkpoint}.ckpt"
        if not path.is_file():
            raise FileNotFoundError(f"no beat tracker checkpoint {checkpoint!r}")

        import torch  # pyright: ignore[reportMissingImports]
        from beat_this.inference import Audio2Beats  # pyright: ignore[reportMissingImports]

        torch.set_num_threads(threads)
        self._name = f"beat_this/{checkpoint}"
        self._model: Any = Audio2Beats(
            checkpoint_path=str(path), device="cpu", float16=False, dbn=False
        )

    @property
    def name(self) -> str:
        """Names the tracker and checkpoint."""
        return self._name

    def track(self, audio: DecodedAudio) -> TrackedBeats:
        """Return beat and downbeat times in seconds, in that order."""
        from src.audio_analysis.types import DECODE_SAMPLE_RATE, TrackedBeats

        if audio.sample_rate != DECODE_SAMPLE_RATE:
            raise ValueError(f"expected {DECODE_SAMPLE_RATE} Hz audio")
        beats, downbeats = self._model(audio.samples, audio.sample_rate)
        return TrackedBeats(
            beats_s=tuple(float(time_s) for time_s in beats),
            downbeats_s=tuple(float(time_s) for time_s in downbeats),
        )
