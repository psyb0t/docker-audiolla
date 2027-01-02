---
title: "MIDI"
description: "Audio-to-MIDI with basic-pitch, JSON song specs to MIDI, drum step patterns, chord MIDI, inspect, transform, quantize, humanize, and rendering through SF2 and SFZ SoundFonts."
nav_order: 12
---

# MIDI

Turn a recording into notes, compose from a JSON score, edit a MIDI file or render it through a SoundFont. Compose, generate and drum take the score or pattern and the output options in one JSON body, like every other route: `output_path` or `output_url`, or `async_job: true` to run it in the background.

## Audio-to-MIDI transcription

Use Basic Pitch to detect notes in a recording. Inspect the result before rendering, particularly on dense or noisy inputs.

API reference: [Transcribe audio to MIDI](/reference/to-midi/).

## Compose MIDI

Send a score with note positions in beats. Channel 9 uses General MIDI percussion note numbers. Stage the output to pass it to another Audiolla operation. These fields describe the score shared by compose and generate.

| Field | Default | Valid values |
| --- | --- | --- |
| `tempo_bpm` | `120` | 1 to 999 |
| `time_signature` | `[4, 4]` | `[numerator, denominator]`, numerator 1 to 32, denominator 1, 2, 4, 8, 16 or 32 |
| `key_signature` | none | a key like `"C"`, `"Am"`, `"F#"`, `"Bbm"` |
| `ticks_per_beat` | `480` | 24 to 1920 |
| `tracks` | required | non-empty list of track objects |
| `tracks[].name` | none | any string |
| `tracks[].program` | `0` | GM program 0 to 127 |
| `tracks[].channel` | `0` | 0 to 15; channel 9 is the GM drum channel |
| `tracks[].volume` | `100` | 0 to 127 (CC 7) |
| `tracks[].pan` | `64` | 0 to 127 (CC 10) |
| `tracks[].notes` | required | list of note objects (may be empty) |
| `notes[].pitch` | required | 0 to 127 (60 is middle C) |
| `notes[].start_beats` | `0.0` | 0 or more |
| `notes[].duration_beats` | required | at least 1/64 of a beat |
| `notes[].velocity` | `100` | 1 to 127 |

```bash
curl -s -X POST "$AUDIOLLA_URL/v1/midi/compose" \
  -H "Authorization: Bearer $AUDIOLLA_AUTH_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "output_path": "midi/song.mid",
    "tempo_bpm": 96,
    "tracks": [
      {
        "name": "Lead",
        "program": 0,
        "notes": [
          {"pitch": 60, "start_beats": 0, "duration_beats": 1},
          {"pitch": 64, "start_beats": 1, "duration_beats": 1},
          {"pitch": 67, "start_beats": 2, "duration_beats": 2}
        ]
      }
    ]
  }'
```

API reference: [Compose a MIDI file](/reference/midi-compose/).

## Inspect MIDI

Read the tracks, channels, tempo events and note ranges before transforming or rendering.

API reference: [Inspect MIDI](/reference/midi-inspect/).

## Transform MIDI

Transpose, re-tempo, quantize or filter tracks by channel. Transposition skips the drum channel and drops notes outside the MIDI pitch range.

API reference: [Transform MIDI](/reference/midi-transform/).

## MIDI quantize

Snap note starts to a grid measured in beats. A grid of `0.25` is a sixteenth note in 4/4.

API reference: [Quantize MIDI](/reference/midi-quantize/).

## MIDI humanize

Add small timing and velocity variations. Fix the seed to repeat the result. Use a staged MIDI file for input.

API reference: [Humanize MIDI](/reference/midi-humanize/).

## Render MIDI to audio

Render through a SoundFont. SF2 and SF3 fonts play in FluidSynth, SFZ libraries in sfizz. Without a font in the request, the server default plays every channel: MuseScore General, unless the operator set another one.

Pick the font with one of these fields:

- `soundfont`: a name from `GET /v1/soundfonts`, such as `fluidr3-gm` or `salamander-piano`.
- `soundfont_path`: a staged `.sf2`, `.sf3` or `.sfz` file. Stage an SFZ instrument together with its samples and any `#include` files. A staged SFZ file whose samples resolve outside the staging area is refused.
- `channel_soundfonts`: names for single MIDI channels, on top of either of the above. Channel 9 plays drums.

This plays the strings on channel 1 from VSCO 2 and everything else from the default font:

```json
{
  "file_path": "midi/song.mid",
  "output_path": "audio/song.wav",
  "channel_soundfonts": { "1": "vsco2-ce" }
}
```

When one SF2 font plays everything, the file goes to FluidSynth as it is. Otherwise the server splits the MIDI file by channel and program, renders each part with its own player at the same time, and sums the parts. An SFZ library plays only the programs it lists; other programs, and the drums when the library has no kit, fall back to the server default. `gain` is FluidSynth's output gain and scales sfizz output by `gain / 0.5`, so the default 0.5 plays both at their own level.

API reference: [Render MIDI](/reference/midi-render/).

## SoundFonts

`GET /v1/soundfonts` lists the fonts requests can name, which of them are installed, the programs each SFZ library covers, and the default. The list comes from `soundfonts.json` in the image.

| Name | Type | License | In the image |
| --- | --- | --- | --- |
| `musescore-general` | SF2 | MIT | yes, the default |
| `fluidr3-gm` | SF2 | MIT | yes |
| `generaluser-gs` | SF2 | GeneralUser GS License v2.0 | downloaded on request, 32 MB |
| `vsco2-ce` | SFZ, orchestral, with a drum kit | CC0-1.0 | downloaded on request, 2.3 GB |
| `sonatina` | SFZ, orchestral and choir | CC Sampling Plus 1.0 | downloaded on request, 1.4 GB |
| `salamander-piano` | SFZ, concert grand on programs 0 to 7 | CC-BY-3.0 | downloaded on request, 750 MB |

Set `AUDIOLLA_SOUNDFONTS_DOWNLOAD` to the names to fetch (or `all`) and keep `/data` on a volume. The entrypoint downloads each missing font from its pinned URL, checks its SHA-256, unpacks it into `/data/soundfonts/<name>` and starts the server. A font already there is not fetched again. A failed download is logged, the server still starts, and the font lists as `installed: false`.

To add your own fonts, mount a `soundfonts.json` and point `AUDIOLLA_SOUNDFONTS_FILE` at it. It replaces the shipped list, so copy the entries you want to keep. Each entry has a `type` and either a local `path` or a `url` with its `sha256`:

```json
{
  "default": "studio-gm",
  "soundfonts": {
    "studio-gm": {
      "type": "sf2",
      "title": "My General MIDI bank",
      "license": "proprietary",
      "path": "/fonts/studio-gm.sf2"
    },
    "strings": {
      "type": "sfz",
      "title": "My string library",
      "path": "/fonts/strings",
      "programs": { "40": "violin.sfz", "42": "cello.sfz", "48-49": "ensemble.sfz" },
      "drums": "kit/drums.sfz"
    },
    "piano": {
      "type": "sfz",
      "url": "https://example.com/piano.tar.gz",
      "sha256": "<64 hex digits>",
      "programs": { "0-7": "Piano.sfz" }
    }
  }
}
```

- `type` is `sf2` (an SF2 or SF3 file, played by FluidSynth) or `sfz` (a directory of SFZ instruments, played by sfizz).
- `path` is absolute: the font file for `sf2`, the library directory for `sfz`.
- `url` points at the font file, or at a `.tar.gz`, `.tar.xz`, `.tar.bz2`, `.tar` or `.zip` archive. An archive with one top directory is unpacked without it. An `sf2` archive names the font inside it with `file`.
- `programs` maps General MIDI programs, one number or a range like `0-7`, to `.sfz` files relative to the library. `drums` names the kit for channel 9.
- `title`, `license` and `homepage` are shown in the list.

The server checks the file at startup and refuses to start on an unknown key, a bad type, a missing `sha256` or a path that leaves the font's directory. `default` names the entry used when a request names none; `AUDIOLLA_DEFAULT_SOUNDFONT` overrides it.

## Generate music from a spec

Compose and render the same score in one call when you only need the audio result. Put the render settings in the body next to the score: `output_format`, `soundfont`, `soundfont_path`, `channel_soundfonts`, `gain` (default 0.5) and `samplerate` (default 44100). Give each track its own `channel` and map the channels in `channel_soundfonts` to play each track with its own font.

API reference: [Compose and render](/reference/midi-generate/).

## Drum pattern

Each voice has a step sequence. Zero is a rest, one is a hit at the default velocity, and larger values specify the velocity. Swing delays alternating steps.

API reference: [Write a drum pattern](/reference/midi-drum/).

## Chords to MIDI

Export detected chord segments as sustained MIDI chords. Set the target tempo yourself. The chord conversion does not estimate it.

API reference: [Convert chords to MIDI](/reference/chords-to-midi/).
