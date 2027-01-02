"""MCP server for audiolla — mounted at ``/v1/mcp`` on the main FastAPI app.

Exposes the same surface as the HTTP REST API as MCP tools so an agent can
drive audiolla over JSON-RPC / streamable-HTTP. Tools:

  - ``list_engines``   — what engines are loadable
  - ``separate``       — run Demucs stem separation
  - ``master``         — matchering reference + pedalboard chain mastering
  - ``analyze``        — librosa MIR feature extraction
  - ``transform``      — pysox DSP chain
  - ``loudness``       — pyloudnorm analyze / normalize
  - ``list_files``     — what's currently staged
  - ``put_file``       — upload a file (base64-encoded body)
  - ``get_file``       — read a staged file (base64-encoded body back)
  - ``delete_file``    — remove a staged file

Input to audio tools: pass either ``file_path`` (a path in the staging area
populated via ``put_file`` or the REST ``/v1/files`` endpoints) OR
``file_url`` (a remote URL the server fetches — subject to the
``AUDIOLLA_FETCH_MODE`` allowlist/denylist policy in config). Exactly one
of the two is required.

Output from audio tools requires exactly one of ``output_path`` (writes
under ``FILES_DIR``; response is ``{path, size, ...}``) xor ``output_url``
(presigned PUT; response is ``{url, size, ...}``). Inline base64 audio
responses were removed in v1.0.0. ``separate`` and ``hpss`` accept
``output_paths`` / ``output_urls`` as per-stem maps.

Why a separate module: avoids a circular import between ``server.py`` (which
holds the shared ``ENGINES`` / ``REGISTRY`` state) and this module. ``server.py``
calls ``build_mcp_server(...)`` at startup and mounts the returned ASGI app
under ``/v1/mcp`` via FastMCP's streamable_http transport.
"""

from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from mcp.server.fastmcp import FastMCP

from . import config, fetch
from . import files as files_mod
from . import soundfonts as soundfonts_mod
import asyncio

from .audio import (
    AudioConversionError,
    beat_slice,
    clip_detect,
    content_type_for,
    conv_reverb,
    mid_side_decode,
    mid_side_encode,
    transient_shape,
)
from .audio import multiband_compress as _multiband_compress_fn
from .glitches import (
    GLITCH_TYPE_PITCH_JUMP,
    GLITCH_TYPE_PITCH_STEP,
    GLITCH_TYPE_ROUGH_PITCH,
    find_voice_glitches,
    pitch_jump_settings,
    pitch_step_settings,
    rough_pitch_settings,
)
from .schema import (
    AudioSingRequest,
    AudioVoiceGlitchPitchJumpSettings,
    AudioVoiceGlitchPitchStepSettings,
    AudioVoiceGlitchRoughPitchSettings,
    format_value,
)
from .sing import make_tune, sing_audio
from pydantic import ValidationError

_log = logging.getLogger("audiolla.mcp")


def build_mcp_server(
    *,
    engines: dict[str, Any],
    registry: dict[str, dict[str, Any]],
    presets: dict[str, Any] | None = None,
) -> FastMCP:
    """Construct the FastMCP server. Mount under ``/v1/mcp`` so clients
    connect to ``/v1/mcp`` directly (the FastMCP SDK's streamable_http_path
    is configured to ``/`` so the mount doesn't double-prefix).
    """
    mcp = FastMCP(
        name="audiolla",
        instructions=(
            "Self-hosted audio-production tools: stem separation, "
            "restoration (de-reverb / de-echo / de-noise), mastering, MIR "
            "analysis, DSP transform, loudness, speech enhancement, voice "
            "activity detection, speaker diarization, MIDI transcription, "
            "and curated workflows (presets + ad-hoc pipelines). Audio "
            "input: stage via put_file then pass file_path, OR pass "
            "file_url for server fetch (subject to AUDIOLLA_FETCH_MODE). "
            "Audio output (v1.0.0): every audio-producing tool requires "
            "exactly one of output_path (writes under FILES_DIR; response "
            "{path,size,...}) xor output_url (presigned PUT; response "
            "{url,size,...}). Inline base64 audio is no longer supported."
        ),
        stateless_http=True,
        json_response=True,
    )
    mcp.settings.streamable_http_path = "/"

    # ── helpers ─────────────────────────────────────────────────────────────

    def _load_staged(path: str) -> tuple[bytes, str]:
        try:
            rel = files_mod.sanitize_path(path)
            src = files_mod.resolve_under(config.FILES_DIR, rel)
        except files_mod.FilePathError as exc:
            raise ValueError(str(exc)) from exc
        if src.is_symlink() or not src.is_file():
            raise ValueError(f"file not found: {rel}")
        return src.read_bytes(), str(rel)

    async def _load_input(
        file_path: str | None,
        file_url: str | None,
        *,
        field_prefix: str = "file",
    ) -> tuple[bytes, str]:
        """Resolve exactly one of (file_path, file_url) to (bytes, name)."""
        has_path = bool(file_path)
        has_url = bool(file_url)
        n = int(has_path) + int(has_url)
        if n == 0:
            raise ValueError(
                f"must provide one of {field_prefix}_path or {field_prefix}_url"
            )
        if n > 1:
            raise ValueError(
                f"provide only one of {field_prefix}_path or {field_prefix}_url"
            )
        if has_path:
            assert file_path is not None
            return _load_staged(file_path)
        assert file_url is not None
        try:
            return await fetch.fetch_to_bytes(file_url, config.MAX_UPLOAD_BYTES)
        except fetch.FetchError as exc:
            raise ValueError(str(exc)) from exc

    async def _emit_audio(
        data: bytes,
        output_format: str,
        output_url: str | None,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Return audio in one of two forms (v1.0.0: base64 mode removed):
        - ``output_path`` set → stage to FILES_DIR/<output_path>, return
          ``{path, size, output_format}`` (the path is what /v1/files API uses).
        - ``output_url`` set → PUT to the presigned URL, return
          ``{url, size, output_format}``.

        Exactly one of the two is REQUIRED. Passing neither raises
        ValueError — the base64-audio response was dropped in v1.0.0
        because LLMs can't consume audio bytes anyway (they need a path/
        URL to hand off to a downstream player/processor) and large base64
        payloads choke the context window (10MB WAV = ~13MB base64 = ~3M
        tokens). Passing both also raises ValueError (mutually exclusive)."""
        if output_path and output_url:
            raise ValueError("provide only one of: output_path, output_url")
        if not output_path and not output_url:
            raise ValueError(
                "audio-producing MCP tool requires output_path or output_url; "
                "the raw-base64 response mode was removed in v1.0.0"
            )
        if output_path:
            from . import files as files_mod  # noqa: PLC0415
            try:
                rel = files_mod.sanitize_path(output_path)
                dest = files_mod.resolve_under(config.FILES_DIR, rel)
            except files_mod.FilePathError as exc:
                raise ValueError(str(exc)) from exc
            if len(data) > config.MAX_UPLOAD_BYTES:
                raise ValueError(
                    f"output too large to stage ({len(data)} bytes > "
                    f"{config.MAX_UPLOAD_BYTES})"
                )
            files_mod.write_atomic(dest, data)
            return {
                "path": str(rel),
                "size": len(data),
                "output_format": output_format,
            }
        assert output_url is not None  # narrowed by branch
        try:
            await fetch.upload_bytes(
                output_url,
                data,
                content_type_for(output_format),
            )
        except fetch.FetchError as exc:
            raise ValueError(str(exc)) from exc
        return {
            "url": output_url,
            "size": len(data),
            "output_format": output_format,
        }

    async def _run_audio_tool(
        file_path: str | None,
        file_url: str | None,
        work: Callable[[bytes, str], Awaitable[bytes]],
        output_format: str,
        output_url: str | None,
        output_path: str | None = None,
    ) -> dict[str, Any]:
        """Unified MCP audio-tool flow: load input → run `work(raw, filename)`
        → emit audio (base64 / staged path / presigned PUT). AudioConversionError
        is translated to ValueError so the MCP framework reports it cleanly."""
        raw, filename = await _load_input(file_path, file_url)
        try:
            data = await work(raw, filename)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(data, output_format, output_url, output_path)

    # ── engine discovery ────────────────────────────────────────────────────

    @mcp.tool()
    async def list_engines() -> dict[str, Any]:
        """List configured engines + their capabilities."""
        out: list[dict[str, Any]] = []
        for slug, engine in engines.items():
            entry = registry.get(slug, {})
            out.append(
                {
                    "slug": slug,
                    "executor": entry.get("executor", ""),
                    "variant": entry.get("variant"),
                    "stems": entry.get("stems"),
                    "presets": entry.get("presets"),
                    "loaded": engine.loaded(),
                }
            )
        return {"engines": out}

    # ── workflow: presets + pipeline + ops discovery ────────────────────────

    @mcp.tool()
    async def list_presets() -> dict[str, Any]:
        """List server-side curated workflows (name + description).
        Use ``run_preset`` to execute one against a file."""
        if not presets:
            return {"presets": []}
        return {
            "presets": [
                {"name": p.name, "description": p.description}
                for p in presets.values()
            ],
        }

    @mcp.tool()
    async def describe_preset(name: str) -> dict[str, Any]:
        """Get the full step list of a preset before running it."""
        if not presets or name not in presets:
            raise ValueError(
                f"unknown preset {name!r}; configured: {sorted(presets or [])}"
            )
        return presets[name].to_dict()

    @mcp.tool()
    async def list_ops() -> dict[str, Any]:
        """List pipeline op slugs available in ``/v1/pipeline`` and presets."""
        from .pipeline import available_ops  # noqa: PLC0415
        return {"ops": available_ops()}

    @mcp.tool()
    async def run_preset(
        name: str,
        file_path: str | None = None,
        file_url: str | None = None,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Run a curated preset pipeline against an input file.
        Writes audio to `output_path` xor `output_url`; response `{path,size,steps}` or
        `{url,size,steps}`."""
        from .pipeline import PipelineError, run_pipeline  # noqa: PLC0415

        if not presets or name not in presets:
            raise ValueError(
                f"unknown preset {name!r}; configured: {sorted(presets or [])}"
            )
        preset = presets[name]

        async def _work(raw: bytes, filename: str) -> bytes:
            try:
                payload, _log = await run_pipeline(engines, raw, filename, preset.steps)
            except PipelineError as exc:
                raise ValueError(str(exc)) from exc
            return payload

        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    @mcp.tool()
    async def run_pipeline_tool(
        steps: list[dict[str, Any]],
        file_path: str | None = None,
        file_url: str | None = None,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Run an ad-hoc op pipeline: ``steps=[{op, params}, ...]``. Each step's
        output feeds the next. See ``list_ops`` for available op slugs."""
        from .pipeline import PipelineError, run_pipeline  # noqa: PLC0415

        async def _work(raw: bytes, filename: str) -> bytes:
            try:
                payload, _log = await run_pipeline(engines, raw, filename, steps)
            except PipelineError as exc:
                raise ValueError(str(exc)) from exc
            return payload

        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    # ── text-to-music generation (no input file) ────────────────────────────

    @mcp.tool()
    async def generate_music(
        engine: str,
        prompt: str,
        duration_sec: float = 60.0,
        lyrics: str | None = None,
        seed: int | None = None,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Text-to-music generation.

        ``engine`` selects the generator:
        - ``ace-step`` — Apache 2.0, ~4 min vocal+instrumental songs.
        - ``diffrhythm`` — Apache 2.0, ~4m45s songs, lowest VRAM.
        - ``stable-audio-open`` — Stability Community License, 47s cap,
          loops / SFX / textures (no vocals).

        ``lyrics`` applies to ace-step and diffrhythm only; ignored by
        stable-audio-open. Writes audio to `output_path` xor `output_url`;
        ``output_path`` to stage in FILES_DIR or ``output_url`` for a
        presigned PUT. Long generations may take multiple minutes — use
        the REST endpoint with ``async_job=true`` for fire-and-forget.
        """
        eng = engines.get(engine)
        if eng is None:
            raise ValueError(
                f"unknown engine {engine!r}; configured: {sorted(engines)}"
            )
        if not hasattr(eng, "generate"):
            raise ValueError(
                f"engine {engine!r} does not support text-to-music generation"
            )
        try:
            data = await eng.generate(
                prompt,
                duration_sec=duration_sec,
                lyrics=lyrics,
                seed=seed,
                output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(data, output_format, output_url, output_path)

    # ── audio processing tools ──────────────────────────────────────────────

    @mcp.tool()
    async def separate(
        engine: str,
        stems: list[str],
        file_path: str | None = None,
        file_url: str | None = None,
        output_format: str = "wav",
        output_paths: dict[str, str] | None = None,
        output_urls: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Demucs stem separation.

        Provide exactly one of `file_path` or `file_url`. Three output modes
        (mutually exclusive — pass at most one):

        - default: per-stem audio paths under `stems` (one path per stem).
        - `output_paths={stem_name: path}`: stage each stem in FILES_DIR;
          response has `staged_stems` mapping stem -> {path, size}.
        - `output_urls={stem_name: presigned_put_url}`: PUT each stem to
          its URL; response has `uploaded_stems` mapping stem -> {url, size}.

        Both per-stem maps must cover every returned stem (no partials).
        """
        if output_paths and output_urls:
            raise ValueError("provide only one of: output_paths, output_urls")

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get(engine)
        if eng is None or not hasattr(eng, "separate"):
            raise ValueError(
                f"engine {engine!r} not configured or doesn't support separation"
            )
        try:
            result = await eng.separate(
                raw, name, stems=stems, output_format=output_format
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

        if output_paths:
            missing = [s for s in result if s not in output_paths]
            if missing:
                raise ValueError(
                    f"output_paths missing entries for stem(s) {missing}; "
                    f"got keys {sorted(output_paths)}"
                )
            from . import files as files_mod  # noqa: PLC0415
            staged: dict[str, dict[str, Any]] = {}
            for stem_name, audio in result.items():
                if len(audio) > config.MAX_UPLOAD_BYTES:
                    raise ValueError(
                        f"stem {stem_name!r} too large to stage "
                        f"({len(audio)} > {config.MAX_UPLOAD_BYTES})"
                    )
                try:
                    rel = files_mod.sanitize_path(output_paths[stem_name])
                    dest = files_mod.resolve_under(config.FILES_DIR, rel)
                except files_mod.FilePathError as exc:
                    raise ValueError(
                        f"stem {stem_name!r}: {exc}"
                    ) from exc
                files_mod.write_atomic(dest, audio)
                staged[stem_name] = {"path": str(rel), "size": len(audio)}
            return {
                "staged_stems": staged,
                "output_format": output_format,
            }

        if output_urls:
            missing = [s for s in result if s not in output_urls]
            if missing:
                raise ValueError(
                    f"output_urls missing entries for stem(s) {missing}; "
                    f"got keys {sorted(output_urls)}"
                )
            ct = content_type_for(output_format)
            uploaded: dict[str, dict[str, Any]] = {}
            for stem_name, audio in result.items():
                url = output_urls[stem_name]
                try:
                    await fetch.upload_bytes(url, audio, ct)
                except fetch.FetchError as exc:
                    raise ValueError(
                        f"upload of stem {stem_name!r} failed: {exc}"
                    ) from exc
                uploaded[stem_name] = {"url": url, "size": len(audio)}
            return {
                "uploaded_stems": uploaded,
                "output_format": output_format,
            }

        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    @mcp.tool()
    async def master(
        mode: str,
        file_path: str | None = None,
        file_url: str | None = None,
        reference_path: str | None = None,
        reference_url: str | None = None,
        preset: str | None = None,
        target_lufs: float | None = None,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Master audio.

        Provide exactly one of `file_path` or `file_url`. For
        `mode=reference`, also provide one of `reference_path` or
        `reference_url`. For `mode=chain`, set `preset` (transparent or
        loud). Writes audio to `output_path` xor `output_url`; response
        `{path,size,...}` or `{url,size,...}`. target_lufs is optional in
        both modes.
        """
        if mode not in ("reference", "chain"):
            raise ValueError("mode must be 'reference' or 'chain'")
        raw, name = await _load_input(file_path, file_url)
        if mode == "reference":
            eng = engines.get("matchering")
            if eng is None:
                raise ValueError("matchering engine not configured")
            ref_raw, ref_name = await _load_input(
                reference_path,
                reference_url,
                field_prefix="reference",
            )
            try:
                audio = await eng.master_reference(
                    raw,
                    name,
                    ref_raw,
                    ref_name,
                    target_lufs=target_lufs,
                    output_format=output_format,
                )
            except AudioConversionError as exc:
                raise ValueError(str(exc)) from exc
        else:
            if not preset:
                raise ValueError("mode=chain requires preset")
            eng = engines.get("pedalboard-chain")
            if eng is None:
                raise ValueError("pedalboard-chain engine not configured")
            try:
                audio = await eng.master_chain(
                    raw,
                    name,
                    preset=preset,
                    target_lufs=target_lufs,
                    output_format=output_format,
                )
            except AudioConversionError as exc:
                raise ValueError(str(exc)) from exc
        return await _emit_audio(audio, output_format, output_url, output_path)

    @mcp.tool()
    async def analyze(
        file_path: str | None = None,
        file_url: str | None = None,
        features: list[str] | None = None,
    ) -> dict[str, Any]:
        """librosa MIR analysis. Returns extracted features as JSON.

        Provide exactly one of `file_path` or `file_url`. Valid feature
        names: bpm, key, loudness, duration, spectral_centroid, rms,
        zcr. Empty/None features means all of them.
        """
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("librosa-analyze")
        if eng is None:
            raise ValueError("librosa-analyze engine not configured")
        try:
            result = await eng.analyze(raw, name, features=features or [])
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return result

    @mcp.tool()
    async def transform(
        operations: list[dict[str, Any]],
        file_path: str | None = None,
        file_url: str | None = None,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """pysox DSP transform chain.

        Provide exactly one of `file_path` or `file_url`. `operations` is
        a list of {op, params} — valid ops: gain, equalizer, compand,
        reverb, pitch, tempo, rate, channels, trim, pad. Writes audio to
        `output_path` xor `output_url`.
        """
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("sox-transform")
        if eng is None:
            raise ValueError("sox-transform engine not configured")
        try:
            audio = await eng.transform(
                raw,
                name,
                operations=operations,
                output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(audio, output_format, output_url, output_path)

    @mcp.tool()
    async def loudness(
        file_path: str | None = None,
        file_url: str | None = None,
    ) -> dict[str, Any]:
        """Measure integrated loudness (LUFS) via pyloudnorm. Returns JSON only.
        Use ``normalize`` to produce loudness-normalized audio."""
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("librosa-analyze")
        if eng is None or not hasattr(eng, "measure_lufs"):
            raise ValueError("loudness engine not configured")
        try:
            lufs = await eng.measure_lufs(raw, name)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return {"loudness_lufs": lufs}

    @mcp.tool()
    async def normalize(
        file_path: str | None = None,
        file_url: str | None = None,
        target_lufs: float = -14.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Normalize audio to a target LUFS level via pyloudnorm.

        Provide exactly one of `file_path` or `file_url`. Writes audio to
        `output_path` xor `output_url`; response carries ``measured_lufs``
        and ``target_lufs`` plus `{path,size,...}` or `{url,size,...}`.
        """
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("librosa-analyze")
        if eng is None or not hasattr(eng, "normalize_lufs"):
            raise ValueError("loudness engine not configured")
        try:
            audio, measured = await eng.normalize_lufs(
                raw,
                name,
                target_lufs=target_lufs,
                output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        emitted = await _emit_audio(audio, output_format, output_url, output_path)
        emitted["measured_lufs"] = measured
        emitted["target_lufs"] = target_lufs
        return emitted

    # ── effects-chain tool ──────────────────────────────────────────────────

    @mcp.tool()
    async def fx(
        effects: list[dict[str, Any]],
        file_path: str | None = None,
        file_url: str | None = None,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Generic effects chain.

        Provide exactly one of `file_path` or `file_url`. `effects` is an
        ordered list of {type, params} — type names match pedalboard
        classes (Compressor, Reverb, Chorus, Delay, PitchShift,
        HighShelfFilter, ...). Writes audio to `output_path` xor
        `output_url`.
        """
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("fx-chain")
        if eng is None or not hasattr(eng, "fx"):
            raise ValueError("fx-chain engine not configured")
        try:
            audio = await eng.fx(
                raw,
                name,
                effects=effects,
                output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(audio, output_format, output_url, output_path)

    # ── MIDI tools ──────────────────────────────────────────────────────────

    @mcp.tool()
    async def midi_compose(
        spec: dict[str, Any],
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Compose MIDI bytes from a song spec.

        `spec` is the same JSON shape accepted by /v1/midi/compose:
        ``{tempo_bpm, time_signature, tracks: [{program, channel,
        notes: [{pitch, start_beats, duration_beats, velocity}]}]}``.

        Writes MIDI to `output_path` xor `output_url`; response carries
        `size` and either `path` or `url`.
        """
        eng = engines.get("midi-compose")
        if eng is None or not hasattr(eng, "compose"):
            raise ValueError("midi-compose engine not configured")
        try:
            midi = await eng.compose(spec)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

        if output_path:
            try:
                rel = files_mod.sanitize_path(output_path)
                dest = files_mod.resolve_under(config.FILES_DIR, rel)
            except files_mod.FilePathError as exc:
                raise ValueError(str(exc)) from exc
            files_mod.write_atomic(dest, midi)
            return {"path": str(rel), "size": len(midi)}
        if output_url:
            try:
                await fetch.upload_bytes(output_url, midi, "audio/midi")
            except fetch.FetchError as exc:
                raise ValueError(str(exc)) from exc
            return {"url": output_url, "size": len(midi)}
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    @mcp.tool()
    async def list_soundfonts() -> dict[str, Any]:
        """List the SoundFonts `midi_render` and `midi_generate` can use by
        name: type (`sf2` plays in fluidsynth, `sfz` in sfizz), license,
        whether it is installed, the programs an SFZ library covers, and the
        default."""
        return soundfonts_mod.listing()

    @mcp.tool()
    async def midi_render(
        file_path: str | None = None,
        file_url: str | None = None,
        soundfont: str | None = None,
        soundfont_path: str | None = None,
        channel_soundfonts: dict[str, str] | None = None,
        output_format: str = "wav",
        gain: float = 0.5,
        samplerate: int = 44100,
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Render a MIDI file to audio with fluidsynth (SF2) or sfizz (SFZ).

        Provide exactly one of `file_path` (staged MIDI) or `file_url`
        (remote MIDI, subject to fetch policy). `soundfont` names a font
        from `list_soundfonts`; `soundfont_path` is a staged ``.sf2``,
        ``.sf3`` or ``.sfz`` instead (not both). `channel_soundfonts` maps
        MIDI channels "0"-"15" to font names for single channels. Writes
        audio to `output_path` xor `output_url`; response `{path,size,...}`
        or `{url,size,...}`.
        """
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("midi-render")
        if eng is None or not hasattr(eng, "render"):
            raise ValueError("midi-render engine not configured")
        try:
            audio = await eng.render(
                raw,
                name,
                soundfont_path=soundfont_path,
                soundfont=soundfont,
                channel_soundfonts=soundfonts_mod.channel_map(channel_soundfonts),
                output_format=output_format,
                gain=gain,
                samplerate=samplerate,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(audio, output_format, output_url, output_path)

    @mcp.tool()
    async def midi_generate(
        spec: dict[str, Any],
        soundfont: str | None = None,
        soundfont_path: str | None = None,
        channel_soundfonts: dict[str, str] | None = None,
        output_format: str = "wav",
        gain: float = 0.5,
        samplerate: int = 44100,
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Compose AND render a song spec in one call — JSON in, audio
        out. Convenience wrapper around midi_compose + midi_render, with
        the same `soundfont`, `soundfont_path` and `channel_soundfonts`."""
        compose_eng = engines.get("midi-compose")
        render_eng = engines.get("midi-render")
        if compose_eng is None or render_eng is None:
            raise ValueError("midi-compose and midi-render must both be configured")
        try:
            midi = await compose_eng.compose(spec)
            audio = await render_eng.render(
                midi,
                "composed.mid",
                soundfont_path=soundfont_path,
                soundfont=soundfont,
                channel_soundfonts=soundfonts_mod.channel_map(channel_soundfonts),
                output_format=output_format,
                gain=gain,
                samplerate=samplerate,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        result = await _emit_audio(audio, output_format, output_url, output_path)
        result["midi_size"] = len(midi)
        return result

    # ── MIR analysis tools (librosa) ────────────────────────────────────────

    @mcp.tool()
    async def beats(
        file_path: str | None = None,
        file_url: str | None = None,
        click_track: bool = False,
        output_format: str = "wav",
    ) -> dict[str, Any]:
        """Beat tracking. Returns tempo + beat positions in seconds.
        With ``click_track=True`` also writes click-track audio to ``output_path`` xor
        ``output_url`` of input
        mixed with a metronome click on each beat."""
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("librosa-analyze")
        if eng is None or not hasattr(eng, "beats"):
            raise ValueError("librosa-analyze engine not configured")
        try:
            return await eng.beats(
                raw,
                name,
                click_track=click_track,
                output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def onsets(
        file_path: str | None = None,
        file_url: str | None = None,
    ) -> dict[str, Any]:
        """Onset (transient) detection. Returns time + relative strength
        for each detected attack."""
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("librosa-analyze")
        if eng is None or not hasattr(eng, "onsets"):
            raise ValueError("librosa-analyze engine not configured")
        try:
            return await eng.onsets(raw, name)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def melody(
        file_path: str | None = None,
        file_url: str | None = None,
        fmin: float = 65.0,
        fmax: float = 2093.0,
        as_midi: bool = False,
    ) -> dict[str, Any]:
        """Monophonic pitch tracking via pyin. Returns the pitch contour
        and (with ``as_midi=True``) a MIDI file of quantised (writes to ``output_path`` xor
        ``output_url``)
        notes."""
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("librosa-analyze")
        if eng is None or not hasattr(eng, "melody"):
            raise ValueError("librosa-analyze engine not configured")
        try:
            return await eng.melody(
                raw,
                name,
                fmin=fmin,
                fmax=fmax,
                as_midi=as_midi,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def segments(
        file_path: str | None = None,
        file_url: str | None = None,
        num_segments: int = 6,
    ) -> dict[str, Any]:
        """Music structure segmentation via recurrence-matrix clustering.
        Returns N labelled ranges; structurally similar regions share a
        label so verse/chorus repetition is easy to spot."""
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("librosa-analyze")
        if eng is None or not hasattr(eng, "segments"):
            raise ValueError("librosa-analyze engine not configured")
        try:
            return await eng.segments(raw, name, num_segments=num_segments)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── silence detection (ffmpeg) ──────────────────────────────────────────

    @mcp.tool()
    async def silence(
        file_path: str | None = None,
        file_url: str | None = None,
        threshold_db: float = -30.0,
        min_duration_sec: float = 0.5,
        trim_mode: str | None = None,
        output_format: str = "wav",
    ) -> dict[str, Any]:
        """Find silent ranges + optionally auto-trim. ``trim_mode='edges'``
        removes leading/trailing silence; ``'all'`` removes every detected
        silence. When `trim_mode` is set, writes trimmed audio to `output_path` xor
        `output_url`."""
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("silence-detect")
        if eng is None or not hasattr(eng, "detect"):
            raise ValueError("silence-detect engine not configured")
        try:
            return await eng.detect(
                raw,
                name,
                threshold_db=threshold_db,
                min_duration_sec=min_duration_sec,
                trim_mode=trim_mode,
                output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── visualisations (ffmpeg) ─────────────────────────────────────────────

    @mcp.tool()
    async def visualize(
        file_path: str | None = None,
        file_url: str | None = None,
        engine: str = "ffmpeg-render",
        mode: str = "spectrum",
        width: int = 1280,
        height: int = 720,
        color: str = "intensity",
        scale: str = "log",
        fps: int = 30,
        container: str = "mp4",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Render audio visualization.

        ``engine`` selects the visualization engine (default: ``ffmpeg-render``).
        ``mode`` controls the output type:

        - ``spectrogram`` — static PNG via ffmpeg showspectrumpic (color + scale apply)
        - ``waveform`` — static PNG via ffmpeg showwavespic (color applies, no scale/fps/container)
        - ``spectrum`` / ``waves`` / ``cqt`` / ``freqs`` / ``volume`` /
          ``vectorscope`` / ``phasemeter`` / ``histogram`` — animated MP4/WebM video

        Output: PNG/MP4/WebM bytes are written to ``output_path`` xor ``output_url``;
        response is ``{path, size, ...}`` or ``{url, size, ...}``. Pass ``output_path`` to stage in
        FILES_DIR
        and get ``{path, ...}`` back, or ``output_url`` for a presigned PUT
        returning ``{url, ...}``. ``output_path`` + ``output_url`` are mutually
        exclusive.
        """
        if output_path and output_url:
            raise ValueError("provide only one of: output_path, output_url")
        from . import files as files_mod  # noqa: PLC0415

        def _stage(data: bytes) -> dict[str, Any]:
            try:
                rel = files_mod.sanitize_path(output_path)  # type: ignore[arg-type]
                dest = files_mod.resolve_under(config.FILES_DIR, rel)
            except files_mod.FilePathError as exc:
                raise ValueError(str(exc)) from exc
            if len(data) > config.MAX_UPLOAD_BYTES:
                raise ValueError(
                    f"output too large to stage ({len(data)} bytes > "
                    f"{config.MAX_UPLOAD_BYTES})"
                )
            files_mod.write_atomic(dest, data)
            return {"path": str(rel), "size": len(data)}

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get(engine)
        if eng is None:
            raise ValueError(f"engine {engine!r} not configured")
        try:
            if mode in ("spectrogram", "waveform"):
                if mode == "spectrogram":
                    out = await eng.spectrogram(
                        raw, name, width=width, height=height, color=color, scale=scale
                    )
                else:
                    out = await eng.waveform(raw, name, width=width, height=height, color=color)
                base = {"engine": engine, "mode": mode}
                if output_path:
                    return {**_stage(out), **base}
                if output_url:
                    await fetch.upload_bytes(output_url, out, "image/png")
                    return {"url": output_url, "size": len(out), **base}
                raise ValueError(
                    "binary-output MCP tool requires output_path or output_url; "
                    "the raw-base64 response mode was removed in v1.0.0"
                )
            out = await eng.visualize(
                raw, name, mode=mode, width=width, height=height, fps=fps, container=container
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        media_type = "video/mp4" if container == "mp4" else "video/webm"
        base = {"engine": engine, "mode": mode, "container": container}
        if output_path:
            return {**_stage(out), **base}
        if output_url:
            try:
                await fetch.upload_bytes(output_url, out, media_type)
            except fetch.FetchError as exc:
                raise ValueError(str(exc)) from exc
            return {"url": output_url, "size": len(out), **base}
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── fingerprint (Chromaprint) ──────────────────────────────────────────

    @mcp.tool()
    async def fingerprint(
        file_path: str | None = None,
        file_url: str | None = None,
        analyze_seconds: float = 120.0,
        return_raw: bool = False,
    ) -> dict[str, Any]:
        """Chromaprint audio fingerprint via fpcalc. Returns
        ``{duration, fingerprint}`` (+ ``fingerprint_raw`` int array if
        ``return_raw=True``)."""
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("audio-fingerprint")
        if eng is None or not hasattr(eng, "compute"):
            raise ValueError("audio-fingerprint engine not configured")
        try:
            return await eng.compute(
                raw,
                name,
                analyze_seconds=analyze_seconds,
                return_raw=return_raw,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── UVR audio restoration tools ────────────────────────────────────────

    @mcp.tool()
    async def restore(
        file_path: str | None = None,
        file_url: str | None = None,
        engine: str = "uvr-dereverb",
        aggressive: bool = False,
        output_format: str = "wav",
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Remove reverb, echo, or noise from audio using UVR models.

        engine=uvr-dereverb (default): BS-Roformer reverb removal.
        engine=uvr-deecho: VR Architecture echo removal.
          Set aggressive=True for harder echo removal.
        engine=uvr-denoise: MelBand Roformer noise removal (SDR 28).
          For DSP-based noise reduction use noise_reduce with engine=noise-reduce.

        Writes audio to `output_path` xor `output_url`; response is
        `{path,size,engine,output_format}` or `{url,size,engine,output_format}`.
        """
        from .engines import is_uvr_restore_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get(engine)
        if eng is None:
            raise ValueError(f"unknown engine {engine!r}")
        if not is_uvr_restore_engine(eng):
            raise ValueError(f"engine {engine!r} does not support restore operations")
        try:
            audio_bytes = await eng.restore(
                raw, name, output_format=output_format, aggressive=aggressive
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_url:
            try:
                await fetch.upload_bytes(output_url, audio_bytes, content_type_for(output_format))
            except fetch.FetchError as exc:
                raise ValueError(str(exc)) from exc
            return {
                "url": output_url,
                "size": len(audio_bytes),
                "engine": engine,
                "aggressive": aggressive,
                "output_format": output_format,
            }
        raise ValueError(
            "audio-producing MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    @mcp.tool()
    async def denoise(
        file_path: str | None = None,
        file_url: str | None = None,
        engine: str = "uvr-denoise",
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Remove broadband background noise (ML path via UVR MelBand Roformer).

        Thin shim — prefer ``restore`` with engine=uvr-denoise, or
        ``noise_reduce`` with engine=uvr-denoise for the same result.
        engine default: uvr-denoise.
        """
        from .engines import is_uvr_restore_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get(engine)
        if eng is None:
            raise ValueError(f"unknown engine {engine!r}")
        if not is_uvr_restore_engine(eng):
            raise ValueError(f"engine {engine!r} does not support restore operations")
        try:
            audio_bytes = await eng.restore(raw, name, output_format=output_format)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(audio_bytes, output_format, output_url, output_path)

    # ── MIDI inspect + transform (mido) ────────────────────────────────────

    @mcp.tool()
    async def midi_inspect(
        file_path: str | None = None,
        file_url: str | None = None,
    ) -> dict[str, Any]:
        """Parse a Standard MIDI File and return JSON describing tempo,
        time signature, key signature, and per-track stats. Counterpart
        to midi_compose."""
        raw, _name = await _load_input(file_path, file_url)
        eng = engines.get("midi-compose")
        if eng is None or not hasattr(eng, "inspect"):
            raise ValueError("midi-compose engine not configured")
        try:
            return await eng.inspect(raw)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def midi_transform(
        file_path: str | None = None,
        file_url: str | None = None,
        transpose_semitones: int = 0,
        quantize_grid_beats: float | None = None,
        tempo_bpm: float | None = None,
        keep_channels: list[int] | None = None,
        drop_channels: list[int] | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Transform a MIDI file: transpose / quantize / change tempo /
        filter channels. Writes MIDI to `output_path` xor `output_url`; response `{path,size,...}`
        or `{url,size,...}`."""
        raw, _name = await _load_input(file_path, file_url)
        eng = engines.get("midi-compose")
        if eng is None or not hasattr(eng, "transform"):
            raise ValueError("midi-compose engine not configured")
        try:
            out = await eng.transform(
                raw,
                transpose_semitones=transpose_semitones,
                quantize_grid_beats=quantize_grid_beats,
                tempo_bpm=tempo_bpm,
                keep_channels=keep_channels,
                drop_channels=drop_channels,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_url:
            try:
                await fetch.upload_bytes(output_url, out, "audio/midi")
            except fetch.FetchError as exc:
                raise ValueError(str(exc)) from exc
            return {"url": output_url, "size": len(out)}
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── audio-to-MIDI (basic-pitch) ────────────────────────────────────────

    @mcp.tool()
    async def audio_to_midi(
        file_path: str | None = None,
        file_url: str | None = None,
        engine: str = "basic-pitch",
        onset_threshold: float = 0.5,
        frame_threshold: float = 0.3,
        minimum_note_length_ms: float = 58.0,
        minimum_frequency: float | None = None,
        maximum_frequency: float | None = None,
        multiple_pitch_bends: bool = False,
        melodia_trick: bool = True,
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Convert audio to a polyphonic MIDI file via Spotify basic-pitch.

        Provide exactly one of `file_path` or `file_url`. Writes MIDI to
        `output_path` xor `output_url`; response is `{path,size,engine}`
        or `{url,size,engine}`.
        """
        from .engines import is_basic_pitch_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get(engine)
        if eng is None:
            raise ValueError(f"unknown engine {engine!r}")
        if not is_basic_pitch_engine(eng):
            raise ValueError(
                f"engine {engine!r} does not support audio-to-MIDI transcription"
            )
        try:
            midi = await eng.to_midi(
                raw,
                name,
                onset_threshold=onset_threshold,
                frame_threshold=frame_threshold,
                minimum_note_length_ms=minimum_note_length_ms,
                minimum_frequency=minimum_frequency,
                maximum_frequency=maximum_frequency,
                multiple_pitch_bends=multiple_pitch_bends,
                melodia_trick=melodia_trick,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

        if output_path:
            try:
                rel = files_mod.sanitize_path(output_path)
                dest = files_mod.resolve_under(config.FILES_DIR, rel)
            except files_mod.FilePathError as exc:
                raise ValueError(str(exc)) from exc
            files_mod.write_atomic(dest, midi)
            return {"path": str(rel), "size": len(midi), "engine": engine}
        if output_url:
            try:
                await fetch.upload_bytes(output_url, midi, "audio/midi")
            except fetch.FetchError as exc:
                raise ValueError(str(exc)) from exc
            return {"url": output_url, "size": len(midi), "engine": engine}
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── neural enhancement (DeepFilterNet) ────────────────────────────────

    @mcp.tool()
    async def enhance(
        file_path: str | None = None,
        file_url: str | None = None,
        engine: str = "deepfilter",
        output_format: str = "wav",
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Neural speech and vocal enhancement via DeepFilterNet DF3.

        Provide exactly one of `file_path` or `file_url`. Writes audio to
        `output_path` xor `output_url`; response is
        `{path,size,engine,output_format}` or `{url,size,engine,output_format}`.
        """
        from .engines import is_deepfilter_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get(engine)
        if eng is None:
            raise ValueError(f"unknown engine {engine!r}")
        if not is_deepfilter_engine(eng):
            raise ValueError(
                f"engine {engine!r} does not support neural enhancement"
            )
        try:
            audio_bytes = await eng.enhance(raw, name, output_format=output_format)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_url:
            try:
                await fetch.upload_bytes(
                    output_url,
                    audio_bytes,
                    content_type_for(output_format),
                )
            except fetch.FetchError as exc:
                raise ValueError(str(exc)) from exc
            return {
                "url": output_url,
                "size": len(audio_bytes),
                "engine": engine,
                "output_format": output_format,
            }
        raise ValueError(
            "audio-producing MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── chord + key detection (librosa) ───────────────────────────────────────

    @mcp.tool()
    async def chords(
        file_path: str | None = None,
        file_url: str | None = None,
        hop_length: int = 512,
        segment_min_duration_sec: float = 0.5,
    ) -> dict[str, Any]:
        """Chord + key detection via librosa chroma analysis.
        Returns detected key with confidence, and time-stamped chord segments."""
        from .engines import is_chord_detect_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("chord-detect")
        if eng is None:
            raise ValueError("chord-detect engine not configured")
        if not is_chord_detect_engine(eng):
            raise ValueError("chord-detect engine does not support chord detection")
        try:
            return await eng.detect_chords(
                raw,
                name,
                hop_length=hop_length,
                segment_min_duration_sec=segment_min_duration_sec,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def vad(
        file_path: str | None = None,
        file_url: str | None = None,
        threshold: float = 0.5,
        min_speech_duration_ms: float = 250.0,
        min_silence_duration_ms: float = 100.0,
    ) -> dict[str, Any]:
        """Voice activity detection via silero-vad. Returns speech/non-speech segments
        with timestamps and overall speech ratio."""
        from .engines import is_vad_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("silero-vad")
        if eng is None:
            raise ValueError("silero-vad engine not configured")
        if not is_vad_engine(eng):
            raise ValueError("silero-vad engine does not support voice activity detection")
        try:
            return await eng.detect_voice(
                raw,
                name,
                threshold=threshold,
                min_speech_duration_ms=min_speech_duration_ms,
                min_silence_duration_ms=min_silence_duration_ms,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def diarize(
        file_path: str | None = None,
        file_url: str | None = None,
        engine: str = "pyannote",
        num_speakers: int | None = None,
        min_speakers: int | None = None,
        max_speakers: int | None = None,
    ) -> dict[str, Any]:
        """Speaker diarization — who spoke when. Returns time-stamped speaker segments.
        engine options: pyannote (default, requires HUGGINGFACE_TOKEN)."""
        from .engines import is_diarize_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get(engine)
        if eng is None:
            raise ValueError(f"unknown engine {engine!r}")
        if not is_diarize_engine(eng):
            raise ValueError(f"engine {engine!r} does not support speaker diarization")
        try:
            return await eng.diarize(
                raw,
                name,
                num_speakers=num_speakers,
                min_speakers=min_speakers,
                max_speakers=max_speakers,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── stretch / tag / embed ───────────────────────────────────────────────

    @mcp.tool()
    async def stretch(
        file_path: str | None = None,
        file_url: str | None = None,
        output_path: str | None = None,
        tempo_factor: float = 1.0,
        pitch_semitones: float = 0.0,
        output_format: str = "wav",
    ) -> dict[str, Any]:
        """Time-stretch and/or pitch-shift audio. tempo_factor=0.5 halves speed;
        pitch_semitones=12 shifts one octave up. Writes audio to `output_path` xor `output_url`."""
        from .engines import is_stretch_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("stretch")
        if eng is None or not is_stretch_engine(eng):
            raise ValueError("stretch engine not configured")
        try:
            audio_bytes = await eng.stretch(
                raw, name,
                tempo_factor=tempo_factor,
                pitch_semitones=pitch_semitones,
                output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_path:
            try:
                rel = files_mod.sanitize_path(output_path)
                dest = files_mod.resolve_under(config.FILES_DIR, rel)
            except files_mod.FilePathError as exc:
                raise ValueError(str(exc)) from exc
            files_mod.write_atomic(dest, audio_bytes)
            return {"path": str(rel), "size": len(audio_bytes)}
        raise ValueError(
            "audio-producing MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── sing — a spoken recording sung on given notes ──────────────────────

    @mcp.tool()
    async def sing(
        bpm: float,
        words: list[dict[str, Any]],
        file_path: str | None = None,
        file_url: str | None = None,
        output_path: str | None = None,
        output_url: str | None = None,
        output_format: str = "wav",
        tail_beats: float = 0.0,
        glide_sec: float = 0.07,
        vibrato_hz: float = 5.4,
        vibrato_cents: float = 32.0,
        vibrato_after_sec: float = 0.28,
        hard_tune: bool = False,
        pitch_floor_hz: float = 70.0,
        pitch_ceiling_hz: float = 330.0,
    ) -> dict[str, Any]:
        """Sing a spoken recording on a tune, in the voice that spoke it. words:
        the recording's words in spoken order, each {text, start_sec, end_sec,
        notes: [{pitch, beats}]}, with times in the recording (from a
        transcription) and pitch as a MIDI note number (60 is middle C). bpm sets
        how long a beat is. Each word's voiced part is held on its notes; notes
        glide into each other (glide_sec) and get vibrato when held
        (vibrato_hz, vibrato_cents, vibrato_after_sec); hard_tune jumps straight
        to each note with no vibrato. tail_beats adds silence at the end.
        pitch_floor_hz and pitch_ceiling_hz bound the voice's pitch tracking.
        One voice with no music behind it works best. Writes audio to
        output_path xor output_url and returns its path or url, size,
        duration_sec and each word's start_sec and end_sec in the sung output."""
        try:
            checked = AudioSingRequest.model_validate(
                {
                    "bpm": bpm,
                    "words": words,
                    "output_format": output_format,
                    "tail_beats": tail_beats,
                    "glide_sec": glide_sec,
                    "vibrato_hz": vibrato_hz,
                    "vibrato_cents": vibrato_cents,
                    "vibrato_after_sec": vibrato_after_sec,
                    "hard_tune": hard_tune,
                    "pitch_floor_hz": pitch_floor_hz,
                    "pitch_ceiling_hz": pitch_ceiling_hz,
                }
            )
        except ValidationError as exc:
            raise ValueError(f"invalid sing request: {exc}") from exc
        if bool(output_path) == bool(output_url):
            raise ValueError("provide exactly one of: output_path, output_url")
        fmt = format_value(checked.output_format)
        try:
            tune = make_tune(
                bpm=checked.bpm,
                words=[word.model_dump() for word in checked.words],
                tail_beats=checked.tail_beats,
                glide_sec=checked.glide_sec,
                vibrato_hz=checked.vibrato_hz,
                vibrato_cents=checked.vibrato_cents,
                vibrato_after_sec=checked.vibrato_after_sec,
                hard_tune=checked.hard_tune,
                pitch_floor_hz=checked.pitch_floor_hz,
                pitch_ceiling_hz=checked.pitch_ceiling_hz,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        raw, name = await _load_input(file_path, file_url)
        try:
            data, fields = await asyncio.to_thread(sing_audio, raw, name, tune, fmt)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return {**await _emit_audio(data, fmt, output_url, output_path), **fields}

    @mcp.tool()
    async def tag(
        file_path: str | None = None,
        file_url: str | None = None,
        top_k: int = 10,
        window_seconds: int = 8,
    ) -> dict[str, Any]:
        """Score AudioSet labels such as laughter, speech and music across a
        recording. Returns ranked labels and timestamped windows. Windows
        are 8 seconds by default, overlap by half, and can be set to 1 to 10
        seconds with window_seconds. Uses the ast-tag engine."""
        from .engines import is_tag_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("ast-tag")
        if eng is None or not is_tag_engine(eng):
            raise ValueError("ast-tag engine not configured")
        try:
            return await eng.tag(raw, name, top_k=top_k, window_seconds=window_seconds)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def embed(
        file_path: str | None = None,
        file_url: str | None = None,
        query_text: str | None = None,
    ) -> dict[str, Any]:
        """512-dim L2-normalised audio embedding via LAION CLAP. With query_text,
        also returns cosine similarity to the text description.
        Requires HF model cache."""
        from .engines import is_embed_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("clap-embed")
        if eng is None or not is_embed_engine(eng):
            raise ValueError("clap-embed engine not configured")
        try:
            return await eng.embed(raw, name, query_text=query_text)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── audio utilities (info / trim / mix / classify) ─────────────────────

    @mcp.tool()
    async def info(
        file_path: str | None = None,
        file_url: str | None = None,
    ) -> dict[str, Any]:
        """Probe audio file metadata — duration, sample_rate, channels, codec,
        bit_depth, format, size_bytes. No engine required; works on any format."""
        from .audio import audio_info as _audio_info  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415
        raw, name = await _load_input(file_path, file_url)
        try:
            return await _asyncio.to_thread(_audio_info, raw, name)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def trim(
        file_path: str | None = None,
        file_url: str | None = None,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Cut audio to [start_sec, end_sec). end_sec required and must be > start_sec.
        Writes audio to `output_path` xor `output_url`; response `{path,size,...}` or
        `{url,size,...}`."""
        from .audio import trim_audio as _trim  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415
        if end_sec <= start_sec:
            raise ValueError("end_sec must be > start_sec")

        async def _work(raw: bytes, filename: str) -> bytes:
            return await _asyncio.to_thread(
                _trim, raw, filename, start_sec, end_sec, output_format
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    @mcp.tool()
    async def mix(
        tracks: list[dict[str, Any]],
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Mix multiple audio tracks with per-track gain.
        tracks: list of {file_path or file_url, gain_db (optional, default 0.0)}.
        Requires at least 2 tracks. Writes audio to `output_path` xor `output_url`; response
        `{path,size,...}` or `{url,size,...}`."""
        from .audio import mix_audio as _mix  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415
        if len(tracks) < 2:
            raise ValueError("mix requires at least 2 tracks")
        mix_inputs: list[tuple[bytes, str, float]] = []
        for i, spec in enumerate(tracks):
            fp = spec.get("file_path") or None
            fu = spec.get("file_url") or None
            gain_db = float(spec.get("gain_db", 0.0))
            try:
                raw, name = await _load_input(fp, fu)
            except ValueError as exc:
                raise ValueError(f"track {i}: {exc}") from exc
            mix_inputs.append((raw, name, gain_db))
        try:
            audio_bytes = await _asyncio.to_thread(_mix, mix_inputs, output_format)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(audio_bytes, output_format, output_url, output_path)

    @mcp.tool()
    async def classify(
        file_path: str | None = None,
        file_url: str | None = None,
        labels: list[str] = [],
    ) -> dict[str, Any]:
        """Zero-shot audio classification via CLAP. Provide a list of labels
        (genres, moods, instruments — any free-form text). Returns results sorted
        by descending similarity score. Requires clap-embed model cache."""
        if not labels:
            raise ValueError("labels must be a non-empty list of strings")
        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("clap-embed")
        if eng is None or not hasattr(eng, "classify"):
            raise ValueError("clap-embed engine not configured")
        try:
            return await eng.classify(raw, name, labels=labels)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def fade(
        file_path: str | None = None,
        file_url: str | None = None,
        fade_in: float = 0.0,
        fade_out: float = 0.0,
        curve: str = "tri",
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Apply fade-in/fade-out. curve: tri/qsin/esin/hsin/log/exp/lin/etc.
        At least one of fade_in/fade_out must be > 0. Writes audio to `output_path` xor
        `output_url`; response `{path,size,...}` or `{url,size,...}`."""
        from .audio import fade_audio as _fade  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415
        if fade_in <= 0.0 and fade_out <= 0.0:
            raise ValueError("at least one of fade_in or fade_out must be > 0")

        async def _work(raw: bytes, filename: str) -> bytes:
            return await _asyncio.to_thread(
                _fade, raw, filename, output_format,
                fade_in=fade_in, fade_out=fade_out, curve=curve,
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    @mcp.tool()
    async def reverse(
        file_path: str | None = None,
        file_url: str | None = None,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Reverse audio playback direction. Writes audio to `output_path` xor `output_url`;
        response `{path,size,...}` or `{url,size,...}`."""
        from .audio import reverse_audio as _reverse  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415

        async def _work(raw: bytes, filename: str) -> bytes:
            return await _asyncio.to_thread(_reverse, raw, filename, output_format)
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    @mcp.tool()
    async def loop(
        file_path: str | None = None,
        file_url: str | None = None,
        count: int = 2,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Repeat audio count times (minimum 2). Writes audio to `output_path` xor `output_url`;
        response `{path,size,...}` or `{url,size,...}`."""
        from .audio import loop_audio as _loop  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415
        if count < 2:
            raise ValueError(f"count must be >= 2, got {count}")

        async def _work(raw: bytes, filename: str) -> bytes:
            return await _asyncio.to_thread(_loop, raw, filename, output_format, count)
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    @mcp.tool()
    async def bpm_match(
        file_path: str | None = None,
        file_url: str | None = None,
        target_bpm: float = 120.0,
        pitch_semitones: float = 0.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Detect source BPM then time-stretch to target_bpm.
        Requires librosa-analyze + stretch engines.
        Writes audio to `output_path` xor `output_url`; response `{path,size,...}` or
        `{url,size,...}` plus {source_bpm, target_bpm, tempo_factor}."""
        from .engines import is_beats_engine as _is_beats  # noqa: PLC0415
        from .engines import is_stretch_engine as _is_stretch  # noqa: PLC0415
        if target_bpm <= 0:
            raise ValueError(f"target_bpm must be > 0, got {target_bpm}")
        librosa_eng = engines.get("librosa-analyze")
        if librosa_eng is None or not _is_beats(librosa_eng):
            raise ValueError("librosa-analyze engine not configured")
        stretch_eng = engines.get("stretch")
        if stretch_eng is None or not _is_stretch(stretch_eng):
            raise ValueError("stretch engine not configured")
        raw, name = await _load_input(file_path, file_url)
        try:
            beats_result = await librosa_eng.beats(raw, name)
            source_bpm = beats_result["tempo"]
            tempo_factor = target_bpm / source_bpm
            audio_bytes = await stretch_eng.stretch(
                raw,
                name,
                tempo_factor=tempo_factor,
                pitch_semitones=pitch_semitones,
                output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        result = await _emit_audio(audio_bytes, output_format, output_url, output_path)
        result["source_bpm"] = round(source_bpm, 2)
        result["target_bpm"] = target_bpm
        result["tempo_factor"] = round(tempo_factor, 4)
        return result

    @mcp.tool()
    async def stereo_width(
        file_path: str | None = None,
        file_url: str | None = None,
        width: float = 1.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Adjust stereo image width via M/S processing.
        width=0.0 → mono, 1.0 → original, >1.0 → wider. Range: [0.0, 3.0].
        Writes audio to `output_path` xor `output_url`; response `{path,size,...}` or
        `{url,size,...}`."""
        from .audio import stereo_width_audio as _stereo_width  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415
        if not (0.0 <= width <= 3.0):
            raise ValueError(f"width must be in [0.0, 3.0], got {width}")

        async def _work(raw: bytes, filename: str) -> bytes:
            return await _asyncio.to_thread(
                _stereo_width, raw, filename, output_format, width
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    # ── split / pan / eq / key-match / sidechain-duck ─────────────────────────

    @mcp.tool()
    async def split(
        file_path: str | None = None,
        file_url: str | None = None,
        mode: str = "equal",
        count: int | None = None,
        threshold_db: float = -30.0,
        min_duration_sec: float = 0.5,
        output_format: str = "wav",
    ) -> dict[str, Any]:
        """Split audio into segments.
        mode=equal: requires count>=2, splits into equal time parts.
        mode=silence: splits on quiet gaps (uses threshold_db/min_duration_sec).
        DEPRECATED in v1.0.0: raises ValueError; use REST `POST /v1/audio/split` with
        `output_path`."""
        import asyncio as _asyncio  # noqa: PLC0415
        from .audio import (  # noqa: PLC0415
            split_audio_equal as _split_equal,
            trim_audio as _trim,
        )
        from .engines import is_silence_engine as _is_silence  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        if mode == "equal":
            if count is None or count < 2:
                raise ValueError("mode=equal requires count >= 2")
            try:
                segs = await _asyncio.to_thread(
                    _split_equal, raw, name, output_format, count
                )
            except AudioConversionError as exc:
                raise ValueError(str(exc)) from exc
        elif mode == "silence":
            eng = engines.get("silence-detect")
            if eng is None or not _is_silence(eng):
                raise ValueError("silence-detect engine not configured")
            try:
                result = await eng.detect(
                    raw, name,
                    threshold_db=threshold_db,
                    min_duration_sec=min_duration_sec,
                )
            except AudioConversionError as exc:
                raise ValueError(str(exc)) from exc
            non_silent_ranges = result.get("non_silent_ranges", [])
            if not non_silent_ranges:
                raise ValueError("no non-silent segments found")
            segs = []
            for r in non_silent_ranges:
                try:
                    seg = await _asyncio.to_thread(
                        _trim, raw, name,
                        r["start_sec"], r["end_sec"], output_format,
                    )
                except AudioConversionError as exc:
                    raise ValueError(str(exc)) from exc
                segs.append(seg)
        else:
            raise ValueError("mode must be 'equal' or 'silence'")
        # v1.0.0: split MCP tool no longer returns inline base64 segments.
        # Use REST POST /v1/audio/split with output_path for per-segment staging,
        # or iterate via repeated MCP calls writing each segment to a path.
        raise ValueError(
            "split MCP tool no longer returns inline base64 segments in "
            "v1.0.0; use REST POST /v1/audio/split with output_path"
        )

    @mcp.tool()
    async def pan(
        file_path: str | None = None,
        file_url: str | None = None,
        position: float = 0.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Pan audio in the stereo field.
        position: -1.0=hard left, 0.0=center, 1.0=hard right.
        Writes audio to `output_path` xor `output_url`; response `{path,size,...}` or
        `{url,size,...}`."""
        import asyncio as _asyncio  # noqa: PLC0415
        from .audio import pan_audio as _pan  # noqa: PLC0415

        if not (-1.0 <= position <= 1.0):
            raise ValueError(f"position must be in [-1.0, 1.0], got {position}")

        async def _work(raw: bytes, filename: str) -> bytes:
            return await _asyncio.to_thread(
                _pan, raw, filename, output_format, position
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    @mcp.tool()
    async def eq(
        file_path: str | None = None,
        file_url: str | None = None,
        bands: list[dict[str, Any]] = [],
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Parametric EQ. bands: [{freq, gain_db, width_hz (opt)}].
        Writes audio to `output_path` xor `output_url`; response `{path,size,...}` or
        `{url,size,...}`."""
        import asyncio as _asyncio  # noqa: PLC0415
        from .audio import eq_audio as _eq  # noqa: PLC0415

        if not bands:
            raise ValueError("bands must contain at least one entry")

        async def _work(raw: bytes, filename: str) -> bytes:
            return await _asyncio.to_thread(
                _eq, raw, filename, output_format, bands
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    @mcp.tool()
    async def key_match(
        file_path: str | None = None,
        file_url: str | None = None,
        target_key: str = "C",
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Detect source key then pitch-shift to target_key (e.g. C, F#, Bb).
        Writes audio to `output_path` xor `output_url`; response `{path,size,...}` or
        `{url,size,...}` plus {source_key, target_key, semitones}.
        Requires chord-detect + stretch engines."""
        from .engines import (  # noqa: PLC0415
            is_chord_detect_engine as _is_chord,
            is_stretch_engine as _is_stretch,
        )

        _NOTE_MAP: dict[str, int] = {
            "C": 0, "C#": 1, "DB": 1, "D": 2, "D#": 3, "EB": 3,
            "E": 4, "F": 5, "F#": 6, "GB": 6, "G": 7, "G#": 8,
            "AB": 8, "A": 9, "A#": 10, "BB": 10, "B": 11,
        }
        _MODE_SFX = frozenset({"MAJOR", "MINOR", "MAJ", "MIN", "M"})

        def _parse_root(key_str: str) -> int:
            parts = key_str.strip().upper().split()
            root = parts[0]
            for sfx in sorted(_MODE_SFX, key=len, reverse=True):
                if root.endswith(sfx) and len(root) > len(sfx):
                    root = root[: -len(sfx)]
                    break
            val = _NOTE_MAP.get(root)
            if val is None:
                raise ValueError(
                    f"unrecognised key root {root!r}; "
                    f"valid roots: {list(_NOTE_MAP.keys())}"
                )
            return val

        target_semitone = _parse_root(target_key)
        chord_eng = engines.get("chord-detect")
        if chord_eng is None or not _is_chord(chord_eng):
            raise ValueError("chord-detect engine not configured")
        stretch_eng = engines.get("stretch")
        if stretch_eng is None or not _is_stretch(stretch_eng):
            raise ValueError("stretch engine not configured")
        raw, name = await _load_input(file_path, file_url)
        try:
            source_result = await chord_eng.detect_chords(raw, name)
            source_key = source_result["key"]
            source_semitone = _parse_root(source_key)
            diff = (target_semitone - source_semitone) % 12
            if diff > 6:
                diff -= 12
            audio_bytes = await stretch_eng.stretch(
                raw, name,
                tempo_factor=1.0,
                pitch_semitones=float(diff),
                output_format=output_format,
            )
        except (AudioConversionError, ValueError):
            raise
        except Exception as exc:
            raise ValueError(str(exc)) from exc
        result = await _emit_audio(audio_bytes, output_format, output_url, output_path)
        result["source_key"] = source_key
        result["target_key"] = target_key.strip()
        result["semitones"] = diff
        return result

    @mcp.tool()
    async def sidechain_duck(
        file_path: str | None = None,
        file_url: str | None = None,
        trigger_file_path: str | None = None,
        trigger_file_url: str | None = None,
        threshold_db: float = -20.0,
        ratio: float = 4.0,
        attack_ms: float = 10.0,
        release_ms: float = 200.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Duck primary audio when trigger audio is loud.
        Provide primary via file_path/file_url, trigger via
        trigger_file_path/trigger_file_url.
        Writes audio to `output_path` xor `output_url`; response `{path,size,...}` or
        `{url,size,...}`."""
        import asyncio as _asyncio  # noqa: PLC0415
        from .audio import sidechain_duck as _duck  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        trigger_raw, trigger_name = await _load_input(
            trigger_file_path, trigger_file_url, field_prefix="trigger_file"
        )
        try:
            audio_bytes = await _asyncio.to_thread(
                _duck,
                raw, name,
                trigger_raw, trigger_name,
                output_format,
                threshold_db, ratio, attack_ms, release_ms,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(audio_bytes, output_format, output_url, output_path)

    # ── audio utilities: concat / speed / convert / similar / midi_quantize ──

    @mcp.tool()
    async def concat(
        files: list[dict[str, Any]],
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Concatenate N audio files in order.
        files: list of {file_path or file_url}. Requires at least 2.
        Writes audio to `output_path` xor `output_url`; response `{path,size,...}` or
        `{url,size,...}`."""
        from .audio import concat_audio as _concat  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415
        if len(files) < 2:
            raise ValueError("concat requires at least 2 files")
        concat_inputs: list[tuple[bytes, str]] = []
        for i, spec in enumerate(files):
            fp = spec.get("file_path") or None
            fu = spec.get("file_url") or None
            try:
                raw, name = await _load_input(fp, fu)
            except ValueError as exc:
                raise ValueError(f"file {i}: {exc}") from exc
            concat_inputs.append((raw, name))
        try:
            audio_bytes = await _asyncio.to_thread(_concat, concat_inputs, output_format)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(audio_bytes, output_format, output_url, output_path)

    @mcp.tool()
    async def speed(
        file_path: str | None = None,
        file_url: str | None = None,
        speed: float = 1.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Change playback speed without pitch shift via ffmpeg atempo.
        speed=0.5 halves speed; speed=2.0 doubles. Range: 0.1–10.0.
        Writes audio to `output_path` xor `output_url`; response `{path,size,...}` or
        `{url,size,...}`."""
        from .audio import speed_audio as _speed  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415
        if not (0.1 <= speed <= 10.0):
            raise ValueError(f"speed must be in [0.1, 10.0], got {speed}")

        async def _work(raw: bytes, filename: str) -> bytes:
            return await _asyncio.to_thread(_speed, raw, filename, speed, output_format)
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    @mcp.tool()
    async def convert(
        file_path: str | None = None,
        file_url: str | None = None,
        output_format: str = "wav",
        sample_rate: int | None = None,
        channels: int | None = None,
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Re-encode audio to a different format, sample rate, or channel count.
        output_format: wav/mp3/flac/opus/aac/pcm. sample_rate: e.g. 16000, 44100, 48000.
        channels: 1 (mono) or 2 (stereo). Writes audio to `output_path` xor `output_url`; response
        `{path,size,...}` or `{url,size,...}`."""
        from .audio import convert_audio as _convert  # noqa: PLC0415
        import asyncio as _asyncio  # noqa: PLC0415

        async def _work(raw: bytes, filename: str) -> bytes:
            return await _asyncio.to_thread(
                _convert, raw, filename, output_format, sample_rate, channels
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    @mcp.tool()
    async def similar(
        file_path: str | None = None,
        file_url: str | None = None,
        reference_file_path: str | None = None,
        reference_file_url: str | None = None,
    ) -> dict[str, Any]:
        """Cosine similarity between two audio files via CLAP embeddings.
        Returns {similarity: float [-1,1], dim: 512}. Requires clap-embed model cache."""
        from .engines import is_embed_engine  # noqa: PLC0415
        raw_a, name_a = await _load_input(file_path, file_url)
        raw_b, name_b = await _load_input(
            reference_file_path, reference_file_url, field_prefix="reference_file"
        )
        eng = engines.get("clap-embed")
        if eng is None or not is_embed_engine(eng):
            raise ValueError("clap-embed engine not configured")
        try:
            return await eng.similar(raw_a, name_a, raw_b, name_b)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    @mcp.tool()
    async def midi_quantize(
        file_path: str | None = None,
        file_url: str | None = None,
        grid_beats: float = 0.25,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Snap MIDI note timings to the nearest rhythmic grid.
        grid_beats: 0.25=16th note, 0.5=8th, 1.0=quarter. Writes MIDI to `output_path` xor
        `output_url`; response `{path,size,...}` or `{url,size,...}`."""
        if grid_beats <= 0:
            raise ValueError(f"grid_beats must be > 0, got {grid_beats}")
        raw, _name = await _load_input(file_path, file_url)
        eng = engines.get("midi-compose")
        if eng is None or not hasattr(eng, "transform"):
            raise ValueError("midi-compose engine not configured")
        try:
            out = await eng.transform(raw, quantize_grid_beats=grid_beats)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_url:
            try:
                await fetch.upload_bytes(output_url, out, "audio/midi")
            except fetch.FetchError as exc:
                raise ValueError(str(exc)) from exc
            return {"url": output_url, "size": len(out), "grid_beats": grid_beats}
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── HPSS + noise reduction ──────────────────────────────────────────────

    @mcp.tool()
    async def hpss(
        file_path: str | None = None,
        file_url: str | None = None,
        margin: float = 1.0,
        kernel_size: int = 31,
        output_format: str = "wav",
    ) -> dict[str, Any]:
        """Harmonic/percussive source separation via librosa HPSS median filter.

        Provide exactly one of `file_path` or `file_url`. Returns
        ``{stems: {harmonic: <path|url>, percussive: <path|url>}, output_format}``; pass
        ``output_paths={'harmonic':..., 'percussive':...}`` xor ``output_urls={...}``.
        ``margin`` ≥1.0 controls separation aggressiveness; ``kernel_size``
        sets the median filter width (odd int, default 31).
        """
        from .engines import is_hpss_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get("hpss")
        if eng is None or not is_hpss_engine(eng):
            raise ValueError("hpss engine not configured")
        try:
            await eng.hpss(
                raw,
                name,
                margin=margin,
                kernel_size=kernel_size,
                output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    @mcp.tool()
    async def noise_reduce(
        file_path: str | None = None,
        file_url: str | None = None,
        engine: str = "noise-reduce",
        stationary: bool = False,
        prop_decrease: float = 1.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Noise reduction — DSP or ML depending on engine.

        engine=noise-reduce (default): DSP via noisereduce, no GPU.
          stationary=True targets constant noise (hum/hiss); False = adaptive.
          prop_decrease [0,1] scales reduction strength.
        engine=uvr-denoise: ML via UVR MelBand Roformer (SDR 28), higher quality.
          stationary and prop_decrease are ignored for ML engine.
        """
        from .engines import is_noise_reduce_engine, is_uvr_restore_engine  # noqa: PLC0415

        raw, name = await _load_input(file_path, file_url)
        eng = engines.get(engine)
        if eng is None:
            raise ValueError(f"unknown engine {engine!r}")
        try:
            if is_noise_reduce_engine(eng):
                audio_bytes = await eng.reduce(
                    raw, name,
                    stationary=stationary,
                    prop_decrease=prop_decrease,
                    output_format=output_format,
                )
            elif is_uvr_restore_engine(eng):
                audio_bytes = await eng.restore(raw, name, output_format=output_format)
            else:
                raise ValueError(f"engine {engine!r} does not support noise reduction")
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(audio_bytes, output_format, output_url, output_path)

    # ── file staging tools ──────────────────────────────────────────────────

    @mcp.tool()
    async def list_files() -> dict[str, Any]:
        """List files in the staging area."""
        return {"files": files_mod.list_files(config.FILES_DIR)}

    @mcp.tool()
    async def put_file(path: str, content_base64: str) -> dict[str, Any]:
        """Upload a file (base64-encoded) to the staging area."""
        try:
            data = base64.b64decode(content_base64, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise ValueError(f"content_base64 is not valid base64: {exc}") from exc
        if len(data) > config.MAX_UPLOAD_BYTES:
            raise ValueError(
                f"upload too large ({len(data)} bytes > " f"{config.MAX_UPLOAD_BYTES})"
            )
        try:
            rel = files_mod.sanitize_path(path)
            dest = files_mod.resolve_under(config.FILES_DIR, rel)
        except files_mod.FilePathError as exc:
            raise ValueError(str(exc)) from exc
        files_mod.write_atomic(dest, data)
        return {"path": str(rel), "size": len(data)}

    @mcp.tool()
    async def get_file(path: str) -> dict[str, Any]:
        """Read a staged file (base64-encoded back)."""
        data, rel = _load_staged(path)
        if len(data) > config.MAX_UPLOAD_BYTES:
            raise ValueError(
                f"file too large to return over MCP "
                f"({len(data)} bytes > {config.MAX_UPLOAD_BYTES})"
            )
        return {
            "path": rel,
            "size": len(data),
        }  # v1.0.0: content_base64 dropped — fetch via REST GET /v1/files/{path}

    @mcp.tool()
    async def delete_file(path: str) -> dict[str, Any]:
        """Delete a staged file."""
        try:
            rel = files_mod.sanitize_path(path)
            target = files_mod.resolve_under(config.FILES_DIR, rel)
        except files_mod.FilePathError as exc:
            raise ValueError(str(exc)) from exc
        if target.is_symlink() or not target.is_file():
            raise ValueError(f"file not found: {rel}")
        target.unlink()
        files_mod.prune_empty_parents(target, config.FILES_DIR)
        return {"deleted": str(rel)}

    # ── metadata — read / write audio tags ─────────────────────────────────

    @mcp.tool()
    async def audio_metadata(
        file_path: str | None = None,
        file_url: str | None = None,
        tags: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Read or write audio file tags (ID3 for MP3, Vorbis for FLAC/OGG).
        Without tags: returns title, artist, album, year, bpm, key, etc.
        With tags: writes provided fields and returns updated tag set."""
        from .engines import is_metadata_engine  # noqa: PLC0415
        eng = next((e for e in engines.values() if is_metadata_engine(e)), None)
        if eng is None:
            raise ValueError("metadata engine not configured")
        raw, filename = await _load_input(file_path, file_url)
        try:
            if tags is not None:
                updated_bytes = await eng.write_tags(raw, filename, tags)
                return await eng.read_tags(updated_bytes, filename)
            return await eng.read_tags(raw, filename)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── clip_detect — detect digital clipping ──────────────────────────────

    @mcp.tool()
    async def detect_clipping(
        file_path: str | None = None,
        file_url: str | None = None,
    ) -> dict[str, Any]:
        """Detect digital clipping in an audio file.
        Returns: clipped, clip_count, clip_ratio, peak_db, duration_sec,
        sample_rate, channels."""
        raw, filename = await _load_input(file_path, file_url)
        try:
            return await asyncio.to_thread(clip_detect, raw, filename)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── glitches_voice — find voice glitches (alpha) ───────────────────────

    @mcp.tool()
    async def glitches_voice(
        file_path: str | None = None,
        file_url: str | None = None,
        types: list[str] | None = None,
        pitch_jump: dict[str, Any] | None = None,
        rough_pitch: dict[str, Any] | None = None,
        pitch_step: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Alpha: tuned and tested on one text-to-speech voice, and it misses
        glitches, so an empty list does not prove a recording is clean. Finds
        glitches in a speaking voice. types: glitch types to look for,
        'pitch_jump' (a short upward jump inside a vowel; misses about one in
        five), 'rough_pitch' (a raised vowel that turns rough; built from
        one real example, misses most) and 'pitch_step' (a vowel whose pitch
        steps up and stays up; built from one real example, misses most small
        steps); omit for every type. pitch_jump:
        optional thresholds (min_jump_semitones, max_level_dip_db,
        max_vowel_change_db, max_duration_sec, max_gap_sec,
        run_split_semitones, min_run_sec, pitch_floor_hz, pitch_ceiling_hz,
        context_periods, max_context_sec, vowel_lifter, min_input_sec).
        rough_pitch: optional thresholds (min_duration_sec,
        min_raise_semitones, max_raise_semitones, max_repeat_strength,
        min_repeat_strength, max_level_drop_db, max_gap_sec). pitch_step:
        optional thresholds (min_jump_semitones, min_duration_sec,
        max_level_dip_db, max_vowel_change_db, max_level_drop_db,
        max_gap_sec, pitch_floor_hz, pitch_ceiling_hz, min_input_sec).
        Omitted fields keep their defaults. Returns duration_sec, checked,
        settings (what each type ran with) and glitches sorted by start, each
        with type, start_sec, end_sec and semitones, plus vowel_change_db for
        pitch_jump and pitch_step or repeat_strength for rough_pitch. A
        pitch_step that starts inside a listed pitch_jump or rough_pitch is
        left out, so one glitch is listed once."""
        try:
            jump_values = AudioVoiceGlitchPitchJumpSettings(**(pitch_jump or {}))
        except ValidationError as exc:
            raise ValueError(f"invalid pitch_jump settings: {exc}") from exc
        try:
            rough_values = AudioVoiceGlitchRoughPitchSettings(**(rough_pitch or {}))
        except ValidationError as exc:
            raise ValueError(f"invalid rough_pitch settings: {exc}") from exc
        try:
            step_values = AudioVoiceGlitchPitchStepSettings(**(pitch_step or {}))
        except ValidationError as exc:
            raise ValueError(f"invalid pitch_step settings: {exc}") from exc
        raw, filename = await _load_input(file_path, file_url)
        try:
            settings = {
                GLITCH_TYPE_PITCH_JUMP: pitch_jump_settings(jump_values.model_dump()),
                GLITCH_TYPE_ROUGH_PITCH: rough_pitch_settings(rough_values.model_dump()),
                GLITCH_TYPE_PITCH_STEP: pitch_step_settings(step_values.model_dump()),
            }
            return await asyncio.to_thread(find_voice_glitches, raw, filename, types, settings)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── mid_side — M/S encode or decode ────────────────────────────────────

    @mcp.tool()
    async def mid_side(
        file_path: str | None = None,
        file_url: str | None = None,
        mode: str = "encode",
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Encode stereo audio to Mid/Side or decode M/S back to L/R.
        mode: 'encode' (L+R→Mid, L-R→Side) or 'decode' (Mid+Side→L/R).
        Returns audio base64 or uploads to output_url."""
        if mode not in ("encode", "decode"):
            raise ValueError("mode must be 'encode' or 'decode'")
        raw, filename = await _load_input(file_path, file_url)
        try:
            fn = mid_side_encode if mode == "encode" else mid_side_decode
            result = await asyncio.to_thread(fn, raw, filename, output_format)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(result, output_format, output_url, output_path)

    # ── beat_slice — slice audio at beat positions ──────────────────────────

    @mcp.tool()
    async def slice_at_beats(
        file_path: str | None = None,
        file_url: str | None = None,
        output_format: str = "wav",
    ) -> dict[str, Any]:
        """Slice audio at beat positions detected by librosa-analyze.
        Returns a base64-encoded ZIP of numbered beat slice WAV/MP3 files."""
        from .engines import is_beats_engine  # noqa: PLC0415
        librosa_eng = engines.get("librosa-analyze")
        if librosa_eng is None or not is_beats_engine(librosa_eng):
            raise ValueError("librosa-analyze engine not configured")
        raw, filename = await _load_input(file_path, file_url)
        try:
            beats_result = await librosa_eng.beats(raw, filename)
            beat_times = beats_result.get("beats", [])
            if not beat_times:
                raise ValueError("no beats detected in audio")
            await asyncio.to_thread(beat_slice, raw, filename, beat_times, output_format)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── conv_reverb — convolution reverb ──────────────────────────────────

    @mcp.tool()
    async def convolution_reverb(
        file_path: str | None = None,
        file_url: str | None = None,
        ir_file_path: str | None = None,
        ir_file_url: str | None = None,
        wet_mix: float = 0.3,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Apply convolution reverb to audio using an impulse response (IR) file.
        wet_mix: 0.0 = dry only, 1.0 = wet only. Range [0.0, 1.0].
        Provide the IR via ir_file_path (staged) or ir_file_url (remote)."""
        if not (0.0 <= wet_mix <= 1.0):
            raise ValueError(f"wet_mix must be in [0.0, 1.0], got {wet_mix}")
        raw, filename = await _load_input(file_path, file_url)
        ir_raw, ir_filename = await _load_input(ir_file_path, ir_file_url, field_prefix="ir_file")
        try:
            result = await asyncio.to_thread(
                conv_reverb, raw, filename, ir_raw, ir_filename,
                wet_mix=wet_mix, output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return await _emit_audio(result, output_format, output_url, output_path)

    # ── transient — transient shaper ──────────────────────────────────────

    @mcp.tool()
    async def transient_shaper(
        file_path: str | None = None,
        file_url: str | None = None,
        attack_gain_db: float = 0.0,
        sustain_gain_db: float = 0.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Shape transients via dual-compressor attack/sustain blending.
        attack_gain_db > 0 makes drums punchier; sustain_gain_db < 0 cuts room tail.
        Returns processed audio base64 or uploads to output_url."""
        async def _work(raw: bytes, filename: str) -> bytes:
            return await asyncio.to_thread(
                transient_shape, raw, filename,
                attack_gain_db=attack_gain_db,
                sustain_gain_db=sustain_gain_db,
                output_format=output_format,
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    # ── multiband_compress — N-band compressor ────────────────────────────

    @mcp.tool()
    async def multiband_compress(
        file_path: str | None = None,
        file_url: str | None = None,
        crossovers_hz: list[float] = [],
        bands: list[dict[str, Any]] = [],
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Multiband compression. ``crossovers_hz`` is an ascending list of
        crossover frequencies in Hz (length N). ``bands`` is a list of N+1
        compressor specs, each with ``threshold_db``, ``ratio``, and optional
        ``attack_ms``, ``release_ms``, ``makeup_db``. Splits signal into N+1
        bands with zero-phase LR4-equivalent filters, compresses each
        independently, sums the result."""
        async def _work(raw: bytes, filename: str) -> bytes:
            return await asyncio.to_thread(
                _multiband_compress_fn, raw, filename,
                crossovers_hz=crossovers_hz, bands=bands,
                output_format=output_format,
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    # ── dj_prep — BPM + key + LUFS + Camelot ─────────────────────────────

    @mcp.tool()
    async def dj_prep(
        file_path: str | None = None,
        file_url: str | None = None,
    ) -> dict[str, Any]:
        """Analyse a track for DJ use: BPM, musical key, Camelot wheel position,
        and integrated LUFS loudness. Requires librosa-analyze + chord-detect."""
        from .engines import (  # noqa: PLC0415
            is_beats_engine,
            is_chord_detect_engine,
            is_loudness_engine,
        )
        _camelot: dict[str, str] = {
            "C major": "8B", "A minor": "8A", "G major": "9B", "E minor": "9A",
            "D major": "10B", "B minor": "10A", "A major": "11B", "F# minor": "11A",
            "E major": "12B", "C# minor": "12A", "B major": "1B", "G# minor": "1A",
            "F# major": "2B", "D# minor": "2A", "C# major": "3B", "A# minor": "3A",
            "G# major": "4B", "F minor": "4A", "D# major": "5B", "C minor": "5A",
            "A# major": "6B", "G minor": "6A", "F major": "7B", "D minor": "7A",
        }
        librosa_eng = engines.get("librosa-analyze")
        if librosa_eng is None or not is_beats_engine(librosa_eng):
            raise ValueError("librosa-analyze engine not configured")
        chord_eng = engines.get("chord-detect")
        if chord_eng is None or not is_chord_detect_engine(chord_eng):
            raise ValueError("chord-detect engine not configured")
        loudness_eng = next((e for e in engines.values() if is_loudness_engine(e)), None)
        raw, filename = await _load_input(file_path, file_url)
        try:
            beats_result = await librosa_eng.beats(raw, filename)
            chord_result = await chord_eng.detect_chords(raw, filename)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        bpm = beats_result.get("tempo_bpm")
        key = chord_result.get("key", "")
        lufs: float | None = None
        if loudness_eng is not None:
            try:
                lufs = await loudness_eng.measure_lufs(raw, filename)
            except AudioConversionError:
                pass
        return {
            "bpm": round(bpm, 2) if bpm else None,
            "key": key,
            "camelot": _camelot.get(key, ""),
            "integrated_lufs": round(lufs, 2) if lufs is not None else None,
        }

    # ── jobs — list / poll / cancel async jobs ────────────────────────────

    @mcp.tool()
    async def list_jobs(status: str | None = None) -> dict[str, Any]:
        """List async jobs submitted to the job queue.
        status: filter by 'pending', 'running', 'completed', 'failed', 'cancelled'."""
        from .jobs import JOB_QUEUE  # noqa: PLC0415
        jobs = await JOB_QUEUE.list_jobs(status=status)
        return {"jobs": jobs}

    @mcp.tool()
    async def get_job(job_id: str) -> dict[str, Any]:
        """Get the status and result of an async job by ID."""
        from .jobs import JOB_QUEUE  # noqa: PLC0415
        job = await JOB_QUEUE.get(job_id)
        if job is None:
            raise ValueError(f"job {job_id!r} not found")
        return job.to_dict()

    @mcp.tool()
    async def cancel_job(job_id: str) -> dict[str, Any]:
        """Cancel a running async job or remove a completed job from the queue."""
        from .jobs import JOB_QUEUE  # noqa: PLC0415
        job = await JOB_QUEUE.get(job_id)
        if job is None:
            raise ValueError(f"job {job_id!r} not found")
        cancelled = await JOB_QUEUE.cancel(job_id)
        return {"job_id": job_id, "cancelled": cancelled}

    # ── loudness_curve — RMS envelope over time ────────────────────────────

    @mcp.tool()
    async def loudness_curve(
        file_path: str | None = None,
        file_url: str | None = None,
        hop_length: int = 512,
    ) -> dict[str, Any]:
        """Compute the RMS loudness envelope of an audio file as a time series.
        Returns curve (list of {time_sec, rms_db}), duration, sample_rate, points."""
        from .audio import loudness_curve as _lc  # noqa: PLC0415
        raw, filename = await _load_input(file_path, file_url)
        try:
            return await asyncio.to_thread(_lc, raw, filename, hop_length=hop_length)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── pitch_correct — auto-tune to nearest semitone ──────────────────────

    @mcp.tool()
    async def pitch_correct(
        file_path: str | None = None,
        file_url: str | None = None,
        strength: float = 1.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Pitch-correct audio toward the nearest chromatic semitone.
        Uses pyin F0 detection. strength=1.0 is full correction, 0.0 is bypass.
        Returns corrected audio as base64 or uploads to output_url."""
        from .engines import is_pitch_correct_engine  # noqa: PLC0415
        eng = next((e for e in engines.values() if is_pitch_correct_engine(e)), None)
        if eng is None:
            raise ValueError("pitch-correct engine not configured")

        async def _work(raw: bytes, filename: str) -> bytes:
            return await eng.pitch_correct(
                raw, filename, strength=strength, output_format=output_format
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    # ── repair_audio — declip + dehum ─────────────────────────────────────

    @mcp.tool()
    async def repair_audio(
        file_path: str | None = None,
        file_url: str | None = None,
        declip: bool = True,
        dehum: bool = False,
        hum_freq: float = 50.0,
        output_format: str = "wav",
        output_path: str | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Repair audio artifacts: interpolate clipped samples and/or remove mains hum.
        declip: fix digital clipping (interpolates ±0.999 saturation).
        dehum: notch-filter 50 or 60 Hz hum + harmonics.
        hum_freq: 50 (EU) or 60 (US) Hz."""
        from .audio import repair_audio as _repair  # noqa: PLC0415

        async def _work(raw: bytes, filename: str) -> bytes:
            return await asyncio.to_thread(
                _repair, raw, filename,
                declip=declip, dehum=dehum, hum_freq=hum_freq,
                output_format=output_format,
            )
        return await _run_audio_tool(
            file_path, file_url, _work, output_format, output_url, output_path
        )

    # ── find_loop_point — best seamless loop boundary ─────────────────────

    @mcp.tool()
    async def find_loop_point(
        file_path: str | None = None,
        file_url: str | None = None,
        min_loop_bars: int = 4,
        num_candidates: int = 5,
    ) -> dict[str, Any]:
        """Find the best seamless loop point in audio using beat-grid MFCC similarity.
        Returns loop_start_sec, loop_end_sec, bars, score, tempo_bpm, and top candidates."""
        from .engines import is_loop_point_engine  # noqa: PLC0415
        eng = next((e for e in engines.values() if is_loop_point_engine(e)), None)
        if eng is None:
            raise ValueError("loop-point engine not configured")
        raw, filename = await _load_input(file_path, file_url)
        try:
            return await eng.loop_point(
                raw, filename, min_loop_bars=min_loop_bars, num_candidates=num_candidates
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc

    # ── drum_pattern — step-sequencer spec → GM drum MIDI ─────────────────

    @mcp.tool()
    async def drum_pattern(
        pattern: dict[str, list[int]],
        tempo_bpm: float = 120.0,
        steps: int = 16,
        bars: int = 1,
        swing: float = 0.0,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Generate a MIDI drum pattern from a step-sequencer spec.
        pattern: dict of instrument → step array (1=hit, 0=rest; or 1-127 for velocity).
        Instruments: kick, snare, hihat, hihat_open, ride, crash, clap, rim, cowbell, etc.
        Returns MIDI base64 or uploads to output_url."""
        from .engines import is_drum_pattern_engine  # noqa: PLC0415
        eng = next((e for e in engines.values() if is_drum_pattern_engine(e)), None)
        if eng is None:
            raise ValueError("drum-pattern engine not configured")
        spec = {
            "tempo_bpm": tempo_bpm,
            "steps": steps,
            "bars": bars,
            "swing": swing,
            "pattern": pattern,
        }
        try:
            midi_bytes = await eng.drum_pattern(spec)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_url:
            import httpx  # noqa: PLC0415
            async with httpx.AsyncClient(timeout=30) as client:
                await client.put(
                    output_url, content=midi_bytes, headers={"Content-Type": "audio/midi"}
                )
            return {"output_url": output_url, "size": len(midi_bytes)}
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── chords_to_midi — chord progression → MIDI ─────────────────────────

    @mcp.tool()
    async def chords_to_midi(
        file_path: str | None = None,
        file_url: str | None = None,
        tempo_bpm: float = 120.0,
        velocity: int = 80,
        octave: int = 4,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Detect chord progression in audio and export as a MIDI chord progression.
        Each chord segment becomes a held chord (root + 3rd + 5th).
        Returns MIDI base64 or uploads to output_url."""
        from .audio import chords_to_midi_bytes as _ctm  # noqa: PLC0415
        from .engines import is_chord_detect_engine  # noqa: PLC0415
        chord_eng = next((e for e in engines.values() if is_chord_detect_engine(e)), None)
        if chord_eng is None:
            raise ValueError("chord-detect engine not configured")
        raw, filename = await _load_input(file_path, file_url)
        try:
            chord_result = await chord_eng.detect_chords(raw, filename)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        chords = chord_result.get("chords", [])
        if not chords:
            raise ValueError("no chords detected in audio")
        try:
            midi_bytes = await asyncio.to_thread(
                _ctm, chords, tempo_bpm=tempo_bpm, velocity=velocity, octave=octave,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_url:
            import httpx  # noqa: PLC0415
            async with httpx.AsyncClient(timeout=30) as client:
                await client.put(
                    output_url, content=midi_bytes, headers={"Content-Type": "audio/midi"}
                )
            return {
                "output_url": output_url,
                "size": len(midi_bytes),
                "key": chord_result.get("key", ""),
            }
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── deess — sibilance suppressor ─────────────────────────────────────────

    @mcp.tool()
    async def deess(
        file_path: str | None = None,
        file_url: str | None = None,
        threshold_db: float = -20.0,
        frequency_hz: float = 6000.0,
        ratio: float = 4.0,
        output_format: str = "wav",
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Split-band de-esser: detect sibilance above frequency_hz and compress it.
        Returns audio base64 or uploads to output_url."""
        from .audio import deess as _deess  # noqa: PLC0415
        raw, filename = await _load_input(file_path, file_url)
        try:
            result = await asyncio.to_thread(
                _deess, raw, filename,
                threshold_db=threshold_db, frequency_hz=frequency_hz,
                ratio=ratio, output_format=output_format,
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_url:
            import httpx  # noqa: PLC0415
            async with httpx.AsyncClient(timeout=30) as client:
                await client.put(
                    output_url,
                    content=result,
                    headers={"Content-Type": content_type_for(output_format)},
                )
            return {"output_url": output_url, "size": len(result)}
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── stereo_field — stereo field analysis ─────────────────────────────────

    @mcp.tool()
    async def stereo_field(
        file_path: str | None = None,
        file_url: str | None = None,
    ) -> dict[str, Any]:
        """Analyse the stereo field: L/R correlation, width, balance, mono compatibility.
        Returns correlation (-1..1), width (0=mono, 1=normal), balance_db, phase_issues flag."""
        from .audio import stereo_field as _sf  # noqa: PLC0415
        raw, filename = await _load_input(file_path, file_url)
        try:
            result = await asyncio.to_thread(_sf, raw, filename)
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        return result

    # ── audio_thumbnail — extract most interesting segment ────────────────────

    @mcp.tool()
    async def audio_thumbnail(
        file_path: str | None = None,
        file_url: str | None = None,
        duration_sec: float = 30.0,
        output_format: str = "wav",
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Extract the most energetically interesting segment of duration_sec.
        Uses onset strength to locate the peak-activity region.
        Returns audio base64 with start_sec/end_sec metadata."""
        from .engines import is_thumbnail_engine  # noqa: PLC0415
        eng = next((e for e in engines.values() if is_thumbnail_engine(e)), None)
        if eng is None:
            raise ValueError("thumbnail engine not configured")
        raw, filename = await _load_input(file_path, file_url)
        try:
            audio_bytes, meta = await eng.thumbnail(
                raw, filename, duration_sec=duration_sec, output_format=output_format
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_url:
            import httpx  # noqa: PLC0415
            async with httpx.AsyncClient(timeout=30) as client:
                await client.put(
                    output_url,
                    content=audio_bytes,
                    headers={"Content-Type": content_type_for(output_format)},
                )
            return {"output_url": output_url, "size": len(audio_bytes), **meta}
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # ── midi_humanize — add timing jitter + velocity variation ────────────────

    @mcp.tool()
    async def midi_humanize(
        file_path: str | None = None,
        file_url: str | None = None,
        timing_ms: float = 10.0,
        velocity_pct: float = 10.0,
        seed: int | None = None,
        output_url: str | None = None,
    ) -> dict[str, Any]:
        """Add random timing jitter and velocity variation to MIDI notes.
        timing_ms: max ±offset per note in ms. velocity_pct: max ±velocity change as % of 127.
        seed: optional RNG seed for reproducibility. Returns MIDI base64."""
        from .engines import is_humanize_engine  # noqa: PLC0415
        eng = next((e for e in engines.values() if is_humanize_engine(e)), None)
        if eng is None:
            raise ValueError("humanize engine not configured")
        raw, _filename = await _load_input(file_path, file_url)
        if not raw.startswith(b"MThd"):
            raise ValueError("input is not a MIDI file")
        try:
            result = await eng.humanize(
                raw, timing_ms=timing_ms, velocity_pct=velocity_pct, seed=seed
            )
        except AudioConversionError as exc:
            raise ValueError(str(exc)) from exc
        if output_url:
            import httpx  # noqa: PLC0415
            async with httpx.AsyncClient(timeout=30) as client:
                await client.put(
                    output_url, content=result, headers={"Content-Type": "audio/midi"}
                )
            return {"output_url": output_url, "size": len(result)}
        raise ValueError(
            "binary-output MCP tool requires output_path or output_url; "
            "the raw-base64 response mode was removed in v1.0.0"
        )

    # Log the live tool count via the public list_tools() API — avoids a
    # hardcoded number that drifts every time a tool is added/removed.
    try:
        _tool_count = len(asyncio.get_event_loop().run_until_complete(mcp.list_tools()))
    except (RuntimeError, AttributeError):
        # No running loop in some import contexts — fall back to async-counter
        # built into the manager.
        try:
            _tool_count = len(asyncio.run(mcp.list_tools()))
        except (RuntimeError, AttributeError):
            _tool_count = -1
    _log.info("mcp server initialised: %d tools", _tool_count)
    return mcp
