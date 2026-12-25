"""Exercise the real Beat This! model against a deterministic 120 BPM click track."""

from __future__ import annotations

import argparse
import json
import math
import resource
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

import numpy as np

from src.audio_analysis import (
    DECODE_SAMPLE_RATE,
    DecodedAudio,
    KrumhanslKeyEstimator,
    MusicalAnalyzer,
    NoBeatsFound,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.audio_analysis.ports import BeatTracker


class SmokeMeasurements(TypedDict):
    """Metrics measured by one tracker evaluation."""

    expected_beats: int
    matched_beats: int
    detected_beats: int
    downbeats: int
    bpm: float | None
    failures: list[str]


class SmokeResult(SmokeMeasurements):
    """Measurements and process metadata printed by the CLI."""

    checkpoint: str
    seconds: int
    model_load_ms: int
    analysis_ms: int
    peak_memory_bytes: int


__all__ = ["evaluate", "main", "synthesize_click_track"]

_CHECKPOINTS = ("final0", "small0")
_CHECKPOINT_DIR = Path("/opt/beat_this")
_TORCH_THREADS = 2


def synthesize_click_track(seconds: int) -> DecodedAudio:
    """Build a 22,050 Hz 120 BPM track with a louder low accent every fourth beat."""
    if seconds < 1:
        raise ValueError("seconds must be positive")

    samples = np.zeros(seconds * DECODE_SAMPLE_RATE, dtype=np.float32)
    regular_length = int(DECODE_SAMPLE_RATE * 0.012)
    accent_length = int(DECODE_SAMPLE_RATE * 0.08)
    random = np.random.default_rng(0)
    for beat_index, beat_s in enumerate(np.arange(0.5, seconds, 0.5)):
        start = round(float(beat_s) * DECODE_SAMPLE_RATE)
        accent = beat_index % 4 == 0
        click_length = accent_length if accent else regular_length
        stop = min(start + click_length, len(samples))
        length = stop - start
        if length <= 0:
            continue

        noise = random.standard_normal(length).astype(np.float32)
        decay = np.exp(-np.arange(length, dtype=np.float32) / (DECODE_SAMPLE_RATE * 0.003))
        amplitude = 0.9 if accent else 0.45
        samples[start:stop] += amplitude * noise * decay
        if accent:
            bass_time = np.arange(length, dtype=np.float32) / DECODE_SAMPLE_RATE
            bass = np.sin(2.0 * math.pi * 70.0 * bass_time) * np.exp(-bass_time * 28.0)
            samples[start:stop] += (0.7 * bass).astype(np.float32)

    np.clip(samples, -1.0, 1.0, out=samples)
    return DecodedAudio(samples=samples, sample_rate=DECODE_SAMPLE_RATE)


def _matched_beats(expected: Sequence[float], actual: Sequence[float]) -> int:
    """Count expected pulses with an actual beat no more than 70 ms away."""
    return sum(
        any(abs(expected_s - actual_s) <= 0.07 for actual_s in actual) for expected_s in expected
    )


def evaluate(tracker: BeatTracker, seconds: int) -> SmokeMeasurements:
    """Measure beat recall, tempo and downbeat output for a tracker on the click track."""
    audio = synthesize_click_track(seconds)
    expected = tuple(float(beat_s) for beat_s in np.arange(0.5, seconds, 0.5))
    try:
        result = MusicalAnalyzer(tracker, KrumhanslKeyEstimator()).analyze(audio, seconds * 1000)
    except NoBeatsFound:
        return {
            "expected_beats": len(expected),
            "matched_beats": 0,
            "detected_beats": 0,
            "downbeats": 0,
            "bpm": None,
            "failures": ["beat_recall"],
        }

    analysis = result.analysis
    actual = tuple(beat.t_ms / 1000.0 for beat in analysis.beats)
    match_count = _matched_beats(expected, actual)
    detected_beats = len(analysis.beats)
    downbeats = sum(beat.bar == 1 for beat in analysis.beats)
    failures: list[str] = []
    if not expected or match_count < math.ceil(0.8 * len(expected)):
        failures.append("beat_recall")
    if analysis.bpm is None or abs(analysis.bpm - 120.0) > 2.4:
        failures.append("tempo")
    if not 0 < downbeats < detected_beats:
        failures.append("downbeats")

    return {
        "expected_beats": len(expected),
        "matched_beats": match_count,
        "detected_beats": detected_beats,
        "downbeats": downbeats,
        "bpm": analysis.bpm,
        "failures": failures,
    }


def _run(checkpoint: str, seconds: int) -> SmokeResult:
    """Load a checkpoint, evaluate it and return measurements with process timings."""
    from src.audio_analysis.beat_this_tracker import BeatThisTracker

    started = time.perf_counter()
    tracker = BeatThisTracker(checkpoint, checkpoint_dir=_CHECKPOINT_DIR, threads=_TORCH_THREADS)
    loaded = time.perf_counter()
    analysis_started = time.perf_counter()
    result = evaluate(tracker, seconds)
    finished = time.perf_counter()

    peak_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    peak_bytes = int(peak_rss if sys.platform == "darwin" else peak_rss * 1024)
    return {
        "checkpoint": checkpoint,
        "seconds": seconds,
        "model_load_ms": round((loaded - started) * 1000),
        "analysis_ms": round((finished - analysis_started) * 1000),
        "peak_memory_bytes": peak_bytes,
        "expected_beats": result["expected_beats"],
        "matched_beats": result["matched_beats"],
        "detected_beats": result["detected_beats"],
        "downbeats": result["downbeats"],
        "bpm": result["bpm"],
        "failures": result["failures"],
    }


def main() -> int:
    """Run the checkpoint smoke and print one JSON result line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", choices=_CHECKPOINTS, default="final0")
    parser.add_argument("--seconds", type=int, default=30)
    args = parser.parse_args()
    if args.seconds < 1:
        parser.error("--seconds must be positive")
    try:
        result = _run(args.checkpoint, args.seconds)
    except Exception as exc:
        sys.stdout.write(
            json.dumps(
                {"error_type": type(exc).__name__, "error_message": str(exc)},
                separators=(",", ":"),
            )
            + "\n"
        )
        return 1
    sys.stdout.write(json.dumps(result, separators=(",", ":")) + "\n")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
