# Media ingest

Scope: media preparation and the PDQ ledger in `src/api/services/media_ingest/`.

## Invariants

- **Media ingest and PDQ ledger** (`src/api/services/media_ingest/`, `src/api/services/media_hash_ledger.py`, `media_hashes`): every new **image or video** original is prepared before R2 by the process-local shared ingestor; **audio has no perceptual hash** (uploads only: `prepare_audio` uses stream copy for MP3 frames, M4A and WAV, lossless re-encode for FLAC with bit-identical samples, strips metadata and computes waveform peaks; no ledger row, `MediaHashMediaType` is unchanged). It strips unapproved container metadata, bakes static orientation, and hashes the exact stored image/video samples under immutable profiles. ICC/colour/aspect and compressed rendering data are functional exceptions, so “sanitized” does not mean every identifying byte is removed. Original row → ledger rows → mandatory flush must occur before each optional thumbnail savepoint. Ledger rows survive content retention/deletion, cascade with a hard user deletion, and null their job relation on hard job deletion. See `docs/designs/media-ingest-pdq-ledger.md` for format, animation, failure, and transaction details.

---


## Gotchas

- Audio probing uses ffprobe and ignores the client MIME value.
- Every service comes from `_build` (`factory.py`), so they cannot drift: user uploads, provider videos, and studio final cuts (`build_final_cut_ingest_service`, its own byte budget `studio_final_cut_max_bytes`).

## Tests that guard this

- `tests/unit/test_media_ingest.py`
- `tests/unit/test_media_ingest_audio.py`
- `tests/unit/test_media_ingest_validation.py`
