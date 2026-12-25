# Audio analysis

Scope: "Analyze beats" — the pure context `src/audio_analysis/`, its services in `src/api/services/audio_analysis/`, the job queue (`src/db/repositories/audio_analysis_jobs.py`), the workers `src/workers/audio_analysis.py` and `src/workers/audio_analysis_sweep.py`, and the routes `src/api/routes/studio_audio_analysis.py`; contract `docs/contracts/studio-contract.md` "Audio analysis".

## Invariants

- **The context is pure.** `src/audio_analysis` imports no `src.api`, `src.db`, `litestar` or `sqlalchemy`. `torch`, `torchaudio` and `beat_this` are imported only inside functions in `beat_this_tracker.py`; importing the API or worker module leaves them out of `sys.modules`. The tracker returns beats before downbeats (Beat This! 1.1.0). `MusicalAnalyzer` composes it with the key estimator and names the result `"<beats>+<key>"` (at most 64 characters).
- **One reader picks the analysis.** `read_audio_analysis` (`src/db/repositories/studio_audio_analysis.py`) is the only code that chooses between a file's analyses. A chosen `studio_track_audio.analysis_source` is the only candidate, with no fallback to the other source; automatic prefers a complete analysis over a partial one, then `suno` over `apex`. Never read `library_audio_analyses` to choose.
- **`bar = 0` means "position unknown"; a downbeat is exactly `bar == 1`.** Assembly drops and counts beats that are out of range or not strictly increasing, and `partial` is "no downbeats". An `apex` row carries its `analyzer`; a `suno` row has none (a CHECK). The UI labels `apex` with the product brand, never "Apex".
- **A job is a queue row**: `queued → running → succeeded | failed`. Claims use `FOR UPDATE SKIP LOCKED` and write a fresh `lease_token`; every later write is `UPDATE … WHERE status = 'running' AND lease_token = :claimed`, so a worker that lost its lease writes nothing and a job is terminal once. A job has no other terminal path than the runner's and the sweeps'.
- **One active job per asset and kind** (partial unique indexes on `upload_id` / `output_id`). Requests take the owner's advisory lock before checking for an active job, so repeats return the winner (`200`, no new event) before the limits are checked; a new job is `202`. Limits count under that same lock and refuse when the count is already at the limit. Nothing is charged for an analysis.
- **The sweeps run in the API** (`AudioAnalysisSweepWorker`, leader-leased), so jobs still finish while no analyzer is up: an expired lease queues the job again while `attempts < AUDIO_ANALYSIS_MAX_ATTEMPTS`, then fails it `attempts_exhausted`; a job queued past `AUDIO_ANALYSIS_QUEUE_TIMEOUT_SECONDS` since it last entered the queue fails `analyzer_unavailable`. The API never starts `AudioAnalysisWorker`.
- **No database transaction is open across a download, a decode or an analysis.** The result is stored in one transaction (lock asset, then claimed row, upsert in a savepoint, complete it); events are published after the commit and never raise.
- **One deadline** (`asyncio.timeout_at`) covers the storage read, the download, the decode and the analysis. The analysis runs in a dedicated one-thread executor; a thread cannot be killed, so after a timeout `runner.is_busy` stays true until it ends and the worker claims nothing meanwhile.
- **Diagnostics carry ids, counts, codes and timings only**: never storage keys, file names, URLs or exception text. A failed tick raises an error that carries only the cause's type.
- **The feature is off by default.** `AUDIO_ANALYSIS_ENABLED` false: the job routes answer `404` (after `studio_feature_guard`, before `auth_guard`) and no sweep starts. Reading the analyses and choosing one (`PATCH … analysis_source`) need only the studio.
- **The analyzer is a separate process and image.** `python -m src.workers.audio_analysis --check` loads the selected local checkpoint without opening database, Redis or R2 connections. The API image does not install PyTorch.

## Locks

- Request: track → audio version (`lock_owned_audio`) → owner quota advisory lock → active-job lookup and job insert. Store: asset (`LibraryHoldRepository.lock_upload` / `lock_output`) → job row → analysis row. Sweeps lock job rows.

## Gotchas

- A job's asset FK cascades, so deleting the asset deletes its job: a runner that finds its claim gone logs `lease_lost`. The runner takes the asset key-share lock before the job lock, matching the asset-delete cascade order and preventing a deadlock while storing.
- ffmpeg decodes with `-t <max>+1` to bound memory: mono, 22,050 Hz, float32.
- A migration of `library_audio_analyses` rows must name an analyzer for every `apex` row; `upgrade 075` refuses rather than invent one.

## Tests that guard this

- `tests/unit/audio_analysis/test_architecture.py`
- `tests/unit/audio_analysis/test_beat_this_tracker.py`
- `tests/unit/test_audio_analysis_process.py`
- `tests/unit/test_audio_analysis_workers.py`
- `tests/unit/test_audio_analysis_settings.py`
- `tests/integration/test_audio_analysis_requests.py`
- `tests/integration/test_audio_analysis_runner.py`
- `tests/integration/test_audio_analysis_jobs.py`
- `tests/integration/test_audio_analysis_sweep.py`
- `tests/integration/test_migration_075.py`
- `tests/integration/test_studio_track_audio_analysis_choice.py`
