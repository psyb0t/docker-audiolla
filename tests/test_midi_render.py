"""Unit tests for MidiRenderEngine validation — the parts that don't
need a real fluidsynth subprocess. End-to-end fluidsynth invocation is
covered by the integration suite."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

import mido
import pytest

from audiolla import soundfonts
from audiolla.engines import midi_render
from audiolla.engines.midi_render import MidiRenderEngine, MidiRenderError
from audiolla.soundfonts import Registry, SoundFont, SoundFontError


def _engine() -> MidiRenderEngine:
    return MidiRenderEngine(slug="midi-render", entry={"executor": "midi_render"})


def _song() -> bytes:
    """Piano on channel 0, violin (program 40) on channel 1."""
    mid = mido.MidiFile(ticks_per_beat=480)
    for channel, program, note in ((0, 0, 60), (1, 40, 67)):
        mid.tracks.append(mido.MidiTrack([
            mido.Message("program_change", channel=channel, program=program),
            mido.Message("note_on", channel=channel, note=note, velocity=90),
            mido.Message("note_off", channel=channel, note=note, velocity=0, time=480),
        ]))
    buf = io.BytesIO()
    mid.save(file=buf)
    return buf.getvalue()


@pytest.fixture
def fonts(tmp_path, monkeypatch):
    """A registry with an installed SF2 font and an installed SFZ library."""
    sf2 = tmp_path / "gm.sf2"
    sf2.write_bytes(b"RIFF")
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "violin.sfz").write_text("<region> sample=v.wav")
    reg = Registry(soundfonts={
        "gm": SoundFont(name="gm", type="sf2", path=str(sf2)),
        "strings": SoundFont(name="strings", type="sfz", path=str(lib),
                             programs={40: "violin.sfz"}),
    }, default="gm")
    monkeypatch.setattr(soundfonts, "_REGISTRY", reg)
    monkeypatch.setattr(midi_render.config, "SOUNDFONT_PATH", "")
    monkeypatch.setattr(midi_render.config, "DEFAULT_SOUNDFONT", "")
    return {"sf2": sf2, "lib": lib}


@pytest.fixture
def players(monkeypatch):
    """Fake fluidsynth and sfizz_render: record each command, write its WAV."""
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        out = cmd[cmd.index("-F") + 1] if cmd[0] == "fluidsynth" else cmd[cmd.index("--wav") + 1]
        Path(out).write_bytes(b"RIFF" + cmd[0].encode())
        return subprocess.CompletedProcess(cmd, 0, "", "")

    mixed: list[list[Path]] = []

    def mix(self, wavs, parts, gain, out):
        mixed.append(list(wavs))
        out.write_bytes(b"RIFFmix")

    monkeypatch.setattr(midi_render.subprocess, "run", run)
    monkeypatch.setattr(MidiRenderEngine, "_mix", mix)
    monkeypatch.setattr(
        midi_render, "encode_audio", lambda path, fmt: (Path(path).read_bytes(), "audio/wav"),
    )
    return calls, mixed


@pytest.mark.asyncio
async def test_render_rejects_empty_midi():
    with pytest.raises(MidiRenderError, match="empty"):
        await _engine().render(b"", "x.mid")


@pytest.mark.asyncio
async def test_render_rejects_non_midi_header():
    """A misuploaded WAV should fail fast with a clear message — saves
    a fluidsynth round-trip + makes the error obvious."""
    with pytest.raises(MidiRenderError, match="Standard MIDI File"):
        await _engine().render(b"RIFF" + b"\x00" * 100, "x.wav")


@pytest.mark.asyncio
async def test_render_rejects_no_default_soundfont(monkeypatch):
    """With no registry default, no AUDIOLLA_SOUNDFONT and no override, the
    engine must refuse with a clear pointer to the config knob."""
    from audiolla.engines import midi_render
    monkeypatch.setattr(midi_render.config, "SOUNDFONT_PATH", "")
    monkeypatch.setattr(midi_render.config, "DEFAULT_SOUNDFONT", "")
    monkeypatch.setattr(soundfonts, "_REGISTRY", Registry(soundfonts={}))
    with pytest.raises(MidiRenderError, match="no default SoundFont"):
        # Build a minimal valid MIDI header to skip the earlier guard.
        await _engine().render(b"MThd" + b"\x00" * 100, "x.mid")


@pytest.mark.asyncio
async def test_render_rejects_missing_soundfont_file(monkeypatch):
    """If AUDIOLLA_SOUNDFONT points at a path that doesn't exist, refuse
    rather than handing fluidsynth a bogus path."""
    from audiolla.engines import midi_render
    monkeypatch.setattr(
        midi_render.config, "SOUNDFONT_PATH", "/nope/does-not-exist.sf2",
    )
    with pytest.raises(MidiRenderError, match="is not a file"):
        await _engine().render(b"MThd" + b"\x00" * 100, "x.mid")


@pytest.mark.asyncio
async def test_render_rejects_traversal_in_override(tmp_path, monkeypatch):
    from audiolla.engines import midi_render
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    monkeypatch.setattr(midi_render.config, "FILES_DIR", files_dir)
    monkeypatch.setattr(midi_render.config, "SOUNDFONT_PATH", "")
    with pytest.raises(MidiRenderError, match="soundfont_path"):
        await _engine().render(
            b"MThd" + b"\x00" * 100, "x.mid",
            soundfont_path="../etc/passwd",
        )


@pytest.mark.asyncio
async def test_render_rejects_override_not_found(tmp_path, monkeypatch):
    from audiolla.engines import midi_render
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    monkeypatch.setattr(midi_render.config, "FILES_DIR", files_dir)
    monkeypatch.setattr(midi_render.config, "SOUNDFONT_PATH", "")
    with pytest.raises(MidiRenderError, match="not found in staging"):
        await _engine().render(
            b"MThd" + b"\x00" * 100, "x.mid",
            soundfont_path="missing.sf2",
        )


@pytest.mark.asyncio
async def test_render_rejects_bad_gain(monkeypatch, tmp_path):
    from audiolla.engines import midi_render
    sf2 = tmp_path / "fake.sf2"
    sf2.write_bytes(b"RIFF" + b"\x00" * 16)
    monkeypatch.setattr(midi_render.config, "SOUNDFONT_PATH", str(sf2))
    with pytest.raises(MidiRenderError, match="gain"):
        await _engine().render(
            b"MThd" + b"\x00" * 100, "x.mid", gain=99.0,
        )


@pytest.mark.asyncio
async def test_render_rejects_unsupported_samplerate(monkeypatch, tmp_path):
    from audiolla.engines import midi_render
    sf2 = tmp_path / "fake.sf2"
    sf2.write_bytes(b"RIFF" + b"\x00" * 16)
    monkeypatch.setattr(midi_render.config, "SOUNDFONT_PATH", str(sf2))
    with pytest.raises(MidiRenderError, match="samplerate"):
        await _engine().render(
            b"MThd" + b"\x00" * 100, "x.mid", samplerate=12345,
        )


# ── named fonts, channel fonts and the two players ───────────────────────────


async def test_render_refuses_soundfont_with_soundfont_path(fonts):
    with pytest.raises(MidiRenderError, match="not both"):
        await _engine().render(_song(), "x.mid", soundfont="gm", soundfont_path="a.sf2")


async def test_render_refuses_an_unknown_soundfont(fonts):
    with pytest.raises(SoundFontError, match="unknown soundfont 'nope'"):
        await _engine().render(_song(), "x.mid", soundfont="nope")
    with pytest.raises(SoundFontError, match="unknown soundfont 'nope'"):
        await _engine().render(_song(), "x.mid", channel_soundfonts={1: "nope"})


async def test_render_refuses_a_channel_out_of_range(fonts):
    with pytest.raises(MidiRenderError, match="channel 16"):
        await _engine().render(_song(), "x.mid", channel_soundfonts={16: "gm"})


async def test_one_sf2_font_is_one_fluidsynth_run_on_the_raw_file(fonts, players):
    calls, mixed = players
    raw = _song()
    out = await _engine().render(raw, "x.mid", soundfont="gm", gain=0.7, samplerate=48000)

    assert out == b"RIFFfluidsynth"
    assert mixed == []
    [cmd] = calls
    assert cmd[:2] == ["fluidsynth", "-ni"]
    assert cmd[cmd.index("-r") + 1] == "48000"
    assert cmd[cmd.index("-g") + 1] == "0.7"
    assert cmd[-2] == str(fonts["sf2"])


async def test_the_default_font_plays_when_none_is_named(fonts, players):
    calls, _ = players
    await _engine().render(_song(), "x.mid")
    assert calls[0][-2] == str(fonts["sf2"])


async def test_an_sfz_channel_renders_with_sfizz_and_is_mixed(fonts, players):
    calls, mixed = players
    out = await _engine().render(_song(), "x.mid", channel_soundfonts={1: "strings"})

    assert out == b"RIFFmix"
    assert sorted(c[0] for c in calls) == ["fluidsynth", "sfizz_render"]
    sfizz = next(c for c in calls if c[0] == "sfizz_render")
    assert sfizz[sfizz.index("--sfz") + 1] == str(fonts["lib"] / "violin.sfz")
    assert sfizz[sfizz.index("--samplerate") + 1] == "44100"
    assert len(mixed[0]) == 2


async def test_an_sfz_font_without_a_program_falls_back_to_the_default(fonts, players):
    calls, mixed = players
    await _engine().render(_song(), "x.mid", soundfont="strings")
    assert sorted(c[0] for c in calls) == ["fluidsynth", "sfizz_render"]
    fluid = next(c for c in calls if c[0] == "fluidsynth")
    assert fluid[-2] == str(fonts["sf2"])


async def test_a_staged_sfz_plays_every_channel(fonts, players, tmp_path, monkeypatch):
    calls, _ = players
    files = tmp_path / "files"
    (files / "kit").mkdir(parents=True)
    (files / "kit" / "drums.sfz").write_text("<region> sample=kick.wav")
    monkeypatch.setattr(midi_render.config, "FILES_DIR", files)

    await _engine().render(_song(), "x.mid", soundfont_path="kit/drums.sfz")

    assert [c[0] for c in calls] == ["sfizz_render", "sfizz_render"]
    assert {c[c.index("--sfz") + 1] for c in calls} == {str(files / "kit" / "drums.sfz")}


async def test_a_staged_sfz_reading_outside_staging_is_refused(fonts, players, tmp_path,
                                                             monkeypatch):
    calls, _ = players
    files = tmp_path / "files"
    files.mkdir()
    (files / "evil.sfz").write_text("<region> sample=../../../etc/passwd")
    monkeypatch.setattr(midi_render.config, "FILES_DIR", files)

    with pytest.raises(SoundFontError, match="outside the staging area"):
        await _engine().render(_song(), "x.mid", soundfont_path="evil.sfz")
    assert calls == []


async def test_a_player_failure_reports_its_last_real_line(fonts, monkeypatch):
    def run(cmd, **kwargs):
        stderr = "[sfizz] Cannot set current thread scheduling parameters\n"
        return subprocess.CompletedProcess(cmd, 1, "There was an error loading the SFZ file.",
                                           stderr)

    monkeypatch.setattr(midi_render.subprocess, "run", run)
    violin = mido.MidiFile(file=io.BytesIO(_song()))
    violin.tracks = violin.tracks[1:]
    buf = io.BytesIO()
    violin.save(file=buf)
    with pytest.raises(MidiRenderError, match="sfizz_render exit=1: There was an error"):
        await _engine().render(buf.getvalue(), "x.mid", soundfont="strings")
