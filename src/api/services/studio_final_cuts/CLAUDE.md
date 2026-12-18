# Studio final cut

Scope: the picked takes and the song assembled into one music video — `src/api/services/studio_final_cuts/`, its pure core `src/studio/final_cut.py`, the worker `src/workers/studio_final_cut.py`, and the final-cut section of `docs/contracts/studio-contract.md`.

## Invariants

- **A cut is a library upload, not a generation.** No provider, no generation job. The video is stored through video ingest (`store_studio_video`, `origin = studio_final_cut` on the video and its derivatives), with its own byte budget.
- **Readiness** (`final_cut.readiness`): the storyboard is complete and every shot has a pick that `take_usable` accepts for **that** storyboard version; otherwise `no_pick`, `pick_out_of_date` or `take_unavailable` per shot. Quote and request read it through one method, so they cannot disagree; the request reads it again under its locks.
- **The snapshot is the only input the worker reads:** `plan` (take outputs and spans), `audio_upload_id`, size and duration on the row. A re-pick or a deleted storyboard (`storyboard_id` goes `NULL`) changes nothing. Inputs are not held: a missing one fails `input_missing`.
- **De-duplication by `plan_hash`** (inputs, spans, size, fps, `FINAL_CUT_ENCODER_VERSION`): a queued, running, or completed-with-video cut of that plan is returned (`200`, no charge, `expected_tokens` ignored). Bump the version whenever the encoder arguments change the output. `Idempotency-Key` is required and checked first.
- **Request idempotency:** every accepted key records its request hash and the cut it answered with, including a de-duplicated cut. A key's answer is stable; deleting that cut cascades its request records and frees the key.
- **Money:** a flat price, reserved in the same transaction as the row (the cut id is the ledger's `job_id`), and **refunded exactly once, only in the transaction whose guarded `running → failed` update hit the row**. Never refund on a path that did not flip it.
- **One row per cut, terminal once:** `queued → running → completed | failed`, every step a guarded `UPDATE`. An expired lease queues the cut again while `attempts < 2`, then fails it `assembly_timeout`.
- **Encode first, then store, then one completion transaction** that locks the row, re-checks `lease_token`, holds the video and completes the cut. A failure or a lost lease discards every stored object (`abandon_upload`) and writes nothing.
- **The hold** (`studio.final_cut`, `holder_id` = the cut id, video only) pins the video while the cut exists. Deleting a cut releases it and the video stays; a queued or running cut is `409 final_cut_in_progress`. Audio version and track deletion refuse the same way, and otherwise release cut holds after the rows are gone (a cascade runs no Python).
- **Caps:** cuts in flight per user (counted under the owner's advisory lock) and cuts kept per audio version (counted under the audio lock). The size estimate is checked before anything is billed, the real size after encoding.
- **`studio.final_cut.updated`** follows every committed status change; publishing never raises.
- **Only `encoder.py` builds ffmpeg arguments**, from numbers and paths the service made. No user text reaches them; the track title only names the library file.
- **Worker** (`studio_final_cut_assembler`: `src/workers/studio_final_cut.py` + `FinalCutAssembler`): leader-leased, one cut at a time, in process behind `STUDIO_FINAL_CUT_WORKER_IN_PROCESS` or standalone (`python -m src.workers.studio_final_cut`) on the same lease. A tick claims and returns; the assembly runs in a background task, so a long cut keeps the heartbeat and the lease fresh.

## Locks

- Request: **track → audio version → owner-quota advisory lock → cut row**, the order of take requests and of audio and track deletion. Never lock a cut, then a track.
- `DELETE` and the completion transaction lock only the cut row.

## Gotchas

- Every segment has `-an`, and the concat maps only the song: takes carry generated sound.
- A segment is cut by `-frames:v` from the integer frame plan, never by `-ss` / `-t`: seconds drift over many shots.
- The concat trims to the song with `-t`; do not add `-shortest`.
- The concat copies the video stream, so every segment needs identical encoder parameters.
- No database transaction is open across a download or an encode.
- Sizes are even (`yuv420p`), hence 854×480.
- The finished file is held in memory, about twice over (the file and its remux): size a worker for 2 × the byte budget.
- Storage caps a video at the upload limit unless the caller passes `max_bytes`, as this ingest does.

## Tests that guard this

- `tests/unit/studio/test_final_cut.py`
- `tests/unit/studio/test_final_cut_encoder.py`
- `tests/unit/studio/test_final_cut_architecture.py`
- `tests/unit/test_studio_final_cut_worker.py`
- `tests/integration/test_studio_final_cut_request.py`
- `tests/integration/test_studio_final_cut_assembler.py` (runs real ffmpeg)
- `tests/integration/test_studio_final_cut_routes.py`
