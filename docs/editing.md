---
title: "Editing, time and pitch"
description: "Trim, mix, concat, fade, loop, split and slice audio, change speed, tempo, pitch and key, sing a spoken recording on a tune, write tags, and render spectrograms, waveforms and videos."
nav_order: 10
---

# Editing, time and pitch

Use these operations to cut, join, re-encode and reshape recordings. See [input and output](getting-started.md#input-and-output) for how to pass staged files and save results.

## Trim

Cut a time range out of a recording. Leave the end open to keep everything after the start.

API reference: [Trim audio](/reference/trim/).

## Mix

Mix simultaneous tracks. Inputs are summed at unity gain, so loud overlapping tracks can clip. Adjust the levels before mixing. Use [remix](separation-and-restoration.md#remix-stems) for per-stem levels on a single recording.

API reference: [Mix tracks](/reference/mix/).

## Concat

Join files end to end in input order. Use mixing when the inputs should play at the same time.

API reference: [Concatenate files](/reference/concat/).

## Speed

Change playback speed while keeping pitch. Use [time-stretch and pitch-shift](#time-stretch-and-pitch-shift) to adjust both in one request.

API reference: [Change speed](/reference/speed/).

## Convert

Re-encode a file or change its channel count or sample rate.

API reference: [Convert audio](/reference/convert/).

## Fade

Smooth the beginning or end of a clip. Use the request schema to compare the supported fade curves.

API reference: [Apply fades](/reference/fade/).

## Reverse

Play the recording backwards.

API reference: [Reverse audio](/reference/reverse/).

## Loop

Repeat the entire recording. The count is the total number of plays. Use [loop point analysis](analysis.md#loop-point) to find a good cut first.

API reference: [Loop audio](/reference/loop/).

## Split

Get a ZIP with equal-length pieces or split the recording on silence. The silent-gap mode uses the silence detection engine.

API reference: [Split audio](/reference/split/).

## Beat slice

Get a ZIP of beat-aligned slices. Anything before the first detected beat is omitted.

API reference: [Slice on beats](/reference/beat-slice/).

## Audio thumbnail

Pick the most active window for a preview or teaser.

API reference: [Make an audio thumbnail](/reference/thumbnail/).

## Time-stretch and pitch-shift

Adjust tempo and pitch independently. Use it to slow a passage or move a vocal into another key.

API reference: [Stretch audio](/reference/stretch/).

## Pitch correct

Correct a recording that is consistently sharp or flat. This applies one shift to the whole recording.

API reference: [Correct pitch](/reference/pitch-correct/).

## Sing a spoken recording

Turn a spoken take into a sung one, in the same voice. Send the words of the recording with where each one starts and ends, and the notes each is sung on. Every word's longest voiced part, usually its vowel, is held on its notes and stretched to their length; the consonants around it keep at most 45% of the word's time, so they stay crisp. The voice is cut into its pitch periods and laid back down at the spacing each note needs (PSOLA), so its tone stays its own.

Pitches are MIDI note numbers: 60 is middle C, 69 is A at 440 Hz. Note lengths are in beats at `bpm`. A word sung on several notes slides through them, one per syllable or as a melisma.

Word times usually come from a transcription of the take with word timestamps. The output holds only the listed words, back to back, then `tail_beats` of silence; breaths and pauses between them are left out.

```bash
curl -s http://localhost:8000/v1/audio/sing \
  -H "Content-Type: application/json" \
  -d '{
    "file_path": "uploads/line.wav",
    "output_path": "out/line-sung.wav",
    "bpm": 92,
    "words": [
      {
        "text": "rain",
        "start_sec": 0.12,
        "end_sec": 0.48,
        "notes": [
          {"pitch": 67, "beats": 1}
        ]
      },
      {
        "text": "away",
        "start_sec": 0.52,
        "end_sec": 1.05,
        "notes": [
          {"pitch": 64, "beats": 0.5},
          {"pitch": 62, "beats": 1.5}
        ]
      }
    ],
    "tail_beats": 1
  }'
```

```json
{
  "path": "out/line-sung.wav",
  "size": 125260,
  "output_format": "wav",
  "duration_sec": 2.609,
  "words": [
    {
      "text": "rain",
      "start_sec": 0.0,
      "end_sec": 0.652
    },
    {
      "text": "away",
      "start_sec": 0.652,
      "end_sec": 1.957
    }
  ]
}
```

The `words` in the response say where each word sits in the sung file, for lip sync or captions.

| Setting | Default | What it does |
| --- | --- | --- |
| `glide_sec` | 0.07 | Time the voice takes to slide into the next note. |
| `vibrato_hz` | 5.4 | Vibrato speed on held notes. |
| `vibrato_cents` | 32 | Vibrato depth above and below the note, in hundredths of a semitone. 0 turns it off. |
| `vibrato_after_sec` | 0.28 | How long a note is held before vibrato fades in. |
| `hard_tune` | false | Jump to each note at once with no vibrato, the hard auto-tune sound. |
| `pitch_floor_hz`, `pitch_ceiling_hz` | 70, 330 | The range the voice's pitch is tracked in. Raise the ceiling for a high voice. |

It works on one voice with nothing behind it; music or noise in the take confuses the pitch tracking. One request sings at most 600 seconds. Word times can come straight from a transcriber: a start before 0 is read as 0, and an end past the recording as its length. It is a plain DSP step with no model and no engine to enable.

API reference: [Sing a spoken recording on a tune](/reference/sing/).

## BPM match

Detect the source tempo, then stretch to the target tempo. The request fails if the source tempo cannot be detected.

API reference: [Match BPM](/reference/bpm-match/).

## Key match

Detect the source key and shift by the shortest interval to the target root. Mode suffixes do not change the target root.

API reference: [Match key](/reference/key-match/).

## Audio metadata tags

Read or update file tags without re-encoding. Supply an output destination to persist the change. The `tags` field holds JSON encoded as a string.

API reference: [Read or edit metadata](/reference/audio-metadata/).

## Visualize (spectrogram, waveform, video)

Use a spectrogram for frequency content, a waveform for the amplitude envelope, or an animated visualization with the original audio muxed in.

API reference: [Spectrogram](/reference/visualize-spectrogram/), [Waveform](/reference/visualize-waveform/), [Video](/reference/visualize-video/).

## Errors

See [Troubleshooting](troubleshooting.md#requests-fail) for unavailable engines, invalid requests and output format errors.
