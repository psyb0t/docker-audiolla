---
title: "Speech"
description: "Clean up voice recordings with DeepFilterNet, find speech with silero-vad, label who spoke when with pyannote speaker diarization, and find text-to-speech glitches."
nav_order: 9
---

# Speech

Enhance the recording, find the time ranges that contain speech, mark who spoke when, or find glitches in a generated voice. Use [Talkies](https://psyb0t.github.io/docker-talkies/) for transcription.

## Neural speech and vocal enhancement

Use DeepFilterNet to reduce noise in a voice recording before transcription or mixing.

API reference: [Enhance speech](/reference/audio-enhance/).

## Voice activity detection

Use Silero VAD to locate speech and non-speech time ranges. It describes the recording without rewriting it.

API reference: [Detect speech](/reference/vad/).

## Speaker diarization

Use pyannote to assign speaker labels to time ranges. A known speaker count can help separate overlapping voices. Accept the [pyannote model terms](https://huggingface.co/pyannote/speaker-diarization-3.1) before enabling it, then provide a Hugging Face read token as described in [Configuration](configuration.md).

API reference: [Diarize a recording](/reference/diarize/).

## Voice glitch detection (alpha)

This finder is alpha. It was tuned and tested on one text-to-speech voice, a Qwen3-TTS 1.7B model with one cloned voice. It misses glitches, so an empty list does not prove a recording is clean. Other voices, real recordings and singing are untested. The thresholds and response fields may change before it leaves alpha.

The finder reports each glitch with its type and where it starts and ends, so you can re-voice only the lines that have one.

| Type | What it finds | Tests so far |
| --- | --- | --- |
| `pitch_jump` | The voice jumps up in pitch in the middle of a vowel for a moment, which sounds robotic. Jumps that come with a drop in loudness or a change of vowel are skipped, since those are normal speech between two sounds. | Found 73% to 82% of the glitches planted into clean takes. |
| `rough_pitch` | A vowel jumps up and turns rough, because its voice periods stop repeating evenly. | Built from one real example, which it finds. Found 5% of 316 planted glitches and flagged none of 159 clean lines, so treat a hit as worth a listen and an empty result as no information. |
| `pitch_step` | The pitch of a loud vowel steps up and stays up. | Built from one real example, which it finds. Found 11% of planted steps of 2.5 semitones, 35% of 3, 60% of 3.5 and 75% of 4.5. Flagged none of 257 clean English lines, and 7 of 560 lines the same voice spoke in seven other languages; nobody has listened to those 7. |

Each request checks all three types unless you pick some with `types`. A `pitch_step` that starts inside a listed `pitch_jump` or `rough_pitch` is left out, so one glitch is listed once.

```bash
curl -s http://localhost:8000/v1/audio/glitches/voice \
  -H "Content-Type: application/json" \
  -d '{"file_path": "uploads/narration.wav"}'
```

```json
{
  "duration_sec": 12.4,
  "checked": ["pitch_jump", "rough_pitch", "pitch_step"],
  "settings": {
    "pitch_jump": {
      "min_jump_semitones": 3.6,
      "max_level_dip_db": 6.0,
      "...": "every setting, defaults filled in"
    },
    "rough_pitch": {
      "min_duration_sec": 0.1,
      "...": "every setting, defaults filled in"
    },
    "pitch_step": {
      "min_jump_semitones": 2.5,
      "...": "every setting, defaults filled in"
    }
  },
  "glitches": [
    {
      "type": "pitch_jump",
      "start_sec": 3.371,
      "end_sec": 3.432,
      "semitones": 19.7,
      "vowel_change_db": 3.7
    },
    {
      "type": "rough_pitch",
      "start_sec": 8.214,
      "end_sec": 8.344,
      "semitones": 6.9,
      "repeat_strength": 0.44
    },
    {
      "type": "pitch_step",
      "start_sec": 10.27,
      "end_sec": 10.41,
      "semitones": 2.96,
      "vowel_change_db": 3.73
    }
  ]
}
```

`types` picks the glitch types to look for; leave it out for all of them. Every threshold can be set in an object named after its type, and fields you leave out keep their defaults. Looser thresholds find more glitches and flag more normal speech.

Settings for `pitch_jump`:

| Setting | Default | What it controls |
| --- | --- | --- |
| `min_jump_semitones` | 3.6 | Smallest upward jump that counts. |
| `max_level_dip_db` | 6.0 | Largest loudness drop allowed across the jump. |
| `max_vowel_change_db` | 7.5 | Largest change in vowel shape allowed across the jump. |
| `max_duration_sec` | 0.1 | Longest raised section that counts as a glitch. |
| `max_gap_sec` | 0.07 | Longest unvoiced gap allowed between the pitch before and after. |
| `run_split_semitones` | 1.2 | Pitch step between two frames that ends a steady stretch. |
| `min_run_sec` | 0.02 | Shortest steady stretch of pitch used. |
| `pitch_floor_hz` | 65 | Lowest pitch tracked. Raise it for a high voice. |
| `pitch_ceiling_hz` | 450 | Highest pitch tracked. |
| `context_periods` | 4 | Voice periods compared on each side of a very short glitch. |
| `max_context_sec` | 0.14 | Longest context accepted around a very short glitch. |
| `vowel_lifter` | 14 | Detail kept when comparing vowel shapes. |
| `min_input_sec` | 0.5 | Shorter recordings return no `pitch_jump`. |

Settings for `rough_pitch`:

| Setting | Default | What it controls |
| --- | --- | --- |
| `min_duration_sec` | 0.1 | Shortest rough section that counts. |
| `min_raise_semitones` | 3.9 | Smallest rise above the recording's usual pitch. |
| `max_raise_semitones` | 9.2 | Largest rise above the recording's usual pitch. |
| `max_repeat_strength` | 0.65 | How evenly the voice may repeat and still count as rough, from 0 to 1. |
| `min_repeat_strength` | 0.22 | Weakest repeat still treated as voice. |
| `max_level_drop_db` | 10 | How far below the loud parts a section may be and still be checked. |
| `max_gap_sec` | 0.04 | Longest break inside one rough section. |

Settings for `pitch_step`:

| Setting | Default | What it controls |
| --- | --- | --- |
| `min_jump_semitones` | 2.5 | Smallest upward step that counts. |
| `min_duration_sec` | 0.05 | Shortest time the pitch has to stay up. |
| `max_level_dip_db` | 6.0 | Largest loudness drop allowed across the step. |
| `max_vowel_change_db` | 6.0 | Largest change in vowel shape allowed across the step. |
| `max_level_drop_db` | 7.0 | How far below the loud parts the step may be and still be checked. |
| `max_gap_sec` | 0.07 | Longest unvoiced gap allowed between the pitch before and after. |
| `pitch_floor_hz` | 65 | Lowest pitch tracked. Raise it for a high voice. |
| `pitch_ceiling_hz` | 450 | Highest pitch tracked. |
| `min_input_sec` | 0.5 | Shorter recordings return no `pitch_step`. |

Use `async_job: true` for long recordings and read the result from the job.

API reference: [Find voice glitches](/reference/glitches-voice/).
