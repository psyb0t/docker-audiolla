"""MIDI-to-audio renderer: fluidsynth for SF2 fonts, sfizz for SFZ libraries.

fluidsynth is a GPL v3 binary on an LGPL v2.1 library; sfizz_render is
BSD-2-Clause. Neither needs model weights, so ``get_model()`` is a no-op and
the engine is CPU-only.

Which font plays what:

- ``soundfont_path``: a staged ``.sf2``, ``.sf3`` or ``.sfz`` file plays
  every channel.
- ``soundfont``: a name from the SoundFont registry (``soundfonts.json``)
  plays every channel.
- neither: the server default (``AUDIOLLA_DEFAULT_SOUNDFONT``, else
  ``AUDIOLLA_SOUNDFONT``, else the registry's ``default``).
- ``channel_soundfonts`` assigns registry names to single channels on top.

When one SF2 font plays everything, the MIDI file goes to fluidsynth as it
is, in one run:

    fluidsynth -ni -F <out.wav> -r <samplerate> -g <gain> -T wav <font.sf2> <in.mid>

Otherwise ``midi_channels.split`` writes one MIDI file per player run (one
per SF2 font, one per SFZ instrument and channel), the runs go in parallel
and their outputs are summed in floating point. An SFZ instrument that lacks
a program, or a library with no drum kit, falls back to the server default.
``gain`` scales fluidsynth as its ``-g`` option does and scales sfizz output
by ``gain / 0.5``, so the default 0.5 leaves both at their natural level.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import config
from .. import files as files_mod
from .. import soundfonts
from ..audio import AudioConversionError, encode_audio
from ..midi_channels import FLUIDSYNTH, MidiSplitError, Part, split
from .base import EngineBase

_TIMEOUT_SECONDS = 300
_SFIZZ_POLYPHONY = 256
_SAMPLERATES = (22050, 44100, 48000, 88200, 96000)


class MidiRenderError(AudioConversionError):
    """A player was missing, a SoundFont was unusable, or a render failed."""


class MidiRenderEngine(EngineBase):
    """Renders MIDI with fluidsynth and sfizz."""

    def __init__(self, slug: str, entry: dict) -> None:
        super().__init__(slug, entry)

    async def render(
        self,
        raw: bytes,
        filename: str,
        *,
        soundfont_path: str | None = None,
        soundfont: str | None = None,
        channel_soundfonts: dict[int, str] | None = None,
        output_format: str = "wav",
        gain: float = 0.5,
        samplerate: int = 44100,
    ) -> bytes:
        self._log.info(
            "render start: filename=%s input_bytes=%d soundfont=%s soundfont_path=%s "
            "channel_soundfonts=%s output_format=%s gain=%.2f samplerate=%d",
            filename, len(raw), soundfont, soundfont_path, channel_soundfonts,
            output_format, gain, samplerate,
        )
        t0 = time.perf_counter()
        async with self._lock:
            result = await asyncio.to_thread(
                self._render_sync,
                raw, filename, soundfont_path, soundfont, channel_soundfonts or {},
                output_format, gain, samplerate,
            )
            self._touch()
            self._log.info(
                "render done: filename=%s duration_ms=%.1f output_bytes=%d",
                filename, (time.perf_counter() - t0) * 1000.0, len(result),
            )
            return result

    def _staged_font(self, override: str) -> soundfonts.SoundFont:
        """A staged font file, with the same path checks as file_path."""
        try:
            rel = files_mod.sanitize_path(override)
            src = files_mod.resolve_under(config.FILES_DIR, rel)
        except files_mod.FilePathError as exc:
            self._log.warning("render: bad soundfont_path %r: %s", override, exc)
            raise MidiRenderError(f"soundfont_path {override!r}: {exc}") from exc
        if src.is_symlink() or not src.is_file():
            self._log.warning("render: soundfont not found in staging: %s", rel)
            raise MidiRenderError(f"soundfont_path not found in staging: {rel}")
        if src.suffix.lower() == ".sfz":
            soundfonts.check_staged_sfz(src, config.FILES_DIR)
        return soundfonts.from_file(f"staged:{rel}", src)

    def resolve_font(
        self, soundfont_path: str | None, soundfont: str | None
    ) -> soundfonts.SoundFont:
        """The font that plays every channel not assigned another one."""
        if soundfont_path and soundfont:
            raise MidiRenderError("give soundfont or soundfont_path, not both")
        if soundfont_path:
            return self._staged_font(soundfont_path)
        if soundfont:
            return soundfonts.get(soundfont)
        font = soundfonts.default_font()
        if font is None:
            self._log.warning("render: no default SoundFont configured")
            raise MidiRenderError(
                "no default SoundFont configured; set AUDIOLLA_DEFAULT_SOUNDFONT "
                "or pass soundfont or soundfont_path on the request"
            )
        if font.name == soundfonts.LEGACY_NAME and not os.path.isfile(config.SOUNDFONT_PATH):
            self._log.warning("render: AUDIOLLA_SOUNDFONT=%r not a file", config.SOUNDFONT_PATH)
            raise MidiRenderError(f"AUDIOLLA_SOUNDFONT={config.SOUNDFONT_PATH!r} is not a file")
        soundfonts.require_installed(font)
        return font

    def _render_sync(
        self,
        raw: bytes,
        filename: str,
        soundfont_path: str | None,
        soundfont: str | None,
        channel_soundfonts: dict[int, str],
        output_format: str,
        gain: float,
        samplerate: int,
    ) -> bytes:
        if not raw:
            self._log.warning("render: MIDI input empty")
            raise MidiRenderError("MIDI input is empty")
        if not raw.startswith(b"MThd"):
            # Fail before starting a player, so a misuploaded WAV gets a clear error.
            self._log.warning("render: input missing MThd header")
            raise MidiRenderError(
                "input does not look like a Standard MIDI File (missing 'MThd')"
            )

        base = self.resolve_font(soundfont_path, soundfont)
        channel_fonts = {}
        for channel, name in channel_soundfonts.items():
            if not 0 <= channel <= 15:
                raise MidiRenderError(f"channel_soundfonts: channel {channel} is not 0-15")
            channel_fonts[channel] = soundfonts.get(name)

        if not (0.0 <= gain <= 5.0):
            self._log.warning("render: gain out of range: %.2f", gain)
            raise MidiRenderError(f"gain must be in [0.0, 5.0], got {gain}")
        if samplerate not in _SAMPLERATES:
            self._log.warning("render: samplerate %d unsupported", samplerate)
            raise MidiRenderError(
                f"samplerate {samplerate} unsupported (use 22050/44100/48000/88200/96000)"
            )

        if base.type == "sf2" and not channel_fonts:
            parts = [Part(FLUIDSYNTH, base.sf2_file(), (), raw)]
        else:
            fallback = soundfonts.default_font()
            if fallback is not None and not fallback.installed():
                fallback = None
            try:
                parts = split(raw, base, channel_fonts, fallback)
            except MidiSplitError as exc:
                raise MidiRenderError(str(exc)) from exc
        self._log.info(
            "render plan: %s",
            [(p.player, p.font.name, list(p.channels)) for p in parts],
        )

        with tempfile.TemporaryDirectory(prefix="audiolla-midi-") as tmp:
            workers = max(1, min(len(parts), os.cpu_count() or 1, 8))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                wavs = list(pool.map(
                    lambda ip: self._play(ip[1], Path(tmp), ip[0], gain, samplerate),
                    enumerate(parts),
                ))
            if len(wavs) == 1 and parts[0].player == FLUIDSYNTH:
                out_wav = wavs[0]
            else:
                out_wav = Path(tmp) / "mix.wav"
                self._mix(wavs, parts, gain, out_wav)
            audio_bytes, _ct = encode_audio(str(out_wav), output_format)
            return audio_bytes

    def _play(self, part: Part, tmp: Path, index: int, gain: float, samplerate: int) -> Path:
        """Render one part to a WAV file with its player."""
        mid = tmp / f"part{index}.mid"
        wav = tmp / f"part{index}.wav"
        mid.write_bytes(part.midi)
        if part.player == FLUIDSYNTH:
            name = "fluidsynth"
            cmd = [
                "fluidsynth", "-ni", "-F", str(wav), "-r", str(samplerate),
                "-g", str(gain), "-T", "wav", str(part.font), str(mid),
            ]
        else:
            name = "sfizz_render"
            cmd = [
                "sfizz_render", "--sfz", str(part.font), "--midi", str(mid),
                "--wav", str(wav), "--samplerate", str(samplerate),
                "--polyphony", str(_SFIZZ_POLYPHONY),
            ]
        try:
            proc = subprocess.run(
                cmd, check=False, capture_output=True, text=True, timeout=_TIMEOUT_SECONDS,
            )
        except FileNotFoundError as exc:
            self._log.exception("%s binary missing", name)
            raise MidiRenderError(
                f"{name} binary not found on PATH; is the prod image being used? "
                "(Dev image doesn't ship it.)"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            self._log.warning("%s render exceeded %ds timeout", name, _TIMEOUT_SECONDS)
            raise MidiRenderError(
                f"{name} render exceeded {_TIMEOUT_SECONDS}s timeout"
            ) from exc
        if proc.returncode != 0:
            lines = [
                ln for ln in ((proc.stderr or "") + (proc.stdout or "")).strip().splitlines()
                if "scheduling parameters" not in ln
            ]
            last = lines[-1] if lines else "<no stderr>"
            self._log.warning("%s exit=%d stderr=%s", name, proc.returncode, last)
            raise MidiRenderError(f"{name} exit={proc.returncode}: {last}")
        if not wav.is_file() or wav.stat().st_size == 0:
            self._log.warning("%s produced no output WAV", name)
            raise MidiRenderError(f"{name} produced no output WAV (silent MIDI?)")
        return wav

    def _mix(self, wavs: list[Path], parts: list[Part], gain: float, out: Path) -> None:
        """Sum the part renders into one float WAV at `out`."""
        import numpy as np
        import soundfile as sf

        tracks = []
        rate = 0
        for wav, part in zip(wavs, parts):
            data, rate = sf.read(str(wav), dtype="float32", always_2d=True)
            if data.shape[1] == 1:
                data = np.repeat(data, 2, axis=1)
            if part.player != FLUIDSYNTH:
                data = data * (gain / 0.5)
            tracks.append(data[:, :2])
        length = max(t.shape[0] for t in tracks)
        mix = np.zeros((length, 2), dtype=np.float32)
        for track in tracks:
            mix[: track.shape[0]] += track
        peak = float(np.abs(mix).max()) if length else 0.0
        if peak > 0.999:
            self._log.warning("render: mix peaked at %.3f; scaled down to 0.999", peak)
            mix *= 0.999 / peak
        sf.write(str(out), mix, rate, subtype="FLOAT")
