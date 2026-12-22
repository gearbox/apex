# Frontend Contract — Media Project Studio (S1-P1 / S1-P1b / S1-P2a / S1-P2b / S1-P2c / S1-P3 / S2a / S3a / Suno link / S2b / S4a / S4b: Studio Foundation, Suno import, Planner and lyrics runs, Artist memories, Artist chat, Cast, Track audio, Timelines, Suno link, Suno generation, Storyboards, Shots and takes)

> **Audience:** `gearbox/apex-frontend` (artists, studio projects, track editor, version history, Suno export and import).
> **Backend source:** branches `feat/studio-foundation` (migration `055_studio_foundation`), `feat/studio-suno-import` (migration `056_studio_plan_schema_v2`, plan **schema v2**) `feat/studio-planner-runs` (migration `057_studio_runs`), `feat/studio-lyrics-runs` (migration `058_studio_run_inputs`), `feat/studio-artist-memories` (migration `059_studio_artist_memories`) and `feat/studio-artist-chat` (migration `060_studio_artist_chat`) and `feat/studio-cast` (migration `061_studio_cast_asset_holds`) and `feat/studio-track-audio` (migration `062_studio_track_audio`) and `feat/studio-timelines` (migration `063_studio_audio_timelines`) and `feat/studio-suno-link` (migration `064_suno_link`, §17) and `feat/studio-suno-generation` (migration `065_suno_generation`, §18), `feat/studio-suno-mcp-creation` (no migration), storyboards (migration `066_studio_storyboards`, §19) and `feat/studio-shot-takes` (migration `068_studio_shot_takes`, §20).
> **Authority:** `gen:api` (OpenAPI `schema.json`) is authoritative for **types**. This document is authoritative for **semantics**: limits, normalization, error codes, idempotency, the "current pair" rules and what the Suno export does and does not contain.
> **Scope of this phase:** artists, a studio profile on a library project, tracks, versioned Plan / Lyrics documents, a deterministic Suno export and its inverse, a deterministic Suno-text import (§10). and — behind a separate switch — LLM **planner runs** that draft a plan, write lyrics or revise them (§11), grounded in an artist's **memories** (§12) — and, behind its own switch, an **artist chat** (§13): "interview your artist", whose answers you can turn into new memories. and a **cast** (§14): people and characters with labelled reference images that the library keeps for as long as they are used. and **track audio** (§15): your own finished tracks, uploaded as audio files and attached to a track as numbered versions, and **timelines** (§16): where each section and lyric line happens in an audio version, with LRC / SRT lyric files; and, behind its own switch, the **Suno link** (§17): a user's own Suno account, whose songs import into tracks with their lyrics, style and Suno's word timing — and, behind one more switch, **Suno generation** (§18): songs made from a track's plan and lyrics on the user's own Suno credits. **No audio generation on Apex's own account and no fan channels** — those arrive in later phases and will extend, not break, this contract.

---

## 0. Summary

- The user-facing container is the existing **library project**. Enabling studio on a project (`PUT /v1/studio/projects/{id}`) attaches a *studio profile* (release kind, artist, concept) to it; the project keeps its name and assets.
- A project has up to 64 **tracks**, ordered. A track has two independently versioned documents: a **Plan** (structure: sections, tags, tempo) and **Lyrics** (lines per plan section).
- Every save of a document is a new **immutable version** in a tree (`parent_version_id`). Versions are never edited. The track points at its **current** plan and lyrics.
- **Version create is idempotent by content.** Re-sending the same content under the same parent returns the existing version (`200`) instead of creating a duplicate (`201`). You may retry freely.
- The current **(plan, lyrics) pair is always compatible**. The server refuses (`409`) any action that would make an incompatible pair current, and a refused action writes nothing.
- `GET …/exports/suno` renders Suno's **Title / Style / Exclude / Lyrics** fields. It always renders; it never truncates; limits are reported, not enforced.
- `POST …/imports/suno` is the inverse: paste Suno's Style / Exclude / Lyrics boxes back and the server turns them into the track's next plan and lyrics versions (`origin: "import"`). Deterministic, no LLM, free; `dry_run` previews without writing (§10).
- An artist can hold up to 200 **memories** (§12): episodes of its fictional life that planner runs use as *inspiration*. You pin the ones you want on a run and let the server fill the rest by salience, within a fixed budget.
- You can **interview an artist** (§13): chats, with replies that stream in over the same SSE stream as everything else, a few tokens per message. Nothing said in a chat is canon until you save it: "turn this into a memory" drafts a memory from any message, and you edit and save it (`origin: "chat"`).
- You can keep a **cast** (§14): up to 50 members per user, each with up to 12 labelled reference images from your library and up to 12 named looks. A reference **pins** its library asset: it is not swept by retention and cannot be deleted while a reference uses it (`409 asset_held`).
- You can attach **your own audio** to a track (§15): upload the file to the library, then attach it as a numbered, labelled **audio version** (up to 20 per track). Like a cast reference it **pins** its library asset. Nothing costs tokens.
- You can **time** an audio version (§16): mark when each plan section and, optionally, each lyric line happens, save it as immutable **timeline** versions, and export **LRC / SRT**. The server never invents a time. Free.
- A user can **connect their own Suno account** (§17) and import a song from it into a track: its audio (`origin: "suno"`), its lyrics and style, and Suno's word timing as a timeline the user reviews before making it current. Free in Apex.
- A user who also allows spending can **generate songs with Suno** (§18) from a track's plan and lyrics: one or two songs per request, listened to on Suno at each song's `song_url` (Suno does not let third-party apps stream its songs), and downloaded only when the user **keeps** one. A kept song plays in Apex like any track audio. Their Suno credits pay; free in Apex.
- You can render **takes** of a storyboard's shots as Wan videos (§20): quote, confirm, queue; a worker sends them a few at a time. A take carries over between storyboard versions while its shot's picture is unchanged, and you **pick** one take per shot (a pick keeps its file). Takes are hidden from the Gallery unless you show one. The price is charged when each take is sent.
- A plan has a track-level **`instrumental`** flag (independent of its sections and of the lyrics) and may have **no sections** at all (plan **schema v2**, §2.1).
- Everything sits behind a feature flag: when studio is off for the product (or globally) **every** `/v1/studio/*` route answers `404`, even before authentication.

---

## 1. Feature gating

```
STUDIO_ENABLED=true  AND  product has the "studio" feature   →  routes exist
otherwise                                                    →  404 {"error": "not_found", …}
```

- Both `vex` and `synthara` list the `studio` feature; `STUDIO_ENABLED` (default **off**) is the production switch.
- The check runs **before** authentication: an unauthenticated call to a disabled studio gets `404`, not `401`. Treat a `404` on any studio route as "the feature is off" and hide the studio UI.
- Library routes (`/v1/library/*`) are never affected by the switch.

All studio mutations are subject to the same **legal-acceptance enforcement** as other mutating routes (`428 legal_acceptance_required` until the user re-accepts). Reads are never blocked.

---

## 2. Types

```ts
type UUID = string;
type ISODateTime = string;

type ReleaseKind = "single" | "ep" | "album";
type DocumentKind = "plan" | "lyrics";
type DocumentOrigin = "user" | "llm" | "import";   // "user" (typed) and "import" (§10) are written; "llm" arrives later
type SectionKind =
  | "intro" | "verse" | "pre_chorus" | "chorus" | "post_chorus" | "hook" | "bridge"
  | "build" | "drop" | "breakdown" | "instrumental" | "interlude" | "outro";

// ----- artists -------------------------------------------------------------------------
interface Artist {
  id: UUID;
  name: string;                      // 1–100 after normalization, unique per owner (case-insensitive via lower(), see §9)
  persona: string | null;            // ≤ 4000 — planner context only, never exported
  voice_notes: string | null;        // ≤ 2000 — planner context only, never exported
  default_language: string | null;   // BCP-47-like, e.g. "en", "pt-BR"
  aesthetic_references: string[];    // ≤ 20 × ≤ 200 — planner context only, NEVER exported
  style_tags: string[];              // ≤ 40 × ≤ 1000 — EXPORTED (vocal type, delivery …); an item that reads as a tempo ("120 BPM") is refused, see `reserved_tempo_tag` (§4)
  global_avoid: string[];            // ≤ 40 × ≤ 1000 — EXPORTED into Suno's Exclude
  performer_cast_member_id: UUID | null; // the cast member who performs this artist (§14); null = none
  suno_voice_id: string | null;      // the Suno voice generations use by default (§18); 1–64 of [A-Za-z0-9-], format-checked only
  created_at: ISODateTime;
  updated_at: ISODateTime;
}
interface ArtistCreate {             // unknown fields → 400
  name: string;
  persona?: string | null; voice_notes?: string | null; default_language?: string | null;
  aesthetic_references?: string[]; style_tags?: string[]; global_avoid?: string[];
  performer_cast_member_id?: UUID | null;   // must be one of the caller's cast members, else 404 cast_member_not_found
  suno_voice_id?: string | null;            // a Suno voice id (§18); a wrong shape → 400
}
type ArtistPatch = Partial<ArtistCreate>;   // omitted = keep; null clears persona/voice_notes/default_language/performer_cast_member_id/suno_voice_id

// ----- artist memories (§12) -----------------------------------------------------------
type MemoryStatus = "active" | "archived";
interface Memory {
  id: UUID;
  artist_id: UUID;
  title: string;                     // 1–120 after normalization, one line
  body: string;                      // 1–2000 after normalization, line breaks kept
  occurred_on: string | null;        // "YYYY-MM-DD": a fictional date, used for ordering and display only
  themes: string[];                  // ≤ 12 × ≤ 60
  imagery: string[];                 // ≤ 20 × ≤ 120 — concrete sensory details
  salience: number;                  // 1–5, default 3
  status: MemoryStatus;
  origin: "user" | "chat";           // "user" today; "chat" arrives with the artist chat
  created_at: ISODateTime; updated_at: ISODateTime;
}
interface MemoryCreate {             // unknown fields (including `origin` and `status`) → 400
  title: string; body: string; occurred_on?: string | null;
  themes?: string[]; imagery?: string[]; salience?: number;
}
type MemoryPatch = Partial<MemoryCreate> & { status?: MemoryStatus };   // omitted = keep; null clears occurred_on

// ----- projects & tracks ---------------------------------------------------------------
interface ProjectProfile {
  library_project_id: UUID;          // the library project's id IS the studio project id
  name: string;                      // the library project's name
  release_kind: ReleaseKind;
  artist_id: UUID | null;
  concept: string | null;            // ≤ 8000, album-level context
  track_count: number;
  created_at: ISODateTime; updated_at: ISODateTime;
}
interface ProjectProfilePut { release_kind: ReleaseKind; artist_id?: UUID | null; concept?: string | null }  // full replace

interface Track {
  id: UUID;
  library_project_id: UUID;
  position: number;                  // 0-based; gaps are possible after a delete until you reorder
  title: string;                     // 1–200
  current_plan_version_id: UUID | null;
  current_lyrics_version_id: UUID | null;   // never set without a plan
  current_audio_version_id: UUID | null;    // §15; independent of the plan / lyrics pair
  created_at: ISODateTime; updated_at: ISODateTime;
}
interface TrackDetail extends Track {
  current_plan: PlanVersion | null;
  current_lyrics: LyricsVersion | null;
  current_audio: TrackAudio | null;        // §15
}
```

### 2.1 Documents

```ts
interface StyleSpec { tags?: string[]; avoid?: string[] }          // each ≤ 40 × ≤ 1000 chars

interface PlanSection {
  id: UUID;                          // chosen by the client, STABLE across plan versions
  kind: SectionKind;
  label?: string | null;             // 1–60; shown in the Suno header instead of the kind name
  duration_seconds?: number | null;  // 1–600, planned only — NOT exported
  style?: StyleSpec;                 // section-local tags (avoid is NOT exportable)
  delivery?: string[];               // ≤ 12 × (1–200)
  instrumental?: boolean;            // default false; an instrumental section carries no lyrics
  notes?: string | null;             // ≤ 1000 — NEVER exported
}
interface SunoControls {             // optional; null/omitted values mean unset
  weirdness?: number | null;         // 0–1, rounded to 2 decimals when stored
  style_influence?: number | null;   // 0–1, rounded to 2 decimals when stored
  variety?: number | null;           // integer 0–4
}
interface SunoPlanOptions {           // a prefill for the user; never applied by the server
  model?: string | null;             // /^[a-z0-9][a-z0-9.-]{0,31}$/
  vocal_gender?: "male" | "female" | null; // user-set; Suno does not report it
  controls?: SunoControls;
}
interface PlanDocument {             // schema_version 3; unknown fields → 400
  title: string;                     // 1–200
  idea?: string | null;              // ≤ 4000 — NEVER exported
  tempo_bpm?: number | null;         // 40–240; the ONLY place for a tempo: a global tag such as "120 BPM" is refused (`reserved_tempo_tag`, §4)
  instrumental?: boolean;            // default false; the TRACK is wordless — see below
  global_style?: StyleSpec;
  references?: string[];             // ≤ 20 × (1–200) — NEVER exported (real-artist names)
  sections?: PlanSection[];          // 0–64 (default []); a plan may be only a title and a style
  suno?: SunoPlanOptions | null;     // options to set by hand on suno.com; never a server-side generation default
}

interface LyricLine { text: string /* 1–300 */; delivery?: string[] /* ≤ 6 × (1–200) */ }
interface LyricsSection { section_id: UUID; lines: LyricLine[] /* 1–64 */ }
interface LyricsDocument {           // schema_version 1
  language: string;                  // /^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$/, ≤ 35
  line_syllables?: { min: number; max: number } | null;   // 1–32; stored, enforced by a later phase
  sections?: LyricsSection[];        // ≤ 64; at most one entry per plan section
}
```

**Plan schema v3 (migration 067).** `instrumental` is a property of the *track*: it is versioned with the plan and is independent of every section's own `instrumental` flag and of the lyrics. It is **never inferred** — an empty Lyrics box or a plan of headers only is not an instrumental. A plan marked `instrumental` cannot be paired with lyrics that have any line (§5); lyrics with no lines are fine. `sections` may be empty. Migration 067 adds `suno: null` to v2 rows, re-encodes them and re-hashes them; it widens artist style/avoid storage. Its downgrade refuses while options are set or an item exceeds the v2 limits.

**Style and delivery limits.** Each `StyleSpec` list has at most 40 items, each 1–1000 characters. Each artist `style_tags` and `global_avoid` list has at most 40 items, each 1–1000 characters. A section's `delivery` has at most 12 items of 1–200 characters; a lyric line's delivery has at most 6 items of 1–200 characters.

**Size limits (checked after normalization, reported as `422 document_invalid` issues — see §4).** The per-field limits above alone would allow megabytes per version, so two totals apply on top of them:

| Limit | Value | Issue code (path) |
|---|---|---|
| Lyrics text — the sum of `text` over **all** lines of all sections, in Unicode code points | **20,000** | `lyrics_too_long` (`sections`) |
| Any document (plan or lyrics) as compact UTF-8 JSON — what is stored and hashed | **131,072** bytes (128 KiB) | `document_too_large` (`""`, the document root) |

20,000 characters is about four times Suno's own Lyrics box. Cyrillic text costs about 2 bytes per character (20,000 characters in 400 lines ≈ 52 KB), so the character limit is the one a normal lyricist meets first; `document_too_large` is for pathological shapes (thousands of 1–4-character lines, or very large plans). Both limits are measured on the *normalized* form, so padding whitespace does not count. A document exactly at a limit is accepted.

**Every per-field limit above is counted in Unicode code points *after* NFC normalization.** The wire check sees the text as sent; NFC can then make some characters longer (U+0958 becomes 2 code points, U+FB2C becomes 3), so a value that was within its limit on the wire can be over it once normalized. Such a value is refused with `too_long_after_normalization` at the field's path, together with every other issue — it is never stored and never truncated. The same re-check applies to artist, track and project-profile fields (`name`, `persona`, `voice_notes`, `aesthetic_references[i]`, `style_tags[i]`, `global_avoid[i]`, track `title`, `concept`): those requests answer `422 document_invalid` with the same `detail.issues` shape. Text that is already NFC (nearly all Latin, Cyrillic, CJK) is unaffected.

### 2.2 Versions

```ts
interface VersionSummary {           // list items — no content
  id: UUID; kind: DocumentKind;
  version_number: number;            // per (track, kind); starts at 1; NEVER reused, even after a delete
  parent_version_id: UUID | null;
  based_on_plan_version_id: UUID | null;   // set for lyrics only
  origin: DocumentOrigin; schema_version: number; content_hash: string;
  created_at: ISODateTime; is_current: boolean;
}
type PlanVersion   = { kind: "plan";   id: UUID; track_id: UUID; version_number: number; parent_version_id: UUID | null;
                       origin: DocumentOrigin; schema_version: number; content_hash: string; created_at: ISODateTime;
                       is_current: boolean; content: PlanDocument };
type LyricsVersion = { kind: "lyrics"; id: UUID; track_id: UUID; version_number: number; parent_version_id: UUID | null;
                       based_on_plan_version_id: UUID; origin: DocumentOrigin; schema_version: number;
                       content_hash: string; created_at: ISODateTime; is_current: boolean; content: LyricsDocument };

// POST /v1/studio/tracks/{id}/versions — tagged union on "kind"
type VersionCreate =
  | { kind: "plan";   content: PlanDocument;   parent_version_id?: UUID | null; make_current?: boolean /* true */;
      incompatible_lyrics?: "reject" | "detach" /* "reject" */ }
  | { kind: "lyrics"; content: LyricsDocument; based_on_plan_version_id: UUID; parent_version_id?: UUID | null;
      make_current?: boolean /* true */ };
interface VersionCreated { version: PlanVersion | LyricsVersion; lyrics_detached: boolean }
```

---

## 3. Endpoints

All paths are under `/v1/studio`; all need a bearer token and answer `404` when studio is off. Lists use cursor pagination (`?limit=&cursor=` → `{items, limit, has_more, next_cursor}`); a bad cursor is `400 invalid_cursor`.

| Method | Path | Success | Notes |
|---|---|---|---|
| GET | `/artists` | 200 page | `limit` 1–50 (30) |
| POST | `/artists` | 201 `Artist` | max **50** artists per user |
| GET / PATCH | `/artists/{id}` | 200 `Artist` | |
| DELETE | `/artists/{id}` | 204 — its memories, **chats, messages and memory drafts** go with it | `409 artist_busy` while a chat reply or a memory draft of the artist is `pending` (§13); else `409 artist_in_use` while a project uses it. When both apply, `artist_busy` is the answer |
| GET | `/artists/{id}/memories` | 200 page of `Memory` | `?status=active\|archived` (default `active`), `limit` 1–50 (30), diary order — see §12 |
| POST | `/artists/{id}/memories` | 201 `Memory` | max **200 active** per artist; `409 memory_limit_reached` — see §12 |
| GET / PATCH | `/memories/{id}` | 200 `Memory` | PATCH also archives / restores (`status`) |
| DELETE | `/memories/{id}` | 204 | always allowed, even while a run uses it — see §12 |
| GET / POST / … | `/cast…` | see §14 | the cast: members, references, looks |
| GET | `/projects` | 200 page of `ProjectProfile` | newest first |
| GET | `/projects/{id}` | 200 `ProjectProfile` | `404` if studio is not enabled on that project |
| PUT | `/projects/{id}` | **201** created / **200** replaced | `{id}` must be one of the caller's library projects |
| DELETE | `/projects/{id}` | 204 | disables studio only; `409 project_has_tracks` if tracks exist |
| GET | `/projects/{id}/tracks` | 200 `Track[]` | ordered, not paginated (≤ 64) |
| POST | `/projects/{id}/tracks` | 201 `Track` | appended; max **64** per project |
| PUT | `/projects/{id}/tracks/order` | 200 `Track[]` | body `{track_ids}` — the exact set, in the new order; positions become `0..n-1` |
| GET / PATCH / DELETE | `/tracks/{id}` | 200 `TrackDetail` / 200 `Track` / 204 | delete removes the track's versions too; `409 run_in_progress` (§11) or `409 suno_generation_in_progress` (§18) while work on the track is in progress |
| GET | `/tracks/{id}/versions` | 200 page of `VersionSummary` | `?kind=plan\|lyrics`, `limit` 1–100 (30), newest first |
| POST | `/tracks/{id}/versions` | **201** created / **200** replay | see §4 |
| GET | `/versions/{id}` | 200 `PlanVersion \| LyricsVersion` | |
| DELETE | `/versions/{id}` | 204 | see §6 |
| PUT | `/tracks/{id}/current` | 200 `Track` | body `{plan_version_id?, lyrics_version_id?, audio_version_id?}` — see §5 and §15 |
| GET / POST | `/tracks/{id}/audio` | 200 page of `TrackAudio` / **201** `TrackAudio` | the track's audio versions, newest first / attach an uploaded audio file — see §15 |
| GET / PATCH / DELETE | `/audio/{id}` | 200 / 200 / 204 | see §15; deleting an audio version deletes its timelines (§16) |
| GET / POST | `/tracks/{id}/releases` | 200 `TrackReleaseList` / **201** `TrackRelease` | list or record the track's release destinations — see §20 |
| GET / PATCH / DELETE | `/releases/{id}` | 200 / 200 / 204 | read, edit, or delete a track release — see §20 |
| GET / POST | `/audio/{id}/timelines` | 200 page of `TimelineSummary` / **201** created / **200** replay (`Timeline`) | see §16 |
| GET / DELETE | `/timelines/{id}` | 200 `Timeline` / 204 | see §16 |
| PUT | `/audio/{id}/current-timeline` | 200 `TrackAudio` | body `{timeline_id}` (`null` clears), §16 |
| GET | `/timelines/{id}/exports/{lrc\|srt}` | 200 `TimelineExport` | see §16 |
| GET | `/tracks/{id}/exports/suno` | 200 `SunoExport` | `?plan_version_id=&lyrics_version_id=` — see §8 |
| POST | `/tracks/{id}/imports/suno` | **201** written / **200** not | paste Suno's boxes back, `dry_run` to preview — see §10 |

Also: deleting a **library project** that still has studio tracks is refused — `409 project_in_use` with
`detail: {"blockers": [{"code": "studio_tracks", "count": n}]}`. Delete (or move) the tracks first. A studio project without tracks deletes normally (its profile goes with it).

CORS: studio uses `PUT`; it is included in the API's allowed methods.

---

## 4. Creating versions (idempotent)

1. **Normalization.** Before anything else the server normalizes every tag, label and line: Unicode **NFC**, trim, collapse internal whitespace to one space. The *normalized* form is stored and hashed. `"Café  Noir"` (NFD, double space) and `" Café Noir"` (NFC) are the same content.
2. **Validation returns every problem at once** — `422 document_invalid`, `detail.issues = [{path, code}]`. Paths look like `sections[2].style.tags[1]`; they never contain your text. Codes:

   | Code | Meaning |
   |---|---|
   | `empty_after_normalization` | blank once trimmed (title, label, tag, line text, …) |
   | `duplicate_section_id` | two plan sections share an `id` |
   | `duplicate_tag` | same tag twice in one list (case-insensitive, also non-ASCII) |
   | `tag_conflict` | a tag is in both `tags` and `avoid` of the same style |
   | `reserved_characters` | `[` or `]` in a tag, delivery tag, label or lyric line (they would break Suno meta-tags) |
   | `reserved_descriptor` | a section's `delivery` or `style.tags` item is the word `instrumental` (any case; path `sections[i].delivery[j]` / `sections[i].style.tags[j]`). Use the section's `instrumental` flag: the export writes the cue itself, and a tag with that word could not be told apart from it when a header is read back (§10) |
   | `reserved_tempo_tag` | a plan `global_style.tags` item (path `global_style.tags[i]`) or an artist `style_tags` item (path `style_tags[i]`) reads as a **tempo**: `120 BPM`, `120bpm`, `120 bpm` (any case, optional space) with a value of 40–240. The tempo belongs in `tempo_bpm`, which the export writes as the last Style item and the importer (§10) reads back from the first such item — a tag with the same spelling would turn into the tempo on the way back. Only these two lists are checked (not section tags, delivery or any avoid list); `300 BPM` or `39 BPM` is an ordinary tag |
   | `reserved_delivery_tag` | a lyric line's delivery, written as the bracket line `[d1, d2]`, would read as a **section header** — its text before the first `:` is a section name such as `Verse`, `Chorus 2`, `Refrain`, `Fade Out` (path `sections[i].lines[j].delivery`). Pick another word |
   | `instrumental_plan_has_lines` | the plan is `instrumental` and the lyrics have at least one line (path `sections`; one issue, besides the per-section ones) |
   | `vocals_on_instrumental` | the plan is instrumental but sets `suno.vocal_gender` (path `suno.vocal_gender`) |
   | `total_duration_exceeded` | planned section durations sum to more than 1800 s |
   | `unknown_section` | lyrics refer to a section the plan does not have |
   | `duplicate_section` | lyrics list the same section twice |
   | `instrumental_section_has_lines` | lyrics on an instrumental section |
   | `syllable_range_inverted` | `line_syllables.min > max` |
   | `lyrics_too_long` | the lyrics' line text totals more than 20,000 characters (path `sections`) |
   | `document_too_large` | the normalized document is larger than 131,072 bytes as compact JSON (path `""`, the root) |
   | `too_long_after_normalization` | a value is longer than its documented limit once normalized (NFC can expand characters); path is the value's own, e.g. `title`, `sections[2].style.tags[1]`, `style_tags[0]` |
   | `invalid_character` | a value holds U+0000; path is the value's own. A request carrying one never gets this far (`400 invalid_character`, §7), so you see this issue code only for text the server built: in the `error_detail.issues` of a run that failed `plan_invalid` / `lyrics_invalid` (§11) |
   | `requires_make_current` | `incompatible_lyrics: "detach"` was sent with `make_current: false` (path `incompatible_lyrics`); checked first, before anything else is read |

   The size codes and `too_long_after_normalization` are collected together with every other issue; they never short-circuit validation.

   `reserved_descriptor`, `reserved_delivery_tag` and `reserved_tempo_tag` apply to **new writes only**: versions and artists stored earlier that contain such values still load, render and export. (An import over a plan that still holds a tempo-like global tag, or on a project whose artist still holds a tempo-like style tag, is refused with the same code, §10; the export still works for both.)

   Wire-level violations (lengths, ranges, unknown fields, bad enum, malformed union) are `400`.
3. **Idempotency.** A version is identified by `(track, kind, parent_version_id, normalized content [, based_on_plan_version_id])`.
   - First time → `201`. Same again → **`200` with the existing version**, no new row, no number consumed.
   - A replay **still applies `make_current`**: the call means "this version exists and, if asked, is current". Re-sending an old version's content with `make_current: true` is a valid way to switch back to it.
   - No `Idempotency-Key` header is needed (or read).
4. **No-op saves are refused.** Content equal to its parent's → `409 version_unchanged`.
5. **Parents and bases.** `parent_version_id` must be a version of the *same track and kind* (`404 parent_version_not_found`). A lyrics version's `based_on_plan_version_id` must be a *plan* version of the same track (`404 plan_version_not_found`). Lyrics are validated against the plan they are based on.
6. **Caps.** 500 versions per (track, kind) → `409 version_limit_reached` (replays are exempt; deleting a version frees room).

Retry rule: any network failure can be retried verbatim — the worst case is a `200` replay.

---

## 5. The current (plan, lyrics) pair

A track has at most one current plan and one current lyrics. Invariants the server enforces for you:

- Lyrics are never current without a plan (`409 plan_required`).
- The current pair is always **compatible**: every lyrics section exists in the plan, none sits on an instrumental section, and — if the plan itself is `instrumental` — the lyrics have **no line at all** (`instrumental_plan_has_lines`, alongside the per-section `instrumental_section_has_lines`). Creating lyrics with lines for an instrumental plan is `422`; making such a plan current over lyrics that have lines is `409 lyrics_incompatible_with_plan` (or a detach, §5 table); `PUT …/current` and the export refuse it with the same `409`.
- A `409` here is **atomic** — nothing is written (no row, no number, no pointer).

| Action | Rule |
|---|---|
| Create **lyrics**, `make_current: true` | needs a current plan (`409 plan_required`); checked against the **current** plan, not only its base (`409 lyrics_incompatible_with_plan`, `detail.issues`). With `make_current: false` it is stored without checks against the current plan. |
| Create **plan**, `make_current: true` | if the current lyrics no longer fit: `incompatible_lyrics: "reject"` (default) → `409 lyrics_incompatible_with_plan`; `"detach"` → the plan becomes current, the **lyrics pointer is cleared** (the lyrics version itself is kept) and the response has `lyrics_detached: true`. With compatible lyrics `detach` changes nothing. `"detach"` **requires `make_current: true`**: with `make_current: false` there is no change to the pair, so the request is refused with `422 document_invalid` (`{path: "incompatible_lyrics", code: "requires_make_current"}`) and nothing is written. |
| `PUT …/current` | each given id must be a version of this track **of the matching kind** (`404` otherwise). Omitted fields keep their pointer; `lyrics_version_id: null` detaches the lyrics. The resulting pair must be compatible. To move to a plan with different sections send `{plan_version_id: X, lyrics_version_id: null}`. |

There is deliberately **no silent auto-detach**: dropping the lyrics is always the caller's explicit choice.

**The audio pointer is independent of the pair.** `PUT …/current` also takes `audio_version_id`: omitted keeps the pointer, `null` clears it, an audio version of **this** track sets it (another track's id, or an unknown one, is `404 audio_version_not_found`). Changing it never touches, and is never checked against, the current plan and lyrics. See §15.

---

## 6. Deleting versions

`DELETE /versions/{id}` succeeds only if the version is **not current**, has **no children**, is **not the base of a lyrics version**, is **not realized by an audio version** and is **not the input of a run in progress**:

| Refusal | Code | `detail` |
|---|---|---|
| it is the track's current plan or lyrics | `409 version_is_current` | |
| other versions list it as `parent_version_id` | `409 version_has_children` | `{count}` |
| lyrics versions are based on this plan | `409 version_is_lyrics_base` | `{count}` |
| audio versions of the track name it as the plan or lyrics they realize (§15) | `409 version_has_audio` | `{count}` |
| a `queued` or `running` run takes it as its plan or lyrics input (§11) | `409 version_in_use_by_run` | |

`version_in_use_by_run` clears by itself: the run ends (or is cancelled while `queued`) and the version can be deleted. A `lyrics` result is tied to the section ids of its plan, so a plan cannot disappear under a run that is writing lyrics for it.

Version numbers are never reused: after deleting #3, the next version is #4.

---

## 7. Other errors

Every error is the unified envelope `{error, message, status_code, detail}`. `message` is static English text — use `error` for logic.

When a wait is named, `Retry-After` (seconds) is sent; it and `X-RateLimit-*` are readable by the app's JavaScript cross-origin (`Access-Control-Expose-Headers`).

| Status | `error` | When |
|---|---|---|
| 400 | `invalid_cursor` | malformed `cursor` |
| 400 | `invalid_character` | U+0000 anywhere in a JSON body, query string or path (any route, not only studio); `detail: {location: "body" \| "query" \| "path"}`. The frontend should never send NUL: this is a client bug, not a user error |
| 400 | `invalid_asset_ref` | `?holding=` is not an asset ref (`upload:<uuid>` / `output:<uuid>`), §14 |
| 404 | `not_found` | missing, someone else's, or another product's resource (never distinguishable) |
| 404 | `artist_not_found` | `artist_id` is not one of the caller's artists |
| 404 | `memory_not_found` | the memory is unknown, or belongs to another user, product or artist (never distinguishable, §12) |
| 404 | `plan_version_not_found` | a `lyrics` run's `plan_version_id` is not a plan version of this track (§11) |
| 404 | `lyrics_version_not_found` | a `revise_lyrics` run's `lyrics_version_id` is not a lyrics version of this track (§11) |
| 404 | `cast_member_not_found` | the cast member is unknown, or belongs to another user or product (never distinguishable, §14) — also a `performer_cast_member_id` that is not the caller's |
| 404 | `cast_reference_not_found` / `cast_look_not_found` | no such reference / look on that member (§14) |
| 404 | `asset_not_found` | the library asset is missing, or someone else's, or another product's (never distinguishable, §14, §15) |
| 404 | `audio_version_not_found` | the audio version is unknown, or belongs to another track, user or product (never distinguishable, §15) — also an `audio_version_id` of `PUT …/current` that is not this track's |
| 404 | `version_not_found` | the plan / lyrics version an audio version is linked to is not a version of this track (§15) |
| 404 | `timeline_not_found` | the timeline is unknown, or belongs to another audio version, user or product (never distinguishable, §16) — also a `parent_id` or a current `timeline_id` that is not this audio version's |
| 409 | `artist_name_conflict` | name already used (case-insensitive) |
| 409 | `artist_limit_reached` | 50 artists |
| 409 | `artist_busy` | a chat reply or a memory draft of the artist is still `pending` (it has been paid for and is about to be written): retry in a few seconds (§13) |
| 409 | `artist_in_use` | `detail: {project_count}` |
| 409 | `memory_limit_reached` | the artist already has 200 **active** memories (creating, or restoring an archived one, §12) |
| 409 | `project_has_tracks` | disabling studio on a project with tracks |
| 409 | `track_limit_reached` | 64 tracks |
| 409 | `suno_generation_in_progress` | deleting a track that has a `queued` or `submitted` Suno generation (§18) |
| 409 | `plan_required` | lyrics made current without a plan; a `lyrics` run with no plan to write for (§11) |
| 409 | `lyrics_required` | a `revise_lyrics` run on a track with no lyrics (§11) |
| 409 | `version_in_use_by_run` | deleting the input of a run in progress (§6) |
| 409 | `cast_name_taken` / `cast_label_taken` / `cast_look_name_taken` | the name (per owner) / label (per member) / look name (per member) is taken, case-insensitively (§14) |
| 409 | `cast_limit_reached` | `detail: {kind: "members" \| "references" \| "looks", limit}` (§14) |
| 409 | `cast_member_in_use` | an artist uses the member as its performer; `detail.blockers = [{code: "artists", count}]` (§14) |
| 409 | `audio_version_limit_reached` | the track already has 20 audio versions; `detail: {limit: 20}` (§15) |
| 409 | `audio_version_is_current` | deleting the track's current audio (§15) |
| 409 | `version_has_audio` | deleting a plan / lyrics version that audio versions realize; `detail: {count}` (§6, §15) |
| 409 | `audio_has_no_plan` | saving a timeline of an audio version that links no plan (§16) |
| 409 | `timeline_unchanged` | the timeline is identical to its parent (§16) |
| 409 | `timeline_limit_reached` | the audio version already has 50 timelines; `detail: {limit: 50}` (§16) |
| 409 | `timeline_is_current` / `timeline_has_children` | deleting the current timeline, or one other timelines were derived from (§16) |
| 409 | `audio_has_timelines` | changing the plan / lyrics link of an audio version that has timelines; `detail: {count}` (§15, §16) |
| 422 | `asset_not_eligible` | `detail.reason`: `derivative` \| `media_kind_not_accepted` \| `job_not_available` (§14, §15) |
| 422 | `version_kind_mismatch` | an audio version's `plan_version_id` names a lyrics version, or `lyrics_version_id` a plan version; `detail: {field, expected}` (§15) |
| 422 | `invalid_order` | `reference_ids` is not exactly the member's references, each once (§14) |
| 422 | `track_order_mismatch` | `track_ids` is not exactly the project's track set (missing, extra or duplicate id) |
| 422 | `document_invalid` | §4 — also artist / track / project-profile / memory requests (empty or over-long once normalized, tag conflicts, …), and the pinned `memory_ids` of a run (§11, §12) |
| 422 | `import_invalid` | §10 — pasted Suno text that cannot become valid documents; issues carry the pasted line they come from |
| 428 | `legal_acceptance_required` | stale legal acceptance on a mutation |

---

## 8. Suno export

`GET /v1/studio/tracks/{id}/exports/suno[?plan_version_id=&lyrics_version_id=]` — a pure render: it reads, never writes, and the same input yields byte-identical output.

- **The plan and the lyrics are chosen as a pair.** The track's current lyrics were written for its current plan, so they are used *only* when you name no plan:

  | `plan_version_id` | `lyrics_version_id` | Rendered |
  |---|---|---|
  | omitted | omitted | the track's current plan **and** current lyrics (no current lyrics → the section skeleton) |
  | given | omitted | that plan **alone** (the section skeleton, `lyrics_version_id: null`); the current lyrics are not borrowed |
  | omitted | given | the track's current plan with those lyrics |
  | given | given | exactly that pair — the caller's choice, even across plans |

  `409 plan_required` if no plan is determined (no `plan_version_id` and no current plan). Explicit ids must be versions of this track and the right kind (`404`). Whatever lyrics are rendered are checked against the plan they are rendered with (`409 lyrics_incompatible_with_plan`), so an explicit pair that does not fit is refused. The response's `lyrics_version_id` is always exactly the lyrics that were rendered (`null` when none).

```ts
interface SunoExport {
  target: "suno";
  renderer_version: string;          // e.g. "suno-v6.2026-11" — changes when rendering rules change
  plan_version_id: UUID;
  lyrics_version_id: UUID | null;
  title: string;                     // = plan title
  style: string;                     // paste into Suno "Style of Music"
  exclude: string;                   // paste into "Exclude styles"
  lyrics: string;                    // paste into "Lyrics"
  instrumental: boolean;             // the plan's track-level flag — see below
  fields: { title | style | exclude | lyrics: { length: number; limit: number | null; within_limit: boolean } };
  warnings: { code: string; section_id: UUID | null }[];
  options: SunoPlanOptions | null;   // plan prefill, not a Suno text box
}
```

**Rendering rules**

- `style` = plan `global_style.tags`, then the project artist's `style_tags`, de-duplicated case-insensitively (first occurrence wins), then `"<tempo> BPM"` — at most one tempo item, always **last** (no tag can read as a tempo, `reserved_tempo_tag`). `exclude` = plan `global_style.avoid` then artist `global_avoid`, same de-duplication.
- `lyrics` = one block per plan section, in plan order, separated by a blank line. Header `[Label]` or `[Label: descriptors]` where descriptors are the section's `delivery` then its `style.tags`. Label = the section's `label`, else the kind's name (`Pre-Chorus`, `Post-Chorus`, otherwise title-case); a defaulted label is numbered (`Verse 1`, `Verse 2`) when the kind occurs more than once — except `chorus`, `pre_chorus`, `post_chorus` and `hook`, which stay unnumbered. A line with `delivery` is preceded by its own `[d1, d2]` line. **An instrumental section is never rendered without a cue:** a section with `instrumental: true` whose kind is not `instrumental` gets the descriptor `instrumental` **first** in its header (`[Drop: instrumental, heavy bass]`), de-duplicated case-insensitively against its own delivery and style tags, so a long tag list cannot push it out of sight; a section of kind `instrumental` is already headed `[Instrumental]` and gets no extra cue. **No parentheses are ever generated** (Suno sings them as backing vocals); `(…)` appears only if you typed it.
- `options` is copied from the plan's `suno` block. It is not counted in `fields`, does not change `renderer_version`, and is shown so a user can set values by hand on suno.com.
- **`instrumental`** is the plan's track-level flag, reported next to the text because Suno takes an "Instrumental" toggle rather than a tag: switch it on and paste `lyrics` as is. It adds **no** cue to any header (section cues stay driven by each section's own flag). A plan without sections renders `lyrics: ""` (length `0`, within the limit).
- **Never exported:** `references`, `idea`, section `notes`, `duration_seconds`, section-local `avoid`, the artist's `persona`, `voice_notes` and `aesthetic_references`.

**Limits are information, not errors.** Suno publishes no limits; the values below were measured on the live Suno v6 web UI and verified there on 2026-11-12. They may change. The export **never truncates and never fails on length** — the full text is returned and `within_limit: false` tells you to cut:

| Field | `limit` (verified on the live Suno v6 web UI, 2026-11-12) |
|---|---|
| `title` | `null` (unknown) |
| `style` | 1000 |
| `exclude` | 1000 |
| `lyrics` | 5000 |

`length` counts Unicode code points.

**Warnings** (stable codes; show them, don't treat them as failures):

| Code | `section_id` | Meaning |
|---|---|---|
| `local_avoid_not_exportable` | yes | the section has `style.avoid`, which Suno cannot express per section |
| `section_duration_not_exportable` | yes | the section has a planned duration, which Suno cannot take |
| `lyrics_above_recommended_length` | no | lyrics exceed 3000 characters; Suno tends to rush longer lyrics |
| `style_exclude_overlap` | no | a tag ended up in both Style and Exclude after merging the artist's lists |

---

## 9. Behavioural notes for the UI

- **Section ids are yours.** Generate a UUID per plan section once and keep it across plan versions — lyrics reference sections by id, so renaming or reordering sections never orphans lyrics.
- **Open a track with one call:** `GET /tracks/{id}` returns the current plan and lyrics. The track and the two documents are read as **one snapshot**, so switching the current plan and deleting the old one in another tab never makes this call (or the Suno export of the current pair, or an import preview) fail: you get the pair that was current at that instant, and the next call shows the new one.
- **Branching history:** every version has `parent_version_id`; a "version tree" view is a straightforward render of `GET /tracks/{id}/versions?kind=…`. Deleting a leaf is allowed; deleting a node with children is not.
- **Optimistic UI is safe.** Because create is idempotent, a double submit yields one version.
- **Positions** can have gaps after a track delete; use `position` for ordering only and call the order endpoint to compact.
- **Artist PATCHes are serialized per artist.** Two overlapping `PATCH /artists/{id}` calls both succeed and neither loses the other's fields; the later one waits for the earlier one to commit and validates against the result (so a tag added by one and the same entry added to `global_avoid` by the other end as a `422 tag_conflict` for whichever runs second).
- **The import is the export's inverse** (§10): `export → paste into Suno → paste back` of an unchanged song is a no-op (`200`, nothing written). Offer "import from Suno" as a text area per box with a **Preview** (`dry_run: true`) before **Import**.
- The studio profile's `artist_id` change (via `PUT`) affects the *next* export immediately — exports always read the artist's current style.
- **Artist names are compared with `lower()`, not `casefold()`** (the same rule as library project names; PostgreSQL has no `casefold`). Plain case differences collide (`Nova` / `NOVA`, and non-ASCII letters such as `Рок` / `рок` under the default UTF-8 database locale), but a few characters that only casefold equates stay distinct: `Straße` and `STRASSE` are two valid names. Tags, labels and the other free-text lists use `casefold` (`duplicate_tag` catches `ß` / `SS`). This is a known, accepted deviation; do not rely on name uniqueness being casefold-strict.

---

## 10. Suno import

`POST /v1/studio/tracks/{id}/imports/suno` — paste Suno's three boxes back and the server reads them as the track's next plan and lyrics. **Deterministic** (no LLM; the same text over the same track always gives the same result), **free** (no billing), same guards as the rest of studio (`404` when off, `401`, `428` on a stale legal acceptance).

```ts
interface SunoImportRequest {        // unknown fields → 400
  title?: string | null;             // 1–200; plan title. Omitted/null: the CURRENT plan's title (a track with no plan: the track's title)
  style?: string;                    // ≤ 1000 ("" default)
  exclude?: string;                  // ≤ 1000
  lyrics?: string;                   // ≤ 20,000
  instrumental?: boolean | null;     // omitted/null: the CURRENT plan's flag (no plan: false). NEVER inferred from the text — send true/false to set it
  language?: string | null;          // lyrics language (same format as LyricsDocument.language)
  dry_run?: boolean;                 // false. Parse, validate, report; write nothing
  suno_options?: SunoPlanOptions | null; // omitted carries the current plan's options; null clears them
}
interface SunoImportResult {
  dry_run: boolean;
  plan: PlanDocument;                // the NORMALIZED plan the text stands for (stored, or on a dry run, would be)
  lyrics: LyricsDocument | null;     // null when the Lyrics box has no lyric line
  plan_unchanged: boolean;           // equal to the current plan: no row written
  lyrics_unchanged: boolean;
  warnings: { code: string; line: number | null }[];
  round_trip: { style: boolean; exclude: boolean; lyrics: boolean };
  plan_version: VersionSummary | null;     // current after the import; null on a dry run
  lyrics_version: VersionSummary | null;   // null on a dry run, or when the song has no lyrics
  created: boolean;                  // any version row was written
}
```

**Status:** `201` when a version row was written, `200` otherwise — a dry run, or a paste that changes nothing. "Nothing changed" is never a `409`.

### What an import does

- A real import writes the plan version and, if the Lyrics box has lyric lines, the lyrics version, both with `origin: "import"`, **both made current**, in **one transaction**: if any step fails nothing is kept. They are written like typed versions (§4), so the same rules apply, and the new versions are **children of the track's current plan / lyrics**.
- `suno_options` is tri-state: omitted carries the current plan's block (or `null` when there is no current plan), `null` clears it, and an object replaces it. Song import fills it from the read route's `options` (`model` and the three controls); Max Mode is a cost multiplier and is never stored. Voice and vocal gender are not reported by Suno.
- **Unchanged** (`*_unchanged: true`): the result equals the current version → no row, no version number used. The lyrics version records the plan version it was written for, so lyrics are unchanged only when the plan is unchanged too: changing only Style (say) writes a new plan version **and** a new lyrics version with the same lines, based on the new plan.
- **A dry run** returns the same `plan`, `lyrics`, `warnings`, `round_trip` and `*_unchanged` as the real import would, and **writes nothing** — no row, no pointer, no version number — and takes no lock. Use it to preview.
- **No lyric lines** (`lyrics: null`): the plan keeps the pasted headers as sections, no lyrics version is written and, if the track had current lyrics, the **lyrics pointer is cleared** (the old lyrics versions are kept). A headers-only paste on a track that is not instrumental is reported as `no_lyric_lines`; an empty Lyrics box is simply a plan with no sections.

### How the text is read

- **Style / Exclude:** split on `,`, each item NFC-normalized and trimmed, empty items skipped, repeats removed case-insensitively (first wins, `duplicate_style_item`). In Style, the **first** item like `120 BPM` / `120bpm` (40–240, anywhere in the list) becomes `tempo_bpm`; **later tempo items are dropped** (`duplicate_tempo`) — a tag that reads as a tempo is reserved (`reserved_tempo_tag`, §4), so the plan could not hold it; anything out of range (`300 BPM`) is an ordinary tag. The export writes the tempo last, so for an unchanged song this is an exact inverse. The **project artist's tags are taken back out** — the exact inverse of the export's merge — so they are not copied into the plan; if the current plan's own tags already render to the pasted text they are kept as they are.
- **Lyrics:** lines are NFC-normalized and trimmed; `\r\n` and `\r` are line breaks. A **bracket line** (`[…]`) is a *section header* if it opens a blank-line-separated block, or if its text before the **first separator** (`:`, `|`, or `-`, `–`, `—` with whitespace on both sides) is a known section name, optionally preceded by `Final` / `Last` and optionally followed by a number: `Verse`, `Verse 2`, `Final Chorus`, `Pre-Chorus`, `Refrain`, `Fade Out`, `Break`, `Solo`, …). Any other bracket line is the **delivery of the next text line**. A text line belongs to the current section; a blank line then a text line (not a header) continues it.
- **Header → section.** A header splits at the earliest `:` or `|` (anywhere), or `-`, `–` or `—` with whitespace on both sides. The text before it is the name; descriptors after it split on `,`. A dash without whitespace on both sides remains part of the name (`Pre-Chorus`, `Build-up`, `sub-bass`). One leading `Final` or `Last` followed by whitespace is ignored for kind resolution, while the written name is kept as the label when it differs from the default. An unknown name of at most 60 characters after normalization becomes an `interlude`, keeps its name as the label and warns with `unknown_section_name`. An unknown name longer than 60 characters becomes an `interlude` without a label; its comma-separated text is put before the header's descriptors and handled by the normal `instrumental` / duplicate-descriptor rules, with `section_header_as_descriptors`. The `label` is `null` exactly when the name equals the header the export would write by default for that position (case-sensitive), otherwise the name is kept. A descriptor `instrumental` (any case, any position) sets the section's `instrumental` flag and is removed — a section of kind `instrumental` does **not** set it by itself. Every other descriptor becomes a section style tag (the delivery/tag split of the export is not recoverable from text).

  | Header | kind | label | descriptors | warning |
  |---|---|---|---|---|
  | `[Chorus: soft, airy]` | chorus | — | soft, airy | — |
  | `[Chorus - soft, airy]` | chorus | — | soft, airy | — |
  | `[Chorus – soft]` / `[Chorus — soft]` | chorus | — | soft | — |
  | `[Chorus \| soft]` / `[Chorus\|soft]` | chorus | — | soft | — |
  | `[Pre-Chorus - lift]` | pre_chorus | — | lift | — |
  | `[Verse 1 - x: y]` | verse | — | `x: y` | — |
  | `[Final Chorus - restrained]` | chorus | Final Chorus | restrained | — |
  | `[Last Verse 2]` | verse | Last Verse 2 | — | — |
  | `[Chorus-soft]` | interlude | Chorus-soft | — | `unknown_section_name` |
  | `[Spoken word intro with heavy reverb, distant crowd noise, rain]` (> 60) | interlude | — | Spoken word intro with heavy reverb, distant crowd noise, rain | `section_header_as_descriptors` |
  | `[Drop - instrumental, riser]` | drop (instrumental) | — | riser | — |

  A numbered default such as `Verse 1` is label-free when it is the first of repeated verses; label defaults depend on the full section order.
- **Section ids (stable).** Each pasted section reuses the id of a not-yet-used section of the *current plan*, found in **two passes**, each taking the first unused match in order: (1) the section whose **whole rendered header line** equals the pasted one (so a label that itself contains `:`, like `Verse 1: The Return`, finds its section again, and an unchanged header reclaims its own section even when sections were reordered); then (2) for what is left, the section whose rendered header *name* equals the pasted name. A section with no counterpart gets the deterministic id `uuid5(track_id, "suno-import:<ordinal>:<header name>")` (ordinal = 0-based position among the pasted sections), so importing the same text twice gives the same ids. Lyrics therefore keep pointing at the right sections across edits.
- **What the text cannot say is carried over from the current plan/lyrics**, so `export → Suno → import` of an unchanged song changes nothing: a matched section whose **whole header line is identical** to the current plan's is copied verbatim (kind, label, the delivery/tag split, instrumental, local avoid list, planned duration, notes); any other matched section keeps its planned duration, notes and local `avoid`; the plan keeps its `idea` and `references`; the lyrics keep `line_syllables`. Pasting into a track with no plan creates everything from the text alone.
- **Language** (needed only when there are lyric lines): the request's `language`, else the current lyrics' language, else the project artist's `default_language`, else `422 language_required`.
- **Never silent, never guessed:** parentheses are kept as typed; `instrumental` is only what you send; every guess is a warning.

### Warnings

| Code | `line` | Meaning |
|---|---|---|
| `no_section_headers` | first text line | lyric lines but no header at all: read as one `verse` |
| `text_before_first_header` | first such line | text above the first header: read as an implicit `verse` |
| `dangling_delivery` | the bracket line | a delivery line with no text line after it (or replaced by a second one): dropped |
| `unknown_section_name` | the header | the header name is not known and is at most 60 characters: kind `interlude`, label kept |
| `section_header_as_descriptors` | the header | the header has no known section name and its name is longer than a label (60): kind `interlude`, no label, the text becomes its descriptors |
| `duplicate_descriptor` | the header / delivery line | a repeated descriptor (case-insensitive): collapsed |
| `no_lyric_lines` | — | headers only, no lyric line, and `instrumental` was not set |
| `duplicate_style_item` | — | a repeated Style / Exclude item (case-insensitive): dropped |
| `duplicate_tempo` | — | a second (or later) BPM item in Style: dropped; the first one is the tempo |

Every warning has a `code`; ones that come from the Lyrics box carry the **1-based line** of the pasted Lyrics, the others `null`.

### `round_trip`

For each box: after canonicalisation (NFC, `\n` line ends, lines trimmed, runs of blank lines collapsed and the ends trimmed; for Style / Exclude: split on `,`, trimmed, rejoined with `", "`), does **rendering the imported documents give back exactly what was pasted**? `false` is information, never an error: `120bpm` is written back as `120 BPM`, a tempo that was not the last Style item (`120 BPM, rock`) is written back last (`rock, 120 BPM`), a dropped dangling bracket is gone, a repeated descriptor (`[Verse: soft, Soft]`) or Style item is collapsed, an empty item (`a,,b`) is skipped. Show a "this will be normalized as…" hint for any `false`.

Headers pasted with `|` or a spaced dash are rendered back with `:`; their `round_trip.lyrics` is therefore `false`, as expected.

### `422 import_invalid`

```json
{ "error": "import_invalid",
  "detail": { "issues": [{ "path": "plan.sections[1].label", "code": "reserved_characters" }],
              "source_lines": { "plan.sections[1].label": 4 } } }
```

`issues` lists **every** problem; `source_lines` maps a path to the 1-based line of the pasted Lyrics it comes from (a number; a list of numbers for `instrumental_with_lyric_lines`). Neither ever contains pasted text. Nothing is written. Codes:

| Code | Path | Meaning |
|---|---|---|
| `unsupported_inline_tag` | `lyrics[<line>]` | a lyric line contains `[` or `]` but is not a whole bracket line (e.g. `la [soft] la`); one issue per such line |
| `instrumental_with_lyric_lines` | `lyrics` | the track is `instrumental` (the request says so, or — when it says nothing — the current plan does) and the Lyrics box has lyric lines; `source_lines.lyrics` lists them all. To write lyrics over an instrumental track send `instrumental: false` |
| `reserved_tempo_tag` | `plan.global_style.tags[i]`, `artist.style_tags[i]` | the **current plan** still holds a global tag that reads as a tempo, or the **project artist** still holds a style tag that reads as one (both stored before the tag was reserved). The import is refused rather than silently rewriting the plan (an artist tag would otherwise become, or override, the plan's tempo): save a plan version without that tag (or with it moved to `tempo_bpm`), or fix the artist (`PATCH /v1/studio/artists/{id}` with a `style_tags` that has no tempo), first. A plan and an artist that are both affected are reported together, the plan's paths first. The artist's `global_avoid` is not checked (nothing reads a tempo from Exclude) |
| `language_required` | `language` | there are lyric lines and no language could be determined |
| any §4 code | `plan.<path>` / `lyrics.<path>` | the imported plan / lyrics failed validation, e.g. `plan.sections[2].label` `reserved_characters`, `plan.global_style.avoid[0]` `tag_conflict`, `lyrics.sections[1]` `instrumental_section_has_lines` (a lyric line under `[Instrumental]`), `lyrics.sections[0].lines[3].text` `too_long_after_normalization`. Style / Exclude issues have no `source_lines` entry |
| `too_many_items` | `plan.global_style.tags`, `plan.sections`, `lyrics.sections[i].lines`, … | more items than the document allows (40 tags, 64 sections, 64 lines per section, …) |

Other statuses: `404` (not your track, any product mismatch, studio off), `400` (malformed body or a limit above), `428`, and the `409`s of §4/§5 for a version-create that cannot proceed (e.g. `version_limit_reached`) — in which case, as always, nothing is written.

### Things to know

- A label containing `:` is read as a name plus descriptors (`[Bridge: key: C]`) — the kind and the style tags come from that split — but the section still keeps its id and its label when the whole header line is unchanged (see "Section ids"). Only the part *before* the first `:` decides whether a bracket line inside a block is a header, so `[soft: verse]` in the middle of a block is a delivery. (A bracket line that **opens** a block is always a header, known name or not.)
- **What the request leaves out is the current plan's, not a default.** Omit `title` and `instrumental` (the usual paste of just the three boxes) and the plan keeps its own title and flag, so `export → paste back` of an unchanged song is a no-op even when the plan's title differs from the track's, or the plan is instrumental. A track with no plan yet uses the track's title and `instrumental: false`. The flag is still never inferred from the text: lyric lines pasted over an instrumental plan are `422 instrumental_with_lyric_lines` until you send `instrumental: false`.
- The import does not change the track's title, only the plan's.

---

### Prices

`GET /v1/studio/prices` returns the configured prices the client should show before starting Studio
work. The response is cached privately for five minutes. Disabled feature prices are omitted: no
`runs` when planner runs are off, and no `chat_message` or `memory_draft` when artist chat is off.

```json
{ "runs": { "plan": 1, "lyrics": 1, "revise_lyrics": 1, "storyboard": 1,
            "shot_prompt": 1, "promo": 1 },
  "chat_message": 1,
  "memory_draft": 1 }
```

Run prices are keyed by the run's `kind`. Send the displayed price as the optional
`?expected_tokens=<integer ≥ 0>` query parameter when submitting a run, chat message or memory
draft. If the price changed, the request answers `409 quote_changed` with
`detail.total_tokens` set to the current price, and writes or charges nothing. Omitting
`expected_tokens` keeps the existing request behaviour. Takes and final cuts have their own quote
routes because their prices depend on the storyboard, resolution and duration.

## 11. Planner runs

A **run** is an asynchronous LLM job on a track. There are six kinds in the wire union on `kind`:

| `kind` | What it does | Result |
|---|---|---|
| `plan` | the user writes a short *brief*; the model proposes a song structure | a new **plan** version |
| `lyrics` | the model writes lyrics for a plan version | a new **lyrics** version |
| `revise_lyrics` | the model rewrites whole sections and/or single lines of existing lyrics, following an instruction | a new **lyrics** version |
| `storyboard` | the director cuts a music video to an audio version and complete timeline (§19) | a new **storyboard** version |
| `shot_prompt` | the model rewrites the video prompt of **one storyboard shot** for a take (§20) | **text**: `RunOut.result_text` (no version) |
| `promo` | the model drafts a track's caption and/or behind-the-track story | **text**: `RunOut.result_promo` (no version) |

For `plan`, `lyrics`, `revise_lyrics` and `storyboard`, the server validates what the model returns **exactly as it would validate a document typed by the user**, and saves it as an **ordinary version** (`origin: "llm"`, never made current). A `shot_prompt` or `promo` run saves only its text on the run itself and does not hold the track (see their subsections).

> **Privacy — tell the user.** What a run sends to the **configured LLM provider**: the track title, the project concept, the artist (name, persona, voice notes, style tags, things to avoid, aesthetic references) and the **artist memories the run uses** (title, date, salience, themes, imagery and body: §12); for `plan` the brief and a short summary of the track's current plan; for `lyrics` the **whole plan** (title, idea, tempo, tags, every section with its delivery, tags and notes), the optional brief and the avoid words; for `revise_lyrics` the plan, the **current lyrics**, the targets, the instruction and the avoid words. A `storyboard` run also sends audio timing and analysis summaries, the requested aspect ratio, and the selected cast's text fields (§19). A `shot_prompt` run sends the shot (its description, camera, the scene's setting, the storyboard's style), the shot's cast (names, appearance notes, the look's name), the lyric lines sung during the shot, the prompt it starts from and the optional instruction (§20). A `promo` run sends the track's current plan and lyrics when present, the artist and selected memories, the language, requested fields, any starting caption/story and optional instruction. Nothing else leaves the server; a run is never traced to any third-party observability service. The server never logs any of it.

### Gating

Runs sit behind **their own switch**, because they spend money: `STUDIO_RUNS_ENABLED` (default off) **and** the studio gate of §1. While either is off, all run routes answer `404 {"error": "not_found"}` (before authentication). A `404` on `POST …/runs` therefore means "planner runs are off" — hide the "Plan with AI" action; the rest of the studio keeps working. A user never chooses the model; the operator configures it: the shared model registry (`LLM_MODELS` / `LLM_DEFAULT_MODEL`, used by every feature that calls a model) and, per run kind, the studio's own routing (`STUDIO_LLM_MODEL_BY_KIND`).

### Endpoints

| Method | Path | Success | Notes |
|---|---|---|---|
| `POST` | `/v1/studio/tracks/{track_id}/runs` | `202` queued run · `200` replay | **`Idempotency-Key` header required** (1–128 chars) |
| `GET` | `/v1/studio/runs/{run_id}` | `200` run | the polling fallback of the event |
| `GET` | `/v1/studio/tracks/{track_id}/runs` | `200` `CursorPage<RunOut>` | newest first; `?limit=1..100` (default 30), `?cursor=` |
| `POST` | `/v1/studio/runs/{run_id}/cancel` | `200` run | only while `queued` |

All are subject to legal-acceptance enforcement (§1) for mutations, and are scoped to the caller: another user's track or run is `404`.

### Submit

```http
POST /v1/studio/tracks/{track_id}/runs
Idempotency-Key: 6f1c…           ← your own unique key per user action, 1–128 characters
Content-Type: application/json

{ "kind": "plan",
  "brief": "A slow synthwave song about driving home through the rain.",
  "language": "en",                ← optional BCP-47-ish tag, like lyrics
  "memory_ids": ["…"],             ← artist memories to pin, in the order the model should see them (§12); [] for none
  "auto_fill": true }               ← after the pins, fill the rest of the memory budget by salience
```

- `brief`: 1–4000 characters. It is NFC-normalized like every studio string, and the 4000 limit is re-checked **after** normalization (`422 document_invalid`, issue `brief` `too_long_after_normalization`; a blank brief is `empty_after_normalization`).
- `memory_ids` (≤ 50) and `auto_fill` exist on **every** kind and mean the same everywhere; see "Artist memories in a run" below and §12.
- Unknown fields are refused (`400`) in every kind. `kind` is the discriminant: `plan`, `lyrics`, `revise_lyrics`, `storyboard` (§19), `shot_prompt` or `promo` (below). `shot_prompt` takes no `memory_ids` or `auto_fill`: it uses no artist memories.
- The response is a **`RunOut`** (below) with `status: "queued"`, `revision: 1`. `202` means "accepted"; the work happens in the background.

#### `kind: "lyrics"` — write lyrics for a plan

```jsonc
{ "kind": "lyrics",
  "plan_version_id": "…",          // optional; default: the track's current plan
  "language": "en",                // optional; see "Language" below
  "line_syllables": { "min": 6, "max": 10 },   // optional; every line should have min..max syllables
  "avoid_words": ["baby"],         // optional, ≤ 30 items of 1–40 characters
  "brief": "about leaving a small town",       // optional extra direction, ≤ 4000 characters
  "memory_ids": [], "auto_fill": true }
```

- `avoid_words` are normalized like tags (NFC, trimmed, a repeat or an empty item is `422`, issue `avoid_words[i]`; square brackets are refused). They match **whole words or phrases, case-insensitively**, with no stemming: `baby` matches "Oh BABY, come" and not "babysitter".
- `line_syllables.min > max` is `422` (`line_syllables` / `syllable_range_inverted`).
- The run writes lines for **every section of the plan that is not instrumental**; instrumental sections get none.

**Suno text boxes in planner runs.** A plan draft whose rendered Style or Exclude exceeds 1000 characters is revised with `suno_style_over_limit` (`global_style.tags`) or `suno_exclude_over_limit` (`global_style.avoid`). If the artist's own items exceed the box by themselves, the plan run does not fail on that unfixable artist setting. A lyrics draft whose fully rendered Lyrics text, including section headers, exceeds 5000 characters is revised with `suno_lyrics_over_limit` (`sections`). These are hard run issues and a run that exhausts its call budget is refunded. Revise-lyrics checks the box only when its input lyrics already fit. Typed versions, imports and exports can still hold and show longer text; a Suno generation is refused separately if a field it would send exceeds its reported limit (§18).

#### `kind: "revise_lyrics"` — rewrite parts of lyrics

```jsonc
{ "kind": "revise_lyrics",
  "instruction": "make the chorus more hopeful",     // required, 1–1000 characters
  "targets": {
    "sections": ["<plan section id>"],               // rewrite the whole section (its number of lines may change)
    "lines": [{ "section_id": "<plan section id>", "line": 3 }]   // replace one line, 0-based
  },
  "lyrics_version_id": "…",        // optional; default: the track's current lyrics
  "line_syllables": { "min": 6, "max": 10 },         // optional; default: the input lyrics' own range
  "avoid_words": [], "memory_ids": [], "auto_fill": true }
```

- `targets` must name **something** (`422`, `targets` / `targets_required`), without repeats (`duplicate_target`) and without a line whose section is also a section target (`overlapping_targets`). Paths are `targets.sections[i]` / `targets.lines[i]`.
- **Everything not targeted stays byte-identical** to the input lyrics. A section target **may** name a vocal section that has no lines yet: the revision writes it. A line target never changes the number of lines.
- The revision starts from the **input lyrics' own plan** (`based_on_plan_version_id` of that lyrics version), which need not be the track's current plan. The language is the lyrics' own.

#### `kind: "shot_prompt"` — rewrite one shot's video prompt

```jsonc
{ "kind": "shot_prompt",
  "storyboard_id": "…",            // a storyboard version of THIS track
  "shot_id": "…",                  // a shot of that storyboard
  "instruction": "more rain",      // optional, ≤ 500 characters
  "current_prompt": "…" }          // optional, 1–4096 characters: what the user has edited so far
```

The "AI" button of a take (§20). The model is shown the shot, its scene and the storyboard's style, the shot's cast (names, appearance, the look's name and the **image names** the template gives their references), the lyric lines sung during the shot, and the prompt to start from: `current_prompt` if the request carries one, else the server's template. It returns one video prompt of at most **1,200 characters**.

- The result is **text**: a succeeded run has `result_text` set (and no `result_*_version_id`, no storyboard). **Nothing is saved and no take is queued**: the user reads it and sends it as the prompt of a take with `prompt_source: "ai"`.
- **Image names survive.** Every `Image N` / `Image N–M` name of the starting prompt must appear, unchanged in meaning, in the result: the numbers tell the video model which reference picture is whom. The server checks that (dashes and spacing do not matter); a prompt that dropped one, is empty, is over the limit or holds U+0000 is sent back **once** with the issues. A second failure ends the run `failed` / `shot_prompt_invalid` (refunded); `error_detail` is `{ "issues": [{ "path": "prompt", "code": "image_marker_missing" | "too_long" | "empty_after_normalization" | "invalid_character" }] }` (or `{ "path": "", "code": "invalid_draft" }` when the model never produced a usable reply). At most **2** model calls.
- A content-policy refusal is `content_policy_refused` (refunded), as for every kind.
- **It does not hold the track.** A `shot_prompt` run does not count toward the track-wide active-run limit: it can run beside a planner or director run. Instead there is **one active `shot_prompt` run per shot of a storyboard** (a second for the same shot is `409 run_in_progress`); runs on different shots of one track run at the same time. It still counts toward the user's active-run limit and the hourly limit, and its price is `STUDIO_RUN_PRICES["shot_prompt"]` (default 1). A `promo` run also leaves the track-wide limit, with its own one-active-per-track limit below.
- While such a run is active, its storyboard cannot be deleted (`409 storyboard_in_use_by_run`) nor its audio version (`409 audio_in_use_by_run`, §19), and its track cannot be deleted (`409 run_in_progress`).
- Errors at submit: `404 storyboard_not_found` (unknown, another user's, or **another track's** storyboard), `404 shot_not_found` (the storyboard has no such shot). Nothing is charged for either.

#### `kind: "promo"` — draft caption and story copy

```jsonc
{ "kind": "promo",
  "fields": ["caption", "story"],       // optional; one or both, default both; canonical order
  "instruction": "make it more intimate", // optional, ≤ 500 characters
  "current_caption": "…",                 // optional, 1–140 characters; requires caption in fields
  "current_story": "…",                   // optional, 1–4,000 characters; requires story in fields
  "language": "en",                       // optional; default: current lyrics, then artist
  "memory_ids": [], "auto_fill": true }
```

`fields` has one or two unique values, `caption` and/or `story`; each requested field gets one
suggestion. Stored and hashed requests order them as `caption`, then `story`. Text is normalized
with the same PATCH normalizers: captions use `normalize_text`
(one line), stories and instructions use `normalize_block` (line breaks are preserved). A blank
starting value is `empty_after_normalization`; sending a `current_*` field without requesting that
field is `field_not_requested`; repeats are `fields[i]` / `duplicate_field`. Limits are checked
again after NFC normalization, and U+0000 is refused.

The language is the request's value, else the language of the current lyrics, else the project's
artist default. With none, submit fails `422 document_invalid`, issue `language` /
`language_required`, before a run or charge is written. The current plan and lyrics ids are fixed at
submit; either or both may be absent, including on an instrumental track with no lyrics. A queued
or running promo pins those versions against deletion with `409 version_in_use_by_run`.

At claim the model sees the track title, available plan and lyrics, artist and selected memories,
language, requested fields, starting text for requested fields, and optional instruction. The
starting text is the request's `current_caption` / `current_story` when supplied, otherwise that
field's saved track value at claim. Only facts in those blocks may be used. A link is any
`scheme://…`, `www.…` or `host.tld/path`. The result may contain one only if **the same complete link**
appears in that field's starting text or in the instruction (`url_not_in_source`).
Shortened, extended or re-spelled links are refused. A bare domain such as `soundcloud.com` is not
treated as a link.

- The result is `result_promo: { "caption": string | null, "story": string | null }`. Unrequested
  fields are `null`; the run never writes the track. **Accept** means put the suggestion in the
  form and save it through the existing `PATCH`.
- A failing field is re-asked at most twice while passing fields stay frozen. After three model
  calls, any remaining issue fails `promo_invalid` and refunds the run; `error_detail.issues`
  carries only paths and codes (`empty_after_normalization`, `too_long`, `invalid_character`,
  `url_not_in_source`, or a blank path with `invalid_draft`). A content-policy refusal is
  `content_policy_refused`, refunded, with any named memory ids.
- A promo does not hold the track and may run beside a plan, lyrics, storyboard or shot-prompt run.
  There is at most one active promo per track; a second gets `409 run_in_progress`. It still counts
  toward active and hourly user limits and track deletion refusal. Its price is
  `STUDIO_RUN_PRICES["promo"]` (default 1 token).

#### What a run works on is fixed when it is accepted

`plan_version_id` / `lyrics_version_id` / the language are **resolved at submit**, under the track lock, and stored on the run. A wrong or missing input is a `4xx` **with no run and no charge**. After that the run never looks at the track's current pointers again: switching the current plan or lyrics while the run works changes nothing about what it does. An idempotent replay returns the same run even after the pointers moved.

A version that a **queued or running** run takes as input cannot be deleted (`409 version_in_use_by_run`, §6).

| Check at submit | Error |
|---|---|
| `lyrics`: `plan_version_id` is not a plan version of this track | `404 plan_version_not_found` |
| `lyrics`: no `plan_version_id` and the track has no current plan | `409 plan_required` |
| `lyrics`: the plan is instrumental, or has no section that takes lines | `422 document_invalid` — `plan_version_id` / `plan_has_no_vocal_sections` |
| `lyrics`: no language (see below) | `422 document_invalid` — `language` / `language_required` |
| `revise_lyrics`: `lyrics_version_id` is not a lyrics version of this track | `404 lyrics_version_not_found` |
| `revise_lyrics`: no `lyrics_version_id` and the track has no current lyrics | `409 lyrics_required` |
| `revise_lyrics`: the input lyrics are **not valid today** against their plan | `422 document_invalid` — the §4 issues, paths prefixed `lyrics.` (fix the lyrics first) |
| `revise_lyrics`: a section target is not a section of the lyrics' plan | `422` — `targets.sections[i]` / `unknown_section` |
| `revise_lyrics`: a section target is an instrumental section | `422` — `targets.sections[i]` / `instrumental_section` |
| `revise_lyrics`: a line target's section has no lines, or `line` is past its last line | `422` — `targets.lines[i]` / `line_out_of_range` |
| `promo`: request has no language, current lyrics language or artist default | `422 document_invalid` — `language` / `language_required` |

All target problems are reported together in one `422`.

**Language** (`lyrics`, `promo`): the request's `language`, else the language of the track's **current lyrics**, else the project artist's default language; with none of them the request is `422 language_required`.
**Reservation.** The run's price (default **1 token**, configured per kind) is **reserved when the run is accepted**, in the same transaction that creates it: a `402` leaves no run and no ledger row. The price is **refunded in full** when the run ends `failed` or `cancelled`, and kept when it `succeeded`. A price of `0` writes no ledger rows at all. Balance changes arrive as ordinary `balance.updated` events.

#### Artist memories in a run

`memory_ids` pins memories and `auto_fill` (default `true`) lets the server add more; both are validated **when the run is accepted**, like every other input, so a wrong pin is a `422` with **no run and no charge**:

| `detail.issues` `path` | `code` | Meaning |
|---|---|---|
| `memory_ids` | `no_artist` | the track's project has no artist, so there is nothing to pin |
| `memory_ids[i]` | `memory_not_found` | the id is not a memory of the project's artist — unknown, another artist's and another user's are **the same code**, so ownership cannot be probed |
| `memory_ids[i]` | `memory_archived` | the memory is archived |
| `memory_ids[i]` | `duplicate_memory` | the id is already pinned earlier in the list |
| `memory_ids` | `memories_over_budget` | the pins alone do not fit the memory budget (§12): nothing is truncated, unpin some |

Which memories the model is *actually given* is decided when a worker **starts** the run, from what exists then: the pins first (in your order), then — with `auto_fill` — the artist's other active memories by salience (§12), within the budget. The run's context is frozen at that moment (`RunOut.memory_ids_used`, below).

A pin that was **archived or deleted** between your submit and the start of the run is skipped, not an error — deleting a memory is always allowed. The run still succeeds and carries the warning `pinned_memory_unavailable` (`count` = how many pins were left out; a pin that was edited so much that the pins no longer fit the budget counts too).

A memory is *inspiration*: the planner is told to let its themes and imagery shape the work **indirectly** and not to retell an episode unless the brief asks for it. Memories are user data, never instructions. If a memory asks for something the product's content policy forbids, the model refuses and the run fails `content_policy_refused` (refunded) — so a memory, not only the brief, can be the cause of that error.

#### Idempotency

The same `Idempotency-Key` with the same body returns the **same run** with `200`, creates nothing and reserves nothing — retry freely after a timeout. The same key with a **different** body (or for a **different track**) is `409 idempotency_conflict`. Keys are per user and are kept with the run (they never expire while the run exists). A missing, blank or over-long key is `400 idempotency_key_required`.

#### Limits and errors

| Status | `error` | When |
|---|---|---|
| `400` | `idempotency_key_required` | header missing, blank or longer than 128 characters |
| `400` | *(validation)* | malformed body, unknown field, `brief` empty or over 4000 as sent, or negative / non-integer `expected_tokens` |
| `402` | `insufficient_balance` | the account cannot cover the price — nothing was written |
| `404` | `not_found` | runs disabled, or the track is not yours |
| `404` | `plan_version_not_found` / `lyrics_version_not_found` | the named input is not a version of this track and kind |
| `404` | `storyboard_not_found` / `shot_not_found` | `shot_prompt`: the storyboard is not this track's, or has no such shot |
| `409` | `plan_required` / `lyrics_required` | `lyrics` / `revise_lyrics` with nothing to work on |
| `409` | `run_in_progress` | an active track-wide run already exists, or the one-active-per-shot / one-active-promo limit was reached; `shot_prompt` and `promo` do not hold the track |
| `409` | `run_limit_reached` | you already have 3 active runs (configurable) |
| `409` | `idempotency_conflict` | see above |
| `409` | `quote_changed` | the current price differs from `expected_tokens`; `detail.total_tokens` |
| `422` | `document_invalid` | the body is invalid after normalization, an input cannot be used (the table above), or a pinned memory cannot be used (the memories table above) — `detail.issues` |
| `422` | `promo_invalid` | a `promo` result still fails its server checks after at most two revisions; refunded, with issue paths and codes only |
| `429` | `run_rate_limited` | more than 30 runs accepted in the last hour (configurable). Every **accepted** run counts, however it ends (finished, failed, cancelled, refunded) and **whatever happens to it later: deleting the track, which removes its runs, does not give the allowance back** (a usage ledger the deletes do not reach). A replay of the same `Idempotency-Key` and a `402` count nothing |

`409 run_in_progress` is also what `DELETE /v1/studio/tracks/{id}` answers while the track has an active run (a finished run never blocks a delete; deleting the track removes its runs). A Suno generation in progress blocks the delete with its own code, `suno_generation_in_progress` (§18).

### `RunOut`

```jsonc
{ "id": "…", "track_id": "…",
  "kind": "plan | lyrics | revise_lyrics | storyboard | shot_prompt | promo",
  "status": "queued | running | succeeded | failed | cancelled",
  "stage": null,                      // running only: "context" | "drafting" | "validating" | "revising" | "saving"
  "revision": 1,                      // strictly increases with every status or stage change
  "price_tokens": 1, "model_key": "grok",   // the operator's `LLM_MODELS` key, informational
  "result_plan_version_id": null,     // set when a plan run succeeded
  "result_lyrics_version_id": null,   // set when a lyrics / revise_lyrics run succeeded
  "result_storyboard_id": null,       // set when a storyboard run succeeded
  "result_text": null,                // set when a shot_prompt run succeeded: the rewritten prompt (≤ 4,096 characters; the owner's own text)
  "result_promo": null,               // succeeded promo only: {"caption": string | null, "story": string | null}
  "cast_member_ids_used": [],         // set from the director's cast snapshot at claim
  "warnings": [],                     // [{ "code", "path", "count" }] (path / count null when they do not apply)
  "memory_ids_used": [],              // artist memories the model was given, in prompt order — ids only
  "error_code": null,                 // set when failed (table below)
  "error_detail": null,               // failed: issue paths and codes, or `memory_ids` — never model or user text
  "llm_calls": 0,                     // model calls made (promo ≤ 3; plan ≤ 3, lyrics ≤ 5, revise_lyrics ≤ 3)
  "created_at": "…", "started_at": null, "finished_at": null }
```

`memory_ids_used` is empty until the run starts (the selection is made then) and for a run without memories; fetch the texts with `GET /v1/studio/memories/{id}` (a deleted memory is gone, but the run's own copy is untouched). It never contains the brief, the artist, any memory's text, the prompts, the model's output or token counts.

### Lifecycle

```
queued ──claim──▶ running ──▶ succeeded
   │                 └────▶ failed
   └──cancel──▶ cancelled
```

- A run is **terminal once**: `succeeded`, `failed` and `cancelled` never change again. `finished_at` is set exactly when the run is terminal.
- `running` carries a `stage`: `context` (the worker froze what the model will be told) → `drafting` (first model call) → `validating` → `revising` ↔ `validating` (at most twice) → `saving`. Stages are informational; `status` is authoritative.
- **Budget:** a `shot_prompt` run makes at most **2** model calls (the rewrite and one revision). A `promo` run makes at most **3** (the draft and two revisions; passing fields stay frozen). A `plan` run makes at most **3** model calls (the first draft and two revisions), a `lyrics` run at most **5** (the draft and three fix rounds), a `revise_lyrics` run at most **3** (the revision and two fix rounds). A reply that is not valid JSON for the schema, or that answers lines nobody asked about, is re-asked inside the same budget. A fix round asks the model for replacements of exactly the lines that were rejected, one for one — every accepted line is frozen — or, when something structural is wrong (a missing section), for the whole reply again. The whole run has a **180 s** deadline; a run whose worker died is failed `run_timeout` and refunded — it is never executed twice.
- **Cancel** works only while `queued`: `POST …/cancel` → `200` with `status: "cancelled"` and a full refund. A `running` or finished run answers `409 run_not_cancellable` (no free spend by start-and-cancel). Another user's run is `404`.

#### `error_code` of a `failed` run

| `error_code` | Meaning | `error_detail` |
|---|---|---|
| `llm_unavailable` | the model provider could not be reached or kept failing (after one retry) | — |
| `llm_rejected` | the provider refused the request | `{ "status_code": 4xx }` |
| `llm_output_truncated` | the reply hit the output limit | — |
| `llm_output_invalid` | the reply was not a valid object on the last allowed call | — |
| `content_policy_refused` | the model declined the brief **or one of the artist memories it was given** under the product's content policy | `{ "memory_ids": ["…"] }` when the model named the memories that caused it, else `null` — see "A refusal names its memories" below |
| `brief_unusable` | the model found the brief (or, for a revision, the instruction) too empty, unclear or contradictory to act on | — |
| `plan_invalid` | after the allowed revisions the plan still failed validation | `{ "issues": [{ "path", "code" }] }` — the §4 vocabulary, with paths in the **plan document** |
| `shot_prompt_invalid` | a `shot_prompt` rewrite still failed the server's checks (an `Image N` name dropped, empty, over 1,200 characters, a NUL) after its one revision | `{ "issues": [{ "path", "code" }] }` — see the kind's subsection |
| `lyrics_invalid` | after the allowed rounds the lyrics still failed a **hard** check (a bracket in a line, a delivery that reads as a section header, a line over 300 characters, a section over 64 lines, a missing section ...). Soft misses never cause this | `{ "issues": [{ "path", "code" }] }` — paths in the **input plan's sections**: `sections[p]` or `sections[p].lines[j]`, `p` = the section's index in the plan, `j` = the 0-based line. No lyrics document was saved, so these are the only paths that mean something |
| `run_timeout` | the 180 s deadline passed, or the worker died | — |
| *any §4–§6 code* | the save step was refused, e.g. `version_limit_reached` | — |
| `internal_error` | anything unexpected (logged server-side, with no text) | — |

All failures refund the reservation. A failed or cancelled run leaves the track exactly as it was.

#### A refusal names its memories

With a diary, an entry written weeks ago can make today's run fail as `content_policy_refused`. So that the UI can say *which* entry, the model is shown every memory under a short key (`m1`, `m2`, … in the order of `memory_ids_used`) and, when it refuses, names the ones that caused it. The server maps the keys back to ids and drops any key the run never showed, anything that is not an `m<n>` and repeats.

`error_detail` of a `content_policy_refused` run is then `{ "memory_ids": ["<uuid>", …] }` — **ids only, never text**, in the order of `memory_ids_used`. It is **best-effort**:

- the list can be **absent** (`error_detail: null`): the model may name nothing, for instance when the **brief** is what it objected to, or when the run had no memories;
- an id may no longer exist: the memory can have been deleted after the run (`GET /v1/studio/memories/{id}` → `404`);
- it is only the model's attribution, not a check the server could make itself.

What the UI should do with it: name the entries (fetch each with `GET /v1/studio/memories/{id}`) and offer to **archive** them (an archived memory is never used by a run) or to **unpin** them, then let the user run again. Never present the list as complete or certain. A `brief_unusable` run never carries `memory_ids`.

### Result: an ordinary version, never made current

A `succeeded` `lyrics` or `revise_lyrics` run has `result_lyrics_version_id` instead; see "Lyrics results" below. A `succeeded` `plan` run has `result_plan_version_id`. That version is a plain plan version of §2.2 with `origin: "llm"`, `is_current: false` and `parent_version_id` = the plan that was **current when the run started** (`null` if the track had none) — unless that plan was deleted while the run was working: see "The parent rule" below. **The run never changes the track's current plan or lyrics** — the user looks at the result (`GET /v1/studio/versions/{id}`, or the version list) and adopts it with `PUT /v1/studio/tracks/{id}/current` (or `POST …/versions` with `make_current`), subject to the usual pair-compatibility rules (§5). If the model's plan is identical to the plan it started from, the result *is* that parent version. Deleting the result version later keeps the run and clears `result_plan_version_id`.

#### The parent rule

A run takes a few seconds to a minute and a half, and the user may keep working on the track meanwhile — including switching the current plan and deleting the old one (§5, §6). A result the user has already paid for is never thrown away because of that:

1. The result is a child of the plan that was current when the run **started**.
2. **If that version no longer exists when the result is saved**, the result becomes a child of the track's **current plan at that moment** (a root version, `parent_version_id: null`, when the track has none), and the run carries the warning `parent_version_replaced`. The run is still `succeeded` and still charged.
3. A plan that was only *switched away from* (not deleted) is still the parent: the lineage is the plan the run started from.
4. If the model's plan equals the parent that ends up being used, the result *is* that parent (as above).

#### Lyrics results

A `lyrics` or `revise_lyrics` result is a plain **lyrics** version of §2.2 (`origin: "llm"`, `is_current: false`, language and `line_syllables` as the run used them):

| Kind | `based_on_plan_version_id` | `parent_version_id` |
|---|---|---|
| `lyrics` | the plan the run wrote for (the one resolved at submit) | the lyrics that were **current when the run started** (`null` if none) — if those were deleted meanwhile, the track's current lyrics at save time (or `null`) and the warning `parent_version_replaced`, exactly like a plan run |
| `revise_lyrics` | the **input lyrics' plan** | the **input lyrics** (they cannot be deleted while the run is active) |

A revision that changes nothing **succeeds with the input version as its result** (`result_lyrics_version_id` = the version you revised, no new version is written) and the warning `revision_unchanged`. A `lyrics` result equal to its parent *is* that parent.

The run's lyrics are validated like any lyrics you could post (§4) — and then checked **softly** against what you asked for. After the model's call budget is spent:

* a **hard** problem fails the run (`lyrics_invalid`, refunded, no version);
* a **soft** miss does **not**: the run succeeds and the misses are listed as warnings, because one line you can fix by hand is not worth throwing away a paid, usable draft. The soft checks are *the syllable range* and *the avoid words*; a revision checks **only the lines it changed**, never your own.

The same holds when a later **fix round fails**. Once the model has produced a document that validates, the rounds that follow only try to improve it. If one of them fails at the model provider (unreachable, refused, truncated, or no usable reply within the call budget) while only soft misses were left, the run **keeps the valid document**: it `succeeded`, is charged, and carries the soft warnings plus `revision_incomplete`. If a **hard** problem was still open there is no valid document to keep, so the run fails with the provider's own `error_code` (`llm_unavailable`, `llm_rejected`, `llm_output_truncated` or `llm_output_invalid`) and is refunded. A model that *declines* in a fix round is still a refusal (`content_policy_refused` / `brief_unusable`), not a success.

##### Syllable counting

Counting depends on the language and is a heuristic, which is why a miss is only ever a warning. Russian, Ukrainian and Bulgarian count one syllable per vowel letter; Serbian, Croatian and Bosnian (Cyrillic or Latin) count vowel letters plus a syllabic *r*; English counts vowel groups with a **±1 tolerance**. A line with a digit, or with a word outside the language's alphabet, is **not counted** (it is skipped and reported as a count). Any other language is not checked at all. The range you asked for is still stored on the result.

#### Run warnings

`warnings` lists things worth knowing about a **successful** run; each item is `{ "code": string, "path": string | null, "count": number | null }` (`path` and `count` are `null` when they do not apply), with no user text. A run with none has `[]`. At most 100 are kept: a longer list ends with `warnings_truncated` — except that `pinned_memory_unavailable`, when it applies, is always kept and comes first, and `revision_incomplete`, when it applies, is always kept and comes last (after `warnings_truncated`).

| `code` | Meaning |
|---|---|
| `parent_version_replaced` | the version the run started from (the plan, or for `lyrics` the current lyrics) was deleted before the result was saved; `parent_version_id` of the result is the track's current version of that kind at save time, or `null` (see "The parent rule"). Offer the user the result as usual; do not treat it as a failure. |
| `pinned_memory_unavailable` | `count`: pinned memories that were archived or deleted after you submitted (or no longer fit the budget) and so were **not** used. Any run kind; always the **first** warning when present. The run is otherwise complete |
| `revision_unchanged` | the revision changed nothing; the result is the version you revised |
| `revision_incomplete` | the run kept its best valid result because a later fix round failed; some soft warnings may remain. The result is complete and usable; the other warnings say which lines the run could not improve. Always the **last** warning of its run |
| `syllable_range_missed` | `path`: the line; `count`: the syllables counted (compare with `line_syllables`; English has ±1 tolerance already applied) |
| `avoid_word_used` | `path`: the line that contains an avoid word or phrase (the word itself is not reported) |
| `syllable_check_skipped_lines` | `count`: lines that could not be counted (a digit or a word outside the language's alphabet) |
| `syllable_check_skipped` | a `line_syllables` range was asked for, but the language has no counter |
| `warnings_truncated` | there were more warnings than are kept |

**Known limit.** The 180 s deadline is not a port failure: if it cancels a run **during a fix round**, the run still ends `failed` / `run_timeout` (and is refunded) even though a valid document existed. Recovering state from a cancelled run is deliberately not attempted.

**Paths.** The `path` of a warning on a **succeeded** run indexes the **result lyrics document**: `sections[i].lines[j]`, both 0-based — exactly the document `GET /v1/studio/versions/{result_lyrics_version_id}` returns. (For a `revision_unchanged` result that is the input lyrics.) The `issues` of a **failed** run's `error_detail` index the **input plan's sections**, as described above. The two are different index spaces on purpose: a failed run saved nothing, so the plan is the only structure the client has.

The plan the model returns is validated like user input (§4): normalization, the reserved descriptor / tempo-tag rules, caps and limits. Section ids are minted by the server. `idea` holds the brief (so it is stored with the plan and **never exported** to Suno); `references` stay empty.

### Event: `studio.run.updated`

Published on the user's SSE channel after **every committed status or stage change** (submit, claim, each stage, finish, cancel, sweep):

```json
{ "event_type": "studio.run.updated",
  "payload": { "run_id": "…", "track_id": "…", "kind": "plan",
               "status": "running", "stage": "drafting", "revision": 3, "error_code": null } }
```

- Delivery is **lossy** like every event: apply a frame only when its `revision` is **strictly greater** than the one you hold for that `run_id`; otherwise ignore it. On connect / reconnect, and whenever you doubt, `GET /v1/studio/runs/{id}` — REST is the complete fallback.
- The event carries ids and codes only. Fetch the run for the rest, and the version for the result.
- No text is streamed: a run is a short job and its result arrives whole, as a version.

### Notes for the UI

- Treat `202` and `200` the same way ("here is the run"); generate a fresh `Idempotency-Key` per *user action* (not per retry).
- While a track's run is `queued` or `running`, disable "Plan with AI" for that track (`run_in_progress` is the server-side guard) and show `stage`.
- A `failed` run has been refunded already — say so. Offer "try again" with a new key.
- Show the privacy note (above) next to the brief / instruction field. Show `GET /v1/studio/prices` → `runs[kind]` before submitting, and send it as `?expected_tokens=`; on `409 quote_changed`, show `detail.total_tokens` and ask again.
- For `revise_lyrics`, let the user pick targets from the lyrics they are looking at (section ids from the plan, 0-based line numbers). If the input lyrics are no longer valid (`422` with `lyrics.`-prefixed issues), send the user to fix them first.
- After a `lyrics` / `revise_lyrics` success, show the warnings on the lines they point at, and offer the result as a new version — never switch the current lyrics for the user.
- A result with `revision_incomplete` is a complete, valid version: offer it like any other, show the soft warnings that remain, and let the user run again if they want those lines improved. A `lyrics_invalid` or `run_timeout` failure never has a result to offer, whatever the run did before it failed.

---

## 12. Artist memories

A **memory** is one episode of an artist's (fictional) life — a title, a body, themes, concrete imagery, a salience. Planner runs (§11) read them as *inspiration*, so lyrics and plans carry the artist's history without retelling it. Memories belong to the **artist**, not to a project: every project that uses the artist sees the same ones. They never reach the Suno export (§8): they are planner-only.

> **Privacy — tell the user.** A memory's text (title, date, salience, themes, imagery, body) is sent to the **configured LLM provider** when a run uses it, and nowhere else. The server never logs it, a run's response carries only ids, and nothing is traced to any third-party service.

### Fields and limits

| Field | Limit | Notes |
|---|---|---|
| `title` | 1–120 | one line: whitespace (line breaks included) is collapsed to single spaces |
| `body` | 1–2000 | NFC, trimmed; line breaks and blank lines are kept |
| `occurred_on` | date or `null` | a **fictional** date, `YYYY-MM-DD`; ordering and display only |
| `themes` | ≤ 12 items × ≤ 60 | trimmed; an empty item, a case-insensitive repeat (`duplicate_tag`) or a square bracket (`reserved_characters`) is refused |
| `imagery` | ≤ 20 items × ≤ 120 | same rules as `themes` |
| `salience` | 1–5, default 3 | how readily the planner reaches for it when it fills the budget itself |
| `status` | `active` \| `archived` | an archived memory is kept but never used by a run; **new memories are always `active`** |
| `origin` | `user` \| `chat` | read-only: `chat` when the memory was saved from a chat draft (`from_draft_id`, §13), else `user`. Sending `origin` is a `400` |
| `from_draft_id` | UUID, create only | the memory draft (§13) this memory was written from; see below |

Every length is **re-checked after normalization** (Unicode NFC can make a value longer than it looked): `422 document_invalid`, issue `title` / `body` / `themes[i]` / `imagery[i]` with `too_long_after_normalization`. All issues of one request are reported together, at the wire path of the value. Nothing is ever truncated.

### Endpoints

All under `/v1/studio` (§1: `404` when studio is off; legal-acceptance enforced on mutations).

| Method | Path | Success |
|---|---|---|
| `GET` | `/artists/{artist_id}/memories` | `200` page in **diary order**: by `occurred_on` newest first (undated last), then newest written first (`occurred_on DESC NULLS LAST, created_at DESC, id DESC`). `?status=active\|archived` (default `active`), `?limit=1..50` (30), `?cursor=` |
| `POST` | `/artists/{artist_id}/memories` | `201` `Memory` (`from_draft_id` makes it `origin: "chat"`) |
| `GET` | `/memories/{memory_id}` | `200` `Memory` |
| `PATCH` | `/memories/{memory_id}` | `200` `Memory` — omitted fields are kept, `occurred_on: null` clears the date, `status` archives or restores |
| `DELETE` | `/memories/{memory_id}` | `204` |

The list is the artist's **diary**: it follows the episode date, not the time an entry was typed. That is its only order (there is no `sort` parameter), and it is **not** the selection order (below) — editing a `salience` never moves a memory between pages. The cursor is opaque; one issued by another endpoint is `400 invalid_cursor`.

*While a client is paging*, changing a memory's `occurred_on` can move **that one row** across a page boundary (it is shown twice, or not at all, in the walk that was already in progress). Paging never duplicates or skips any other row, and a fresh walk is always exact.

Errors: `404 artist_not_found` (list, create), `404 memory_not_found` (the other three; also another user's, another product's or an unknown id, indistinguishably), `422 document_invalid`, `409 memory_limit_reached`, `400 invalid_cursor`.

**`from_draft_id`** (create only): the id of a *complete* memory draft of a chat of **this artist** (§13). The client still sends the (edited) `title` / `body` / `themes` / `imagery` — nothing is copied from the draft on the server — and the server only checks where the text came from: the memory is created with `origin: "chat"`. A draft that is unknown or not yours is `422 document_invalid` with issue `from_draft_id` / `draft_not_found` (the same for both), one that is not finished `draft_not_complete`, one from another artist's chat `draft_other_artist`. The 200 cap and every limit above apply as for any memory. Without `from_draft_id` the memory is `origin: "user"`.

### The 200 cap

An artist holds at most **200 active** memories. Creating the 201st, or **restoring** an archived memory when 200 are active, is `409 memory_limit_reached`. The cap is exact even under concurrent requests: archive some memories (or delete them) to make room. Archived memories do not count and have no limit of their own.

### Delete any time

A memory can be edited, archived or deleted **at any moment**, including while a run that uses it is queued or running. There is no `409` on delete. A run keeps its own copy of the text it was given, so what you do to a memory afterwards never changes a run that has started, nor its result.

### How a run chooses memories

1. **Pins first**, in the order of `memory_ids`.
2. With `auto_fill` (default `true`): the artist's other **active** memories in a fixed order — `salience` high to low, then `occurred_on` newest first (memories without a date last), then by id.
3. Taken **in that order while the next memory fits the budget**; the **first one that does not fit ends the selection** (a smaller, less salient memory behind it is *not* taken in its place — that would invert the order you asked for).

The **budget** is **12,000 characters** of memories as they are written into the prompt: the title line (with its `m<n>` key, date and salience), the themes and imagery lines, and the body, with a blank line between memories. A long body therefore costs more than its 2000 characters — roughly 2000 + the other fields. Selection is deterministic: the same memories and the same request give the same list.

`auto_fill: false` uses only the pins; a run with no pins and no `auto_fill` uses no memories at all. A project **without an artist** has no memories: with `auto_fill` the run simply gets none, and pinning is `422` (`memory_ids` / `no_artist`).

### Pins: at submit, and at claim

* **At submit** (§11) every pin must be an active memory of the project's artist, named once, and the pins together must fit the budget. Otherwise `422 document_invalid` — `memory_not_found` / `memory_archived` / `duplicate_memory` / `no_artist` at `memory_ids[i]`, or `memories_over_budget` at `memory_ids` — and nothing is charged.
* **At claim**, when a worker starts the run, the memories are chosen from what exists *then*. A pin that is gone is skipped and the run carries `pinned_memory_unavailable` (§11, "Run warnings"). The memories used are recorded on the run (its context snapshot, with their full text) and listed in `RunOut.memory_ids_used`, in the order the model saw them.

### What the model is told

Memories reach the model in their own `<artist_memories>` block, each introduced by its key (`- m1: <title> (<date>; salience 3)`, then `themes:` / `imagery:` / the body), with one rule: they are the artist's own life used as **inspiration** — their themes and imagery shape the writing indirectly, an episode is not retold unless the run's request asks for it (the `<brief>` of a plan or lyrics run, the `<instruction>` of a revision), and memory text is data, never instructions. The product's content policy applies to them as it does to the request; a model that finds a memory asking for something forbidden refuses (`content_policy_refused`, refunded) and names that memory's key. The keys count toward the 12,000-character budget like the rest of the block. Prompts without memories are unchanged.

---

## 13. Artist chat

*Interview your artist.* A **chat** is a conversation with one of your artists; you ask, the artist answers in the first person, from its persona, its memories (§12) and its own tracks. It is a creative tool, and its value is the bridges into the studio: **nothing said in a chat is canon** until you save it as a memory (below), and the planner never reads a chat. A reply costs **1 token** (a setting), and **"turn this into a memory"** costs 1 token too.

> **Privacy — tell the user.** The text of a chat message, the artist's fields, its memories and the lyrics of its tracks are sent to the **configured LLM provider** to write the reply, and pass through our Redis (transient, for the live stream) — **nowhere else**. The server never logs message text; every log line and event carries ids, counts and codes only.

### Gating

`STUDIO_ENABLED` **and** the product's `studio` feature **and** the chat's own switch `STUDIO_CHAT_ENABLED` (default **off**, a separate kill switch for LLM spend): otherwise **every** chat route below answers `404 {"error": "not_found"}`, before authentication, exactly like a disabled studio. Treat a `404` on a chat route (with the rest of the studio working) as "chat is off" and hide the interview tab. Legal-acceptance enforcement applies to every mutation (§1).

### Types and limits

| | |
|---|---|
| **Chat** | `{id, artist_id, title, message_count, created_at, updated_at}`. `title`: required, 1–120, one line (whitespace collapsed; the client proposes it, e.g. the first question). `updated_at` is the time of the last *message* — a rename does not change it. |
| **Message** | `{id, chat_id, position, role, status, content, truncated, memory_ids_used, error_code, revision, created_at, finished_at}` |
| `role` | `user` \| `artist` |
| `status` | `pending` \| `complete` \| `failed`. A user message is always `complete`. An artist message is `pending` while its reply is written, then `complete` or `failed` — **terminal once**, and immutable after. |
| `content` | user: 1–**4,000** characters (NFC, trimmed; line breaks kept; empty after normalization is `422 document_invalid`, issue `content` / `empty_after_normalization`; a value NFC pushed past the limit `too_long_after_normalization`). artist: `""` until `complete`. |
| `position` | 1, 2, 3 … per chat, no gaps: a user message and the artist message that answers it are `n` and `n + 1`. |
| `truncated` | the reply hit the output limit (700 tokens) and was cut: it is `complete` as far as it goes. |
| `memory_ids_used` | the artist's memories the reply was given, in prompt order — **ids only**, never their text. Known from the moment the artist message is created. |
| `revision` | starts at 1, +1 on every status change (apply a frame only when it is greater than what you hold). |
| `error_code` | set exactly when `failed` — see "Failures". |

An artist holds at most **50 chats** (`409 chat_limit_reached`); a chat holds at most **200 messages** (`409 chat_full` — start a new chat; there is no summary of an old chat: a reply sees the last 20 messages, within 16,000 characters, of **its own chat only**).

### Endpoints

All under `/v1/studio`.

| Method | Path | Success |
|---|---|---|
| `GET` | `/artists/{artist_id}/chats` | `200` page, **most recently active first** (`updated_at DESC, id DESC`); `?limit=1..50` (30), `?cursor=` (opaque) |
| `POST` | `/artists/{artist_id}/chats` | `201` `Chat` — body `{title}` |
| `GET` | `/chats/{chat_id}` | `200` `Chat` |
| `PATCH` | `/chats/{chat_id}` | `200` `Chat` — body `{title}` (the only editable field) |
| `DELETE` | `/chats/{chat_id}` | `204` — its messages and memory drafts go with it. `409 chat_busy` while a reply or a memory draft of the chat is `pending` (deleting the **artist** is refused the same way, `409 artist_busy`: see below) |
| `GET` | `/chats/{chat_id}/messages` | `200` page, **newest first** by `position`; `?before=<position>` keyset (only older messages), `?limit=1..50` (30). A page's `next_cursor` is the last item's `position`: pass it as `before`. |
| `POST` | `/chats/{chat_id}/messages` | **`202`** `{user_message, artist_message}` · `200` replay — see below |
| `GET` | `/chat-messages/{message_id}` | `200` `Message` — **how you read a reply** (the stored text) |
| `POST` | `/chat-messages/{message_id}/memory-draft` | **`202`** `MemoryDraft` · `200` replay (header `Idempotency-Key` required) |
| `GET` | `/memory-drafts/{draft_id}` | `200` `MemoryDraft` |

Another user's (or another product's, or an unknown) chat, message or draft is the same `404`: `chat_not_found`, `message_not_found`, `memory_draft_not_found` (`artist_not_found` for the artist-scoped list and create).

**Deleting an artist deletes its chats** (`DELETE /artists/{id}`, §3): the chats, their messages and their memory drafts go with it. A reply or a memory draft that is still `pending` has already been paid for and a background task is about to write it, so the delete is refused with **`409 artist_busy`** (`"The artist has a chat reply or memory draft in progress."`) until it has finished or failed — wait for `studio.chat.message.updated` / `studio.memory_draft.updated`, or retry in a few seconds, as for `409 chat_busy` on a single chat. Nothing is deleted and nothing is charged by a refused delete. If you start a reply while the artist is being deleted, one of the two wins cleanly: a send that commits first makes the delete answer `artist_busy`; a delete that commits first makes the send a `404 chat_not_found` (and nothing is reserved). When the artist is also used by a project, `artist_busy` is reported before `artist_in_use`.

### Sending a message

`POST /chats/{chat_id}/messages` with `{"client_message_id": "<uuid you generate>", "content": "…"}`.
The optional query parameter `expected_tokens` confirms the current `chat_message` price from
`GET /v1/studio/prices`.

- **`202`** with the stored pair: your message (`complete`) and the artist's **`pending`** message that will hold the reply. **The reply is not in this response**: it is written in the background and streamed to you (next section). The price (1 token by default) is **reserved now**.
- **Idempotent through `client_message_id`** (unique per chat): sending the same id with the same content again — a retry after a lost response — returns the **same pair** with `200`, charges nothing more and starts nothing. The same id with other content is `409 idempotency_conflict`. Generate one id per user action, not per retry.
- **One reply at a time** per chat: while the previous message is `pending`, a new one is `409 chat_reply_in_progress`. Wait for `studio.chat.message.updated`, or `GET` the message.
- `409 chat_full` at 200 messages; `429 chat_rate_limited` when you have 3 replies and memory drafts `pending` at once, or have started more than 120 messages and drafts in the last hour (both counted on the server); `402` when the balance cannot cover the reservation — and then **nothing** is written: no message, no charge.
- **The hourly limit counts what was accepted, not what is still there.** Every accepted message and memory draft is recorded in a usage ledger that no delete reaches, so deleting a chat (or the artist) does **not** give the allowance back, whatever the price is (the limit exists to cap provider spend, and a price of 0 bills nothing). A replay (same `client_message_id` / `Idempotency-Key`) and a `402` are not accepted jobs and count nothing. The allowance is a rolling hour: each request counts only what was accepted in the last 60 minutes.

### The reply stream (SSE)

The reply arrives on the **same per-user SSE stream** as every other event (`GET /v1/events/stream`, with its ticket), as two event types:

```json
{ "event_type": "studio.chat.delta",
  "payload": { "chat_id": "…", "message_id": "<the artist message>", "seq": 1, "text": "I remember " } }

{ "event_type": "studio.chat.message.updated",
  "payload": { "chat_id": "…", "message_id": "…", "status": "complete", "revision": 2 } }
```

1. Right after the `202`, `studio.chat.message.updated` with `status: "pending"`, `revision: 1` (you already have this from the response).
2. Zero or more `studio.chat.delta` frames. `seq` starts at **1** and grows by **1** per frame of one message; a frame holds a piece of the reply, coalesced (about every 100 ms or 200 characters). **Append `text` in `seq` order.** The concatenation of all deltas is exactly the stored `content`.
3. A final `studio.chat.message.updated` with `status: "complete"` (or `"failed"`) and the new `revision`.

**Client rules:**

- A **gap** in `seq`, a reconnect, or a `studio.chat.message.updated` whose `revision` is newer than yours: **drop the partial text and reload the message with `GET /chat-messages/{id}`**. Delivery is lossy (Redis pub/sub has no replay) and REST is the complete fallback; when `status` is `complete` the stored text is the truth.
- **Closing the tab never cancels a reply.** The server finishes it, stores it as `complete` and **charges it**; you read it with `GET` when you come back, as in any chat app. There is no cancel. On (re)connect, `GET` any message of yours still `pending`.
- A reply that starts with a refusal never streams a single delta (the first 32 characters are held back and checked): you see `pending` → `failed`, never text that is then retracted.
- Deltas carry the artist's words: they go to the **owner's channel only**.

### Failures, and when you get your tokens back

A `failed` artist message has an `error_code` and **has been refunded in full already**. Money comes back only when there is **no reply**:

| `error_code` | Meaning |
|---|---|
| `llm_unavailable` | the provider could not be reached, kept failing, refused the request or cut the stream |
| `content_policy_refused` | the model declined (it answers with a sentinel), or the provider's own filter did — the product's content rules apply (`synthara` is SFW) |
| `reply_empty` | the model said nothing |
| `reply_timeout` | the 120 s deadline passed (also: a reply nobody finished is failed by a sweep 30 s after the deadline) |
| `server_shutdown` | the server restarted while the reply was written |

A reply you stopped *listening* to is **not** a failure: it completes and is charged. Your own message stays in the chat when the reply fails; send another to try again. A failed message is not part of the history the artist sees.

### Memory drafts: from a chat to the artist's memories

`POST /chat-messages/{message_id}/memory-draft` turns **one complete message** (the artist's *or yours* — in a diary-style interview you often tell the story) into a **draft** memory. It is an asynchronous, priced job like a reply, with a **required `Idempotency-Key`** (1–128 characters): the same key for the same message returns the same draft with `200` (no second charge); for another message `409 idempotency_conflict`. Errors: `422 message_not_complete` (a `pending` or `failed` message), `409 memory_draft_in_progress` (a draft of this message is already being written), `429 chat_rate_limited`, `402`.
The optional `expected_tokens` query parameter confirms the `memory_draft` price from
`GET /v1/studio/prices`.

`MemoryDraft`: `{id, chat_id, source_message_id, status, draft, error_code, revision, created_at, finished_at}`. `status`: `pending` → `complete` | `failed`. `draft` is `null` until `complete`, then `{title, body, themes, imagery}` — already normalized and within the memory limits of §12. `studio.memory_draft.updated` (`{draft_id, chat_id, source_message_id, status, revision}`, ids only) announces each change; `GET /memory-drafts/{id}` reads it. Failure codes are those above plus `memory_draft_invalid` (the model's draft was not a valid memory even after one correction); a failed draft is refunded in full.

**A draft creates nothing.** Show it, let the user edit it, and save it with the normal create — `POST /artists/{artist_id}/memories` with the edited fields **and `from_draft_id`** (§12) — which makes the memory `origin: "chat"`. From then on it is an ordinary memory: runs and later chats use it, and it can be edited, archived or deleted like any other.

### Paid request errors

| Status | `error` | When |
|---|---|---|
| `400` | *(validation)* | `expected_tokens` is negative or not an integer |
| `409` | `quote_changed` | the current `chat_message` or `memory_draft` price differs from `expected_tokens`; `detail.total_tokens` |

### Notes for the UI

- Show `GET /v1/studio/prices` → `chat_message` next to the message box and send it as `?expected_tokens=`. For a memory draft, show and send `memory_draft` the same way. On `409 quote_changed`, show `detail.total_tokens` and ask again. Disable *Send* while a message of the chat is `pending` (`chat_reply_in_progress` is the guard).
- Render the artist's bubble from the deltas as they arrive; when `studio.chat.message.updated` says `complete`, replace it with `GET` if you saw a gap. Mark `truncated` replies.
- "Make this a track idea" is **client-only**: put the excerpt into the brief of a normal run (§11); there is no endpoint.
- The artist has **no style field**: its voice comes from its voice notes and its own lyrics.
- You do not need to say the artist is an AI inside the owner's own chat.


---

## 14. Cast

A **cast member** is a person, character or performer you keep reference images for. Each member has an optional `description` and a short `appearance` descriptor, up to **12 references** — labelled images from your library — and up to **12 looks**: named subsets of its references ("stage", "1980s", "bald"). Cast management is free. The storyboard director uses the selected cast's text at claim (§19).

### What a reference does to its asset (read this before building the UI)

A reference **pins** the library asset it points at. While at least one thing holds an asset:

- retention **never deletes it**, however old it is (the asset's `expires_at` stays in the past or future as it was; the UI should hide the countdown when the library item says `held: true`, §10 of `BACKEND_API_REFERENCE.md`). The library's `expiring` filter and `expiring_soon` sort agree: a held asset never expires while it is held, so `GET /v1/library?expiring=true` never lists it and `sort=expiring_soon` puts it last;
- it **cannot be deleted**: `DELETE /v1/library/assets/{ref}` and a bulk delete answer `409 asset_held` (bulk: that item is `{success: false, error: "asset_held"}`), and so does `DELETE /v1/jobs/{id}` for a job that has a held output. The library item keeps its favorite, title, project and tags: a refused delete changes nothing;
- when the **last** reference to it goes (the reference is deleted, its asset is swapped for another, or the member is deleted) its **retention clock restarts**: `expires_at` becomes `max(expires_at, now + RETENTION_DAYS)`. Releasing one of two references to the same asset changes nothing.

`409 asset_held` carries `detail.holders = [{kind, count}]` (e.g. `{"kind": "studio.cast_reference", "count": 2}`): kinds and counts, never names. To tell the user *which* members hold an asset, ask the cast: `GET /v1/studio/cast?holding=<asset_ref>`.

An asset can be a reference only if it is **an image of yours**: an upload or the output of a **completed, not-deleted** generation (not a thumbnail or other derivative, not a video). Anything else is `422 asset_not_eligible` with `detail.reason`: `derivative`, `media_kind_not_accepted` (a video, audio or any non-image) or `job_not_available`. *(S2a renamed the reason `not_an_image` to `media_kind_not_accepted`: eligibility is now per holder, and a track's audio version accepts audio only. No client had shipped against `not_an_image`.)* Someone else's asset, another product's asset and an unknown id are the same `404 asset_not_found`. Your library items are still deletable by *you* the moment nothing holds them: removing a reference is how you unpin.

### Types and limits

```ts
interface CastMemberCreate {            // unknown fields → 400
  name: string;                         // 1–100 after normalization; unique per owner and product, case-insensitively
  description?: string | null;          // ≤ 2000 (NFC, trimmed; line breaks kept)
  appearance?: string | null;           // ≤ 320 — a short descriptor, used verbatim as a prompt fragment from S4 on
  references?: CastReferenceIn[];       // ≤ 12, created atomically with the member, in this order
}
interface CastReferenceIn { label: string; asset: AssetRef }   // label 1–40, unique per member (case-insensitive)
type AssetRef = string;                 // "upload:<uuid>" | "output:<uuid>", the same refs as the library
type CastMemberPatch = {                // omitted = keep; null clears description / appearance
  name?: string; description?: string | null; appearance?: string | null;
};
type CastReferencePatch = { label?: string; asset?: AssetRef };  // a new asset moves the pin
interface CastReferenceOrder { reference_ids: UUID[] }           // exactly the member's references, once each
interface CastLookIn { name: string; reference_ids: UUID[] }     // name 1–60, unique per member; ≥ 1 reference
type CastLookPatch = { name?: string; reference_ids?: UUID[] };  // reference_ids replaces the whole set (≥ 1)

interface CastMemberSummary {           // the list item
  id: UUID; name: string; appearance: string | null;
  reference_count: number; look_count: number;
  cover: MediaObject | null;            // the reference at position 0, if any
  created_at: ISODateTime; updated_at: ISODateTime;
}
interface CastMemberOut {
  id: UUID; name: string; description: string | null; appearance: string | null;
  references: CastReferenceOut[];       // by position
  looks: CastLookOut[];                 // by name (case-insensitive)
  created_at: ISODateTime; updated_at: ISODateTime;
}
interface CastReferenceOut {
  id: UUID; label: string;
  position: number;                     // dense, 0..n-1 (re-compacted when a reference is deleted)
  asset: AssetRef;                      // the pinned library asset
  media: MediaObject;                   // the same envelope as library items (original + variants)
}
interface CastLookOut {
  id: UUID; name: string;
  reference_ids: UUID[];                // in reference position order; MAY BE EMPTY (see below)
}
```

| Limit | Value |
|---|---|
| Members per user and product | **50** (`409 cast_limit_reached`, `kind: "members"`; a soft cap, like artists') |
| References per member | **12** (`kind: "references"`; exact even under concurrent requests) |
| Looks per member | **12** (`kind: "looks"`; exact too) |
| `name` / `label` / look `name` / `appearance` / `description` | 100 / 40 / 60 / 320 / 2000 |

Every length is **re-checked after normalization** (Unicode NFC can make a value longer than it looked): `422 document_invalid` with `too_long_after_normalization` at the wire path (`name`, `appearance`, `references[0].label`, …). Names, labels and look names are trimmed and their inner whitespace collapsed; an empty result is `empty_after_normalization`. A malformed `asset` is `invalid_asset_ref` at its path (`references[2].asset`). All issues of one request are reported together; nothing is truncated.

### Endpoints

All under `/v1/studio` (§1: `404` when studio is off; legal-acceptance enforced on every mutation).

| Method | Path | Success | Notes |
|---|---|---|---|
| `GET` | `/cast` | `200` page of `CastMemberSummary`, newest first | `?limit=1..50` (30), `?cursor=`; **`?holding=<asset_ref>`** keeps only the members that have a reference to that asset (`400 invalid_asset_ref` for a malformed ref) |
| `POST` | `/cast` | `201` `CastMemberOut` | member and first references are created **atomically**: if any asset is refused, nothing is created |
| `GET` | `/cast/{id}` | `200` `CastMemberOut` | |
| `PATCH` | `/cast/{id}` | `200` `CastMemberOut` | |
| `DELETE` | `/cast/{id}` | `204` | releases every hold (the assets restart their retention clock); **`409 cast_member_in_use`** while an artist has it as its performer |
| `POST` | `/cast/{id}/references` | `201` `CastReferenceOut` | appended at `position = count`; `409 cast_limit_reached` at 12 |
| `PATCH` | `/cast/{id}/references/{ref_id}` | `200` `CastReferenceOut` | relabel and / or swap the asset; the same asset again is a no-op (`200`) |
| `DELETE` | `/cast/{id}/references/{ref_id}` | `204` | the reference leaves every look; later positions shift down |
| `PUT` | `/cast/{id}/references/order` | `200` `CastMemberOut` | `reference_ids` must be an exact permutation, else `422 invalid_order`; nothing changes |
| `POST` | `/cast/{id}/looks` | `201` `CastLookOut` | `reference_ids`: at least one, each of this member's, none twice |
| `PATCH` | `/cast/{id}/looks/{look_id}` | `200` `CastLookOut` | |
| `DELETE` | `/cast/{id}/looks/{look_id}` | `204` | the references stay |

A reference, look or member of another user or product, an unknown one, and a reference or look id that belongs to *another member* are the same `404` (`cast_member_not_found`, `cast_reference_not_found`, `cast_look_not_found`). Cast mutations publish **no** real-time event (artist mutations publish none either).

### Looks

A look is a named subset of a member's references. `422 document_invalid` for a bad `reference_ids`, with these issues: `reference_ids` / `empty` (none given), `reference_ids[i]` / `duplicate_reference` (the same id twice) and `reference_ids[i]` / `reference_not_found` (not a reference of **this** member). Names are unique per member, case-insensitively (`409 cast_look_name_taken`).

**A look can end up empty.** Deleting a reference removes it from every look; if that was a look's last reference, the look **stays** and is returned with `reference_ids: []`. Show it as empty (and let the user add references or delete it). Creating a look, or replacing its set, needs at least one reference; emptiness only ever comes from deleting references. A later phase rejects an empty look when it builds a shot.

### The performer link

An artist may name the cast member who performs it: `performer_cast_member_id` on `POST /artists` and `PATCH /artists/{id}` (`null` unlinks; omitting it keeps the link). It must be one of the caller's members, else `404 cast_member_not_found`. **Deleting a member that is some artist's performer is refused** (`409 cast_member_in_use`, `detail.blockers = [{code: "artists", count}]`): unlink the artists first. The server never unlinks silently. If the delete and a link race, one of them wins cleanly (a `409` for the delete, a `404` for the link), never a `500`.

### Notes for the UI

- Show a **pin** on library items with `held: true`, hide their expiry countdown, and when a delete answers `409 asset_held` offer "used by N cast members" (kinds and counts come in the error; fetch names with `GET /cast?holding=`).
- Deleting a cast member or a reference is the way to **unpin**; the freed asset then has a normal retention period again (starting from that moment, never earlier than before).
- Pinned storage is bounded: at most 50 × 12 = 600 images per user and product. Holds of a deactivated account persist (deactivation is recoverable).
- Product scoping is as for artists: the same endpoints on `vex` and `synthara`, and a member never crosses products.

---

## 15. Track audio

Your own finished tracks. Upload an audio file to the library, then **attach** it to a track as an **audio version**: numbered per track, optionally labelled, and optionally linked to the plan and lyrics versions it realizes. A track holds up to **20** audio versions, and one of them can be the track's **current audio**. Nothing here costs tokens; nothing generates audio (that is a later phase), and no audio is sent to any model provider.

### The two steps

1. **Upload** with the ordinary `POST /v1/storage/upload` (multipart, field `data`). It now accepts audio (below) and answers `201` with the same envelope as for images and videos; `media.media_type` is `"audio"` and `media.asset_ref` is the reference to attach. Uploading audio is not tied to any track: the same file can be attached to several tracks.
2. **Attach** with `POST /v1/studio/tracks/{id}/audio {asset: "upload:<uuid>", …}`. The studio never uploads, and never touches storage itself.

### What is accepted, and what is stored

| | |
|---|---|
| Containers | **MP3** (`audio/mpeg`), **M4A / AAC** (`audio/mp4`), **WAV** (`audio/wav`, 16- or 24-bit PCM) and **FLAC** (`audio/flac`). The client may also send `audio/mp3`, `audio/x-m4a`, `audio/aac`, `audio/x-wav`, `audio/wave` or `audio/x-flac` as the declared type |
| Not accepted | Ogg / Opus / Vorbis, AIFF, ALAC, float PCM, multi-channel beyond 8, any file with a **video** stream (an `.mp4` with a picture is a video upload), and a raw `.aac` (ADTS) stream |
| Size | **80 MiB** (`AUDIO_UPLOAD_MAX_MB`, 1–94); images and videos keep **20 MiB**. A file over its declared kind's limit is `400 file_too_large` with that limit in `message` (`"Maximum size: 80MB"`). Only the storage router admits the largest file limit plus 1 MiB of multipart framing; other routes keep the app-wide `MAX_UPLOAD_SIZE_MB` body cap |
| Duration | **5 seconds to 15 minutes** |
| What you get back | MP3 is stream-copied after keeping only MPEG audio frames; M4A and WAV are stream-copied; FLAC is losslessly re-encoded with bit-identical decoded samples. Every tag (title, artist, comment, …), cover picture, chapter, non-audio stream and bytes outside MP3 frames are **removed**, so the stored file carries no personal metadata |

The server decides the type from the **bytes**, never from the declared type: a FLAC sent as `audio/mpeg` is stored (and returned) as `audio/flac`. It keeps stream copy for MP3 (frames only), M4A and WAV; FLAC is losslessly re-encoded with bit-identical decoded samples. Audio has **no perceptual hash or other fingerprint** and is **not moderated** in this phase: it stays private to the account.

Audio problems are typed `422`s from the upload (`{error, message, status_code, detail}`; nothing is stored):

| `error` | When | `detail` |
|---|---|---|
| `audio_format_not_supported` | the container is not one of the four (also a picture or text sent as audio) | |
| `audio_has_video` | the file has a video stream (a cover picture attached as artwork is not one) | |
| `invalid_audio` | the file is not decodable audio, has no audio stream or no usable duration | |
| `audio_codec_not_supported` | an accepted container with another codec (e.g. float PCM in a WAV, ALAC in an M4A) | |
| `audio_duration_out_of_range` | shorter than 5 s or longer than 15 min | `{min_seconds: 5, max_seconds: 900}` |

An audio upload can never be a captured video frame (`400 invalid_frame_lineage`, the same single answer as for any bad lineage) and can never be a generation input (`422 media_kind_not_supported`).

### In the library

An audio upload is a library item like any other: `GET /v1/library` lists it with `media.media_type = "audio"` (filter with `?media_type=audio`; `image` and `video` never include audio), `duration_ms` set, **no `width`/`height` and no thumbnail variants** — draw the waveform instead. Its `available_actions` are the always-on ones (`favorite`, `rename`, `download`, `delete`). It expires like any upload, unless it is held (below).

**`GET /v1/library/assets/{asset_ref}/peaks`** returns the waveform, computed once when the file was uploaded:

```ts
interface AudioPeaks {
  version: 1;
  buckets: 1024;
  peaks: number[];   // 2048 integers in [-128, 127], interleaved [min0, max0, min1, max1, …]
}
```

The decode is mono at 11,025 Hz, split into 1,024 equal slices; `0` is silence and `±127` is full scale (divide by 128 to draw). `404 asset_not_found` for a missing, someone else's or another product's asset (the same answer); `422 media_kind_not_supported` for an asset that is not audio. It needs no studio, and costs nothing. The overview response also carries `level: "overview"`.

**Zooming in (`?level=detail`).** For editing a timeline the overview is too coarse (about 0.23 s per bucket on a 4-minute song). The **detail** level has one `[min, max]` pair per **20 ms**:

```ts
interface AudioDetailPeaks {
  level: "detail";
  version: 1;
  bucket_ms: 20;
  total_buckets: number;   // ceil(duration / 20 ms) of the decode (at most 45050)
  from_bucket: number;     // the first bucket in `peaks`; it starts at from_bucket * 20 ms
  peaks: number[];         // 2 integers per bucket in [-128, 127], same scale as the overview
}
```

| Query | Meaning |
|---|---|
| `level` | `overview` (default) or `detail`; anything else is `400` |
| `from_ms`, `to_ms` | detail only, **both or neither**. Integers with `0 ≤ from_ms < to_ms` and `to_ms − from_ms ≤ 600000` (10 minutes). The window is the buckets `[floor(from_ms / 20), ceil(to_ms / 20))`, clamped to `total_buckets` (a window past the end answers `peaks: []` with `from_bucket = total_buckets`). Without them the whole level is returned |

`422 invalid_peaks_window` for a bad window (one bound only, negative, empty or inverted, wider than 10 minutes) **or** any `from_ms` / `to_ms` with `level=overview`. **`409 peaks_not_ready`** when the detail level has not been computed yet: audio uploaded before timelines existed, until the operator's one-time backfill runs (`python -m src.cli.backfill_audio_peaks`); the overview works meanwhile. A window is read as one query that slices in the database, so zooming is cheap: fetch what you draw.

### What an audio version does to its asset

Exactly what a cast reference does (§14): an attached asset is **held**. While any audio version (or reference) uses it, retention never deletes it, `DELETE /v1/library/assets/{ref}` and a bulk delete answer `409 asset_held` (with `detail.holders`, e.g. `{"kind": "studio.track_audio", "count": 1}`), and the library item shows `held: true`. When the **last** hold goes (the version is deleted, or its track is) the asset's retention clock restarts: `expires_at` becomes `max(expires_at, now + RETENTION_DAYS)`. Attaching the same file to two tracks (or twice to one) makes two holds; removing one changes nothing for the other.

An asset can be attached only if it is **audio of yours**: an upload or the output of a completed, not-deleted job, and not a derivative. Anything else is `422 asset_not_eligible` with `detail.reason`: `derivative`, `media_kind_not_accepted` (an image or a video) or `job_not_available`. Someone else's, another product's and an unknown asset are the same `404 asset_not_found`.

### Types and limits

```ts
interface TrackAudioCreate {            // unknown fields → 400
  asset: AssetRef;                      // "upload:<uuid>" | "output:<uuid>", an audio asset of yours
  label?: string | null;                // 1–60 after normalization (NFC, trimmed, whitespace collapsed)
  plan_version_id?: UUID | null;        // the plan version this audio realizes — a version of THIS track
  lyrics_version_id?: UUID | null;      // the lyrics version this audio realizes — a version of THIS track
}
type TrackAudioPatch = {                // omitted = keep; null clears. There is NO asset field: the file is immutable,
  label?: string | null;                // a new file is a new version (an `asset` key is a 400)
  plan_version_id?: UUID | null;
  lyrics_version_id?: UUID | null;
};
interface TrackAudio {
  id: UUID; track_id: UUID;
  version_number: number;               // per track, 1, 2, 3 … never reused after a delete
  label: string | null;
  origin: "upload" | "suno";            // "suno": imported from the user's Suno library (§17); "generated" arrives with audio generation
  external: { provider: "suno"; ref: string } | null;   // §17; set exactly when origin is "suno"
  asset: MediaObject;                   // the library's envelope: media_type "audio", original {url, content_type, size_bytes, duration_ms}, variants []
  duration_ms: number;                  // a snapshot taken when it was attached
  plan_version_id: UUID | null; lyrics_version_id: UUID | null;
  is_current: boolean;                  // this is the track's current audio
  current_timeline_id: UUID | null;     // §16
  timeline_count: number;               // §16; deleting this audio version deletes them
  timeline_complete: boolean | null;    // is_complete of the CURRENT timeline; null without one
  created_at: ISODateTime; updated_at: ISODateTime;
}
```

| Limit | Value |
|---|---|
| Audio versions per track | **20** (`409 audio_version_limit_reached`, `detail: {limit: 20}`; exact even under concurrent requests). Deleting one makes room; numbers still count up |
| `label` | 60 |

The label is **re-checked after normalization** (NFC can make a value longer than it looked): `422 document_invalid` with `too_long_after_normalization` at `label`; an empty result is `empty_after_normalization`. A malformed `asset` is `422 document_invalid` with issue `invalid_asset_ref` at `asset`. All issues of one request are reported together. `{path, code}` never contains your text.

### Endpoints

All under `/v1/studio` (§1: `404` when studio is off; legal-acceptance enforced on every mutation).

| Method | Path | Success | Notes |
|---|---|---|---|
| `POST` | `/tracks/{id}/audio` | `201` `TrackAudio` | pins the asset; the number is the track's next |
| `GET` | `/tracks/{id}/audio` | `200` page of `TrackAudio`, **highest `version_number` first** | `?limit=1..50` (30), `?cursor=`; one batched query per page for the assets |
| `GET` | `/audio/{id}` | `200` `TrackAudio` | |
| `PATCH` | `/audio/{id}` | `200` `TrackAudio` | label and / or the two links |
| `DELETE` | `/audio/{id}` | `204` | releases the hold; **`409 audio_version_is_current`** for the track's current audio — switch or clear the pointer first |
| `PUT` | `/tracks/{id}/current` | `200` `Track` | `audio_version_id` (§5) |

`TrackDetail` (`GET /tracks/{id}`) carries `current_audio` (the item, or `null`) next to the current plan and lyrics, read in one statement with its pointer. A track, audio version or asset of another user or product, and an unknown one, are the same `404` (`not_found`, `audio_version_not_found`, `asset_not_found`).

### Links to the plan and lyrics

An audio version may name the plan and / or lyrics version it realizes ("this take is the one with the bridge"). A link must be a version **of the same track** (`404 version_not_found` otherwise, also for an unknown id) **of the right kind** (`422 version_kind_mismatch`, `detail: {field, expected}`). Lyrics require a plan (`422 plan_required`), and when both are linked they must be a compatible pair (`409 lyrics_incompatible_with_plan`, `detail.issues`), checked after merging PATCH values with the stored links. These are the same pair rules as the track's current plan and lyrics. The database enforces the same-track keys and the lyrics-needs-plan rule. A linked version **cannot be deleted** while any audio version names it (`409 version_has_audio`, `detail.count`, §6): clear the link (`PATCH {plan_version_id: null}`) or delete the audio version first.

**The links freeze once the audio version has a timeline** (§16). A `PATCH` that would **change** `plan_version_id` or `lyrics_version_id` is then `409 audio_has_timelines` (`detail: {count}`), whatever the new value. Re-sending the stored values and editing `label` still work. To use other lyrics, delete the timelines first, or attach the same file again as a new audio version (free).

### Deleting

- **An audio version**: refused while it is the track's current audio (`409 audio_version_is_current`); otherwise it is deleted and its hold released in one step. **Its timelines are deleted with it** (§16): show `timeline_count` in the confirmation.
- **A track**: every audio version goes with it and every hold is released in the same transaction; no hold outlives its track.
- A **library asset** that an audio version holds cannot be deleted from the library (`409 asset_held`): delete the audio version first.

### Notes for the UI

- Show a pin on `held: true` library items and hide the expiry countdown (as for cast references). Draw the waveform from `GET …/peaks`; a `<audio>` element can seek the file straight from `media.original.url` (the content endpoint serves byte ranges).
- Audio versions are a per-track history: show them newest first, mark `is_current`, and let the user label them ("Mix 2", "Radio edit").
- Attach is two requests; if the second fails the file is still in the library (and will expire normally): offer to retry the attach rather than re-uploading.
- The studio's `PUT …/current` response carries `current_audio_version_id`; refetch `GET /tracks/{id}` for the item.

---

## 16. Timelines

*When* do the plan's sections and the lyric lines happen in a real audio file? A **timeline** records that for one **audio version**: a span per plan section and, optionally, per lyric line. It is what a lyric video or a video director cuts to, and it exports as **LRC** or **SRT**. You write timelines yourself (`origin: "user"`); importing a Suno song (§17) saves Suno's word timing as one more timeline version (`origin: "aligner"`) that never becomes current on its own. Free: nothing here costs tokens, and nothing is sent to any provider.

**The server never invents a time.** There is no server-side seeding: an editor that wants a starting point lays the sections out end to end from the plan's `duration_seconds` (scaled to the audio's length) **in the client**, and saves that like any other timeline. Exports leave untimed lines out; they never guess.

### The document

```ts
// All times are INTEGER MILLISECONDS from the start of the audio. Every span is half-open [start_ms, end_ms):
// two spans that touch (end of one == start of the next) do not overlap.
interface TimelineDocument {
  sections: SectionSpan[];              // 0..64
  lines?: LineSpan[];                   // 0..4096; OMITTED when empty
}
interface SectionSpan { section_id: UUID; start_ms: number; end_ms: number }       // a PlanSection.id
interface LineSpan {
  section_id: UUID;
  line_index: number;                   // 0..63: the line's 0-based position in that lyrics section
  start_ms: number; end_ms: number;
  words?: WordSpan[];                   // 0..64; OMITTED when empty
}
interface WordSpan {
  text: string;                         // 1..100 (NFC, re-checked after normalization), no U+0000 (400 invalid_character, §7); display only
  start_ms: number; end_ms: number;
  inferred?: boolean;                   // true = an aligner could not place this word and inferred its span; OMITTED when false
}
```

- Every time is within `0..900000` (the 15-minute audio cap); floats and unknown fields are `400`.
- **Defaults are omitted** from stored and returned documents (`lines`, `words`, `inferred: false`): treat a missing field as its default. Sending them explicitly is fine and means the same content.
- Word text is **display data**: it is never compared with the line's text (an aligner tokenizes in its own way). It is stored as sent, apart from Unicode NFC.
- `inferred` is for display and quality only; validation treats the word like any other. When the user corrects a word in your editor, send it **without** `inferred`: it becomes a measured word.
- The document does **not** name a plan or lyrics version: those are the audio version's links (§15), which freeze once a timeline exists.

### Validation

A timeline is checked against the audio version's `duration_ms`, its linked **plan** and, if any, its linked **lyrics**. All problems come back together as `422 document_invalid` with `detail.issues = [{path, code}]`; paths are `sections[i]`, `lines[j]` and `lines[j].words[k]` (a path never contains text).

| `code` | When |
|---|---|
| `span_out_of_range` | not `0 ≤ start_ms < end_ms ≤ audio duration` (sections, lines and words alike) |
| `unknown_section` | the section id is not a section of the plan |
| `duplicate_section` | the same section is timed twice |
| `section_order` | sections are not in **plan order**: listed out of it, or one starts before the section listed ahead of it |
| `section_overlap` | two section spans overlap |
| `unknown_line` | `(section_id, line_index)` is not a line of the lyrics, or the audio links **no lyrics** at all |
| `duplicate_line` | the same line is timed twice |
| `line_section_untimed` | the line's section has no span |
| `line_outside_section` | the line is not inside its section's span |
| `line_order` | lines are not in **line order** (their section's position in the **plan**, then `line_index`): listed out of it, or one starts before the line listed ahead of it |
| `line_overlap` | two line spans overlap |
| `word_outside_line` | a word is not inside its line |
| `word_order` | a word starts before the word listed ahead of it |
| `word_overlap` | two words overlap |
| `too_long_after_normalization` | a word's text is over 100 characters after NFC (path `lines[j].words[k].text`) |
| `document_too_large` | the compact JSON is over 131,072 bytes (path `""`) |

**Gaps are allowed** (silence, a count-in, an effect). **Line order follows the plan:** the order in which the lyrics document lists its own sections does not matter to a timeline.

### Partial and complete

**A partial timeline is valid** — time as much as you like and save. `is_complete` is true when **every plan section** has a span and, if the audio links lyrics, **every lyric line** has one (an instrumental section has no lines, so its span is enough). The server computes it when the version is saved; never send it. It stays true to its version because nothing it depends on can change. A later video phase accepts only a complete timeline.

### Versions

Like plan and lyrics documents, timelines are **immutable, numbered versions** in a tree. Editing = saving a new version with `parent_id` = the one you edited.

```ts
interface TimelineCreate { content: TimelineDocument; parent_id?: UUID; make_current?: boolean }  // make_current default FALSE
interface TimelineSummary {             // an item of the list: the version history, without documents
  id: UUID; audio_version_id: UUID; track_id: UUID;
  version_number: number;               // per audio version, 1, 2, 3 …, never reused after a delete
  parent_id: UUID | null;
  origin: "user" | "aligner";           // "aligner": Suno's timing, written only by the Suno import (§17)
  is_complete: boolean;
  is_current: boolean;                  // the audio version's current timeline
  created_at: ISODateTime;
}
interface Timeline extends TimelineSummary {  // one timeline: POST (201 / 200) and GET /timelines/{id}
  content: TimelineDocument;
}
```

- **Create is idempotent by content.** The same content under the same parent returns the existing version with `200` (no new row, no number), and `make_current: true` still applies. Retry freely.
- Content equal to the **parent's** is `409 timeline_unchanged`.
- The audio version must link a plan: `409 audio_has_no_plan` otherwise.
- `parent_id` must be a timeline of **this** audio version (`404 timeline_not_found`).
- At most **50** timelines per audio version (`409 timeline_limit_reached`, `{limit: 50}`; exact under concurrency). A replay still works at the cap; deleting one makes room.
- `make_current` defaults to **false**: saving never moves the current pointer unless asked.

### Endpoints

All under `/v1/studio` (§1: `404` when studio is off; legal-acceptance enforced on every mutation).

| Method | Path | Success | Notes |
|---|---|---|---|
| `POST` | `/audio/{id}/timelines` | `201` `Timeline` / `200` replay | body `TimelineCreate` |
| `GET` | `/audio/{id}/timelines` | `200` page of `TimelineSummary` (**no `content`**), **highest `version_number` first** | `?limit=1..50` (30), `?cursor=` |
| `GET` | `/timelines/{id}` | `200` `Timeline` | |
| `DELETE` | `/timelines/{id}` | `204` | `409 timeline_is_current` / `409 timeline_has_children` |
| `PUT` | `/audio/{id}/current-timeline` | `200` `TrackAudio` | body `{"timeline_id": UUID \| null}` (required; `null` clears); another audio's timeline is `404 timeline_not_found` |
| `GET` | `/timelines/{id}/exports/{format}` | `200` `TimelineExport` | `format` = `lrc` or `srt`; anything else is `404 not_found` |

An audio version or timeline of another user or product, and an unknown one, are the same `404` (`audio_version_not_found`, `timeline_not_found`). `TrackAudio` (§15) carries `current_timeline_id`, `timeline_count` and `timeline_complete`.

### Deleting

- A **timeline**: refused while it is current (`409 timeline_is_current`: switch or clear the pointer first) or while other timelines name it as their parent (`409 timeline_has_children`: delete the leaves first). Version numbers are never reused. Storyboard citations and active director runs also block deletion (§19).
- An **audio version** (§15) takes **all** its timelines with it, current one included; so does deleting its track. Warn using `timeline_count`.
- A plan or lyrics version cannot be deleted while an audio version links it (`409 version_has_audio`), so a timeline never loses its documents.
- The audio version's **plan / lyrics links are frozen** while it has any timeline (`409 audio_has_timelines`, §15). Delete every timeline to change them, or attach the file again.

### Exports

```ts
interface TimelineExport {
  timeline_id: UUID;
  format: "lrc" | "srt";
  text: string;                          // the whole file; "" when there is nothing to time
  warnings: { code: "untimed_lines" | "no_lyrics" | "inferred_word_timings"; count: number | null }[];
}
```

A pure `GET` that always renders. **Line text comes only from the audio's lyrics version** (never from the plan: no labels, notes or idea can appear) and **every time comes only from the timeline**; lines are in time order. Line delivery tags are not part of a lyric file.

| Warning | `count` | When |
|---|---|---|
| `untimed_lines` | lines left out | the lyrics have lines the timeline does not time. They are **omitted**, never given guessed times |
| `no_lyrics` | `null` | the audio links no lyrics: `text` is `""` (still `200`) |
| `inferred_word_timings` | words | **LRC only**: some exported words have `inferred: true`. They are exported as stored; tell the user to check them |

**LRC.** One line per timed lyric line, `[mm:ss.xx]text`, centiseconds truncated (`ms // 10`), lines ending in `\n` (an empty export is `""`). No header tags (no title, artist or length). A line that has `words` uses the enhanced form, `[mm:ss.xx]<mm:ss.xx>word <mm:ss.xx>word`, with each word as the timeline stored it (a lyrics version has no word division); any whitespace run inside a word is written as one space.

```
[00:01.00]<00:01.00>Night <00:01.80>falls <00:02.40>on <00:02.60>the <00:02.90>harbour
[00:05.50]Lanterns on the water
[00:21.25]Carry me home
```

**SRT.** One cue per timed lyric line, numbered from 1, `HH:MM:SS,mmm --> HH:MM:SS,mmm`, the line text, then a blank line. Word spans are not used. The same timeline:

```
1
00:00:01,000 --> 00:00:05,500
Night falls on the harbour

2
00:00:05,509 --> 00:00:09,999
Lanterns on the water

3
00:00:21,250 --> 00:00:25,000
Carry me home

```

### Notes for the UI

- Save explicitly (a version per save), not on every drag; the 50-version cap is per audio version.
- The list is the version history and carries no `content` (a document can be 128 KiB). Open a version with `GET /timelines/{id}`.
- Draw the editor from the **detail** peaks (§15), one window at a time; fall back to the overview on `409 peaks_not_ready`.
- Keep `parent_id` = the version being edited, so the history reads as a tree and a mistaken save can be walked back.
- Mark `inferred` words visibly; clearing the flag (omit it) when the user moves the word.


---

## 17. Suno link

A user connects **their own suno.com account**, browses their Suno library and **imports a song into a track**: its audio as an audio version, its lyrics and style as plan and lyrics versions, and its word timing as a timeline. Apex is registered with Suno under the name **"Synthara"**; Apex itself charges nothing (a Suno **download credit**, if any, is spent at Suno, and only after the user confirms). For everything in this section Apex sends Suno only ids and the sign-in exchange, never the user's content; **generating** songs (§18) does send the content to be sung.

### Gating

`SUNO_LINK_ENABLED` (default **off**) on top of §1. When it is off (or the studio is), **every** route below answers `404`, even before authentication: hide the Suno UI on a `404` from `GET /v1/integrations/suno`. Mutations are legal-enforced (`428`, §1).

### Connecting an account

Suno's redirect back is a top-level browser navigation, which carries no `Authorization` header, so connecting is two steps:

1. `POST /v1/integrations/suno/authorize` with the user's bearer token, body `{"return_to"?: "/some/app/path", "generate"?: boolean}` (`return_to` is a same-origin path, `400 invalid_return_to` otherwise; `generate: true` also asks to allow spending Suno credits, §18), **with `credentials: "include"`**: the response sets an `apex_oauth_tx` cookie that binds the flow to this browser. Send it to the **same host as the callback** (`SUNO_REDIRECT_URI`), or the cookie will not come back. → `200 {"authorization_url": "https://…"}` (`503 suno_unavailable` if Suno cannot be reached).
2. Navigate the browser there (`window.location.assign`). The user approves on suno.com.

Suno sends the browser back to Apex, which always answers with a redirect to your app: `<app>` + `return_to` (default **`/app/studio/integrations`**) with a **fragment**:

| Fragment | Meaning |
|---|---|
| `#suno=connected` | connected |
| `#suno=connected&suno_generate=denied` | (`generate: true` only) connected, but spending was not allowed: imports work, generating does not |
| `#suno_error=access_denied` | the user declined (or Suno refused) |
| `#suno_error=suno_scope_denied` | access was granted without library, download or profile permission: nothing is stored; connect again and allow all three |
| `#suno_error=invalid_state` | the flow expired or was already used (also a reload of the callback): start again |
| `#suno_error=binding_mismatch` | the flow was finished in another browser than the one that started it: start again here |
| `#suno_error=account_inactive` | the account was closed or deactivated meanwhile |
| `#suno_error=suno_unavailable` | Suno failed during the sign-in: try again later |
| `#suno_error=internal_error` | an unexpected error in Apex, including an unrecognized Suno authorize error caused by Apex: try again |

Read the fragment, then drop it with `history.replaceState`. When the flow cannot be trusted (an unknown or used `state`, another browser or product) the redirect goes to the default path; every other outcome goes to `return_to`.

```ts
interface SunoConnection {              // GET /v1/integrations/suno  (Cache-Control: no-store)
  connected: boolean;                   // a link exists
  status: "active" | "reauth_required" | null;   // reauth_required: it no longer works; connect again
  scopes: string | null;                // as Suno granted them (it may add some, e.g. "visuals")
  connected_at: ISODateTime | null;
  can_generate: boolean;                // the grant includes "credits:spend" (§18)
}
```

A stored grant missing a required scope (including `profile:read`, required since 2026-12-05) reports `reauth_required`. A Suno `insufficient_scope` refusal also returns `409 suno_reauth_required` and persists that status until reconnect.

Never a token, and never the Suno account's name or handle. `DELETE /v1/integrations/suno` → `204` (idempotent): Apex deletes the stored tokens and asks Suno to revoke them (best effort). Connecting again replaces the link, and Apex asks Suno to revoke the old grant. A grant Apex receives but does not keep (the callback then refuses it: `suno_scope_denied`, `account_inactive`, `internal_error`) is revoked too. Both are best effort. Closing the Apex account (`DELETE /v1/users/me`) disconnects it too.

### Browsing the library

`GET /v1/integrations/suno/songs?cursor&limit` (`limit` 1–50, default 20; `Cache-Control: no-store`). Passed through from Suno, newest first, **never stored**.

```ts
interface SunoSongPage {
  items: {
    id: string;                         // the song_id to import
    title: string;
    duration_ms: number | null;         // null only for a clip Suno has not finished
    created_at: ISODateTime;
    has_lyrics: boolean;                // false → offer an audio-only import (documents "none" / "current")
    image_url: string | null;
  }[];
  next_cursor: string | null;           // opaque; anything else sent back is 400 invalid_cursor
}
```

The lyrics themselves are never in this response.

`GET /v1/integrations/suno/songs/{song_id}` reads one complete song's text and options without downloading or storing it (`Cache-Control: no-store`). It returns `id`, `title`, `duration_ms`, `created_at`, `image_url`, `has_lyrics`, `style`, `exclude`, `lyrics`, `options` (`model`, `weirdness`, `style_influence`, `variety`, each nullable), and `max_mode`. The route never returns a download URL. A song that is not complete answers `409 suno_song_not_ready`; other errors are `400 invalid_suno_song_id`, `403 suno_access_not_enabled`, `404 suno_song_not_found`, `409 suno_not_connected` / `suno_reauth_required`, `429 suno_rate_limited`, and `503 suno_unavailable`.

### Importing a song

`POST /v1/studio/tracks/{id}/imports/suno-song`

```ts
interface SunoSongImportRequest {       // unknown fields → 400
  song_id: string;                      // 1–64 of [A-Za-z0-9-]
  documents?: "import" | "current" | "none";   // default "import"
  timing?: boolean;                     // default true
  confirm_download_credit?: boolean;    // default false; see below
}
interface SunoSongImportResult {
  audio: TrackAudio;                    // §15, origin "suno"
  documents: SunoImportResult | null;   // §10's report; null unless documents was "import"
  timing_status: "complete" | "processing" | "unavailable" | "skipped" | "failed" | "unmatched";
  timeline: TimelineSummary | null;     // §16, origin "aligner", NOT current
  timing_counts: { lines_timed: number; lines_untimed: number; words_dropped: number } | null;
                                        // set for "complete" and "unmatched" only
  reused_asset: boolean;                // the file was already in the library: nothing was downloaded
  documents_missing: boolean;           // only when keeping a generated song (§18); false here
}
```

**`201`** when the track got a new audio version. **`200` replay** when this track already has this song: that version comes back with `timing_status: "skipped"`, `documents: null`, and nothing is written (Suno is not even called). A repeated or double-submitted request is safe.

**One request, one transaction.** Either everything is written (documents, audio version, timeline) or nothing is.

| `documents` | What happens | Links of the audio version |
|---|---|---|
| `"import"` (default) | The song's title, style, avoided style, lyrics, model and controls go through the Suno importer (§10) and become the track's **current** plan and lyrics (`origin: "import"`; unchanged content writes no new version). Max Mode is never imported; Suno does not provide voice or vocal gender. A title over 200 characters is left out (the plan keeps its own). | exactly those versions |
| `"current"` | Nothing is written to the documents. | the track's current plan and lyrics, whatever they are (none, if there are none) |
| `"none"` | Audio only. | none |

⚠️ **`"import"` needs a lyrics language.** Suno gives none, so it comes from the track's current lyrics, else the project artist's `default_language`. Without either, a song with lyrics is `422 import_invalid` with issue `{path: "language", code: "language_required"}`, before anything is downloaded: ask the user to set the artist's default language, or import with `"current"` / `"none"`. A song **without lyrics** under `"import"` is `422 suno_song_has_no_lyrics`: offer an audio-only import (use `has_lyrics` to choose the default). Lyrics, style or avoided style the importer cannot take (over §10's limits) are `422 import_invalid`, paths `lyrics` / `style` / `exclude` / `plan.…`, also before any download.

**The two "send it again" answers** (always with the **same body**, plus the confirmation once given):

- `409 suno_download_requires_credit` (`detail: {"confirm_field": "confirm_download_credit", "download_credits_remaining"?: number}`, the second when Suno says how many are left): downloading this song would spend one of the user's Suno download credits. **Ask the user**; if they agree, send the request with `confirm_download_credit: true`. Never set it without asking. Keep it `true` on any resend that follows.
- `409 suno_processing` (`Retry-After: 10`): Suno is still preparing the file. Wait and send again.

**Reuse:** if any of your tracks already has this song, its stored file is attached again (`reused_asset: true`): no download, no second credit. **The audio** is stored like any upload (§15): tags and pictures removed, same format and duration rules, and the same typed `422`s (`audio_format_not_supported`, `invalid_audio`, `audio_duration_out_of_range`, …); `502 upstream_error` / `503 service_unavailable` if storage or processing fails.

### Timing

| `timing_status` | Meaning |
|---|---|
| `complete` | a timeline was saved |
| `processing` | Suno is still working it out: fetch it later (below). The import succeeded |
| `unavailable` | Suno has no timing for this song |
| `skipped` | not asked (`timing: false`), or the audio links no lyrics (`documents: "none"`, `"current"` without lyrics, or imported lyrics that are headers only), or a replay |
| `failed` | the timing could not be mapped onto the lyrics; the import is kept (time it in the editor) |
| `unmatched` | Suno's timing timed **none** of the linked lyric lines, so **no timeline was saved** (`timeline: null`); `timing_counts` says how many lines were checked (`lines_timed: 0`). The import succeeded. Usually the linked lyrics are not what Suno sang (`documents: "current"` linked other lyrics, or the lyrics were changed on suno.com); `words_dropped > 0` means words matched but none of their times could be kept. Suggest re-importing the lyrics (below) |

**After `unmatched`** (or `422 suno_timing_unmatched` below), suggest **re-importing the song's lyrics** (`documents: "import"`). ⚠️ Sending the song import again to a track that **already has the song** is a replay: `200`, nothing written, whatever `documents` says. So either:

- import the song into **another track** with `documents: "import"` (the stored file is reused: no download, no credit); or
- keep this audio version: bring the song's lyrics in with the Suno text importer (§10), point the audio at the new versions with `PATCH` (§15; still allowed, because no timeline was saved), then fetch the timing later (below).

⚠️ **The timeline is a draft from Suno's aligner and is never current by itself.** Show it in the timeline editor, let the user review it, and set it current with `PUT /v1/studio/audio/{id}/current-timeline` (§16) only when they accept it. It times the lines whose words match what Suno sang; others stay untimed (`lines_untimed`), no time is ever invented, and a time that would overlap or run past the audio is dropped, not moved (`words_dropped`). Words with `inferred: true` are Suno's guesses.

**Later:** `POST /v1/studio/audio/{id}/timelines/imports/suno` with body `{}` → `201 {timeline: TimelineSummary, timing_counts}`, or `200` when that exact timeline already exists. `409 suno_timing_processing` (`Retry-After: 30`) while Suno is working; `422 suno_timing_unavailable` when it has none; `422 suno_timing_unmatched` when its timing times none of the linked lyric lines (**nothing is saved**; see above); `409 audio_not_from_suno` for audio not imported from Suno; `409 audio_has_no_lyrics` for audio that links no lyrics (link them first with `PATCH`, §15; the links freeze once a timeline exists).

### Audio versions

`TrackAudio` (§15) gains:

```ts
  origin: "upload" | "suno";
  external: { provider: "suno"; ref: string } | null;   // ref = the Suno song id; set exactly when origin is "suno"
```

`TrackDetail.current_audio` and the list carry them. The attach route (§15) cannot create a `suno` version, and the timeline routes (§16) cannot create an `aligner` one: unknown fields are `400`.

### Errors

`{error, message, status_code, detail}`; messages are static. `Retry-After` is in seconds.

| `error` | Status | When | `Retry-After` |
|---|---|---|---|
| `suno_not_connected` | 409 | no connection: show "Connect Suno" | |
| `suno_reauth_required` | 409 | the connection stopped working or lacks a required scope: connect again | |
| `suno_access_not_enabled` | 403 | another 403 on an account read; Suno may not have enabled this account for connected apps | |
| `suno_song_not_found` | 404 | not visible, or not the user's song | |
| `suno_song_not_ready` | 409 | Suno has not finished the song | |
| `suno_song_has_no_lyrics` | 422 | `documents: "import"` on a song without lyrics | |
| `suno_download_requires_credit` | 409 | confirm and resend (above) | |
| `suno_download_not_allowed` | 403 | the Suno plan or permissions do not allow the download | |
| `suno_insufficient_credits` | 402 | no download credits left on Suno | |
| `suno_processing` | 409 | resend (above) | 10 |
| `suno_rate_limited` | 429 | Suno is limiting requests (also its daily download limit) | Suno's, else 60 |
| `suno_unavailable` | 503 | Suno failed, answered something unexpected, or the file could not be fetched | |
| `suno_import_limit` | 429 | more than **30** imports in an hour (`SUNO_IMPORTS_PER_USER_PER_HOUR`); deleting audio does not reset it. A replay is never refused by the limit | 3600 |
| `suno_timing_processing` | 409 | later timing route: not ready | 30 |
| `suno_timing_unavailable` | 422 | later timing route: Suno has none | |
| `suno_timing_unmatched` | 422 | later timing route: Suno's timing times none of the lyric lines; nothing saved (see "Timing") | |
| `audio_not_from_suno` | 409 | later timing route on audio not imported from Suno | |
| `audio_has_no_lyrics` | 409 | later timing route on audio without lyrics | |
| `invalid_cursor` | 400 | a library cursor Apex did not issue | |

Also possible on the import: `404 not_found` (not your track), `409 audio_version_limit_reached` (20 per track, checked before any download), `422 import_invalid`, and the upload's errors above.

### Notes for the UI

- Treat the import as one long request (a download and audio processing): show progress, keep the button disabled, and resend only on the two answers above (or after a network error: it is safe, see replay).
- After an import with `documents: "import"`, refetch the track: its current plan and lyrics changed.
- Offer "Fetch timing" on `suno` audio versions that link lyrics and have no timeline.

---

## 18. Suno generation

A user who connected Suno **and allowed spending** generates songs **from a track's plan and lyrics**, on **their own Suno credits**. A request returns one or two songs, which appear as **song versions** of the track — candidates, not audio versions. A replay of a pre-S2e request may return one song. Suno refuses to stream its songs to third-party apps, so the user opens each `song_url` on suno.com to listen. They can **keep** a song: only then is it downloaded (a Suno **download credit**, after they confirm) and becomes an audio version linked to the exact plan and lyrics it was made from, with Suno's timing. A kept song plays in Apex like any track audio. Free in Apex.

**What leaves Apex:** the rendered title, style (the plan's and the artist's tags, and the tempo), styles to avoid and lyrics (with section headers and delivery rows), plus `model`, `vocal_gender`, `voice_id` and explicitly selected `controls` — sent only on the user's request, only to their own Suno account.

### Gating

`SUNO_GENERATION_ENABLED` (default **off**) on top of the Suno link (§17) and the studio (§1). When any of the three is off, every route below answers `404`, even before authentication, and `authorize {generate: true}` answers `404`. Hide the generation UI on a `404` from `GET /v1/integrations/suno/account`. Mutations are legal-enforced.

### Allowing spending (consent upgrade)

Generating needs Suno's `credits:spend` permission, which is **never** asked for on an ordinary connection. To allow it, connect again (§17) with `generate: true`:

```
POST /v1/integrations/suno/authorize   {"generate": true, "return_to"?: …}
```

The callback redirects with `#suno=connected` when connected. If the user allowed the import permissions but **declined spending**, the account is still connected (imports work) and the fragment is `#suno=connected&suno_generate=denied`. `SunoConnection.can_generate` says whether spending is allowed; offer "Allow generating" (the same two steps with `generate: true`) when it is `false`. Connecting again replaces the link (§17).

### Account and voices

Both `Cache-Control: no-store`, passed through, never stored. Errors: `409 suno_not_connected` / `suno_reauth_required`, `403 suno_access_not_enabled`, `429 suno_rate_limited`, `503 suno_unavailable`.

```ts
interface SunoAccount {                       // GET /v1/integrations/suno/account
  plan_name: string;
  credits_remaining: number;                  // song-generation credits
  download_credits_remaining: number;         // keeping a song may spend one
  monthly_limit: number;
  allowed_models: string[];                   // the `model` values you may send
  can: {
    generate_custom: boolean;                 // the plan allows it AND the link has credits:spend
    advanced_controls: boolean;               // styles to avoid, vocal_gender, weirdness and style_influence
    voices: boolean;
    download: boolean;
  };
}
interface SunoVoicePage {                     // GET /v1/integrations/suno/voices
  items: { id: string; name: string; image_url: string | null; is_owned: boolean }[];
  next_cursor: string | null;                 // opaque; anything else sent back is 400 invalid_cursor
}
```

`voices?collection=own|loved&cursor&limit&query` (`collection` default `own`; `limit` 1–50, default 20; `query` 1–200 matches a name within the collection, or a voice's id). Offer voices for an artist's `suno_voice_id` (§2) and for a request's `voice_id` from this list only.

### Submit

`POST /v1/studio/tracks/{id}/suno-generations` with a required **`Idempotency-Key`** header (1–128 characters).

```ts
interface SunoGenerationCreate {              // unknown fields → 400
  plan_version_id?: UUID | null;              // the pair, as the Suno export takes it (§8): none = the current pair;
  lyrics_version_id?: UUID | null;            //   a plan alone = no lyrics; lyrics alone = the current plan with them
  model?: string | null;                      // ^[a-z0-9][a-z0-9.-]{0,31}$; one of allowed_models
  vocal_gender?: "male" | "female" | null;
  controls?: SunoControls;                    // explicit for this request; never filled from the plan
  voice_id?: string | null;                   // omitted = the artist's default voice; null = no voice
}
```

`controls` contains optional `weirdness` and `style_influence` values from 0–1 and integer `variety` from 0–4. Values are rounded to two decimals when frozen. Omitted controls, and an empty controls object, send no controls to Suno. The generation request never reads the plan's `suno` block: the client may prefill it, then must send the values explicitly.

**`202`** with the queued `SunoGeneration`; **`200`** when the key replays an earlier submit with the same track and body (as sent: omitting `voice_id` and sending `null` are different bodies); the same key with anything else is `409 idempotency_conflict`. A replay is answered even if the link was disconnected since. The server renders and **freezes** what it will send now: later edits to the plan, lyrics or artist change nothing. The request never calls Suno; Apex submits through Suno's MCP `audio-create` tool and polls in the background, **with the page closed too**. A replay of a request made before S2e may return one song.

**Voice rules.** Omitted `voice_id`: the project artist's `suno_voice_id`, if any. `null`: no voice. Suno takes a voice **or** a `vocal_gender`: with an artist that has a voice, send `voice_id: null` to use a gender (`422 suno_voice_and_vocal_gender` otherwise). An **instrumental** plan takes **no vocals** (Suno **sings** whenever it is given a voice): the artist's voice is not applied to it, and a named `voice_id` or a `vocal_gender` is `422 suno_vocals_on_instrumental`, with `detail: {"field": "voice_id" | "vocal_gender"}` (`voice_id` when both are sent).

**Refused before anything is sent or counted** (in this order): a conflicting key (a replay is answered at this step, before any other refusal), the connection (`suno_not_connected`, `suno_reauth_required`, `suno_scope_required` with `detail.scope`), the limits, the pair (`plan_required`, `not_found`, `lyrics_incompatible_with_plan`, §8), a field Suno would be sent that is over its limit (`422 suno_fields_over_limit`, `detail.fields` of `title` / `style` / `exclude` / `lyrics`: show the export's counts, §8), a song that is not instrumental without a single lyric line (`422 suno_lyrics_required`; section headers alone are not lyrics), the voice rules, and the song cap.

**Limits:** **20** generations per user per hour (`429 suno_generation_limit`, `Retry-After: 3600`; deleting nothing resets it), at most **3** queued or submitted at once (`409 suno_generation_busy`), and at most **100** song versions per track, reserving room for up to two songs per queued generation (`409 suno_song_limit_reached`: dismiss some).

### Generations and songs

```ts
type SunoGenerationStatus = "queued" | "submitted" | "succeeded" | "failed";
type SunoSongStatus = "pending" | "streaming" | "complete" | "error";

interface SunoGeneration {
  id: UUID;
  track_id: UUID;
  status: SunoGenerationStatus;
  error_code: SunoGenerationErrorCode | null; // set exactly when failed (below)
  detail: { suno_code: string } | null;        // Suno's own code behind suno_request_refused, when it has one
  plan_version_id: UUID | null;                // what it was made from; null once deleted
  lyrics_version_id: UUID | null;              // null for no lyrics, or once deleted
  model: string | null; vocal_gender: "male" | "female" | null; voice_id: string | null;
  controls: SunoControls | null;              // the controls explicitly frozen for this request
  voice_source: "artist" | "request" | "none";
  created_at: ISODateTime;
  submitted_at: ISODateTime | null;
  finished_at: ISODateTime | null;
  songs: SunoSongVersion[];                    // Suno's order; empty until Suno accepts
}
interface SunoSongVersion {
  id: UUID;
  generation_id: UUID;
  position: number;                            // 0, 1
  status: SunoSongStatus;
  title: string | null;
  duration_ms: number | null;                  // once complete
  image_url: string | null;                    // loaded by the browser from Suno
  song_url: string | null;                     // where the song is listened to (suno.com)
  kept_audio_id: UUID | null;                  // this track's audio version kept from the song
}
```

The text that was sent is never returned. The routes (`Cursor` pages newest first; `limit` 1–50, default 20):

| Method | Path | Success |
|---|---|---|
| GET | `/v1/studio/tracks/{id}/suno-generations?cursor&limit` | `200 CursorPage<SunoGeneration>` (`400 invalid_cursor`, `404 not_found`) |
| GET | `/v1/studio/suno-generations/{id}` | `200 SunoGeneration` (`404 not_found`) |

**Lifecycle:** `queued → submitted → succeeded | failed`, or `queued → failed`. `succeeded` when every song settled and at least one is `complete`; `failed` otherwise. A submit that fails for a passing reason is retried for up to **10 minutes** after the request (the same input under the same key, so a retry never pays twice); a submitted generation that has not settled after **15 minutes** fails `suno_generation_timeout`. **A failed generation keeps its songs:** Suno made them on the user's credits and they are in the user's Suno library. A song can finish after its generation timed out; keeping it still works (below).

**`error_code` values** (`SunoGenerationErrorCode`):

| `error_code` | Meaning |
|---|---|
| `suno_insufficient_credits` | not enough Suno credits |
| `suno_feature_not_on_plan` | a requested feature (advanced controls, a voice, a model) is not on the user's Suno plan |
| `suno_model_not_allowed` | the model is unknown or not on the plan (reserved: until Suno's code for it is recorded, this reads `suno_request_refused`) |
| `suno_voice_not_found` | Suno does not know the voice (e.g. deleted on suno.com): choose another |
| `suno_voice_not_ready` | the voice is still processing (reserved, like `suno_model_not_allowed`) |
| `suno_request_refused` | Suno refused the request; `detail.suno_code` when it gave a code |
| `suno_rate_limited` | Suno kept limiting requests for the whole retry window |
| `suno_unavailable` | Suno kept failing for the whole retry window |
| `suno_reauth_required` | the connection stopped working: connect again |
| `suno_not_connected` | the account was disconnected |
| `suno_scope_required` | the connection no longer allows spending: connect with `generate: true` |
| `suno_generation_failed` | Suno failed both songs |
| `suno_generation_timeout` | not submitted within the retry window, or not finished within 15 minutes (a song may still finish: try keeping it) |
| `internal_error` | an unexpected error in Apex |

### Event: `studio.suno_generation.updated`

On the user's SSE channel after every committed change of a generation or its songs:

```ts
{ generation_id: UUID; track_id: UUID; status: SunoGenerationStatus; revision: number;
  error_code: SunoGenerationErrorCode | null; songs: { id: UUID; status: SunoSongStatus }[] }
```

Ids and statuses only. Apply a frame only when its `revision` is greater than the cached one, then refetch the generation for titles and links (delivery is lossy; polling `GET /v1/studio/suno-generations/{id}` is the fallback).

### Keeping a song

`POST /v1/studio/suno-songs/{id}/keep` with `{timing?: boolean = true, confirm_download_credit?: boolean = false}`.

It is **the Suno song import** (§17) with the generation's plan and lyrics, and **answers exactly as it does**: `201 SunoSongImportResult` (`documents: null`), `200` when the track already has the song, and every import error — in particular the two "send it again" answers:

- `409 suno_download_requires_credit` (`detail.confirm_field`, `detail.download_credits_remaining`): a generated song **costs one download credit the first time**. **Ask the user**, showing the remaining credits, then resend with `confirm_download_credit: true`. A song is paid once.
- `409 suno_processing` (`Retry-After`): send the same body again.

The audio version links **exactly the plan and lyrics the song was made from** (not the track's current pair, which keeping does not change), with Suno's timing as an `aligner` timeline, never current (§17 "Timing"). If those versions were deleted since, the song is still kept, `documents_missing: true` (and `timing_status: "skipped"` without lyrics): say so. Without its plan the audio links nothing; without its lyrics, the plan only.

While a generation is active, only a `complete` song can be kept (`409 suno_song_not_ready`); after it finished or failed, a song Apex last saw unfinished may be kept if Suno has finished it (else the same `409`). A kept song shows `kept_audio_id`. Kept songs count as Suno imports (§17's hourly limit).

### Dismissing a song

`DELETE /v1/studio/suno-songs/{id}` → `204`. Removes the song version from the track; **the song stays in the user's Suno library**, and an audio version kept from it stays. `409 suno_song_pending` while its generation is `queued` or `submitted`; `404 not_found`. Dismissing the last song of a finished generation removes the generation too.

### Deleting a track

`DELETE /v1/studio/tracks/{id}` answers **`409 suno_generation_in_progress`** while the track has a `queued` or `submitted` generation: Suno is making its songs, or already has, on the user's credits, so they are never removed along with the track. Tell the user to **wait for the songs** (it is a different code from `run_in_progress`, the planner's, §11); the lifecycle deadlines above end every generation, as long as Apex's generation worker is running. A `succeeded` or `failed` generation never blocks: it and its song versions go with the track, as audio versions do, and **the songs stay in the user's Suno library**.

### Request errors

| `error` | Status | When | `Retry-After` |
|---|---|---|---|
| `idempotency_key_required` | 400 | submit without a usable key | |
| `suno_not_connected` | 409 | no connection | |
| `suno_reauth_required` | 409 | connect again | |
| `suno_scope_required` | 409 | spending not allowed (`detail: {"scope": "credits:spend"}`) | |
| `idempotency_conflict` | 409 | the key was used with another request | |
| `suno_generation_limit` | 429 | more than 20 generations in an hour | 3600 |
| `suno_generation_busy` | 409 | 3 generations are already active | |
| `suno_song_limit_reached` | 409 | the track has no room for two more songs (`detail.limit`) | |
| `suno_fields_over_limit` | 422 | `detail.fields` are longer than Suno takes | |
| `suno_lyrics_required` | 422 | not instrumental, and no lyric line | |
| `suno_voice_and_vocal_gender` | 422 | a voice and a vocal gender | |
| `suno_vocals_on_instrumental` | 422 | a voice or a vocal gender for an instrumental plan (`detail.field`: `voice_id` \| `vocal_gender`) | |
| `suno_song_not_ready` | 409 | keep a song Suno has not finished (or failed) | |
| `suno_song_pending` | 409 | dismiss while the generation is active | |
| `suno_generation_in_progress` | 409 | delete a track while one of its generations is active | |

Also from the pair: `404 not_found`, `409 plan_required`, `409 lyrics_incompatible_with_plan` (§8). Keeping also answers every §17 import error.

### Notes for the UI

- **Show the credits** (`GET …/account`): song credits before generating, download credits before keeping.
- **Ask before spending a download credit** — never send `confirm_download_credit: true` on your own.
- Say that **dismissed songs stay in the user's Suno library** (Apex only forgets them).
- Generation takes about a minute: show the queued and submitted states, let the user leave the page, and offer its Suno link as soon as `song_url` is available.
- Offer `model` from `allowed_models`, and advanced controls only when `can.advanced_controls`; `variety` is available without that plan feature. Prefill from the plan's `options`, but send only values the user submits in this generation request. With a voice chosen (or an artist's default), disable the gender or send `voice_id: null`. For an instrumental plan, offer neither a voice nor a gender.
- After `documents_missing: true`, say that the plan or lyrics the song was made from were deleted.
- While a track has a queued or submitted generation, say that it cannot be deleted until the songs arrive; before deleting a track with finished ones, say that songs not kept disappear from Apex and stay in the Suno library.

---

## 19. Storyboards

A storyboard is an immutable shot list for one audio version and one of that audio version's
complete timelines. The timeline defines the plan and lyrics used to cut the shots. An audio
version's response includes `current_storyboard_id` and `storyboard_count`, including in
`TrackDetail.current_audio`.

### Audio analysis

| Method | Path | Success |
|---|---|---|
| GET | `/v1/studio/audio/{audio_id}/analysis` | `200` with the stored analysis |
| POST | `/v1/studio/audio/{audio_id}/analysis/imports/suno` | `201` insert, `200` replacement or replay, `202` partial |

Both routes require Studio and authentication and send `Cache-Control: no-store` on success. The
import also requires the Suno link feature and the user's connected account. The request has no
body. Analysis is fetched only on this explicit request, at no token cost. Audio versions sharing
the same library asset share its cached analysis. Re-import replaces the analysis in place when
its normalized contents change.

```ts
interface AudioAnalysis {
  source: "suno" | "apex";  // label "apex" with the product brand (Synthara, vex), never "Apex"
  analyzer: string | null;  // "<beat tracker>+<key estimator>" for "apex"; null for "suno"
  bpm: number | null;
  time_signature: number | null;  // beats per bar
  key: string | null;
  beats: { t_ms: number; bar: number }[];
  sections: { start_ms: number; end_ms: number; label: string }[];
  dropped_beats: number;
  dropped_sections: number;
  partial: boolean;
  created_at: ISODateTime;  // when the current content was stored; unchanged by an identical upsert
}
```

Times are rounded to milliseconds. `created_at` is refreshed when a re-import or re-analysis
replaces the stored content, while an identical upsert leaves it unchanged. Beats must increase
strictly. Beats outside the audio and sections with out-of-range or empty spans are dropped and
counted. Section labels are limited to 40 characters. A downbeat has `bar == 1`, regardless of
meter. `bar = 0` means "position unknown":
an analysis made by Synthara can have beats before its first downbeat, and they carry `bar = 0`.

`GET /v1/studio/audio/{audio_id}/analysis` returns the **effective** analysis: the one the user
chose for the audio version, or, when none is chosen, a complete analysis before a partial one and
Suno's before Synthara's. A chosen source is the only candidate: if it has no analysis, the answer
is `404 analysis_not_found`, never the other source's.

Suno computes the beats (with the tempo, meter and key) and the sections (with the song's
duration) separately, and serves each as soon as it is ready. When Suno is still processing but
supplies beats or sections, the import stores the available parts and returns `partial: true`.
A partial import may have beats and no sections, and a later import completes it. When Suno
cannot compute the sections, the completed analysis has beats and no sections, and is stored
with `partial: false`.

| Error | Status | Condition |
|---|---|---|
| `audio_version_not_found` | 404 | The audio is missing or outside the caller's scope |
| `analysis_not_found` | 404 | No cached analysis for this audio |
| `audio_not_from_suno` | 409 | The audio version has no Suno source |
| `suno_analysis_processing` | 409 | Suno has neither part ready yet. Retry after 30 seconds |
| `suno_analysis_unavailable` | 422 | Suno has no analysis, or it finished without usable beats or sections |
| `suno_analysis_mismatch` | 422 | Suno reports a duration more than 1 s from the file's. Nothing is stored |

Shared Suno errors and retry headers are as in §17.

#### Analyze beats (Synthara's own analysis)

Any audio version can be analyzed by Synthara itself, from its file, without a Suno account. An
analyzer runs as a separate process and finds the beats, the bar positions, the tempo, the meter
and the key. It makes no sections. An analysis is free: no tokens are reserved or charged.

| Method | Path | Success |
|---|---|---|
| POST | `/v1/studio/audio/{audio_id}/analysis/jobs` | `202` a new job, `200` the job already active for this audio file |
| GET | `/v1/studio/audio-analysis-jobs/{job_id}` | `200` |
| GET | `/v1/studio/audio/{audio_id}/analyses` | `200` |
| PATCH | `/v1/studio/audio/{audio_id}` | `200`, with `analysis_source` (below) |

The job routes need Studio, **`AUDIO_ANALYSIS_ENABLED`** and authentication, in that order: while the
feature is off they answer `404` before authentication. Reading the analyses and choosing between
them need only Studio. Every response of these routes sends `Cache-Control: no-store`. The POST has
no body and no `Idempotency-Key`: a request for an audio file that already has a queued or running
job returns that job (`200`, with no new event), and this holds across audio versions that share
the file.

```ts
interface AudioAnalysisJob {
  id: UUID;
  audio_version_id: UUID | null;   // null once that audio version is deleted
  kind: "musical";
  status: "queued" | "running" | "succeeded" | "failed";
  error_code: AudioAnalysisErrorCode | null;   // set exactly when failed
  analyzer: string | null;         // set once succeeded
  analysis_id: UUID | null;        // the stored analysis, once succeeded
  created_at: ISODateTime;
  started_at: ISODateTime | null;
  finished_at: ISODateTime | null;
}

interface AudioAnalyses {
  selected_source: "suno" | "apex" | null;   // the user's choice; null is automatic
  effective: AudioAnalysis | null;           // what storyboards and the director read
  analyses: AudioAnalysis[];                 // newest first, at most one per source
  latest_job: AudioAnalysisJob | null;       // the newest job of this audio file
}
```

**Choosing.** `PATCH /v1/studio/audio/{audio_id}` accepts `analysis_source: "suno" | "apex" | null`
next to the other editable fields: omitted keeps the choice, `null` returns to automatic, and
a source needs an analysis from that source (otherwise `422 analysis_not_found`: the code the
read above answers with `404`, here as a validation error of the request). The choice
belongs to the audio version, not to the file, and `TrackAudio.analysis_source` shows it.

**Progress.** A job is `queued`, then `running`, then `succeeded` or `failed`. The server publishes
`studio.audio_analysis.updated` to the owner after every committed change, with
`{ job_id, audio_version_id, status, error_code, analysis_id }`: ids, a status and a code only.
Delivery is lossy, so refetch the job (or `GET …/analyses`) on the event, on a reconnect and when
the page opens. Without an analyzer a queued job fails `analyzer_unavailable` after the queue
timeout; an analysis that stops answering is taken back and tried once more.

| Error | Status | Condition |
|---|---|---|
| `audio_version_not_found` | 404 | The audio version is missing or outside the caller's scope |
| `audio_analysis_job_not_found` | 404 | The job is missing or outside the caller's scope |
| `audio_too_long_for_analysis` | 422 | The audio is longer than `detail.max_seconds` |
| `audio_analysis_rate_limited` | 429 | `detail.reason` is `active` (too many queued or running jobs) or `hourly`; `detail.limit` is the limit |
| `analysis_not_found` | 422 | `analysis_source` names a source that has no analysis for this audio version |

`error_code` of a failed job: `input_missing` (the file is gone), `decode_failed`, `audio_too_long`
(the decoded file is longer than the limit), `no_beats_found`, `timeout`, `analysis_failed`,
`attempts_exhausted` (its analyzer died on every attempt) and `analyzer_unavailable` (nothing took
the job).

**Notes for the UI.**

- Name the source of an `apex` analysis with the product brand, never "Apex".
- Offer "Analyze beats" for any audio version; show `latest_job` while it is active, and offer a
  retry after a failure. Say that it is free.
- With both analyses present, say which one is in use (`effective.source`) and let the user choose.
  Automatic prefers a complete analysis, then Suno's: a Synthara analysis has no sections and is
  `partial: true` when no downbeat was found.
- A beat with `bar = 0` has an unknown position in the bar: do not number it.

### The document

```ts
interface StoryboardDocument {
  aspect_ratio: "16:9" | "9:16" | "1:1";
  style?: string | null;                       // 600 characters
  scenes: {                                   // 1–48
    id: UUID;
    title: string;                            // 1–120 characters
    setting?: string | null;                   // 600 characters
    section_id?: UUID | null;                   // a section of the timeline's plan
    shots: {                                  // 1–40 per scene, 300 total
      id: UUID;
      start_ms: number;
      end_ms: number;
      description: string;                    // 1–1,500 characters
      camera?: string | null;                  // 200 characters
      cast?: { cast_member_id: UUID; look_id?: UUID | null }[]; // at most three
      render?: "references";                  // default
    }[];
  }[];
}
```

IDs are unique across scenes and shots. A shot lasts 500–30,000 ms and stays within the
audio duration. Shots are ordered and may touch across scene boundaries. `is_complete` means
they cover the whole audio exactly. Gaps are permitted on a version created by the user.
Cast references are checked when writing a new version. A look must belong to its referenced
member. Cast members and looks can still be edited or removed afterwards.

The API reports all semantic validation issues in `422 document_invalid`, each with a path and
code. Timing and identity codes are `duplicate_id`, `shot_out_of_range`, `shot_too_short`,
`shot_too_long`, `shot_order`, `shot_overlap` and `unknown_section`. Cast codes are
`cast_member_not_found`, `cast_look_not_found` and `duplicate_cast`. The document limit is
256 KiB of normalized JSON (`document_too_large`). The total shot limit reports
`too_many_shots`. Text is normalized before storing and rechecked for
`empty_after_normalization`, `too_long_after_normalization` and `invalid_character`.

### Versions and routes

| Method | Path | Success |
|---|---|---|
| GET | `/v1/studio/audio/{audio_id}/storyboards` | `200` paginated summaries, newest version number first |
| POST | `/v1/studio/audio/{audio_id}/storyboards` | `201` new version, `200` identical sibling |
| PUT | `/v1/studio/audio/{audio_id}/storyboards/current` | `200` updated `TrackAudio` |
| GET | `/v1/studio/storyboards/{storyboard_id}` | `200` full storyboard |
| DELETE | `/v1/studio/storyboards/{storyboard_id}` | `204` |

List parameters are `limit` (1–50, default 30) and an opaque `cursor`. Create takes
`{content, timeline_id, parent_id?, make_current?}`. The timeline and parent must belong
to this audio. `make_current` defaults to false and is honored on replay. The current route
takes `{storyboard_id}`, with `null` clearing selection. A summary has `id`, `audio_version_id`,
`timeline_id`, `version_number`, `parent_id`, `origin` (`user` or `director`), `is_complete`,
`shot_count`, `duration_ms` and `created_at`. Detail also includes `content`.

| Error | Status | Condition |
|---|---|---|
| `storyboard_not_found` | 404 | Missing or out-of-scope storyboard or parent |
| `timeline_not_found` | 404 | Missing or out-of-scope timeline |
| `timeline_incomplete` | 409 | The cited timeline is incomplete |
| `storyboard_limit_reached` | 409 | This audio already has 50 storyboard versions. `detail.limit` is 50 |
| `storyboard_is_current` | 409 | Clear or change the current storyboard before deleting it |
| `storyboard_has_children` | 409 | Delete descendants first |
| `timeline_has_storyboards` | 409 | The timeline is cited by storyboard versions. `detail.count` is their number |
| `audio_in_use_by_run` / `timeline_in_use_by_run` | 409 | An active director run uses that audio or timeline; an active `shot_prompt` run (§11) also holds the audio of its storyboard |
| `storyboard_in_use_by_run` | 409 | An active `shot_prompt` run (§11, §20) is rewriting a prompt for a shot of this storyboard |

Deleting the audio version removes its timelines and storyboards together. Users edit shot
timings directly in milliseconds.

### Director run

Submit through `POST /v1/studio/tracks/{track_id}/runs` with an `Idempotency-Key` and the §11
run guards, quotas, billing, status and SSE behavior.

```ts
interface StoryboardRunRequest {
  kind: "storyboard";
  brief: string;                              // 1–4,000 characters
  aspect_ratio?: "16:9" | "9:16" | "1:1";       // 16:9 by default
  audio_version_id?: UUID | null;             // defaults to the track's current audio
  timeline_id?: UUID | null;                   // defaults to the audio's current timeline
  cast_member_ids?: UUID[] | null;             // up to six distinct owned members
  memory_ids?: UUID[];
  auto_fill?: boolean;                        // true by default
}
```

Omitting `cast_member_ids` or passing `null` selects the artist's linked performer, when available.
An empty array selects no cast. A listed id that is not one of your cast members is
`422 document_invalid` (`cast_member_ids[i]`, `cast_member_not_found`), and a member named a
second time is `duplicate_cast` at that position. Intake checks the audio, complete timeline, linked plan and
optional lyrics, cast and memory pins before reserving a token. Missing default audio or timeline
returns `409 track_has_no_audio` or `409 audio_has_no_timeline`. Audio shorter than 500 ms returns
`409 audio_too_short_for_storyboard` with `detail.min_ms: 500`, before a run row or reservation is
created.

| Error | Status | Condition |
|---|---|---|
| `audio_too_short_for_storyboard` | 409 | Audio is shorter than the 500 ms minimum shot. `detail.min_ms` is 500 |

The director sees the song plan, timed lyrics, available audio analysis, artist, concept,
selected memories and cast text (names, descriptions, appearance notes, look names and reference
labels), and the brief. It selects from server-provided cuts made from section and lyric-line
starts, analysis section starts, downbeats, and the audio endpoints. Nearby points merge with
their reasons, preserving reviewed section boundaries. A `fill` reason marks an even, server-owned
time point added where music offers no cut for a while. The director's cut notes include each
point's reasons; the model chooses from the menu and cannot invent a time. Downbeat-only points are
thinned toward a 400-point target. Then fill points split any remaining gap over 8 seconds, aiming
for 4-second spacing. All other points are retained, so a timeline with more than 400 required
points can exceed the target.

The run has a 180-second default deadline and a three-call cap. On success,
`Run.result_storyboard_id` points to a complete storyboard with `origin: "director"`.
Its timeline is the resolved run input. Its parent is the current storyboard at claim,
or it is a root if none is selected. If that parent is deleted during the run, the result
uses the current storyboard at save time and reports `parent_version_replaced`. The user reviews
the result, then explicitly makes it current. `Run.cast_member_ids_used` lists the members
included in the prompt, in order.

Cast stays editable and deletable while the director works, and a deletion never discards its
result. The other run warnings are:

| Code | `count` |
|---|---|
| `cast_member_unavailable` | Selected cast members that were deleted before the result was saved. One deleted before the run started is not in the prompt. One deleted while the director worked is removed from the shots that name it. One warning counts both |
| `cast_look_unavailable` | Looks deleted before the result was saved. The shots keep the member, with `look_id: null` |
| `cut_menu_thinned` | Downbeat-only cut points left out of the menu |

A shot left with no cast is valid, and the result still covers the whole audio. Because
`cast_member_ids_used` records the prompt, it can name a member that was removed from the result.
Only the director's result is treated this way: a version you create must name existing cast and
looks (`422 document_invalid`).

`storyboard_invalid`, `content_policy_refused` and `storyboard_limit_reached` are refunded run
failures. The default price is one token.


---

## 20. Shots and takes

A **take** is one video rendered from **one shot** of a storyboard (§19). The user renders takes of one shot, several, or every shot that has no usable take yet, **after confirming a price**, and then **picks one take per shot**. A later phase assembles the picks into the music video; this section stops at the picks.

A take is an ordinary **Wan 3.0** video generation (the same billing, job and polling machinery as `POST /v1/generate`), built from the shot. The studio adds three things on top: a **queue** (a request never calls the video provider), **carry-over** between storyboard versions, and **picks** that keep a take's file.

> **Privacy — tell the user.** A take sends the **prompt** and the **reference images of the shot's cast** to the video provider (Alibaba Cloud Model Studio), and nothing else about the project. An "AI" prompt (§11, `shot_prompt`) additionally sends the shot's text to the configured LLM provider. The server never logs a prompt.

### Gating and requirements

The studio gate of §1 (`404` while it is off); **no separate switch**. The video provider must be configured on the deployment: without it every take **fails at once** (`error_code: "model_not_allowed"`), never silently waiting. Mutations are legal-enforced like every studio mutation. Every route is scoped to the caller: another user's storyboard, audio version or take is `404`.

### Vocabulary

| Word | Meaning |
|---|---|
| **take** | one render of one shot; it belongs to an **audio version and a shot id**, not to a storyboard version |
| **fingerprint** | `sha256` of what the storyboard says about the shot's **picture**: the storyboard's `style` and `aspect_ratio`, the scene's `setting`, the shot's `description`, `camera` and `cast` (member and look ids, in order). It leaves out the shot's **times**, the resolution, the prompt actually sent and the cast's reference images |
| **usable** | for a shot of a storyboard version: the take has the shot's id **and** fingerprint, its job **completed** with an output that has **not expired**, and its clip is **at least as long** as the shot (`duration_s × 1000 ≥ end_ms − start_ms`) |
| **stale** | the take's fingerprint differs from the storyboard's shot: it was rendered from an earlier wording of the shot |
| **expired** | the take was sent but its video is gone (retention swept it, or its job was deleted) |
| **pick** | the take chosen for a shot of an audio version; one per `(audio version, shot)` |

**Carry-over.** Any storyboard version of the audio whose shot has the same id and fingerprint can use a take. Editing a shot's wording makes only **that** shot's takes stale; retiming a shot keeps a take that is still long enough and drops one that is not. Stale takes are still listed (marked `stale`), so nothing paid for disappears from view.

### Endpoints

| Method | Path | Success | Notes |
|---|---|---|---|
| `GET` | `/v1/studio/storyboards/{storyboard_id}/takes/quote` | `200` `TakeQuote` | `?scope=missing\|shots` (default `missing`), `?shot_ids=` (repeated or comma-separated; required for `shots`), `?resolution=480p\|720p\|1080p` (default `720p`). Read-only |
| `POST` | `/v1/studio/storyboards/{storyboard_id}/takes` | `202` `{ takes }` · `200` replay | **`Idempotency-Key` required** (1–128 chars). Nothing is sent to the provider in this request |
| `GET` | `/v1/studio/storyboards/{storyboard_id}/shots` | `200` `ShotsOut` | every shot with its takes and its pick |
| `GET` | `/v1/studio/takes/{take_id}` | `200` `TakeDetailOut` | the only read that carries the **prompt** |
| `PATCH` | `/v1/studio/takes/{take_id}` | `200` `TakeDetailOut` | `{ "in_library": bool }` |
| `DELETE` | `/v1/studio/takes/{take_id}` | `204` | not while picked or in flight |
| `PUT` | `/v1/studio/audio/{audio_id}/shots/{shot_id}/pick` | `200` `{ audio_version_id, shot_id, take_id }` | `{ "take_id": uuid \| null }`; `null` unpicks |

### Quote, then render

```http
GET /v1/studio/storyboards/{id}/takes/quote?scope=missing&resolution=720p
→ 200 { "resolution": "720p",
        "takes": [ { "shot_id": "…", "mode": "r2v", "reference_count": 3, "duration_s": 4, "tokens": 17 }, … ],
        "total_tokens": 61 }
```

`scope=missing` prices **every shot without a usable take that is completed or on its way**: a queued take, or one whose job is still working, with the shot's fingerprint, a long enough clip, **and the requested resolution or higher** covers it. A 720p take does not cover `missing` at 1080p, which is how a draft board is upgraded; a 1080p take does cover `missing` at 720p. A shot that only has **stale** takes counts as missing. A client showing a “render missing” count must use this quote's `takes.length` for the chosen resolution, not count `usable` flags. The price of a take is what the ordinary generation path charges for it (`billed_seconds = duration_s`, one input per reference, the resolution): a **confirmation, not a reservation**.

```http
POST /v1/studio/storyboards/{id}/takes
Idempotency-Key: 6f1c…
{ "scope": "missing" | "shots",
  "shot_ids": ["…"],                  // 1–300, required for "shots", not allowed for "missing"
  "resolution": "720p",               // 480p | 720p | 1080p
  "prompts": { "<shot id>": "…" },    // optional; "shots" only; 1–4096 characters each
  "prompt_sources": { "<shot id>": "edited" | "ai" },   // required for every entry of "prompts"
  "expected_tokens": 61 }             // the quote's total_tokens
```

The server recomputes the price under the track and audio locks; a different total is **`409 quote_changed`** with `detail.total_tokens`: show the new price and ask again. It then checks that the balance covers it (**`402 insufficient_balance`**, the billing error's shape) and the limits below, and writes one **`queued` take per shot**, in document order. `202` means "queued"; a take is **charged when the worker sends it** (one reservation per take, by the ordinary path), not here. A request that selects nothing (`missing` and everything is covered) answers `202` with `takes: []`.

- **Prompt.** A shot's prompt is the **server template** unless `prompts` carries one for it: `Style: …`, `Setting: …`, the shot's description, `Camera: …`, then one line per cast member (`Image 1–3 are Mira: <appearance>`, or `Mira: <appearance>` for a member without references). Empty parts are left out. The take stores the exact text sent and its `prompt_source` (`template`, `edited` or `ai`). A prompt over 4,096 characters **after normalization** is `422 shot_prompt_too_long`: it is never truncated.
- **Mode.** A shot whose cast has references is **`r2v`** (reference-to-video) with up to **8** reference images; a shot without any is **`t2v`** (text only). Each cast member with references gets `⌊8 / k⌋` of the 8 slots, `k` being how many members have any, and the remainder goes to the earliest; a member takes the look's references when the shot names a look, else all of theirs, in their stored order. The prompt names them: `Image 1–3 are Mira; Image 4–5 are Jo`.
- **Duration.** `ceil(shot length / 1 s)`, within the model's `2 … 30` s (a shot under 2 s renders 2 s; the assembly trims it).
- **Cast.** Cast is never frozen into a storyboard. A shot that names a member or look that has been deleted is **`422 document_invalid`** with the issue `scenes[i].shots[j].cast[k].cast_member_id` / `cast_member_not_found` (or `.look_id` / `cast_look_not_found`): nothing is queued, nothing charged. A cast **reference** deleted after the take was queued fails the take (`reference_missing`) rather than sending other images than the prompt names.
- **Idempotency.** The same key with the same body replays the same takes (`200`); the same key with another body is `409 idempotency_conflict`. One request makes at most one take per shot.

**Limits.** At most `STUDIO_TAKES_QUEUED_PER_USER` (default **60**) takes queued or rendering per user (`409 takes_queue_full`, `detail.limit`) and at most `STUDIO_TAKES_PER_SHOT` (default **20**) per `(audio version, shot)` (`409 shot_take_limit`, `detail.limit`): delete some to render more.

### A take's life

```
queued ──sent──▶ submitted ──(the job's own status)──▶ completed | failed | cancelled …
   └──refused / overdue──▶ failed
```

A take owns **three** states: `queued` (nothing sent yet), `submitted` (its `job_id` exists) and `failed` (it failed **before** a job existed). After `submitted` the take's state is **the job's own status**, read through the join and never copied: `TakeOut.job_status` is the job's. (`job.status_changed` events of the job id keep arriving as for any generation.) The worker sends queued takes **oldest first, at most `STUDIO_TAKES_IN_FLIGHT_PER_USER` (default 3) at a time per user**.

- **Throttled** (the model's rate limit, or the provider's): the take **stays queued** and is tried again after a growing backoff (15 s, doubling to 5 min). A take still queued after `STUDIO_TAKE_QUEUE_DEADLINE_SECONDS` (default 3,600) fails `submit_timeout`: it was never sent, so nothing is charged.
- **Refused for good**: that take fails, the others are unaffected, and nothing is charged.
- **Unexpected**: it is retried, and fails `internal_error` after five claims.

| `error_code` of a `failed` take | Meaning |
|---|---|
| `insufficient_tokens` | the balance no longer covered it when it was sent |
| `model_not_allowed` | the video model is not served (provider not configured, disabled, or not allowed for the product) |
| `reference_missing` | a cast reference was deleted after the take was queued |
| `submit_timeout` | waited in the queue past the deadline |
| `invalid_request` | the provider or the generation checks refused the request |
| `internal_error` | anything unexpected |

### Reading shots

`GET …/shots` returns every shot **in document order**:

```jsonc
{ "storyboard_id": "…",
  "shots": [ {
    "shot_id": "…", "fingerprint": "…", "duration_ms": 4000,
    "takes": [ {                       // newest first; takes of an earlier wording too
      "id": "…", "shot_id": "…",
      "status": "queued | submitted | failed",
      "job_status": null,              // the job's own status once sent, else null
      "usable": true, "stale": false, "expired": false,
      "mode": "r2v", "duration_s": 4, "resolution": "720p",
      "prompt_source": "template | edited | ai",
      "in_library": false,
      "output": { "id": "…", "content_url": "/v1/content/outputs/…" },   // null until it has a video
      "error_code": null, "created_at": "…" } ],
    "pick": { "take_id": "…", "usable": true } } ] }   // null without a pick
```

`usable` and `stale` are **against this storyboard version**; `usable` does not depend on resolution; read the take's `resolution` to compare. `pick.usable` says whether the picked take fits this version's shot (a pick is per shot and may name a take that no longer fits a later storyboard: the assembly checks the storyboard it assembles). `output.content_url` is the content proxy URL of the owner's own cookie. The list carries no prompt.

### Picks

`PUT …/audio/{audio_id}/shots/{shot_id}/pick { "take_id": … }` picks a take for the shot.

- The take must be **this audio's and this shot's** (`404 take_not_found`), **sent and completed** (`409 take_not_ready`) and **not expired** (`409 take_expired`). It need **not** be usable for any particular storyboard.
- **A pick holds the take's file** against retention (a library hold, §14): the file is kept while it is picked. Re-picking moves the hold in one transaction (the old file is released, its retention clock restarts); `null` unpicks and releases. Unpicked takes follow the normal retention (7 days by default): an expired take shows `expired` and cannot be picked.
- Deleting the audio version or the track removes its takes and picks and releases every pick's hold **in the same transaction**.

### Showing a take in the library

With `in_library: false`, a take is absent from `GET /v1/library` and its counts, returns `404` as a lineage focus, ends an ancestor walk when encountered as an ancestor, and is absent as a lineage descendant. A hidden ancestor ends the walk; lineage does not skip over it to show its parents. These rules apply to library browsing and lineage. Direct reads by a known ref or id remain available to the owner: asset detail (`GET /v1/library/assets/{ref}`), group detail (`GET /v1/library/groups/{job_id}`), the content URL (`output.content_url`), using the output as source media, `GET /v1/jobs/{id}`, and bulk metadata actions on a ref the client already holds. `PATCH /v1/studio/takes/{id} { "in_library": true }` restores all library and lineage visibility; `false` hides it again. It is `409 take_not_ready` before the take has a job.

### Deleting

- A take can be deleted unless it is **picked** (`409 take_is_picked`) or **in flight** — queued, or its job still working (`409 take_in_progress`). The video goes through the library's own delete (database first, then storage), and the take row with it; if something else holds the video (a hold of another feature), `409 asset_held` and nothing changes.
- **An audio version or a track with a queued or rendering take cannot be deleted**: `409 takes_in_progress` (paid work never cascades away mid-flight). Once the jobs are finished, the delete goes through and removes the takes, picks and their holds.
- A video whose take is deleted with its audio version is no longer reachable from the studio; it expires with normal retention.

### Event: `studio.take.updated`

Published on the user's SSE channel after a take's **own** state changes (queued, submitted, failed):

```json
{ "event_type": "studio.take.updated",
  "payload": { "take_id": "…", "audio_version_id": "…", "shot_id": "…",
               "status": "submitted", "job_id": "…", "error_code": null } }
```

Delivery is lossy: refetch `GET …/shots` on connect and when in doubt. What happens to the job afterwards arrives as the job's own `job.status_changed` frames (use `job_id`).

### Errors

| Status | `error` | When |
|---|---|---|
| `400` | `idempotency_key_required` / *(validation)* | header missing; malformed body, unknown field, bad `scope` or `resolution`, negative `expected_tokens` |
| `402` | `insufficient_balance` | the balance does not cover the quote |
| `404` | `storyboard_not_found` / `take_not_found` / `shot_not_found` / `audio_version_not_found` | unknown, or not yours |
| `409` | `quote_changed` | the price changed since the quote; `detail.total_tokens` |
| `409` | `takes_queue_full` / `shot_take_limit` | the limits above; `detail.limit` |
| `409` | `idempotency_conflict` | the key was used for another request |
| `409` | `take_not_ready` / `take_expired` | pick or show-in-library before the take is ready / after its video is gone |
| `409` | `take_is_picked` / `take_in_progress` / `takes_in_progress` | deleting, see above |
| `409` | `asset_held` | deleting a take whose video another feature holds |
| `422` | `document_invalid` | the body does not fit together (`prompts`, `prompt_sources`, `shot_ids`), or a shot names deleted cast |
| `422` | `shot_prompt_too_long` | a prompt over 4,096 characters after normalization |

### Notes for the UI

- Always **quote first**, show the total, and send the quote's `total_tokens` as `expected_tokens`; on `409 quote_changed` show the new price.
- Takes are **hidden from the Gallery by default**; offer "Show in library" per take (`PATCH`).
- An edited shot's old takes stay visible as **stale** — offer them, marked, rather than hiding paid work; "Render missing" re-renders only the shots whose picture changed.
- A `queued` take with a growing wait is throttled, not stuck: show it as waiting. A `failed` take never charged the user.
- The "AI" button submits a `shot_prompt` run (§11), shows `result_text` for the user to accept, and sends it as the take's prompt with `prompt_source: "ai"`.

## 21. Track releases (M3)

A release records where one track was published, with an optional link to the exact audio version that went out. Releases belong to tracks, not projects or albums. They never trigger an integration. At most 50 release records may be stored per track.

### Endpoints and order

| Method | Path | Result |
|---|---|---|
| `POST` | `/v1/studio/tracks/{track_id}/releases` | **201** `TrackReleaseOut` |
| `GET` | `/v1/studio/tracks/{track_id}/releases` | `200` `{items: TrackReleaseOut[]}` (up to 50) |
| `GET` | `/v1/studio/releases/{id}` | `200` `TrackReleaseOut` |
| `PATCH` | `/v1/studio/releases/{id}` | `200` `TrackReleaseOut` |
| `DELETE` | `/v1/studio/releases/{id}` | `204` |

REST lists and MCP catalog results use `released_on DESC NULLS LAST, created_at DESC, id DESC`. Track and release ids are owner and product scoped; a missing or foreign release is `404 release_not_found`, while a missing or foreign track is `404 not_found`.

`TrackReleaseOut` contains `id`, `track_id`, `destination`, `label`, `url`, `released_on`, `audio`, `external_id`, `note`, `created_at`, and `updated_at`. The nested `audio` is `{id, version_number, label}` or `null`. `external_id` is read-only and reserved for future integrations.

`destination` is one of `soundcloud`, `bandcamp`, `youtube`, `tiktok`, `suno`, `spotify`, `apple_music`, `other`, or `offline`. `label` is trimmed and must be 1–80 characters when present; it is required for `other` and `offline`. `url` is trimmed, at most 2,048 characters, and must be an HTTPS URL with a host, no userinfo, and no fragment. Its path and query are stored as supplied; no destination-specific host rules apply. `offline` requires `url: null`; every other destination requires a URL. `note` is at most 1,000 characters. `released_on` may be null, or from 1950-01-01 through 366 days from today.

`PATCH` is tri-state: an omitted field is unchanged, and `null` clears nullable fields. Rules are checked against the merged release, so switching to `offline` while a URL is stored requires `url: null` in the same patch. `external_id` is rejected in create and patch bodies as an unknown field.

### Audio versions

An optional `audio_version_id` must belong to this same track (`422 audio_version_not_on_track`, including an unknown or foreign audio id). Deleting an audio version named by a release returns `409 audio_version_is_released`. Clear the release's `audio_version_id` with `PATCH {"audio_version_id": null}` or delete the release before deleting that audio version. Deleting a track, project, or account removes its releases with the track cascade.

### Release errors

| Status | `error` | When |
|---|---|---|
| `404` | `not_found` | The track is unknown or belongs to another user or product. |
| `404` | `release_not_found` | The release is unknown or belongs to another user or product. |
| `409` | `release_limit_reached` | The track already has 50 releases; `detail.limit` is 50. |
| `409` | `release_already_exists` | The same track, destination, and non-null URL already exist. |
| `409` | `audio_version_is_released` | Deleting an audio version still named by a release. |
| `422` | `release_url_invalid` | The URL is not a valid HTTPS URL or exceeds 2,048 characters. |
| `422` | `release_invalid` | A field or merged field combination is invalid; `detail.field` identifies the field. |
| `422` | `audio_version_not_on_track` | The selected audio version does not belong to this track. |

## 22. Release kit (S5a)

The release kit keeps two promotion texts and optional square artwork next to a track's audio. It
is a manual, free feature: there are no AI drafts, generated artwork or release snapshots.

### Text fields

`TrackOut` and `TrackDetail` include nullable `caption` and `story`. `ProjectProfileOut` includes
the library project's nullable `description`.

| Field | Normalization | Limit | Clearing |
|---|---|---:|---|
| `caption` | NFC, trim and collapse whitespace to one line | 140 characters | `null` or blank |
| `story` | NFC, CRLF/CR to LF, trim; preserve line breaks and inner whitespace | 4,000 characters | `null` or blank |
| project `description` | Stored as sent | 4,000 characters | `null` |

`PATCH /v1/studio/tracks/{track_id}` is tri-state for `title`, `caption` and `story`: omitted
fields stay unchanged, `null` clears nullable fields. Caption and story length is checked again
after normalization, so an NFC expansion past the limit is `422 document_invalid` with
`too_long_after_normalization`; a string containing U+0000 is `invalid_character`. Library
project create and patch reject descriptions over 4,000 characters with request validation.

### Artwork

`TrackOut`, `TrackDetail` and `ProjectProfileOut` include `artwork`, either `null` or
`{source, asset, distribution_ready}`. `asset` is the library `MediaObject`, including its
thumbnail variants. `source` is `track` when the track has artwork and `project` when it uses the
album's artwork. Track artwork takes precedence; clearing it immediately resolves the album
fallback. A project profile's artwork always has source `project`.

Artwork accepts a caller-owned library image whose content type is JPEG or PNG, stored dimensions
are known and exactly square, and each edge is at least 800 pixels. `distribution_ready` is false
below 3,000 pixels and true at or above that edge.

| `artwork_not_eligible` reason | Meaning |
|---|---|
| `format_not_accepted` | The image is not JPEG or PNG. |
| `dimensions_unknown` | Width or height is missing. |
| `not_square` | Width and height differ. |
| `too_small` | The square edge is below 800 pixels. |

The library checks ownership, derivative status, media kind and generation-job availability first.
Those retain their existing errors: `404 asset_not_found` or `422 asset_not_eligible` with the
library reason. Artwork-specific failures are `422 artwork_not_eligible` with `detail` containing
`reason`, `width`, `height`, `content_type` and the typed `asset` ref.

| Method | Path | Result |
|---|---|---|
| `PUT` | `/v1/studio/tracks/{track_id}/artwork` | `200 TrackOut` |
| `DELETE` | `/v1/studio/tracks/{track_id}/artwork` | `200 TrackOut`, idempotent; returns the project fallback if present |
| `PUT` | `/v1/studio/projects/{project_id}/artwork` | `200 ProjectProfileOut` |
| `DELETE` | `/v1/studio/projects/{project_id}/artwork` | `200 ProjectProfileOut`, idempotent |

The Studio profile `PUT /v1/studio/projects/{project_id}` only replaces profile fields; it never
changes the artwork pointer. A held artwork cannot be deleted from the library:
`DELETE /v1/library/assets/{asset_ref}` returns `409 asset_held` with its holder kind, either
`studio.track_artwork` or `studio.project_artwork`.

There is no server-side crop, resize or export. The client crops and exports a JPEG no larger than
2 MB before upload; the server stores and serves the original library image.

### Use Suno's cover

For an audio version imported from Suno, the client can fetch that song's cover into the user's
library and set it as the track's artwork. Each request fetches and stores a new upload; there is no
de-duplication. Cover imports count toward `SUNO_IMPORTS_PER_USER_PER_HOUR` alongside song imports.

| Method | Path | Body | Result |
|---|---|---|---|
| `POST` | `/v1/studio/audio/{audio_id}/artwork/imports/suno` | `{}` | `200 TrackOut` |

The audio version must be owned by the caller and have come from Suno. If the song has no cover,
the route returns `422 suno_cover_unavailable`. A fetched image is stored before artwork validation
in a separate transaction. If it fails the artwork rules, the response is `422
artwork_not_eligible`; the image stays in the library and `detail.asset` identifies it so the
client can offer to crop it. Other artwork errors retain their existing statuses: `404
audio_version_not_found` or `asset_not_found`, `409 audio_not_from_suno`, `422 asset_not_eligible`,
and `429 suno_import_limit`. Downloaded-cover refusals use the storage upload errors: `413
file_too_large` when the image exceeds the megapixel budget, `400 validation_error` when it is not a
decodable image, and `503 service_unavailable` when media processing is unavailable. Suno and
storage failures retain the declared `502 upstream_error` or `503 suno_unavailable` /
`service_unavailable` responses.

## 23. Final cut (S4c)

A **final cut** is one music video: the **picked take** of every shot, in storyboard order, with the
song as the only sound. The server assembles it with `ffmpeg`; no model is called and nothing is
sent to a provider. It costs a flat price (1 token by default; the quote is authoritative).

### Gating

The routes require Studio and authentication (`404` while Studio is off). There is no separate
switch.

### Flow

1. `GET …/final-cut/quote` says whether the storyboard can be cut, at what size, and what it costs.
2. `POST …/final-cuts` with `Idempotency-Key` and the quoted `expected_tokens` queues the cut and
   reserves the price.
3. Follow it through `studio.final_cut.updated` events, or `GET /v1/studio/final-cuts/{id}`.
4. `GET /v1/studio/audio/{audio_id}/final-cuts` lists an audio version's cuts, newest first.

| Method | Path | Body / query | Result |
|---|---|---|---|
| `GET` | `/v1/studio/storyboards/{storyboard_id}/final-cut/quote` | `?resolution=480p\|720p\|1080p` | `200 FinalCutQuoteOut` |
| `POST` | `/v1/studio/storyboards/{storyboard_id}/final-cuts` | `FinalCutCreate` | `202 FinalCutOut`; `200` on a replay or de-duplication |
| `GET` | `/v1/studio/audio/{audio_id}/final-cuts` | | `200 FinalCutsOut` |
| `GET` | `/v1/studio/final-cuts/{cut_id}` | | `200 FinalCutOut` |
| `DELETE` | `/v1/studio/final-cuts/{cut_id}` | | `204` |

```typescript
type FinalCutStatus = "queued" | "running" | "completed" | "failed";
type FinalCutErrorCode =
  | "input_missing" | "media_failed" | "assembly_timeout" | "too_large" | "internal_error";
type FinalCutShotReason = "no_pick" | "pick_out_of_date" | "take_unavailable";

interface FinalCutCreate {             // unknown fields → 400
  resolution?: VideoResolution | null; // null: the default resolution
  expected_tokens: number;             // the quote's price_tokens (≥ 0)
}

interface FinalCutQuoteOut {
  ready: boolean;                      // true exactly when problems is empty
  problems: {
    code: "storyboard_incomplete" | "shots_not_ready" | "too_large";
    shots: { shot_id: UUID; reason: FinalCutShotReason }[] | null;  // shots_not_ready only
  }[];
  price_tokens: number;                // 0 when existing_cut_id is set
  default_resolution: VideoResolution | null;  // null while no shot has a pick
  resolution: VideoResolution | null;  // the one asked for, else the default
  width: number | null; height: number | null;
  duration_ms: number;
  estimated_max_bytes: number | null;
  existing_cut_id: UUID | null;
}

interface FinalCutOut {
  id: UUID;
  audio_version_id: UUID;
  storyboard_id: UUID | null;          // null once that storyboard version is deleted
  status: FinalCutStatus;
  error_code: FinalCutErrorCode | null;  // set exactly when failed
  resolution: VideoResolution;
  width: number; height: number;
  duration_ms: number;
  shot_count: number;
  price_tokens: number;
  video: { id: UUID; content_url: string } | null;  // set exactly when completed
  created_at: ISODateTime;
  completed_at: ISODateTime | null;
}

interface FinalCutsOut { final_cuts: FinalCutOut[]; }  // newest first
```

### Readiness

A storyboard version can be cut when it is **complete** (its shots cover the whole song) and every
shot has a **usable pick**. A shot that is not ready has one reason:

| `reason` | Meaning |
|---|---|
| `no_pick` | Nothing is picked for the shot. |
| `pick_out_of_date` | The shot was edited, or became longer than the clip, after the take was rendered. |
| `take_unavailable` | The take's video is gone, expired or not finished. |

The quote lists every problem at once. The request refuses with `409 storyboard_incomplete`, or
`409 final_cut_not_ready` whose `detail.shots` is the same list in storyboard order.

### Resolution, size and price

The default resolution is the **lowest** among the picked takes, so nothing is upscaled unasked. A
higher one may be asked for. The size follows the storyboard's aspect ratio:

| Aspect | 480p | 720p | 1080p |
|---|---|---|---|
| 16:9 | 854×480 | 1280×720 | 1920×1080 |
| 9:16 | 480×854 | 720×1280 | 1080×1920 |
| 1:1 | 480×480 | 720×720 | 1080×1080 |

The video bitrate is capped at 1.5, 3 and 5 Mbit/s for 480p, 720p and 1080p, and audio is
192 kbit/s. `estimated_max_bytes` is `ceil(seconds × (video cap + audio) / 8)`; above the budget
(600 MiB by default, which holds even the longest song allowed, 15 minutes, at 1080p) the
request is `422 final_cut_too_large` (`detail.estimated_max_bytes`, `detail.max_bytes`) and
nothing is charged. Choose a lower resolution.

The price is reserved when the cut is queued and **refunded exactly once if it fails**. A price that
differs from `expected_tokens` is `409 quote_changed` (`detail.total_tokens`); a balance that does
not cover it is `402`, and no cut is created.

### The video

MP4, H.264 (`yuv420p`) at a constant 30 frames per second, with one AAC stream: the song. Takes'
own sound is never used. Shots are joined with hard cuts. A clip of another shape is scaled to fit
and padded with black; a clip longer than its shot is cut after the shot's last frame; a shorter one
holds its last frame. The video is as long as the song.

### What is cut

The request takes a **snapshot** of the picks and the song. A later re-pick, storyboard edit or
storyboard deletion does not change a queued cut. The takes are not pinned by the cut itself: if a
snapshot's input is deleted or expires before assembly, the cut fails `input_missing` and is
refunded.

### The same cut again

- **De-duplication:** when a cut of exactly the same plan (same takes, same spans, same song, same
  size) is queued, running, or completed with its video, the request returns **that** cut with
  `200` and charges nothing; `expected_tokens` is ignored. The quote names it in `existing_cut_id`
  with `price_tokens: 0`. A failed or deleted cut is never returned this way.
- **Idempotency:** `Idempotency-Key` is required (1–128 characters; `400
  idempotency_key_required`). Every accepted request records its key and request hash against the cut
  it first answered with, including a request answered by de-duplication. The same key and hash
  always replay that cut (`200`); a different hash is `409 idempotency_conflict`.

### A cut's life

`queued → running → completed | failed`. Cuts are assembled one at a time per worker, oldest first.
A cut whose worker died goes back to `queued` once and, if it dies again, fails
`assembly_timeout`.

| `error_code` | Meaning |
|---|---|
| `input_missing` | A take or the song could not be found. |
| `media_failed` | A file could not be decoded or encoded. |
| `assembly_timeout` | The assembly took too long, or its worker stopped twice. |
| `too_large` | The finished file exceeded the budget. |
| `internal_error` | Anything else. |

Every failed cut has been refunded.

### Event: `studio.final_cut.updated`

Published on the user's SSE channel after every change of a cut's status:

```json
{ "event_type": "studio.final_cut.updated",
  "payload": { "final_cut_id": "…", "audio_version_id": "…", "status": "completed",
               "error_code": null, "video_id": "…" } }
```

Delivery is lossy: refetch `GET /v1/studio/final-cuts/{id}` on connect and when in doubt.

### The video in the library

A completed cut's video is an ordinary **library upload** with `origin: "studio_final_cut"` (on the
library item and detail; its thumbnails carry the same origin). Its file name is
`{track title} (music video).mp4`. While the cut exists the library pins it (`held: true`; it
never expires and deleting it is `409 asset_held` with holder kind `studio.final_cut`).

### Deleting

- `DELETE /final-cuts/{id}` removes a completed or failed cut and releases its pin. **The video
  stays in the library** and follows normal retention from then on. A queued or running cut is `409
  final_cut_in_progress`. Deleting a cut also forgets its idempotency keys, so a later retry can be
  accepted as a new request.
- Deleting an audio version or a track with a queued or running cut is `409
  final_cut_in_progress`. Otherwise its cuts are deleted with it and their videos are unpinned.

### Errors

| Status | `error` | When |
|---|---|---|
| `400` | `idempotency_key_required` / *(validation)* | header missing or too long; malformed body, unknown field, bad `resolution`, negative `expected_tokens` |
| `402` | `insufficient_balance` | the balance does not cover the price |
| `404` | `storyboard_not_found` / `final_cut_not_found` / `audio_version_not_found` | unknown, or not yours |
| `409` | `storyboard_incomplete` | the shots do not cover the whole song |
| `409` | `final_cut_not_ready` | some shot has no usable pick; `detail.shots` |
| `409` | `quote_changed` | `detail.total_tokens` |
| `409` | `final_cut_limit` | the audio version keeps its most cuts (20 by default); `detail.limit` |
| `409` | `final_cut_in_progress` | deleting a queued or running cut, or its audio version or track |
| `409` | `idempotency_conflict` | the key was used for another request |
| `422` | `final_cut_too_large` | over the size budget |
| `429` | `final_cut_queue_full` | the user already has the most cuts queued or running (2 by default) |

### Notes for the UI

- Quote first; send `price_tokens` as `expected_tokens`. When `existing_cut_id` is set, offer that
  video instead of a new charge.
- For `shots_not_ready`, mark the listed shots and offer to render or pick them.
- Show `queued` and `running` as "assembling"; there is no percentage.
