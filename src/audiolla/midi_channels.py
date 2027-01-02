"""Split a MIDI file by the player each note needs.

A render can mix SoundFont types: SF2 instruments play in fluidsynth, SFZ
instruments in sfizz, and sfizz plays one instrument per run. This module
decides, note by note, which font and instrument plays it (from the MIDI
channel, the program in force on that channel at that moment and the fonts
the request assigned) and writes one MIDI file per player run:

- one file per SF2 font, holding every channel that font plays;
- one file per SFZ instrument and channel, so controllers such as volume and
  sustain on one channel never reach another channel's instrument.

Every file keeps the original tracks, tempo map and other meta events, so
the rendered parts line up sample for sample when they are mixed.
"""

from __future__ import annotations

import io
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import mido

from .audio import AudioConversionError
from .soundfonts import DRUM_CHANNEL, SoundFont

FLUIDSYNTH = "fluidsynth"
SFIZZ = "sfizz"


class MidiSplitError(AudioConversionError):
    """The MIDI file could not be read, or a note has no instrument to play it."""


@dataclass(frozen=True)
class Part:
    """One player run: which program plays which file with which MIDI."""

    player: str
    font: Path
    channels: tuple[int, ...]
    midi: bytes


_Key = tuple[str, Path, int]  # player, font file, channel (-1 for fluidsynth)


def _read(raw: bytes) -> mido.MidiFile:
    try:
        return mido.MidiFile(file=io.BytesIO(raw), clip=True)
    except (OSError, EOFError, ValueError, KeyError, IndexError) as exc:
        raise MidiSplitError(f"cannot read the MIDI file: {exc}") from exc


def _font_key(font: SoundFont, channel: int, program: int) -> _Key | None:
    if font.type == "sf2":
        return (FLUIDSYNTH, font.sf2_file(), -1)
    sfz = font.instrument(channel, program)
    return (SFIZZ, sfz, channel) if sfz else None


def split(
    raw: bytes,
    base: SoundFont,
    channel_fonts: dict[int, SoundFont],
    fallback: SoundFont | None,
) -> list[Part]:
    """The player runs that together play `raw`.

    `base` plays every channel `channel_fonts` does not name. A note whose
    SFZ font has no instrument for its program (or no drum kit on channel 10)
    is played by `fallback`, normally the server's default font. When one SF2
    font plays everything, the single part carries `raw` unchanged.
    """
    mid = _read(raw)
    events: list[tuple[int, int, int, Any]] = []  # tick, track, index, message
    for t, track in enumerate(mid.tracks):
        tick = 0
        for i, msg in enumerate(track):
            tick += msg.time
            events.append((tick, t, i, msg))
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    programs: dict[int, int] = defaultdict(int)
    open_notes: dict[tuple[int, int], list[_Key]] = defaultdict(list)
    note_keys: dict[tuple[int, int], _Key] = {}
    channel_keys: dict[int, list[_Key]] = defaultdict(list)

    def target(channel: int, program: int) -> _Key:
        font = channel_fonts.get(channel, base)
        key = _font_key(font, channel, program)
        if key is None and fallback is not None and fallback != font:
            key = _font_key(fallback, channel, program)
        if key is None:
            what = (
                "drum kit for channel 10"
                if channel == DRUM_CHANNEL
                else f"instrument for program {program} on channel {channel + 1}"
            )
            raise MidiSplitError(f"soundfont {font.name!r} has no {what}")
        return key

    for _tick, t, i, msg in events:
        if msg.type == "program_change":
            programs[msg.channel] = msg.program
        elif msg.type == "note_on" and msg.velocity > 0:
            key = target(msg.channel, programs[msg.channel])
            open_notes[(msg.channel, msg.note)].append(key)
            note_keys[(t, i)] = key
        elif msg.type in ("note_off", "note_on"):
            stack = open_notes[(msg.channel, msg.note)]
            key = stack.pop(0) if stack else target(msg.channel, programs[msg.channel])
            note_keys[(t, i)] = key
        else:
            continue
        if note_keys.get((t, i)) and note_keys[(t, i)] not in channel_keys[msg.channel]:
            channel_keys[msg.channel].append(note_keys[(t, i)])

    keys = list(dict.fromkeys(k for ks in channel_keys.values() for k in ks))
    if not keys:
        raise MidiSplitError("the MIDI file has no notes")
    if len(keys) == 1 and keys[0][0] == FLUIDSYNTH:
        return [Part(FLUIDSYNTH, keys[0][1], tuple(sorted(channel_keys)), raw)]

    parts = []
    for key in keys:
        channels = tuple(sorted(c for c, ks in channel_keys.items() if key in ks))
        parts.append(Part(key[0], key[1], channels, _write(mid, key, note_keys, channel_keys)))
    return parts


def _write(
    mid: mido.MidiFile,
    key: _Key,
    note_keys: dict[tuple[int, int], _Key],
    channel_keys: dict[int, list[_Key]],
) -> bytes:
    """`mid` with only the events `key` plays: its notes, the other channel
    events of its channels, and every meta and system event."""
    out = mido.MidiFile(type=mid.type, ticks_per_beat=mid.ticks_per_beat)
    for t, track in enumerate(mid.tracks):
        kept = mido.MidiTrack()
        tick = last = 0
        for i, msg in enumerate(track):
            tick += msg.time
            if msg.is_meta or not hasattr(msg, "channel"):
                keep = True
            elif (t, i) in note_keys:
                keep = note_keys[(t, i)] == key
            elif msg.type == "program_change":
                keep = key[0] == FLUIDSYNTH and key in channel_keys.get(msg.channel, [])
            else:
                keep = key in channel_keys.get(msg.channel, [])
            if keep:
                kept.append(msg.copy(time=tick - last))
                last = tick
        out.tracks.append(kept)
    buf = io.BytesIO()
    out.save(file=buf)
    return buf.getvalue()
