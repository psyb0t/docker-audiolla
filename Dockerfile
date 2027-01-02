# syntax=docker/dockerfile:1.7
#
# CPU image: Torchbase + ffmpeg + sox + Demucs CPU + matchering +
# pedalboard + pyloudnorm + librosa + pysox.
#
# Note on GPL: matchering and pedalboard are GPL v3. This image is for
# self-hosted / internal use. If you distribute the image as a product,
# GPL compliance review is required.
#
# Supply chain:
#   - Lightweight runtime deps exported with `uv export --frozen --no-dev`
#     against uv.lock — uv verifies sdist/wheel hashes from the lockfile.
#   - Heavy ML/DSP deps installed via `uv pip install --require-hashes -r
#     requirements-heavy-cpu.txt` — hashes pinned via
#     scripts/compile_heavy_deps.sh.

ARG TORCHBASE_IMAGE=psyb0t/torchbase:py3.12-torch2.5.1-v0.1.1-cpu@sha256:805f9ea0ad6a815b144e5d110cc762bd4e976e5ba1f6682ea347a485db0d7b37

# -----------------------------------------------------------------------------
# sfizz_render plays SFZ instruments for /v1/midi/render. The base OS has no
# sfizz package, so it is built from the pinned release tarball (BSD-2-Clause,
# with its bundled libraries) on the same base as the runtime. Only the binary
# and the license files reach the final image.
FROM ${TORCHBASE_IMAGE} AS sfizz
USER root
RUN apt-get update && apt-get install -y --no-install-recommends build-essential cmake \
    && rm -rf /var/lib/apt/lists/*
ADD --checksum=sha256:a9339eac7620d7f0f6b44bdfe860680fab73e66efad4b5f15b21198dd9436822 \
    https://github.com/sfztools/sfizz/releases/download/1.2.3/sfizz-1.2.3.tar.gz /tmp/sfizz.tar.gz
RUN mkdir /tmp/sfizz && tar -xzf /tmp/sfizz.tar.gz -C /tmp/sfizz --strip-components=1 \
    && cmake -S /tmp/sfizz -B /tmp/sfizz/build -DCMAKE_BUILD_TYPE=Release \
        -DSFIZZ_JACK=OFF -DSFIZZ_SHARED=OFF -DSFIZZ_RENDER=ON \
        -DSFIZZ_GIT_SUBMODULE_CHECK=OFF -DENABLE_LTO=OFF \
    && cmake --build /tmp/sfizz/build --target sfizz_render -j"$(nproc)" \
    && install -D -m 755 -s /tmp/sfizz/build/library/bin/sfizz_render /out/bin/sfizz_render \
    && cd /tmp/sfizz \
    && find . -path ./build -prune -o -type f \( -iname 'LICENSE*' -o -iname 'COPYING*' \) -print \
        | while read -r f; do install -D -m 644 "$f" "/out/licenses/$f"; done

# -----------------------------------------------------------------------------
FROM ${TORCHBASE_IMAGE} AS dependencies

USER root

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/torch-venv

RUN apt-get update && apt-get install -y --no-install-recommends \
        git \
        ffmpeg sox libsndfile1 libgomp1 libatomic1 \
        fluidsynth fluid-soundfont-gm libchromaprint-tools \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.11.15@sha256:e590846f4776907b254ac0f44b5b380347af5d90d668138ca7938d1b0c2f98d3 /uv /usr/local/bin/uv

WORKDIR /app

# 1) Lightweight runtime deps from the lockfile. Frozen install fails if
#    uv.lock is out of date relative to pyproject.toml.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv export --frozen --no-dev --group build --no-emit-project --format requirements.txt --output-file /tmp/runtime-requirements.txt \
    && uv pip install --python /opt/torch-venv/bin/python --require-hashes -r /tmp/runtime-requirements.txt \
    && python -c "import torch; assert torch.__version__ == '2.5.1+cpu'"

RUN apt-get update && apt-get install -y --no-install-recommends build-essential cargo \
    && rm -rf /var/lib/apt/lists/*

# 2) Heavy ML / DSP deps — CPU torch for demucs, hash-locked requirements.
#    See scripts/heavy-deps-cpu.in for the human spec. Pins/licenses:
#    demucs 4.0.1 (MIT), matchering 2.0.6 (GPL v3), pedalboard 0.9.20 (GPL v3),
#    pyloudnorm 0.1.1 (MIT), librosa 0.10.2 (ISC), sox 1.4.1 (BSD-3),
#    torch 2.5.1+cpu, torchaudio 2.5.1+cpu, numpy 2.1.3,
#    soundfile 0.12.1, huggingface-hub 0.34.6.
COPY requirements-heavy-cpu.txt ./
# deepfilternet==0.5.6 declares numpy<2.0 (overly conservative; works fine
# with 2.x). Extract the full numpy block (with hashes) from the requirements
# file and pass it as --override so uv accepts the constraint conflict.
# Tensorflow exclusion prevents resolution of basic-pitch's optional dep.
RUN --mount=type=cache,target=/root/.cache/uv \
    python3 -c "import re,sys; txt=open('requirements-heavy-cpu.txt').read(); m=re.search(r'(numpy==[\d.]+(?:\s*\\\\\n\s+--hash=sha256:[a-f0-9]+)+)', txt); open('/tmp/np-override.txt','w').write(m.group(1).rstrip(' \\\\\n')+'\ntensorflow ; sys_platform == \"never\"\ntensorflow-cpu ; sys_platform == \"never\"\n') if m else sys.exit('numpy block not found')" && \
    uv pip install --python /opt/torch-venv/bin/python --no-config \
        --extra-index-url https://download.pytorch.org/whl/cpu \
        --index-strategy unsafe-best-match \
        --require-hashes \
        --override /tmp/np-override.txt \
        -r requirements-heavy-cpu.txt \
    && python -c "import torch, torchaudio; assert torch.__version__ == '2.5.1+cpu'; assert torchaudio.__version__ == '2.5.1+cpu'"

RUN apt-get purge -y --auto-remove build-essential cargo \
    && rm -rf /root/.cache /tmp/np-override.txt

# -----------------------------------------------------------------------------
FROM dependencies AS runtime

# MCP Registry ownership label — required for io.github.psyb0t/audiolla publishing.
LABEL io.modelcontextprotocol.server.name="io.github.psyb0t/audiolla"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/torch-venv/bin:$PATH" \
    PYTHONPATH=/app/src \
    TZ=UTC \
    AUDIOLLA_DEVICE=cpu \
    AUDIOLLA_ENGINES_FILE=/app/engines.json \
    AUDIOLLA_DATA_DIR=/data \
    HF_HOME=/data/hf \
    HF_HUB_OFFLINE=0

# The license directory exists before ADD, which would otherwise create it
# with the file's 644 mode and no search permission.
RUN mkdir -p /data /usr/share/doc/musescore-general && chown 1000:1000 /data

# SFZ player, and MuseScore General (MIT), the default SoundFont. FluidR3_GM
# comes from the fluid-soundfont-gm package above. soundfonts.json names them.
COPY --from=sfizz /out/bin/sfizz_render /usr/local/bin/sfizz_render
COPY --from=sfizz /out/licenses /usr/share/doc/sfizz
ADD --chmod=644 --checksum=sha256:ee51d2c4b1525e70f19a45909c4fd7a2e26d91d115fa89dbf5a6bc413d8b9bf3 \
    https://ftp.osuosl.org/pub/musescore/soundfont/MuseScore_General/MuseScore_General.sf2 \
    /usr/share/sounds/sf2/MuseScore_General.sf2
ADD --chmod=644 --checksum=sha256:5ad8d737e13c7f01f5b9674872a82a92b4ba253603e8ed14b9db12293550b4b9 \
    https://ftp.osuosl.org/pub/musescore/soundfont/MuseScore_General/MuseScore_General_License.md \
    /usr/share/doc/musescore-general/MuseScore_General_License.md

WORKDIR /app

COPY --chown=1000:1000 src ./src
COPY --chown=1000:1000 pyproject.toml ./
RUN uv pip install --python /opt/torch-venv/bin/python --no-deps --no-build-isolation .
COPY --chown=1000:1000 engines-cpu.json /app/engines.json
COPY --chown=1000:1000 soundfonts.json /app/soundfonts.json
COPY --chown=1000:1000 openapi.yaml /app/openapi.yaml
COPY --chown=1000:1000 presets /app/presets
COPY --chown=1000:1000 entrypoint.sh /usr/local/bin/audiolla-entrypoint
RUN chmod +x /usr/local/bin/audiolla-entrypoint

USER 1000:1000

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)" || exit 1

ENTRYPOINT ["/usr/local/bin/audiolla-entrypoint"]
