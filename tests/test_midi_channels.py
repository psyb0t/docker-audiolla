"""Unit tests for splitting a MIDI file by the player each note needs."""

from __future__ import annotations

import io
from pathlib import Path

import mido
import pytest

from audiolla.midi_channels import FLUIDSYNTH, SFIZZ, MidiSplitError, split
from audiolla.soundfonts import SoundFont

_LIB = Path("/lib")
GM = SoundFont(name="gm", type="sf2", path="/fonts/gm.sf2")
OTHER_GM = SoundFont(name="other", type="sf2", path="/fonts/other.sf2")
STRINGS = SoundFont(name="strings", type="sfz", path=str(_LIB),
                    programs={40: "violin.sfz", 42: "cello.sfz"})
KIT = SoundFont(name="kit", type="sfz", path=str(_LIB), drums="kit.sfz")


def _midi(*tracks: list[mido.Message]) -> bytes:
    mid = mido.MidiFile(ticks_per_beat=480)
    conductor = mido.MidiTrack([mido.MetaMessage("set_tempo", tempo=500000, time=0)])
    mid.tracks.append(conductor)
    for messages in tracks:
        mid.tracks.append(mido.MidiTrack(messages))
    buf = io.BytesIO()
    mid.save(file=buf)
    return buf.getvalue()


def _note(channel: int, note: int, start: int = 0, length: int = 480) -> list[mido.Message]:
    return [
        mido.Message("note_on", channel=channel, note=note, velocity=90, time=start),
        mido.Message("note_off", channel=channel, note=note, velocity=0, time=length),
    ]


def _events(raw: bytes) -> list[tuple[int, str, int, int]]:
    """(absolute tick, type, channel, note or program) of every channel event."""
    out = []
    for track in mido.MidiFile(file=io.BytesIO(raw)).tracks:
        tick = 0
        for msg in track:
            tick += msg.time
            if hasattr(msg, "channel"):
                value = getattr(msg, "note", getattr(msg, "program", getattr(msg, "value", 0)))
                out.append((tick, msg.type, msg.channel, value))
    return sorted(out)


def _song() -> bytes:
    piano = [mido.Message("program_change", channel=0, program=0), *_note(0, 60)]
    violin = [
        mido.Message("program_change", channel=1, program=40),
        mido.Message("control_change", channel=1, control=7, value=90),
        *_note(1, 67, start=240),
    ]
    drums = _note(9, 36) + _note(9, 38)
    return _midi(piano, violin, drums)


def test_one_sf2_font_plays_the_file_unchanged():
    raw = _song()
    parts = split(raw, GM, {}, None)
    assert len(parts) == 1
    assert parts[0].player == FLUIDSYNTH
    assert parts[0].font == Path("/fonts/gm.sf2")
    assert parts[0].midi == raw
    assert parts[0].channels == (0, 1, 9)


def test_an_sfz_channel_gets_its_own_part():
    parts = split(_song(), GM, {1: STRINGS}, None)
    by_player = {p.player: p for p in parts}
    assert set(by_player) == {FLUIDSYNTH, SFIZZ}

    gm, violin = by_player[FLUIDSYNTH], by_player[SFIZZ]
    assert gm.channels == (0, 9)
    assert violin.channels == (1,)
    assert violin.font == _LIB / "violin.sfz"

    assert all(e[2] != 1 for e in _events(gm.midi))
    assert _events(violin.midi) == [
        (0, "control_change", 1, 90),
        (240, "note_on", 1, 67),
        (720, "note_off", 1, 67),
    ]


def test_every_part_keeps_the_tempo_map():
    for part in split(_song(), GM, {1: STRINGS}, None):
        tempo = [m for t in mido.MidiFile(file=io.BytesIO(part.midi)).tracks
                 for m in t if m.type == "set_tempo"]
        assert [m.tempo for m in tempo] == [500000]


def test_fonts_on_two_sf2_files_split_by_font():
    parts = split(_song(), GM, {9: OTHER_GM}, None)
    assert [(p.player, p.font.name, p.channels) for p in parts] == [
        (FLUIDSYNTH, "gm.sf2", (0, 1)),
        (FLUIDSYNTH, "other.sf2", (9,)),
    ]


def test_missing_sfz_programs_and_drums_fall_back():
    parts = split(_song(), STRINGS, {}, GM)
    assert sorted((p.player, p.channels) for p in parts) == [
        (FLUIDSYNTH, (0, 9)),
        (SFIZZ, (1,)),
    ]


def test_no_fallback_names_what_is_missing():
    with pytest.raises(MidiSplitError, match="has no instrument for program 0 on channel 1"):
        split(_song(), STRINGS, {}, None)
    with pytest.raises(MidiSplitError, match="drum kit for channel 10"):
        split(_midi(_note(9, 36)), STRINGS, {}, None)


def test_the_drum_kit_plays_channel_nine():
    parts = split(_song(), GM, {9: KIT}, None)
    kit = next(p for p in parts if p.player == SFIZZ)
    assert kit.font == _LIB / "kit.sfz"
    assert [e[3] for e in _events(kit.midi) if e[1] == "note_on"] == [36, 38]


def test_a_program_change_moves_later_notes_to_another_instrument():
    track = [
        mido.Message("program_change", channel=0, program=40),
        mido.Message("note_on", channel=0, note=60, velocity=80, time=0),
        # Changed while the first note still sounds: its note-off stays with it.
        mido.Message("program_change", channel=0, program=42, time=240),
        mido.Message("note_off", channel=0, note=60, velocity=0, time=240),
        *_note(0, 48),
    ]
    parts = split(_midi(track), STRINGS, {}, None)
    notes = {p.font.name: [e[1:] for e in _events(p.midi)] for p in parts}
    assert notes == {
        "violin.sfz": [("note_on", 0, 60), ("note_off", 0, 60)],
        "cello.sfz": [("note_on", 0, 48), ("note_off", 0, 48)],
    }


def test_sfz_channels_never_share_a_part():
    two = [mido.Message("program_change", channel=2, program=40), *_note(2, 62)]
    one = [mido.Message("program_change", channel=1, program=40), *_note(1, 60)]
    parts = split(_midi(one, two), STRINGS, {}, None)
    assert sorted(p.channels for p in parts) == [(1,), (2,)]
    assert {p.font for p in parts} == {_LIB / "violin.sfz"}


def test_a_file_without_notes_is_refused():
    with pytest.raises(MidiSplitError, match="no notes"):
        split(_midi([mido.Message("program_change", channel=0, program=40)]), STRINGS, {}, None)


def test_a_broken_file_is_refused():
    with pytest.raises(MidiSplitError, match="cannot read"):
        split(b"MThd\x00\x00\x00\x06\x00\x01", STRINGS, {}, None)
