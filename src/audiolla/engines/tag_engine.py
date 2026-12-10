"""Audio tagging engine via Audio Spectrogram Transformer (AST).

Model: MIT/ast-finetuned-audioset-10-10-0.4593
Returns independently scored AudioSet labels for one or more windows.

Requires HF model cache (set HF_HUB_OFFLINE=0 on first run to download).
"""

from __future__ import annotations

import asyncio
import os
import time
from typing import Any

from ..audio import AudioConversionError, write_temp_input
from ._weights import load_pretrained
from .base import EngineBase

_MODEL_ID = "MIT/ast-finetuned-audioset-10-10-0.4593"
_SAMPLE_RATE = 16000
_MAX_WINDOW_SECONDS = 10
_MAX_WINDOWS = 240
_BATCH_SIZE = 4


def _window_ranges(samples: int, window: int) -> list[tuple[int, int]]:
    if samples == 0:
        raise AudioConversionError("the recording has no audio samples")

    hop = window // 2
    if samples > window + (_MAX_WINDOWS - 1) * hop:
        raise AudioConversionError(
            f"tagging needs more than {_MAX_WINDOWS} windows; choose a longer "
            "window or split the recording"
        )

    ranges = []
    for start in range(0, samples, hop):
        end = min(start + window, samples)
        ranges.append((start, end))
        if end == samples:
            break
    return ranges


def _rank_tags(scores: Any, model: Any, top_k: int) -> list[dict[str, Any]]:
    top_indices = scores.topk(min(top_k, scores.shape[0])).indices.tolist()
    return [
        {"label": model.config.id2label[i], "score": round(scores[i].item(), 4)}
        for i in top_indices
    ]


class TagEngine(EngineBase):
    def _load_sync(self) -> Any:
        from transformers import (  # noqa: PLC0415
            AutoFeatureExtractor,
            AutoModelForAudioClassification,
        )
        import torch  # noqa: PLC0415

        self._log.info("loading %s ...", _MODEL_ID)
        self._extractor = load_pretrained(
            AutoFeatureExtractor.from_pretrained, _MODEL_ID
        )
        model = load_pretrained(
            AutoModelForAudioClassification.from_pretrained, _MODEL_ID
        )
        model.eval()
        self._torch = torch
        self._log.info("TagEngine ready (AST %s)", _MODEL_ID)
        return model

    def _release_model(self, model: Any) -> None:
        try:
            model.cpu()
        except Exception:
            pass

    async def tag(
        self,
        raw: bytes,
        filename: str,
        *,
        top_k: int = 10,
        window_seconds: int,
    ) -> dict:
        if top_k < 1:
            raise AudioConversionError("top_k must be at least 1")
        if not 1 <= window_seconds <= _MAX_WINDOW_SECONDS:
            raise AudioConversionError(
                f"window_seconds must be between 1 and {_MAX_WINDOW_SECONDS}"
            )

        self._log.info(
            "tag start: filename=%s input_bytes=%d top_k=%d",
            filename,
            len(raw),
            top_k,
        )
        t0 = time.perf_counter()
        model = await self.get_model()
        async with self._lock:
            result = await asyncio.to_thread(
                self._tag_sync, raw, filename, top_k, window_seconds, model
            )
            self._touch()
        self._log.info(
            "tag done: filename=%s duration_ms=%.1f tags=%d",
            filename,
            (time.perf_counter() - t0) * 1000.0,
            len(result.get("tags", [])),
        )
        return result

    def _tag_sync(
        self,
        raw: bytes,
        filename: str,
        top_k: int,
        window_seconds: int,
        model: Any,
    ) -> dict[str, Any]:
        import librosa  # noqa: PLC0415

        window = window_seconds * _SAMPLE_RATE
        # Decode one extra second to tell an overlong input apart from an exact fit.
        limit_seconds = (window + (_MAX_WINDOWS - 1) * (window // 2)) / _SAMPLE_RATE + 1
        in_path: str | None = None
        try:
            in_path = write_temp_input(raw, filename)
            samples, _ = librosa.load(
                in_path, sr=_SAMPLE_RATE, mono=True, duration=limit_seconds
            )
            return self._tag_windows(samples, window, top_k, model)

        except AudioConversionError:
            raise
        except Exception as exc:
            self._log.exception("audio tagging failed for %s", filename)
            raise AudioConversionError("could not tag the audio recording") from exc
        finally:
            if in_path and os.path.exists(in_path):
                os.unlink(in_path)

    def _score(self, samples: Any, model: Any) -> Any:
        inputs = self._extractor(
            samples, sampling_rate=_SAMPLE_RATE, return_tensors="pt"
        )
        with self._torch.inference_mode():
            # AudioSet labels can coexist, so each logit has its own score.
            return self._torch.sigmoid(model(**inputs).logits)

    def _tag_windows(
        self, samples: Any, window: int, top_k: int, model: Any
    ) -> dict[str, Any]:
        ranges = _window_ranges(len(samples), window)
        windows = []
        batches = []
        for offset in range(0, len(ranges), _BATCH_SIZE):
            batch = ranges[offset : offset + _BATCH_SIZE]
            scores = self._score([samples[start:end] for start, end in batch], model)
            batches.append(scores)
            for (start, end), row in zip(batch, scores, strict=True):
                windows.append(
                    {
                        "start": round(start / _SAMPLE_RATE, 4),
                        "end": round(end / _SAMPLE_RATE, 4),
                        "tags": _rank_tags(row, model, top_k),
                    }
                )

        peak_scores = self._torch.cat(batches).amax(dim=0)
        return {
            "tags": _rank_tags(peak_scores, model, top_k),
            "duration": round(len(samples) / _SAMPLE_RATE, 4),
            "windows": windows,
        }
