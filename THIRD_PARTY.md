# Third-party components

audiolla's own source is [WTFPL](LICENSE). The **published Docker image**
additionally installs the third-party components below, some of which are
copyleft. This file exists so anyone consuming the image (not just the
source repo) can see what's bundled and under what terms.

| Component | Kind | License | Source | Where it lives | Note |
|---|---|---|---|---|---|
| [matchering](https://github.com/sergree/matchering) | Python package | GPL-3.0 | https://github.com/sergree/matchering | installed into the published Docker image | corresponding source at the URL |
| [pedalboard](https://github.com/spotify/pedalboard) | Python package | GPL-3.0 | https://github.com/spotify/pedalboard | installed into the published Docker image | corresponding source at the URL |
| [Parselmouth](https://github.com/YannickJadoul/Parselmouth) (praat-parselmouth, with Praat) | Python package | GPL-3.0-or-later | https://github.com/YannickJadoul/Parselmouth | installed into the published Docker image | corresponding source at the URL |
| [mutagen](https://github.com/quodlibet/mutagen) | Python package | GPL-2.0-or-later | https://github.com/quodlibet/mutagen | installed into the published Docker image | corresponding source at the URL |
| sox | apt package | GPL-2.0+ | https://sox.sourceforge.net | installed into the published Docker image | corresponding source at the URL |
| ffmpeg | apt package | GPL/LGPL | https://ffmpeg.org | installed into the published Docker image | corresponding source at the URL |
| fluidsynth | apt package | LGPL-2.1+ | https://www.fluidsynth.org | installed into the published Docker image | corresponding source at the URL |
| [sfizz](https://sfz.tools/sfizz/) 1.2.3 (`sfizz_render`) | binary built from the release tarball | BSD-2-Clause | https://github.com/sfztools/sfizz | `/usr/local/bin/sfizz_render` | its license and those of the libraries it bundles (MIT, BSD, Apache-2.0, Boost and others) are in `/usr/share/doc/sfizz` |
| Fluid R3 GM SoundFont | apt package (`fluid-soundfont-gm`) | MIT | https://packages.debian.org/bookworm/fluid-soundfont-gm | `/usr/share/sounds/sf2/FluidR3_GM.sf2` | license in `/usr/share/doc/fluid-soundfont-gm` |
| MuseScore General SoundFont 0.2 | file download at build time | MIT | https://ftp.osuosl.org/pub/musescore/soundfont/MuseScore_General/ | `/usr/share/sounds/sf2/MuseScore_General.sf2` | license in `/usr/share/doc/musescore-general` |

Local copies of the GPL license texts referenced above are in
[`LICENSES/GPL-3.0.txt`](LICENSES/GPL-3.0.txt) and
[`LICENSES/GPL-2.0.txt`](LICENSES/GPL-2.0.txt).

The sfizz and MuseScore General notices are in [`LICENSES/sfizz-BSD-2-Clause.txt`](LICENSES/sfizz-BSD-2-Clause.txt) and [`LICENSES/MuseScore_General-MIT.md`](LICENSES/MuseScore_General-MIT.md).

The other SoundFonts in `soundfonts.json` (GeneralUser GS, VS Chamber Orchestra 2 CE, Sonatina Symphonic Orchestra and Salamander Grand Piano) are **not in the image**. The server downloads them only when the operator names them in `AUDIOLLA_SOUNDFONTS_DOWNLOAD`, from the upstream URLs pinned there, under their own licenses: the GeneralUser GS License v2.0, CC0-1.0, CC Sampling Plus 1.0 and CC-BY-3.0. `GET /v1/soundfonts` lists each font's license and homepage.

Runtime AI models (MusicGen, etc.) are **optional downloads** pulled at
runtime under their own terms (some are CC-BY-NC) and are **not
distributed by this repo** — see the [README License section](README.md#license)
and the model table for per-model licensing.
