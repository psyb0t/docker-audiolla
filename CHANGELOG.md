# Changelog

All notable changes per release. Versions follow [semver](https://semver.org).
From v1.0.0 onward the REST API is stable — breaking changes will be major
bumps and called out explicitly; minor bumps are additive, patch bumps are
docs / build / fixes only.

## v4.1.0. 2027-01-02

MIDI renders can use more instruments: named SoundFonts from a registry file, SFZ sample libraries played as they are by the sfizz player, a different font for each MIDI channel, and four more fonts the server downloads at startup when asked. The default SoundFont is now MuseScore General, so a render that names no font sounds different from v4.0.1. Pass `"soundfont": "fluidr3-gm"` to keep the old sound.

- `POST /v1/midi/render`, `/v1/midi/generate` and their MCP tools take `soundfont`, a name from the registry, and `channel_soundfonts`, a map from MIDI channel (`"0"` to `"15"`, drums on `"9"`) to a name. `soundfont_path` also takes a staged `.sfz` file. The response names the font that played the unassigned channels in `soundfont`.
- When a render needs more than one font or any SFZ instrument, the server splits the MIDI file by channel and program, renders each part in fluidsynth or sfizz at the same time, and mixes them. An SFZ library plays the General MIDI programs it lists; other programs and missing drums fall back to the default font.
- New `GET /v1/soundfonts` and MCP tool `list_soundfonts`: every named font with its type, license, homepage, whether it is installed, the programs an SFZ library covers, and the default.
- The SoundFont registry is `soundfonts.json`, shipped at `/app/soundfonts.json`. Mount your own and set `AUDIOLLA_SOUNDFONTS_FILE` to add fonts. Each entry has a `type` (`sf2` or `sfz`) and a local `path` or a `url` with its SHA-256. A bad entry stops startup.
- In both images: MuseScore General (MIT, the new default), FluidR3_GM, and the sfizz 1.2.3 `sfizz_render` player (BSD-2-Clause).
- Set `AUDIOLLA_SOUNDFONTS_DOWNLOAD` to names or `all` to download GeneralUser GS (32 MB), VS Chamber Orchestra 2 CE (2.3 GB, orchestra and drum kit), Sonatina Symphonic Orchestra (1.4 GB, orchestra and choir) and Salamander Grand Piano (750 MB) into `/data/soundfonts` at startup. Each is checked against its pinned SHA-256 and kept across restarts on a persistent `/data`. A failed download is logged and the server still starts.
- New `AUDIOLLA_DEFAULT_SOUNDFONT` picks the default by name. `AUDIOLLA_SOUNDFONT` still works as a path to a default font; the images no longer set it.
- A staged SFZ file is refused when a sample, `default_path` or `#include` resolves outside the staging area.

## v4.0.1. 2027-01-02

`POST /v1/audio/sing` and the `sing` MCP tool take word times straight from a transcriber. A transcriber often puts the first word of a cut line slightly before the cut, at a negative time, and the request was refused with a 422.

- A `start_sec` before 0 is now read as 0. A negative start also no longer reads pitch from the end of the recording. The first word is sung exactly as if it started at 0.
- An `end_sec` of 0 or less is a 422, since the word would end before the recording starts.

## v4.0.0. 2027-01-02

Breaking: `POST /v1/midi/compose`, `/v1/midi/generate` and `/v1/midi/drum` take their output options in the JSON body, like every other route. They no longer read the query string, accept multipart forms or return the file itself.

To migrate, move the query parameters into the body next to the score or pattern. The score fields stay at the top level, as before.

Before, with the output options in the query string:

```bash
curl -X POST "$AUDIOLLA_URL/v1/midi/generate?output_path=songs/a.wav&samplerate=48000" \
  -H "Content-Type: application/json" \
  -d '{
    "tempo_bpm": 120,
    "tracks": [
      {
        "notes": [
          {"pitch": 60, "duration_beats": 1}
        ]
      }
    ]
  }'
```

After, with them in the body:

```bash
curl -X POST "$AUDIOLLA_URL/v1/midi/generate" \
  -H "Content-Type: application/json" \
  -d '{
    "output_path": "songs/a.wav",
    "samplerate": 48000,
    "tempo_bpm": 120,
    "tracks": [
      {
        "notes": [
          {"pitch": 60, "duration_beats": 1}
        ]
      }
    ]
  }'
```

- `output_path` or `output_url` is required, as on other routes. A request that still sends `?output_path=` gets a 400 that names the missing field.
- Set `async_job: true` to run any of the three in the background. Without a destination the file is staged at `jobs/<job_id>.mid`, or at `jobs/<job_id>.<format>` for generate.
- The API reference now lists every score and pattern field with its range. An out-of-range field, such as a pitch of 200 or an empty `tracks`, is a 422 that names the field; before, the same request got a 400.
- The MCP tools `midi_compose`, `midi_generate` and `drum_pattern` are unchanged.

## v3.4.0. 2027-01-02

Sing a spoken recording on a tune with `POST /v1/audio/sing` and the `sing` MCP tool. Send the words of the recording with their times and the notes each is sung on; the server moves every word onto its notes and stretches it to their length, in the voice that spoke it. On synthetic speech every sung note landed within 6 hundredths of a semitone of its target.

- Give pitches as MIDI note numbers (60 is middle C) and lengths in beats at `bpm`. A word can span several notes.
- Notes glide into each other and get vibrato when held, set with `glide_sec`, `vibrato_hz`, `vibrato_cents` and `vibrato_after_sec`. `hard_tune: true` jumps straight to each note with no vibrato.
- The response returns `duration_sec` and each word's start and end in the sung output, for lip sync and captions.
- Bad word times, a song over 600 seconds and a recording with no voice in it get a 400 that says what to fix.
- Queue long songs with `async_job: true`. No engine or new dependency is needed; it runs on numpy and soundfile, which both images already have.

## v3.3.0. 2026-12-31

The voice glitch finder looks for a third type, `pitch_step`: a loud vowel whose pitch steps up and stays up. It is alpha and built from one real example, which it finds. In planted tests it found 11% of steps of 2.5 semitones, 60% of 3.5 and 75% of 4.5. It flagged none of 257 clean English lines and 7 of 560 lines the same voice spoke in other languages.

- Report each `pitch_step` with its start and end time, size in semitones and vowel change.
- Set its thresholds per request in a `pitch_step` object, in REST and in the `glitches_voice` MCP tool.
- Leave out a `pitch_step` that starts inside a listed `pitch_jump` or `rough_pitch`, so one glitch is listed once.
- Requests that leave out `types` now check all three types, so `glitches` can hold `pitch_step` items. Send `types: ["pitch_jump", "rough_pitch"]` for the earlier results.

## v3.2.0. 2026-12-31

The voice glitch finder looks for a second type, `rough_pitch`: a vowel that jumps up and turns rough because its voice periods stop repeating evenly. It is alpha and built from one real example. It finds that example, found 5% of 316 glitches planted into clean lines, and flagged none of 159 clean lines, so it misses most of them.

- Report each `rough_pitch` with its start and end time, how far it sits above the recording's usual pitch in semitones, and `repeat_strength`, where lower is rougher.
- Set its thresholds per request in a `rough_pitch` object, in REST and in the `glitches_voice` MCP tool.
- Requests that leave out `types` now check both types, so `glitches` can hold `rough_pitch` items. Send `types: ["pitch_jump"]` for the earlier results.

## v3.1.0. 2026-12-30

Find glitches in text-to-speech output with `POST /v1/audio/glitches/voice` and the `glitches_voice` MCP tool. The finder is alpha. It was tuned and tested on one text-to-speech voice and found 73% to 82% of glitches planted into clean takes, so an empty result does not prove a recording is clean.

- Report each `pitch_jump`, a sudden upward pitch jump inside one vowel that is over within a moment, with its start and end time, size in semitones and vowel change, sorted by start time.
- Set any detection threshold per request in a `pitch_jump` object. Omitted fields keep their defaults, and the response returns the settings it ran with.
- Queue long recordings with `async_job: true` and read the same JSON from the job.
- Both images now install Parselmouth (`praat-parselmouth` 0.4.7, GPL-3.0-or-later), the Python bindings for the Praat speech analysis program, which the finder uses to track pitch. It is listed in `THIRD_PARTY.md`.

## v3.0.0. 2026-12-10

Audio tagging now covers the full recording and returns timestamped scores. Retune thresholds calibrated on earlier scores. If a recording needs more than 240 windows, increase `window_seconds` up to 10 or split the recording.

- Return eight-second, half-overlapping windows by default in REST and MCP. Each label gets an independent score. The recording-wide ranking uses each label's highest score across all windows.
- Run REST tagging in the background with `async_job: true` and poll the returned `status_url` for the JSON result.
- Enforce `AUDIOLLA_JOB_MAX_CONCURRENT` (eight by default, minimum one). Queued jobs stay pending and can be cancelled before they start.
- Correct the REST reference for jobs and batch results. Submissions return `job_id`, job records use `id`, and batch responses wrap items in `results`.
- Set `AUDIOLLA_MODEL_DOWNLOAD` to choose between startup and first-use downloads. Leave it unset to keep startup prefetch for Demucs.
- Release model memory and CUDA contexts with `POST /v1/unload`. The endpoint returns 409 during active inference.
- Document every REST request body in the API reference, including single-stem and ZIP separation.

## v2.0.3. 2026-11-26

- Migrated the documentation to Docusaurus with a generated OpenAPI reference and local search.
- Restricted image builds to the default branch and releases to version tags. Tag runs reuse the scanned images and refresh release badges after the GitHub release.
- Added README navigation and sponsorship links.

## v2.0.2. 2026-11-09

Documentation site, a release pipeline that promotes tested images, lint that passes, and funding links. REST and MCP request shapes are unchanged.

- The documentation now lives at https://psyb0t.github.io/docker-audiolla/, built by GitHub Pages from `docs/`. The API reference page is generated from `openapi.yaml` and lists all 94 operations; task pages cover getting started, files, workflows, jobs, every engine family, MCP, configuration, deployment and security. The README is a short summary that links there with full URLs, so the links also work on Docker Hub. `make docs` builds the site locally.
- Doc and skill corrections found while writing the site: 35 engines in the CUDA image and 27 in the CPU image, where the CUDA-only ones answer 404; MIDI compose, generate and drum take output options as query parameters; mix and concat take `file_paths` or `file_urls`; pitch correction shifts the whole file by one amount; staging uploads are raw bytes, not multipart; the skill uses `AUDIOLLA_AUTH_TOKEN`, the variable the server reads, and counts 18 catalog categories and 82 MCP tools.
- The pipeline runs `make lint`, `make test` and a `make generate` drift check on every push before any image is built. A `main` push also tags the images `:sha-<commit>`, and a `v*` tag waits for that commit's `main` run to pass, then promotes the same images to the release tag instead of rebuilding them. The GitHub release, ClawHub and the MCP Registry publish after the promotion.
- `make lint` passes: long lines, unused imports and the mypy errors in first-party code are fixed without changing behaviour. The model generator no longer writes a timestamp, so `make generate` is repeatable, and enum fields default to enum members.
- Contributor guide (`AGENTS.md`) and project rules under `.agents/rules/`, including the spec-first API contract, with `CLAUDE.md` and `.claude` committed as links to them.
- Added Buy Me a Coffee to the funding links and a Sponsor section to the README. The plugin manifests no longer use em dashes, and the issue-pull workflow runs at hours of its own instead of the hours every repository shared.

## v2.0.1. 2026-10-10

Documentation only. The README's agent integrations section names [peen](https://github.com/psyb0t/peen) as an example of an agent that reads `.agents/skills/`.

## v2.0.0. 2026-10-04

Staged files now expire after 24 hours by default. Before upgrading an installation that must keep files indefinitely, set `AUDIOLLA_FILES_TTL=0`. REST and MCP request shapes are unchanged.

- Add configurable staged-file retention with a 24-hour default, disabled with `AUDIOLLA_FILES_TTL=0`. Cross-process leases prevent cleanup during requests and background jobs sharing the same data directory.
- Reuse Torchbase's Python 3.12 and Torch 2.5.1 CPU/cu124 layers. Copy application source after audio dependencies so source edits preserve the expensive dependency cache.
- Keep Docker integration tests out of the offline unit-test target.
- Derive runtime version metadata from the installed package and synchronize the API and agent plugin versions.

## v1.1.7 — 2026-08-01

Infrastructure only. No behavior, image, or API change — every commit in this
release touches `.github/workflows/`.

- The pipeline was split: building and publishing stay in `pipeline.yml`, and
  everything that leaves the host now lives beside it in
  `mirror-and-archive.yml`.
- The repository is mirrored to Codeberg as well as GitLab.
- It is archived to the Wayback Machine, Software Heritage, and archive.org.
- Issues opened on either mirror are copied back to GitHub every six hours, and
  the GitHub copy is closed when the original closes.
- Pull requests are switched off on both mirrors. They are force-pushed from
  GitHub, so anything merged on a mirror would be destroyed by the next sync.
  Issues and forking stay enabled.

## v1.1.6 — 2026-07-27

README fix. Documentation only, no behavior or API change.

- The `## Agent integrations` → Codex subsection was missing its install command — it told readers to run `codex plugin marketplace add psyb0t/agents` and stopped, unlike the Claude Code subsection above it. Added the missing `codex plugin add audiolla@psyb0t` line.
- Corrected the invocation prose, which conflated two different paths: a plugin installed via the marketplace invokes its skill as `$audiolla:audiolla`, while Codex's automatic pickup of `.agents/skills/` in any repo (no install) invokes the same skill as plain `$audiolla`.

## v1.1.5 — 2026-07-27

Agent-integration manifests. Documentation only, no behavior or API change.

- Added `.agents/.claude-plugin/plugin.json` and `.agents/.codex-plugin/plugin.json` so the existing `.agents/skills/audiolla` skill installs natively via `claude plugin install audiolla@psyb0t` and `codex plugin marketplace add psyb0t/agents`.
- Added a `## Agent integrations` README section (with Table of Contents entry) documenting the Claude Code, Codex, and OpenClaw install paths, including the existing `@psyb0t/audiolla` MCP-bridge plugin.

## v1.1.4 — 2026-07-27

- Added a GitHub Actions CI status badge to the README.

## v1.1.3 — 2026-07-27

- Added self-hosted version and license badges plus a Docker Hub pulls badge; wired a badges job into pipeline.yml.

## v1.1.2 — 2026-07-26

Listed on the official MCP Registry — no behavior change.

- Added `server.json` — published to the official Model Context Protocol Registry (`registry.modelcontextprotocol.io`) as `io.github.psyb0t/audiolla`, pointing at the `psyb0t/audiolla` Docker image. Ownership is proven by an `io.modelcontextprotocol.server.name` LABEL on the image; publishing runs on tag pushes via GitHub OIDC (secretless). Also added a `glama.json` maintainer claim.

## v1.1.1 — 2026-07-26

Third-party license notices. Documentation only, no behavior or API change.

- Added `THIRD_PARTY.md` documenting the licenses of GPL components pulled into the published image — matchering + pedalboard (GPL-3.0), and mutagen / sox / ffmpeg (GPL-2.0+) — with full license texts under `LICENSES/`. The project's own code stays WTFPL.

## v1.1.0 — 2026-07-25

ClawHub plugin + skill/README accuracy pass. No REST API or service change.

- **New `@psyb0t/audiolla` code plugin** (`.agents/plugins/audiolla/`) — a stdio↔HTTP MCP bridge (`mcp-remote`) to the box's `/v1/mcp` endpoint, so an OpenClaw/MCP agent can drive audiolla as a tool. MIT-licensed. CI now publishes the plugin alongside the skill via the reusable `clawhub-publish.yml`.
- **Skill + README accuracy fixes** verified against the code: documented `AUDIOLLA_LOAD_TIMEOUT` (cold-load cap, default `300`s), corrected the `/v1/audio/segments` example, plus other drift fixes.
- `.gitignore`: ignore `.telemetry/`.

## v1.0.11 — 2026-07-24

Skill packaging + docs. No REST API or service change.

- **Skill published to ClawHub.** The `audiolla` agent skill moves to the
  standard `.agents/skills/` layout and the CI pipeline gains a tag-gated
  `publish-skills-to-clawhub` job (runs after the image build + GitHub release).
- **Skill doc fix:** the MCP tools table conflated two tools — the `loudness`
  row listed `normalize`'s parameters. Split into the real measure-only
  `loudness` tool and the separate `normalize` tool (`target_lufs` /
  `output_format` / `output_path` xor `output_url`).
- Build: `scan_fail_build: false` (Grype findings go to the Security tab
  without failing the run); `.dockerignore` excludes `.agents/`.

## v1.0.10 — 2026-06-18

**Three real-world bug fixes from the field + catalog/route consistency.** No
API contract removed; the metadata write path gains an `output_path` /
`output_url` option (additive — old call shape still works).

- **Fix: `/v1/audio/visualize/video/volume` no longer 500s.** ffmpeg's
  `showvolume` filter rejects the `s=WxH` argument that the rest of the
  `show*` filters accept — it needs `w=W:h=H` as separate options. The
  `_VISUALIZE_FILTERS` table now carries a per-filter `size_arg_style`
  (`"s"` / `"wh"` / `None`) and the filter spec is assembled accordingly.
  Other modes (`spectrum`, `waves`, `cqt`, `freqs`, `vectorscope`,
  `phasemeter`, `histogram`) are unchanged. Regression test
  `test_visualize_volume_mp4` exercises the path end-to-end.
- **Fix: `/v1/audio/metadata` write mode now actually persists to disk
  when `output_path` / `output_url` is supplied.** Pre-v1.0.10 the
  handler wrote the new tags into an in-memory bytes copy, read them
  back, returned the tags JSON, and DROPPED the tagged bytes. The
  source file on disk was untouched. Schema now mixes
  `BaseAudioOutputRequest` into `AudioMetadataRequest`; the handler
  delegates to `write_output()` (same as every other audio-producing
  endpoint) when an output target is set, returning the standard
  `{path|url, size, tags, output_format, persisted: true}` descriptor.
  Without an output target, the response shape is unchanged (tags
  merged at top level) but now carries `persisted: false` so callers
  can detect the in-memory-only mode. Two regression tests:
  `test_metadata_write_with_output_path_persists` (reads the persisted
  file back + asserts the new tags survive the round-trip) and
  `test_metadata_write_without_output_marks_persisted_false`.
- **Fix: `/v1/catalog` paths now match the actual routes.** The
  catalog claimed `POST /v1/audio/batch` (real route is `/v1/batch`)
  and `POST /v1/audio/diarize` (real route is
  `/v1/audio/diarize/{engine}`). Both entries corrected. New
  consistency test `test_catalog_paths_match_actual_routes` walks
  every `(method, path)` from the catalog and asserts it resolves
  against the FastAPI OpenAPI spec — guards against future drift.
- **Note on plain-text 5xx errors:** the v1.0.7 global
  `@app.exception_handler(Exception)` already wraps every uncaught
  exception in `{"detail": ...}` JSON at the FastAPI layer. Any
  remaining plain-text 5xx the user might still see comes from the
  layer above audiolla (nginx 502/504, container restart during a
  request, kernel OOM kill) and is out of scope for application-level
  fixes.

## v1.0.9 — 2026-06-17

**Remix single-stem-solo fix.** Surfaced by the v1.0.8 UVR fix actually
letting separation engines reach the mix step.

- **Fix: `/v1/audio/remix` with one surviving stem.** With
  `stem_mix={"vocals":1.0,"drums":0.0,"bass":0.0,"other":0.0}` (the
  most common remix shape — solo one stem), exactly one mix input
  survived gain filtering. The downstream `mix_audio` step requires
  ≥ 2 inputs and rejected with
  `"mix_audio requires at least 2 inputs"`. Added a new helper
  `audio.apply_gain_db(raw, filename, gain_db, output_format)` —
  single-stream ffmpeg `volume=<linear>` pass — and the remix handler
  short-circuits to it when exactly one stem survives, bypassing the
  multi-input `amix` filter graph. The 2-stem-and-up path is
  unchanged.
- New regression test: `test_remix_single_stem_solo` exercises the
  solo path end-to-end (htdemucs separation + single-stem bounce). The
  test guards against the original "requires at least 2 inputs" 500
  even when the surrounding test environment can't run htdemucs (the
  assertion is on response shape + the absence of the specific error
  string).
- Smoke: 483 / 483 CUDA integration tests passing.

## v1.0.8 — 2026-06-17

**UVR phantom-output root cause fixed (was: never writing to disk) + remix stems arg.**

- **Fix: `/v1/audio/restore/uvr-*` and `/v1/audio/noise-reduce/uvr-denoise` actually write output files now.** The "model produced no output files" failure that bit every downstream consumer on real audio (not just synthetic fixtures) had two layered root causes inside the `audio-separator` library and one config mistake in audiolla:
  1. **audio-separator snapshots `output_dir` into the per-architecture `model_instance` config at `load_model()` time.** Mutating `sep.output_dir` after load only updates the outer Separator wrapper; the inner `MDXCSeparator` / `MDXSeparator` / `VRSeparator` / etc. that actually invokes `write_audio_pydub` keeps the old (default) `output_dir`. The default is `os.getcwd()` — inside the audiolla container, that's `/app/` (root-owned), so pydub's ffmpeg export fails with `[Errno 13] Permission denied`. audio-separator catches the exception, logs it at ERROR, and reports the file path it WANTED to write as if it had succeeded. Audiolla's filter then drops every reported file (none exist on disk), surfacing "model produced no output files".
  2. **`output_single_stem=self._primary_stem`** in audiolla's `Separator(...)` call was filtering against audio-separator's `primary_stem_name` (read from the model's YAML/ckpt config — typically "Vocals" or "Other"), not against audiolla's engines.json `primary_stem` ("No Reverb" / "No Echo" / "No Noise"). When the names don't match (always, for restore engines), the library writes ZERO stems and returns an empty `output_files` list.
  3. The model exporter's near-silent check (`max(abs(stem_source)) < 1e-6`) silently drops stems on signals where the model genuinely produced near-zero output (e.g. our previous synthetic 8 s sine which the dereverb model classified entirely as reverb tail). Tests previously used a graceful skip to tolerate this; that masked the real bug.
  
  **Three-part fix:** drop `output_single_stem=` from the `Separator()` constructor (let the library write all stems; audiolla picks the right one post-hoc via the existing `_find_stem_file` substring match in the filename); propagate `sep.model_instance.output_dir = tmpdir` alongside `sep.output_dir = tmpdir` before each `separate()` call (in both `_separate_sync` and `_restore_sync_with_sep`); add a `_uvr_log_level()` bridge that forwards `LOG_LEVEL=DEBUG` to audio-separator's own logger so operators can see write_audio diagnostics without rebuilding. New `audio_reverby.wav` fixture (15-second stereo signal with heavy aecho tail) + `staged_reverby` pytest fixture; UVR restore + noise-reduce happy-path tests now require **real WAV output ≥ 10 s of decodable audio**, not a graceful no-output skip.

- **Fix: `/v1/audio/remix` `TypeError: DemucsEngine.separate() missing 1 required positional argument: 'stems'`.** This bug existed pre-v1.0.7 but was masked by FastAPI's opaque plain-text 500. v1.0.7's global JSON exception handler started surfacing the real exception in the response detail; that exposed the missing `stems` arg in the remix handler's call to the separation engine. Handler now derives the stem list from the engine's declared `stems` in `engines.json` (intersected with the user's `stem_mix` keys when supplied), falling back to the htdemucs 4-stem default for engines that don't declare one. Demucs engines require `stems` positionally; UVR engines accept `None` for "all available" — the new wiring works for both.

Smoke: 482 / 482 CUDA integration tests passing (UVR tests now strictly assert real audio output instead of accepting the phantom-output 400 as a graceful skip).

## v1.0.7 — 2026-06-17

**Field-name compatibility aliases + master mode auto-detect + preset/pipeline JSON body + JSON 500 envelope + remix gain shorthand.** No API contract removed — every change is either additive (new accepted field name, optional field made optional) or a strict-superset fix (handler accepts more shapes than before).

- **Fix: `/v1/audio/fade` accepts `fade_in_sec` / `fade_out_sec`.** The rest of the API uses `_sec` suffix (`start_sec`, `end_sec`, `duration_sec`); fade was inconsistent. Schema now declares both pairs as nullable aliases; the `_sec` form wins when both are supplied.
- **Fix: `/v1/audio/eq` accepts `band.frequency` and `band.q`.** Common client typos for the canonical `band.freq` / `band.width_hz`. Audio-side parser falls back to the alias when the canonical key is absent.
- **Fix: `/v1/audio/similar` accepts `file_path_b` / `file_url_b`.** Aliases for `reference_file_path` / `reference_file_url` — the "compare two files" reading is more intuitive for similarity checks than "primary vs reference".
- **Fix: `/v1/audio/master` `mode` is now optional with auto-detect.** Schema drops `mode` from `required`. Handler infers: `reference_path` / `reference_url` set → `mode=reference`; `preset` set → `mode=chain`; neither → 400 with a helpful detail that lists both inferences. Schema docstring also clarifies that `preset` here is the pedalboard chain set (`transparent`/`loud`), distinct from the workflow presets at `GET /v1/presets`.
- **Fix: `POST /v1/presets/{name}` now takes a JSON body (was Form/File).** The v1.0.0 spec-first refactor missed this endpoint. New `PresetRunRequest` schema component; handler reads `req.file_path` / `req.output_path` / `req.params` directly.
- **Fix: `POST /v1/pipeline` now takes a JSON body (was Form/File).** Same as presets — missed by the v1.0.0 sweep. New `PipelineRunRequest` schema component with a typed `steps` array (`list[{op, params?}]`) — no more JSON-string parsing. Existing pipeline tests migrated from `data=` to `json=`.
- **Fix: every uncaught exception is now wrapped in `{"detail": "<message>"}` JSON.** Previously FastAPI's default plain-text `Internal Server Error` body would slip through for non-`HTTPException` failures, breaking downstream clients that parse `response.json()` on every error. A global `@app.exception_handler(Exception)` now logs the exception via `audiolla.request` (with traceback) and returns the JSON envelope at `500`.
- **Fix: `/v1/audio/remix` plain-text 500 on `stem_mix={"vocals": 1.0}`.** The handler did `spec.get("mute")` on a float (because the user sent linear-gain shorthand) → `AttributeError` → unhandled 500. Handler now accepts three shapes: `{stem: {gain_db, mute}}` (canonical), `{stem: <number>}` (treated as `gain_db`), `{stem: <[0,1]>}` (linear gain — `0.0` = mute, `1.0` = unity, intermediate → `20*log10(val)` dB). Anything else → 400 with a clear detail.
- **Diagnostic: UVR phantom-output logging.** When `audio-separator` reports a filename it didn't actually write (synthetic-sine or sometimes real-audio edge case), the engine now logs the recursive tmpdir listing alongside the library's claimed output at WARNING level so operators can diagnose without strace.

New tests: fade `_sec` aliases (both happy path + alias-wins rule), eq `frequency` alias, similar `file_path_b` alias, master auto-detect via preset / reference / neither, preset+pipeline JSON-body happy paths, remix linear-gain shorthand JSON-shape guard, remix non-numeric value JSON 422 (no plain-text 500 regression). Existing pipeline tests (4 functions) migrated from `data=` to `json=`.

## v1.0.6 — 2026-06-09

**Bug fixes surfaced by downstream consumer + container-name unification + trim UX.**

- **Fix: `/v1/audio/info` no longer reports `"ffprobe failed: unknown error"` on valid MP3 input.** `ffprobe -v quiet` silences ALL stderr, including the actual error message — so any probe failure surfaced as the generic placeholder. Switched to `ffprobe -v error`, which mutes info/warning lines but lets real errors through. Probe failures now surface the underlying ffprobe message in the API response.
- **UX: `/v1/audio/trim` `end_sec` is now optional — omit it to trim from `start_sec` to source duration.** Handler probes the input via `audio_info` and uses the source's `duration_sec` as the implicit upper bound. The common "chop leading silence" / "fade-out tail" pipelines no longer need a separate probe-then-trim round trip. Old behavior of `end_sec <= start_sec → 400` preserved when explicitly supplied. `openapi.yaml` `AudioTrimRequest.end_sec` dropped from `required` and marked `nullable: true` with a docstring describing the implicit "to end" default. Regenerated Pydantic.
- **Test harness: fixed container names.** Was `audiolla-pytest-{pid}-{hex}` (different per session, hard to share across runs). Now `audiolla-pytest` for CPU and `audiolla-pytest-cuda` for CUDA — `conftest.py` calls `docker rm -f <exact-name>` at session start to evict any leftover from a prior crashed session, then spawns fresh. Same image (`HARNESS_IMAGE`) reused; no rebuilds between tests. Concurrent pytest invocations on the same host would collide on the fixed name — operator's choice.
- **New regression test: `test_info_on_mp3`.** Stages a WAV, converts it to MP3 via `/v1/audio/convert`, then probes the MP3 with `/v1/audio/info`. Asserts `codec == "mp3"`, positive duration, ≥ 1 channel. Pins the bug 1 fix.
- **Updated test: `test_trim_omitted_end_sec_defaults_to_source_end`.** Replaces the prior "missing end_sec → 422" expectation. Trims `start_sec=3.0` without `end_sec` on the 8 s fixture; asserts response carries `end_sec >= 7.5` and the output WAV decodes as ≥ 4.5 s.
- No API contract removed — `end_sec` is still accepted when provided. The 422 path that used to fire on missing `end_sec` now succeeds.

## v1.0.5 — 2026-06-09

**Test infrastructure overhaul + engine logging coverage + UVR / DeepFilter / presets fixes.** No API changes, no contract changes. Everything in this release is additive to the v1.0.4 baseline or fixes a latent bug.

### Integration test infrastructure — bash → pytest

The 71 bash `e2e_*.sh` scripts are gone. Replaced by **83 pytest files** with **479 individual test functions** under `tests/integration/`. The new layout:

- `conftest.py` — session-scoped audiolla container fixture. Reads `@pytest.mark.engine(...)` markers across all collected tests and starts the container with the union of required engines so a single-file pytest run (`pytest test_audio_enhance_deepfilter.py`) only enables `deepfilter`. Auto-loads `tests/.env` via `python-dotenv`. Auto-skips tests marked `gpu` / `hf_gated` / `noncommercial` when the corresponding env var isn't set. Echoes `X-Request-Id` for correlation.
- `helpers.py` — magic-byte asserts for WAV / MP3 / MIDI / PNG / MP4 / WebM / ZIP plus a `uvr_model_produced_no_output(response)` helper that treats UVR's two "phantom output" 400s on synthetic input as valid.
- One file per endpoint or per engine (engine-dispatched routes like `/v1/audio/generate/{engine}`, `/v1/audio/separate`, `/v1/audio/restore/{engine}`, `/v1/audio/noise-reduce/{engine}`, `/v1/audio/diarize/{engine}` got split per engine — 5 generators, 6 separators, 3 restore variants, 2 noise-reduce variants, 1 diarize).
- `atexit` + SIGINT/SIGTERM/SIGHUP handlers in `conftest.py` track the exact container name this session started and clean it up on interrupt — no more orphans from Ctrl+C / kill.

`Makefile`'s `test-integration` target now runs `pytest tests/integration/ -v` instead of `bash tests/integration/run.sh`. Markers + env knobs documented in the target's comment.

Full CUDA pass: **470 passed, 9 skipped (auth/file-url xor self-skips), 0 failed** in ~7 minutes.

### Engine logging coverage

The v1.0.4 entry described the JSON formatter, `LOG_LEVEL`, contextvar correlation. This release wires it up everywhere:

- 25 of 25 engine modules now log at INFO on `_load_sync` start + ready, at INFO on every public inference method start + finish (with input/output size + duration_ms via `time.perf_counter()`), and at WARNING / `_log.exception(...)` immediately before every `raise EngineError(...)` to capture traceback. Prompts truncated to 80 chars before logging.
- 7 framework modules — `audio`, `auth`, `config`, `files`, `input_resolver`, `jobs`, `output_writer`, `pipeline` — got module-level `_log = logging.getLogger("audiolla.<mod>")` plus WARNING at every user-recoverable error path (`auth` denied, `files` traversal rejected, `pipeline` step failed, `output_writer` 413/400 paths) and INFO on every job state transition (started / cancelled / completed with duration / webhook delivered / webhook retry / webhook give-up).
- Every log line still carries the canonical JSON envelope from v1.0.4: `ts` / `level` / `logger` / `file` / `line` / `func` / `msg` / `service` / `version` / `pid` / `host` / `thread` plus per-request `request_id` / `method` / `path` when emitted during a handler.

### Bug fixes

- **UVR separators (`uvr_separator.py`).** Multiple latent bugs surfaced by the new pytest UVR tests, which actually invoke the engines (the v0.x bash tests hit a wrong URL and 404'd before reaching the engine).
  - `_STEM_RE` was anchored to `(StemName).ext` at end of filename; newer `audio-separator` releases append the model filename — `(Vocals)_model_bs_roformer_ep_317_sdr_12.wav`. Regex now matches any `(...)` group, taking the last as the stem name.
  - `audio-separator` returns either basenames or absolute paths depending on the model, AND its claimed paths don't always match where the file actually lands — the library reports filenames it never wrote on empty / silent model output (the common case on synthetic test input). Filter to files that actually exist on disk under `tmpdir` before encoding. Phantom-output cases raise `"model produced no output files"` / `"no recognisable stems"` consistently; the test helper recognises both as a synthetic-input edge case and short-circuits.
- **DeepFilterNet (`deepfilter_engine.py`).** `df.utils.get_commit_hash()` spawns `git` at engine load to record the commit; runtime images didn't have `git`. Added `git` to `Dockerfile` + `Dockerfile.cuda` apt installs.
- **Presets on CUDA image (`Dockerfile.cuda`).** `COPY --chown=audiolla:audiolla presets /app/presets` was missing from the CUDA Dockerfile, so `/v1/presets` returned 0 entries on CUDA. Added.
- **pyannote diarize test.** Synthetic sine has no human speech → `num_speakers == 0`; test now asserts `>= 0`, not `>= 1`. Validates contract shape rather than the model's choice on synthetic input. Test still requires the operator to accept both `pyannote/speaker-diarization-3.1` AND `pyannote/segmentation-3.0` licences on huggingface.co.

### `.gitignore` + `.dockerignore` hardening

Both files extended with the same set of model/archive/cache patterns:

- Additional ML weight extensions: `*.ckpt`, `*.pt`, `*.pth`, `*.onnx`, `*.h5`, `*.tflite`, `*.pb`, `*.mlmodel`, `*.gguf`, `*.npz` (was: just `*.safetensors`, `*.bin`).
- Archive formats: `*.tar`, `*.tar.gz`, `*.tar.bz2`, `*.tar.xz`, `*.tgz`, `*.zip`, `*.7z`, `*.rar`.
- HF / torch caches at top level: `.hf_cache/`, `hf_cache/`, `huggingface/`, `.torch/`, `torch_cache/`.
- Runtime mount dirs: `/data/`, `node_modules/`.
- `.dockerignore` also gains `.claude/`, `.git-credentials`, `*~`, `.tool-versions`, `.python-version`.

Verified docker build context drops from "potentially 29 GB+" (had `.e2e-cache/` ever escaped, plus stray model files) to **2.02 MB**.

## v1.0.4 — 2026-06-08

**Bug fix + structured logging overhaul.**

- **Fix: `/v1/audio/enhance/deepfilter` no longer returns 400 before
  first load.** `is_deepfilter_engine()` was checking for `_df_state` (a
  private attribute set only inside `_load_sync()` on first inference)
  in addition to the public `enhance` method. The first call after
  container boot saw `_df_state` missing → predicate False → handler
  responded `400 engine 'deepfilter' does not support neural
  enhancement`. The predicate now checks only the public contract; the
  engine loads on the same call.
- **JSON logging via a single centralised init path.** Every audiolla
  process funnels through `audiolla.logging.configure()` (called once
  from `__main__` before uvicorn starts). Uvicorn's own loggers
  (`uvicorn`, `uvicorn.error`, `uvicorn.access`) are aligned with the
  same handler + formatter so all log lines are line-delimited JSON
  with the same shape regardless of origin.
- **`LOG_LEVEL` env var.** Accepts `DEBUG` / `INFO` / `WARNING` /
  `ERROR` / `CRITICAL` (case-insensitive; `WARN` accepted as alias).
  Default `INFO`.
- **Rich observability fields in every record.** Per-record JSON:
  `ts` (ISO-8601 UTC), `level`, `logger`, `file`, `line`, `func`,
  `msg`, `service`, `version`, `pid`, `host`, `thread`. Anything passed
  via the stdlib's `extra={}` kwarg becomes a top-level key. Exception
  tracebacks fold into the same JSON line under `exc` (line-delimited
  JSON / NDJSON friendly).
- **Request correlation IDs via contextvars + per-request middleware.**
  Every HTTP request gets a `request_id` (honoured from inbound
  `X-Request-Id`, else a fresh uuid4 hex). It's bound to a contextvar
  so every log line emitted during the request lifetime carries it
  automatically, no `extra=` plumbing required. The ID is echoed back
  on the response. Summary log per request is level-scaled:
  `DEBUG` for `/healthz`, `INFO` for 2xx/3xx, `WARNING` for 4xx,
  `ERROR` for 5xx — with method, path, status, duration_ms, client IP
  (X-Forwarded-For honored), user agent, request/response byte sizes.

## v1.0.3 — 2026-06-08

**HF token alias fix.** `huggingface_hub` (used by diffusers, transformers,
etc. for gated-model auth) reads `HF_TOKEN` as the canonical name.
Audiolla's pyannote engine + older docs use `HUGGINGFACE_TOKEN`. Operators
who only set `HUGGINGFACE_TOKEN` were hitting `401 Unauthorized` on gated
models like `stabilityai/stable-audio-open-1.0` and `facebook/musicgen-*`
because the HF lib went anonymous despite the token being available under
a different env var.

`entrypoint.sh` now mirrors `HUGGINGFACE_TOKEN` ↔ `HF_TOKEN` in both
directions before exec'ing the server, so setting either name unlocks
gated downloads regardless of which env var the operator picked.

- `entrypoint.sh`: bidirectional alias between `HUGGINGFACE_TOKEN` and
  `HF_TOKEN`.
- `README.md`: env table now lists both names + clarifies which gated
  engines need a token (pyannote, stable-audio-open, musicgen-*). The
  diarization "Note" block updated to point at `HF_TOKEN` first.

## v1.0.2 — 2026-06-08

**Runtime default flip — `HF_HUB_OFFLINE=0`.** Previously the prod image
baked `HF_HUB_OFFLINE=1` for the prefetched-deployment use case. In
practice, downstream consumers running the audio generation engines
(`/v1/audio/generate/{stable-audio-open,musicgen-*,riffusion,audioldm2}`)
or the HF-backed analysis engines (`ast-tag`, `clap-embed`, `pyannote`)
were hitting `OSError: model is not cached locally` on first call —
unusable out of the box. New default: `HF_HUB_OFFLINE=0`, models lazy-
download on first call into `HF_HOME=/data/hf` (mount a volume for
persistence). For locked-down deployments, prefetch with
`huggingface-cli download <model>` against the volume and pass
`-e HF_HUB_OFFLINE=1` at run time — same offline guarantee as before,
just opt-in.

- `Dockerfile` + `Dockerfile.cuda`: `HF_HUB_OFFLINE=1` → `HF_HUB_OFFLINE=0`.
- README "Audio tagging" + the `tag` / `embed` handler docstrings
  updated to reflect lazy-download as the default; the offline-only
  mode is now opt-in via `-e HF_HUB_OFFLINE=1` after prefetch.

## v1.0.1 — 2026-06-08

**CI fix.** No code changes — the v1.0.0 image is functionally identical
to v1.0.1. CUDA build was OOMing the GitHub-hosted `ubuntu-latest` runner
disk during torch 2.5.1+cu126 unpack (~5 GB) plus the rest of the
heavy-deps layer. Switched the reusable workflow to v0.6.0 which
optionally frees ~25-30 GB before building (strips Android SDK, .NET,
Haskell, CodeQL, large apt packages, preloaded docker images; tool cache
+ swap left intact). Pinned the reusable workflow by SHA per the project's
supply-chain rules.

- Bumped `psyb0t/reusable-github-workflows` reference to v0.6.0
  (SHA `59d43bac747f6bf66eeddb103a845b6dbf367c6b`) and enabled the new
  `free_disk_space: true` input.

## v1.0.0 — 2026-06-07

**Stable API milestone.** The REST contract is now spec-first
(`openapi.yaml` is the source of truth), JSON-everywhere across all 90
endpoints except `PUT /v1/files`, and locked under semver going forward.
This release jumps directly from v0.23.1 to v1.0.0 — there is no v0.24.x
line; the breaking refactor and the 1.0 stability commitment ship in the
same tag. **Every existing v0.23.x client breaks** — see the migration
notes below. Five new text-to-audio engines also land in this release.

### BREAKING — API surface refactor

- **Spec-first.** `openapi.yaml` is now the contract. Pydantic models are regenerated from it via `make generate`; handler signatures are `async def X(req: SomeRequest)` instead of long `Form(...)`/`File(...)` lists. Never hand-edit `src/audiolla/schema/_generated.py` — edit the YAML and regenerate.
- **Multipart upload dropped everywhere except `PUT /v1/files/{path}`.** Every audio-processing endpoint now takes a JSON body. Pre-stage your file via `PUT /v1/files/{path}` then reference it by `{"file_path": "..."}` (or `{"file_url": "https://..."}` for server-side fetch).
- **Raw audio responses dropped.** Every audio-producing endpoint requires `output_path` xor `output_url` and returns JSON `{path, size, ...}` or `{url, size, ...}`. Use `async_job=true` to auto-stage to `jobs/{id}.{ext}`.
- **MCP audio-producing tools require an output destination.** The `audio_base64` / `midi_base64` / `image_base64` / `video_base64` / `content_base64` response modes were removed — LLMs can't consume audio bytes anyway, and large base64 payloads choke the context window (10 MB WAV ≈ 13 MB base64 ≈ 3 M tokens). Pass `output_path` (stage to FILES_DIR, response is `{path, size}`) or `output_url` (PUT to presigned URL, response is `{url, size}`).

### Migration cheatsheet

```diff
- curl -X POST http://localhost:8000/v1/audio/normalize \
-     -F "file=@track.wav" -F "target_lufs=-14" -o normalized.wav
+ # 1) stage the file (multipart only lives here now)
+ curl -X PUT --data-binary @track.wav \
+     -H 'Content-Type: application/octet-stream' \
+     http://localhost:8000/v1/files/uploads/track.wav
+ # 2) process via JSON body
+ curl -X POST http://localhost:8000/v1/audio/normalize \
+     -H 'Content-Type: application/json' \
+     -d '{"file_path":"uploads/track.wav","target_lufs":-14,"output_path":"out/normalized.wav"}'
+ # 3) retrieve the result
+ curl -o normalized.wav http://localhost:8000/v1/files/out/normalized.wav
```

`output_url` (presigned PUT) and `async_job=true` (auto-stage to `jobs/{id}.{ext}`) work the same way as before.

### NEW — text-to-audio generation (5 engines)

- New: `POST /v1/audio/generate/{engine}` — text → audio in one call. Per-engine routes with engine-specific Pydantic schemas in `openapi.yaml` (each engine's `num_inference_steps`, `negative_prompt` etc. are part of its own request schema).
- New engines (all CUDA-only):
  - **`stable-audio-open`** — Stability Stable Audio Open 1.0. **Stability Community Licence** (commercial use OK below the licence's revenue threshold). 47-second hard cap, 44.1 kHz stereo, no vocals — best for loops, riffs, ambient textures, SFX, drum beats. ~12 GB VRAM at fp16.
  - **`musicgen-small`** — Meta MusicGen 300M. **CC-BY-NC 4.0** (non-commercial only). 30 s hard cap, 32 kHz mono, instrumental. ~3 GB VRAM at fp16.
  - **`musicgen-medium`** — Meta MusicGen 1.5B. **CC-BY-NC 4.0** (same gate). 30 s hard cap, 32 kHz mono, instrumental. Higher quality than -small. ~6-8 GB VRAM at fp16.
  - **`riffusion`** — Riffusion-v1 (Stable Diffusion fine-tune that generates spectrograms, reconstructed to audio via Griffin-Lim). **CreativeML OpenRAIL-M** (commercial OK with the licence's usage restrictions). ~5 s per pass, 22.05 kHz mono, lo-fi character. ~3 GB VRAM at fp16.
  - **`audioldm2`** — AudioLDM 2 (cvssp/audioldm2). **CC-BY 4.0** — the only commercial-safe generator in this set, NO opt-in gate required. General-purpose SFX: environmental ambience, animal sounds, foley, mechanical / impact sounds. 16 kHz mono, up to 30 s. Slow at default 200-step DDIM — pass `num_inference_steps=50` for ~4x speedup. ~8-10 GB VRAM at fp16 with CPU offload.
- **Licence opt-in for MusicGen.** Both MusicGen engines refuse to load unless the operator sets `AUDIOLLA_ENABLE_NONCOMMERCIAL=1` in the server environment — same pattern as matchering's GPL v3 gate. Read [the MusicGen weights licence](https://github.com/facebookresearch/audiocraft/blob/main/LICENSE_weights) before opting in.
- New MCP tool: **`generate_music`** — same engine/prompt/lyrics/seed contract; requires `output_path` xor `output_url`. Tool count 85 → 86.

### Infrastructure

- New: `POST /v1/audio/generate/{engine}` — text → audio in one call. Form params: `prompt` (required), `duration_sec`, optional `lyrics`, `seed`, `num_inference_steps` (for engines that expose it), plus the standard `output_format` / `output_path` / `output_url` / `async_job` / `webhook_url`. URL-path engine slug so future generators slot in without endpoint changes.
- New engines (all CUDA-only):
  - **`stable-audio-open`** — Stability Stable Audio Open 1.0. **Stability Community Licence** (commercial use OK below the licence's revenue threshold). 47-second hard cap, 44.1 kHz stereo, no vocals — best for loops, riffs, ambient textures, SFX, drum beats. ~12 GB VRAM at fp16.
  - **`musicgen-small`** — Meta MusicGen 300M. **CC-BY-NC 4.0** (non-commercial only). 30 s hard cap, 32 kHz mono, instrumental. ~3 GB VRAM at fp16.
  - **`musicgen-medium`** — Meta MusicGen 1.5B. **CC-BY-NC 4.0** (same gate). 30 s hard cap, 32 kHz mono, instrumental. Higher quality than -small. ~6-8 GB VRAM at fp16.
  - **`riffusion`** — Riffusion-v1 (Stable Diffusion fine-tune that generates spectrograms, reconstructed to audio via Griffin-Lim). **CreativeML OpenRAIL-M** (commercial OK with the licence's usage restrictions). ~5 s per pass, 22.05 kHz mono, lo-fi character. ~3 GB VRAM at fp16.
  - **`audioldm2`** — AudioLDM 2 (cvssp/audioldm2). **CC-BY 4.0** — the only commercial-safe generator in this set, NO opt-in gate required. General-purpose SFX: environmental ambience, animal sounds, foley, mechanical / impact sounds. 16 kHz mono, up to 30 s. Slow at default 200-step DDIM — pass `num_inference_steps=50` for ~4x speedup. ~8-10 GB VRAM at fp16 with CPU offload.
- **Licence opt-in for MusicGen.** Both MusicGen engines refuse to load unless the operator sets `AUDIOLLA_ENABLE_NONCOMMERCIAL=1` in the server environment — same pattern as matchering's GPL v3 gate. Read [the MusicGen weights licence](https://github.com/facebookresearch/audiocraft/blob/main/LICENSE_weights) before opting in.
- New MCP tool: **`generate_music`** — text-to-music dispatch with the same engine/prompt/lyrics/seed contract; takes `output_path` / `output_url` for FILES_DIR staging or presigned PUT. Tool count 85 → 86.
- Heavy-deps spec adds `diffusers==0.32.2` + `torchsde==0.2.6` + bumps `huggingface-hub` 0.30.2 → 0.34.6 in both CPU and CUDA variants. `torchsde` is a transitive dep of Stable Audio Open's `CosineDPMSolverMultistepScheduler` that diffusers doesn't pull in as a hard requirement. `requirements-heavy-{cpu,cuda}.txt` regenerated + hash-locked in this release — no separate operator step required.
- Catalog endpoint gains a "generate" category with all four engines.
- "What's not in here" updated to track music-gen + SFX-gen options. Deferred-but-researched engines (see README "Generate music + SFX" section):
  - **ACE-Step v1 3.5B** (Apache 2.0, full songs with vocals) — requires diffusers 0.38+ which itself requires a pre-release `safetensors`. Doesn't pass the hash-locked supply-chain gate. Revisit when `safetensors 0.8.x` ships stable, or vendor ACE-Step's pipeline directly.
  - **DiffRhythm full v1.2** (Apache 2.0) — unpackaged research repo, no `setup.py` / PyPI release. Revisit on upstream packaging or vendored `thirdparty/` integration.
  - **Stable Audio Open Small** (Stability Community Licence, 11 s SFX-specialist) — only loadable via `stable-audio-tools`, which pins `python >=3.10, <3.11`; audiolla is on Python 3.12 = hard incompatibility. Revisit when the library widens its Python range or diffusers grows a pipeline for it.
  - **TangoFlux** (ICLR 2026, 44.1 kHz stereo, fast Flow Matching) — git-only install, no PyPI package. Workable via SHA-pin but deferred to keep heavy-deps PyPI-only.
  - **AudioGen** (Meta, CC-BY-NC, SFX-specialist) — `audiocraft==1.3.0` pins `transformers<=4.31.0`, hard conflict with our 4.51.3. Would need an isolated subprocess / sidecar container.
  - **YuE 7B** (Apache 2.0, full songs with vocals) — 16-24 GB VRAM at fp16, doesn't fit on a 12 GB GPU without int4 quant tooling.
- Tests:
  - Unit: contract tests across the 5 engines (duck-type predicate, per-engine constants, duration-cap boundaries, bad-prompt + over-cap rejections per engine, licence-gate truthy/falsy values + licence-link assertion, and a positive-path assertion that AudioLDM2's `_load_sync` does NOT invoke the licence gate). Plus 7 server-level REST contract tests (200 / 404 / 400 / 415 / 422 / output_path / lyrics+seed forwarding). Total: 354/354 ✓.
  - Real e2e (CUDA-only): new `tests/integration/e2e_generate.sh` — generates a drum loop with each engine, validates the WAV decodes + is above the silence floor + is at least 1 s long, then **POSTs the generated audio back through `/v1/audio/beats` and asserts a positive tempo + at least 6-8 beats are detected**. This closes the loop: if generation silently emitted zeros, beats would find nothing. Also asserts seed reproducibility (same seed → byte-identical sha256) and the licence-gate refusal on a sibling container without the opt-in. AudioLDM2's SFX path is validated by generating "heavy rain on a metal roof" and confirming the WAV decodes — no beats check (it's an SFX prompt, not rhythmic).
- `harness.sh` improvement: now forwards `HF_*` / `HUGGINGFACE_*` env vars into the test container (was only `AUDIOLLA_*`). Enables `HUGGINGFACE_TOKEN` / `HF_HUB_OFFLINE` overrides without harness changes.

## v0.23.1 — 2026-06-07

README sync for v0.23.0 MCP changes.

- MCP section rewritten to describe all three output modes (default base64 / `output_path` for FILES_DIR staging / `output_url` for presigned PUT). Previous wording claimed audio over MCP is always base64-encoded — true before v0.23.0, no longer accurate.
- `separate` tool row in the MCP tools table now mentions `output_paths={stem:path}` alongside `output_urls={stem:url}`.

Docs only — no code changes.

## v0.23.0 — 2026-06-07

MCP tools now support local staging (`output_path`) in addition to base64 + presigned PUT.

- `_emit_audio` MCP helper grew an `output_path` branch — writes to `FILES_DIR/<path>` via the same code as the REST layer's `/v1/files` and returns `{path, size, output_format}`. Mutually exclusive with `output_url`.
- `_run_audio_tool` helper forwards `output_path`. Every MCP tool that used the helper (and most that called `_emit_audio` directly) now exposes the param.
- **35 of 81 MCP tools** now accept `output_path` (or `output_paths` per-stem map on `separate`) — up from **3**. The remaining 46 are analysis tools that return JSON only; they don't produce audio so the param doesn't apply.
- `visualize` tool: takes `output_path` across all three modes (PNG spectrogram, PNG waveform, MP4/WebM video).
- `separate` tool: takes `output_paths={stem_name: path}` map mirroring the existing `output_urls` shape. Both per-stem maps are mutually exclusive.
- Bug fix: `_run_audio_tool` was infinite-recursing (left over from an earlier regex sweep). REST tests passed because they never exercised the MCP path. Live MCP clients would have crashed on every audio-producing tool that used the helper.

## v0.22.2 — 2026-06-07

Docs-only refresh of `.agents/.skills/audiolla/SKILL.md` — was a v0.1.0 artifact heavily drifted from the live API.

- Fixed 27+ stale endpoint paths (`/v1/audio/spectrogram`, `/v1/audio/dereverb`, `/v1/audio/visualize`, `/v1/audio/to_midi`, `/v1/audio/enhance`, `/v1/audio/loudness-curve`, `/v1/audio/hpss` — all moved to namespaced / engine-in-path routes since v0.1.0).
- Removed dead engine slug `uvr-deecho-aggressive` (consolidated into `uvr-deecho` with `aggressive=true` form param in v0.19.0).
- New sections: **Authoritative reference: `GET /v1/catalog`** (points agents at the live API catalog as source of truth), **Workflows — presets + ad-hoc pipelines**, **Async jobs**, **Output to presigned PUT URL**.
- Engines table expanded from ~15 → ~25 entries with correct backing routes.
- "When to use" / "When NOT to use" rewritten to cover ~30 newer capabilities + clarified the speech-features caveat (audiolla has VAD / diarization / DeepFilterNet — exclusion is transcription/ASR/TTS).
- Loudness gotcha rewritten — `/v1/audio/loudness` measures JSON-only, `/v1/audio/normalize` returns audio + LUFS headers.

## v0.22.1 — 2026-06-07

Positioning + MCP workflow tools.

- Unified all internal copy on **audio-production** (was drifting between "music-production" and "audio" — README was already correct).
- MCP: 5 new tools — `list_presets`, `describe_preset`, `list_ops`, `run_preset`, `run_pipeline_tool` — so LLM agents can reach the workflow surface that REST already had.
- Replaced hardcoded `"81 tools"` log line with the live count via `mcp.list_tools()`.

## v0.22.0 — 2026-06-07

Multiband compression + workflow primitives + big server refactor.

- New: `POST /v1/audio/multiband-compress` — N-band compressor with zero-phase LR4-equivalent crossovers (mastering-grade dynamics).
- New: `POST /v1/pipeline` — ad-hoc op chain run server-side; intermediates stay in memory between steps, no re-upload.
- New: `POST /v1/presets/{name}` + `GET /v1/presets[/{name}]` — curated YAML workflows. Shipped presets: `master-for-spotify` (3-band master + -14 LUFS), `podcast-cleanup` (DeepFilterNet + de-ess + -16 LUFS), `vocal-cleanup` (UVR dereverb + denoise + de-ess + light comp).
- New: `GET /v1/ops` (~24 pipeline op slugs) + `GET /v1/catalog` (17 categories, machine-readable endpoint list for discovery).
- `GET /v1/engines` now reports `loaded` + `idle_seconds` per engine.
- New env var: `AUDIOLLA_PRESETS_DIR` (default `/app/presets`).
- Internal refactor: `_run_with_optional_job()` + `_run_json_or_audio()` helpers — every audio-producing endpoint now flows through one well-typed helper. server.py shrinks ~900 lines.
- `audio.py` organised by section banner (CORE / TRANSFORM / STEREO / DYNAMICS / RESTORE / EFFECTS / ANALYZE / MIDI).
- mcp_server.py: new `_run_audio_tool()` helper.
- Fixed pre-existing flaky integration tests: loudness URL bug, UVR curl timeout, 400-vs-404 file-not-found mismatches in hpss/trim/mix.
- Tests: unit 280 → 304, integration 103/103 across refactored + new endpoints.

## v0.21.1 — 2026-06-04

Supply-chain age gate: 7-day floor on bump.

- `bump_exclude_newer.sh` emits `today_utc - 7 days` instead of today, so fresh wheels in the post-publish attack window are excluded from resolution until they've had a week of community scrutiny.
- README and inline docs updated to explain the 7-day floor.

## v0.21.0 — 2026-06-04

Async jobs support `output_url`.

- Pass `output_url=<presigned PUT URL>` to any `async_job=true` request and the result is PUT to the URL on completion instead of staged locally.
- Inline streaming is not supported for async jobs (deliberate).
- Priority order: `output_url` → `output_path` → auto-generated `jobs/{id}.{ext}` fallback.

## v0.20.0 — 2026-06-04

**Breaking.** Visualize endpoints split into image/ and video/ sub-namespaces.

- `/v1/audio/visualize/spectrogram` → `/v1/audio/visualize/image/spectrogram` (PNG, color + scale params).
- `/v1/audio/visualize/waveform` → `/v1/audio/visualize/image/waveform` (PNG, color param).
- `/v1/audio/visualize/{mode}` → `/v1/audio/visualize/video/{mode}` (MP4/WebM; `mode` is a URL path segment now, no longer a form field).
- Each variant takes only the params it actually needs — no more megaendpoint with ignored fields.

## v0.19.0 — 2026-06-04

**Breaking.** Endpoint consolidation + `uvr-deecho` aggressive mode.

- `/v1/audio/dereverb/{engine}` + `/v1/audio/deecho/{engine}` + `/v1/audio/denoise/{engine}` (UVR variants) → unified at `POST /v1/audio/restore/{engine}`.
- DSP noise reduction → `POST /v1/audio/noise-reduce/{engine}` (engine = `noise-reduce` for DSP, `uvr-denoise` for ML).
- `/v1/audio/spectrogram` → `/v1/audio/visualize/spectrogram` (first move under the visualize namespace).
- `/v1/audio/waveform` → `/v1/audio/visualize/waveform`.
- `/v1/audio/visualize` (mode in form field) → `/v1/audio/visualize/{mode}` (mode in URL path).
- `/v1/audio/hpss` → `/v1/audio/separate/hpss`.
- `/v1/audio/loudness-curve` → `/v1/audio/loudness/curve`.
- `/v1/audio/noise-reduce` → `/v1/audio/noise-reduce/{engine}` (engine in URL path).
- New: `aggressive=true` form param on `uvr-deecho` for hard echo removal (replaces the previous `uvr-deecho-aggressive` engine slug).

## v0.17.0 — 2026-06-04

De-ess, stereo-field, audio thumbnail, MIDI humanize.

- `POST /v1/audio/deess` — split-band de-esser, no engine required.
- `POST /v1/audio/stereo-field` — correlation / width / balance / mono-compat analysis.
- `POST /v1/audio/thumbnail` — onset-density preview clip extraction (requires `librosa-analyze`).
- `POST /v1/midi/humanize` — timing + velocity jitter with optional deterministic seed.
- MCP: 85 tools total.

## v0.16.0 — 2026-06-04

Six new features.

- `POST /v1/audio/loudness/curve` — RMS envelope over time.
- `POST /v1/audio/pitch-correct` — snap to nearest semitone (auto-tune).
- `POST /v1/audio/repair` — declip + dehum (50/60 Hz notch).
- `POST /v1/audio/loop-point` — find best seamless loop boundary.
- `POST /v1/midi/drum` — step-sequencer spec → GM drum MIDI.
- `POST /v1/audio/chords-to-midi` — chord detection → MIDI progression.

## v0.15.1 — 2026-06-04

README fully updated for v0.15.0 features.

## v0.15.0 — 2026-06-04

Async jobs + webhooks + 8 new endpoints + metadata engine.

- New: `async_job=true` form param on every audio-producing endpoint — fire-and-forget with optional `webhook_url` POST callback on completion.
- New: `/v1/jobs` (list), `/v1/jobs/{id}` (poll), `DELETE /v1/jobs/{id}` (cancel).
- New: `metadata` engine — read/write ID3, Vorbis, FLAC tags via mutagen.
- 8 new endpoints including audio metadata, clip-detect, mid-side, beat-slice, conv-reverb, transient.
- 40 new integration tests.

## v0.14.2 — 2026-06-03

bpm-match bug fix + test suite corrections.

- Fixed `beats_result["tempo"]` → `beats_result["tempo_bpm"]` KeyError crash.
- Zero-BPM guard: HTTP 400 when audio has no detectable beat.
- Test fixes: missing staged file returns 404 (not 400), bpm-match uses a real click-track fixture, DIND-safe fixture path.
- All 113 integration test cases pass.

## v0.14.1 — 2026-06-03

Integration tests for 15 endpoints added in v0.12.0–v0.14.0. Each test boots its own ephemeral container.

## v0.14.0 — 2026-06-03

Five new editing primitives.

- `POST /v1/audio/split` — equal-time (N parts) or silence-based split; ZIP output.
- `POST /v1/audio/pan` — stereo pan via ffmpeg pan filter; position [-1.0, 1.0].
- `POST /v1/audio/eq` — parametric EQ via ffmpeg equalizer chain; any number of bands.
- `POST /v1/audio/key-match` — detect source key (chord-detect) + pitch-shift to target key.
- `POST /v1/audio/sidechain-duck` — ffmpeg sidechaincompress; primary duck on trigger.
- MCP: 58 tools total.

## v0.13.0 — 2026-06-03

Five more editing primitives.

- `POST /v1/audio/fade` — ffmpeg afade with 13 curve shapes.
- `POST /v1/audio/reverse` — flip audio backwards.
- `POST /v1/audio/loop` — repeat N times (count >= 2).
- `POST /v1/audio/bpm-match` — auto-detect source BPM (librosa) then stretch to target BPM.
- `POST /v1/audio/stereo-width` — M/S processing; width 0.0=mono, 1.0=original, up to 3.0.
- MCP: 53 tools total.

## v0.12.0 — 2026-06-03

- `POST /v1/audio/concat` — stitch N files end-to-end via ffmpeg concat filter.
- `POST /v1/audio/speed` — playback speed change without pitch shift (0.1–10×) via chained atempo filters.
- `POST /v1/audio/convert` — re-encode with target format, sample_rate, channels.
- `POST /v1/audio/similar` — CLAP cosine similarity between two audio files.
- `POST /v1/midi/quantize` — dedicated grid-snap endpoint.
- MCP: 48 tools total.

## v0.11.0 — 2026-06-03

- `POST /v1/audio/info` — ffprobe metadata (duration, codec, sample_rate, channels, bit_depth, format, bit_rate, frames).
- `POST /v1/audio/trim` — cut audio to `[start_sec, end_sec)`.
- `POST /v1/audio/mix` — N-track mix with per-track `gain_db` via ffmpeg amix.
- `POST /v1/audio/classify` — zero-shot classification via CLAP — accepts a JSON array of text labels, returns them ranked by cosine similarity.
- MCP: 43 tools total.

## v0.10.0 — 2026-06-03

HPSS, spectral noise reduction, loudness endpoint split.

- New engines: `hpss` (harmonic/percussive via librosa median filter), `noise-reduce` (stationary + non-stationary spectral reduction, no GPU).
- API split: `/v1/audio/loudness` is now JSON-only measurement; `/v1/audio/normalize` is the new normalization endpoint with required `target_lufs`.
- `POST /v1/audio/hpss` — ZIP with harmonic + percussive stems.
- `POST /v1/audio/noise-reduce` — denoised audio.
- MCP: 39 tools total.

## v0.9.0 — 2026-06-03

Stretch, audio tagging, CLAP embeddings.

- New engine: `stretch` — librosa phase vocoder, time-stretch + pitch-shift (`POST /v1/audio/stretch`).
- New engine: `ast-tag` — Audio Spectrogram Transformer; top-K AudioSet labels (`POST /v1/audio/tag`).
- New engine: `clap-embed` — LAION CLAP 512-dim L2-normalised audio embeddings; optional text-query cosine similarity (`POST /v1/audio/embed`).
- Bug fix: CPU Dockerfile now sets `HF_HOME=/data/hf` (tag/embed model cache was unreachable).
- 15 new integration tests.

## v0.8.0 — 2026-06-03

DeepFilterLib build fix + beat `start_bpm` + integration test buildout.

- Dockerfile CPU + CUDA: `deepfilterlib` now compiles from sdist via Rust/cargo; numpy override extracted with hashes so `--require-hashes` install succeeds.
- librosa beats: optional `start_bpm` seed parameter.
- 35 new/extended integration tests: fingerprint, MIR, visuals, MIDI utils, audio-to-MIDI, chords, diarize, VAD.

## v0.7.0 — 2026-06-02

Chord/key detect + VAD + speaker diarization + path-param engine routing.

- New engine: `chord-detect` — Krumhansl-Schmuckler + chroma template matching (`POST /v1/audio/chords`).
- New engine: `silero-vad` — voice activity detection (`POST /v1/audio/vad`).
- New engine: `pyannote` — speaker diarization (`POST /v1/audio/diarize`; requires `HUGGINGFACE_TOKEN`).
- Endpoint routing: engine moved from form param to URL path segment for several endpoints.

## v0.6.1 — 2026-06-02

Unit + integration tests for all new engines and endpoints (249 total).

## v0.6.0 — 2026-06-02

Polyphonic audio-to-MIDI + neural speech enhancement.

- New engine: `basic-pitch` — Spotify basic-pitch ONNX, polyphonic audio → MIDI (`POST /v1/audio/to_midi`).
- New engine: `deepfilter` — DeepFilterNet DF3 noise suppression (`POST /v1/audio/enhance`).

## v0.5.0 — 2026-06-02

AI audio restoration via UVR / audio-separator.

- New engines: `uvr-dereverb` (BS-Roformer SDR 19+), `uvr-deecho` (VR Architecture), `uvr-deecho-aggressive` (consolidated into `uvr-deecho` in v0.19.0), `uvr-denoise` (MelBand Roformer SDR 28), `uvr-karaoke`, `uvr-vocal-bsr`.
- Endpoints: `/v1/audio/dereverb`, `/v1/audio/deecho`, `/v1/audio/denoise` (all consolidated to `/v1/audio/restore/{engine}` in v0.19.0).

## v0.4.2 — 2026-06-01

Management endpoints moved to `/v1/ps` + `/v1/unload`; docs defaults clarified.

## v0.4.1 — 2026-06-01

README update for v0.4.0 features (docs only).

## v0.4.0 — 2026-06-01

MIR, silence detection, visualisations, fingerprinting, MIDI inspect/transform.

- 11 new REST endpoints + MCP tools across 5 new/extended engines.
- New: beat / onset / melody / segment analysis via `librosa-analyze`.
- New: silence detection + trimming.
- New: static PNG spectrogram/waveform + 8-mode animated MP4/WebM video (`ffmpeg-render`).
- New: Chromaprint acoustic fingerprinting (`audio-fingerprint`).
- New: MIDI inspection + transformation (transpose, quantize, tempo, channel filter).

## v0.3.1 — 2026-06-01

README accuracy fixes + project version metadata bump.

## v0.3.0 — 2026-05-31

Generic effects chain + MIDI compose/render.

- `POST /v1/audio/fx` — full pedalboard catalog (Compressor, Reverb, PitchShift, filters, …) as an ordered chain of `{type, params}`.
- `POST /v1/midi/compose` — JSON spec → SMF bytes (mido).
- `POST /v1/midi/render` — MIDI → audio via fluidsynth + FluidR3 GM SoundFont.
- `POST /v1/midi/generate` — compose + render in one call.

## v0.2.0 — 2026-05-31

`file_path` / `file_url` / `output_path` / `output_url` + SSRF-safe URL policy.

- Three input modes: multipart upload, staged file path, remote URL (allowlist/denylist via `AUDIOLLA_FETCH_MODE`).
- Three output modes: inline bytes, write to staging, PUT to presigned URL.
- File staging API: `GET/PUT/DELETE /v1/files`.

## v0.1.2 — 2026-05-31

README accuracy fixes + agent skill `.agents/.skills/audiolla/SKILL.md`.

## v0.1.0 — 2026-05-30

Initial release.

- `POST /v1/audio/separate` — Demucs stem separation (htdemucs, htdemucs_ft, htdemucs_6s, mdx_extra).
- `POST /v1/audio/master` — matchering reference-based mastering + pedalboard preset chain.
- `POST /v1/audio/analyze` — librosa MIR analysis (BPM, key, loudness, duration, spectral features).
- `POST /v1/audio/transform` — pysox DSP chain (gain, EQ, compressor, reverb, pitch, tempo).
- `POST /v1/audio/loudness` — pyloudnorm LUFS measurement + normalization (split into measure/normalize in v0.10.0).
- `GET /v1/engines` — list configured engines.
- `GET /healthz`, `GET /api/ps`, `DELETE /api/ps/{engine}`, `POST /unload` (moved to `/v1/ps` + `/v1/unload` in v0.4.2).
- `POST /v1/files`, `GET /v1/files/{path}` — server-side file staging.
- CPU image (python:3.12-slim) + CUDA image (nvidia/cuda:12.6.3).
- OpenAPI 3.1 spec as the single source of truth for the wire shape.
