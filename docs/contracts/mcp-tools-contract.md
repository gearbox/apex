# Synthara MCP Studio catalog tools

The Synthara MCP endpoint exposes the read-only `get_account` tool and, when `STUDIO_ENABLED` is on, nine read-only catalog tools. Every result is scoped in SQL to the authenticated grant's `user_id` and `product_id`. Missing and foreign ids both return the same `not_found` error.

## Tools

All UUID arguments use UUID strings. Optional query arguments may be omitted. `next_cursor` is present on every page and is `null` when the page is final.

| Tool | Arguments | Result |
|---|---|---|
| `get_account` | none | `display_name`, `product_id`, and total `artists`, `projects`, and `tracks` counts. |
| `list_artists` | `cursor?`, `limit=20` (1–50) | `items` of `{id, name, style_tags, active_memory_count, project_count}`, plus `limit`, `has_more`, `next_cursor`. Newest artists first. |
| `get_artist` | `artist_id` | Full profile (`name`, `persona`, `voice_notes`, `default_language`, `aesthetic_references`, `style_tags`, `global_avoid`), `has_default_suno_voice`, active memory and project counts, and up to ten `latest_memories` (`id`, `title`, `occurred_on`) in diary order. The Suno voice identifier is not returned. |
| `list_artist_memories` | `artist_id`, `query?` (1–100 characters), `cursor?`, `limit=20` (1–50) | The `artist_id` must identify the caller's artist; a missing or foreign artist returns `not_found`. Active memories only: `id`, `artist_id`, `title`, full `body`, `occurred_on`, `themes`, `imagery`, `salience`, and `created_at`. Diary order is `occurred_on DESC NULLS LAST, created_at DESC, id DESC`. Query is a case-insensitive literal substring of title or body; `%`, `_`, and `\\` are escaped. |
| `list_projects` | `artist_id?`, `release_kind?` (`single`, `ep`, `album`), `cursor?`, `limit=20` (1–50) | `items` of `{id, name, release_kind, artist_id, artist_name, track_count}`, plus page fields. Newest projects first. |
| `get_project` | `project_id` | `id`, `name`, library `description`, Studio `concept`, `release_kind`, artist id and name, `artwork` facts or `null`, and up to 100 `tracks` in project position order (`id`, `title`, `position`, `has_audio`). `tracks_truncated` reports whether more exist. |
| `list_tracks` | `project_id?`, `artist_id?`, `query?` (1–100 characters), `has_audio?`, `released?`, `cursor?`, `limit=20` (1–50) | `items` of `{id, title, project_id, project_name, artist_id, artist_name, position, has_audio, release_count, created_at}`, plus page fields. Newest tracks first. All provided filters combine. `released` filters on whether at least one release is recorded. |
| `get_track` | `track_id`, `include?` (1–7 values from `plan`, `lyrics`, `audio`, `releases`, `suno`, `analysis`, `release_kit`) | Track identity and requested sections. Omit `include` for the default `plan`, `lyrics`, `audio`, `releases`, and `release_kit`; duplicate values are de-duplicated. `included` records the selected sections. Missing current sections are `null`. |
| `list_releases` | `track_id?`, `project_id?`, `artist_id?`, `destination?` (`soundcloud`, `bandcamp`, `youtube`, `tiktok`, `suno`, `spotify`, `apple_music`, `other`, `offline`), `cursor?`, `limit=20` (1–50) | Release fields plus `track: {id, title}`, `project: {id, name}`, `artist: {id, name}` or `null`, and `audio_version_number` or `null`. Filters combine; foreign identifiers return an empty page. Newest release dates first, undated releases last. |
| `search_studio` | `query` (2–100 characters), `kinds?` (1–5 values from `artist`, `project`, `track`, `memory`, `lyrics`), `limit=5` (1–20 per kind) | `hits` grouped in fixed kind order and `truncated_kinds`. Each hit has `kind`, `id`, `title`, `snippet` (at most 160 characters), and related `artist_id`, `project_id`, and `track_id` when applicable. Omit `kinds` to search all five; duplicate values are de-duplicated. |

### Track sections

- `plan`: current plan version number, origin, creation time, and the saved `PlanDocument` content.
- `lyrics`: current lyrics version number, origin, creation time, `language`, optional `line_syllables`, and `sections`. Each section has `section_id`, `kind`, `label`, and its `lines`; each lyric line appears once in this result.
- `audio`: current audio version number, label, origin, duration, creation time, and total audio version count. Audio bytes and signed URLs are never returned.
- `suno`: the style, exclude, lyrics, instrumental flag, and warnings rendered by the existing Suno renderer for the current plan/lyrics pair; saved plan Suno options; up to twenty newest candidate songs; and `suno_songs_total`. A song URL is returned only when it is HTTPS. `kept` is derived from a matching imported audio version.
- `analysis`: `bpm`, `key`, `time_signature`, typed `sections` (`start_ms`, `end_ms`, `label`), and `partial` for the current audio version. Beat arrays are never returned.
- `releases`: up to 50 release records for the track, with release fields and `audio_version_number` when the release names an audio version. The track's details already identify the track, so these entries do not repeat related track, project, or artist blocks.
- `release_kit`: nullable `caption`, `story`, and `artwork` facts. Artwork facts contain only `source`, `width`, `height`, `content_type`, and `distribution_ready`.

The user is asking their connected agent to read their own Studio, so plans and lyrics are returned whole, including plan `idea`, `references`, and section `notes`, plus artist `aesthetic_references`. Showing this content here does not add it to the Suno export fields. The catalog never returns `suno_voice_id`, performer cast links, storage keys, holds, image URLs, or audio bytes. Artwork facts never contain a URL or an asset reference. Memories are active-only.

### Pagination cursors

List tools use opaque base64url cursors containing a version, tool name, a 16-character SHA-256 fingerprint of canonical filters, and the last row's keyset values. Filter keys are sorted and `null` values are omitted. Cursors are bound to their tool and filters; changing a filter or using another tool's cursor returns `invalid_cursor`. A cursor is not signed because SQL owner and product predicates remain in force for every page. The cursor does not bind the page size.

### Search behavior

Search is case-insensitive literal substring matching. It searches artist name/persona, project name/concept, track title, caption and story, active memory title/body, and line text in the track's current lyrics version. A track match uses the first matching field in this order: title, caption, story. Release records (other than the track's own caption/story) and replaced lyrics versions are not searched. `kinds` accepts 1–5 values; omit it to search all five kinds, and duplicate values are de-duplicated. Track `include` accepts 1–7 values; omit it for the `plan`, `lyrics`, `audio`, `releases`, and `release_kit` default, and duplicate values are de-duplicated. Empty arrays are invalid. `limit` applies separately to each selected kind, and each kind's results are newest first (`created_at DESC`, then id; lyrics use the track's creation time). Snippets are taken from the first matched field and collapse whitespace.

## Errors

Argument errors are rejected by the MCP layer before a tool runs. They are MCP `isError: true` results without `structuredContent`; their text contains `{"error":"Invalid tool arguments","errors":[{"path":"/arguments/limit","message":"Must be >= 1"}]}`. This covers missing required arguments, unknown arguments, wrong types, invalid enum or UUID values, and values outside declared bounds.

Tool errors are MCP `isError: true` results without `structuredContent`. Their text is the standard Apex JSON error envelope:

```json
{"error":"not_found","message":"Resource not found.","status_code":404,"detail":null}
```

| Code | Status | Meaning |
|---|---:|---|
| Argument validation | — | Rejected by the MCP layer before dispatch. Text is `{"error":"Invalid tool arguments","errors":[{"path":"...","message":"..."}]}`; it is not an Apex error envelope. |
| `not_found` | 404 | The requested Studio record is missing or belongs to another user or product. |
| `invalid_cursor` | 400 | Cursor is malformed, for another tool, or bound to different filters. |
| `bad_request` | 400 | A list query is empty after whitespace is stripped; `search_studio` has fewer than 2 characters after stripping (for example, `" a "`); or a defensive service-level argument check fails. |
| `studio_unavailable` | 404 | The request's product does not have the Studio feature. |
| `too_many_requests` | 429 | The OAuth grant exceeded `RATE_LIMIT_MCP_TOOLS`; `detail.retry_after` gives seconds until retry. |
| `internal_error` | 500 | An unexpected server error occurred; exception text is never returned. |

The per-grant tool-call budget defaults to `120/minute`. MCP completion logs contain tool and principal ids, duration, outcome, error code, and result count only. Arguments and results are never logged.
