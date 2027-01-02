"""Named SoundFonts for MIDI rendering.

The registry (``soundfonts.json``, path in ``AUDIOLLA_SOUNDFONTS_FILE``) names
every SoundFont a request can ask for. Each entry has a ``type``: ``sf2``
(SF2 or SF3, played by fluidsynth) or ``sfz`` (an SFZ library, played by
sfizz). An entry is either a local ``path`` (shipped in the image or mounted
by the operator) or a ``url`` with its ``sha256``, downloaded at startup when
``AUDIOLLA_SOUNDFONTS_DOWNLOAD`` names it. A URL may point at the font file
itself or at a tar or zip archive, which is unpacked.

An SFZ library holds one ``.sfz`` file per instrument, so its entry maps
General MIDI program numbers to files (``programs``, keys like ``"40"`` or
``"0-7"``) and may name a drum kit for MIDI channel 10 (``drums``).

Run ``python3 -m audiolla.soundfonts download`` to fetch the entries named in
``AUDIOLLA_SOUNDFONTS_DOWNLOAD``; the entrypoint does this at startup.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import sys
import tarfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlparse

import httpx

from . import config
from .audio import AudioConversionError

log = logging.getLogger("audiolla.soundfonts")

TYPES = ("sf2", "sfz")
DRUM_CHANNEL = 9  # General MIDI channel 10, counted from zero
LEGACY_NAME = "env:AUDIOLLA_SOUNDFONT"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_PROGRAM_RE = re.compile(r"^(\d{1,3})(?:-(\d{1,3}))?$")
_ENTRY_KEYS = frozenset(
    {"type", "title", "license", "homepage", "path", "url", "sha256", "file", "programs", "drums"}
)
_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.bz2", ".tbz2", ".tar", ".zip")
_MARKER = ".audiolla-sha256"
_CHUNK = 1 << 20


class SoundFontError(AudioConversionError):
    """A request named a SoundFont that is unknown, not installed or unsafe."""


@dataclass(frozen=True)
class SoundFont:
    """One registry entry, or a file a request or the legacy setting names."""

    name: str
    type: str
    title: str = ""
    license: str = ""
    homepage: str = ""
    path: str = ""
    url: str = ""
    sha256: str = ""
    file: str = ""
    programs: dict[int, str] = field(default_factory=dict)
    drums: str = ""

    @property
    def source(self) -> str:
        return "download" if self.url else "local"

    @property
    def root(self) -> Path:
        """Where the font's files are: the download directory, the SF2 file's
        directory, or the SFZ library directory."""
        if self.url:
            return config.SOUNDFONTS_DIR / self.name
        path = Path(self.path)
        return path.parent if self.type == "sf2" else path

    def sf2_file(self) -> Path:
        if not self.url:
            return Path(self.path)
        return self.root / (self.file or PurePosixPath(urlparse(self.url).path).name)

    def installed(self) -> bool:
        if self.url:
            marker = self.root / _MARKER
            try:
                ok = marker.read_text(encoding="utf-8").strip() == self.sha256
            except OSError:
                return False
            return ok and (self.type == "sfz" or self.sf2_file().is_file())
        if self.type == "sf2":
            return Path(self.path).is_file()
        return Path(self.path).is_dir()

    def instrument(self, channel: int, program: int) -> Path | None:
        """The SFZ file that plays `program` on `channel`, or None when the
        library has none for it. Channel 9 plays the drum kit."""
        rel = self.drums if channel == DRUM_CHANNEL else self.programs.get(program, "")
        return self.root / rel if rel else None

    def describe(self) -> dict[str, Any]:
        """The entry as GET /v1/soundfonts reports it."""
        return {
            "name": self.name,
            "type": self.type,
            "title": self.title or None,
            "license": self.license or None,
            "homepage": self.homepage or None,
            "source": self.source,
            "installed": self.installed(),
            "programs": sorted(self.programs) if self.type == "sfz" else None,
            "drums": bool(self.drums) if self.type == "sfz" else None,
        }


@dataclass(frozen=True)
class Registry:
    soundfonts: dict[str, SoundFont]
    default: str = ""


def _programs(where: str, raw: Any) -> dict[int, str]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{where}: 'programs' must be a non-empty object")
    out: dict[int, str] = {}
    for key, rel in raw.items():
        match = _PROGRAM_RE.match(str(key))
        lo = int(match.group(1)) if match else -1
        hi = int(match.group(2) or lo) if match else -1
        if not 0 <= lo <= hi <= 127:
            raise ValueError(
                f"{where}: program key {key!r} must be a number 0-127 or a range like '0-7'"
            )
        _relative(where, f"programs[{key!r}]", rel)
        for program in range(lo, hi + 1):
            if program in out:
                raise ValueError(f"{where}: program {program} is mapped twice")
            out[program] = rel
    return out


def _relative(where: str, key: str, rel: Any) -> str:
    """A path inside the font's directory: relative, no '..' segment."""
    if not isinstance(rel, str) or not rel.strip():
        raise ValueError(f"{where}: {key!r} must be a non-empty string")
    parts = PurePosixPath(rel.replace("\\", "/")).parts
    if rel.startswith(("/", "\\")) or ".." in parts:
        raise ValueError(f"{where}: {key!r} must be a relative path inside the font, got {rel!r}")
    return rel


def _entry(where: str, name: str, raw: Any) -> SoundFont:
    if not _NAME_RE.match(name):
        raise ValueError(
            f"{where}: name must be lowercase letters, digits, '.', '_' or '-', "
            "at most 64 characters"
        )
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: entry must be an object")
    unknown = sorted(set(raw) - _ENTRY_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown keys {unknown}; allowed: {sorted(_ENTRY_KEYS)}")
    kind = raw.get("type")
    if kind not in TYPES:
        raise ValueError(f"{where}: 'type' must be one of {list(TYPES)}, got {kind!r}")
    for key in ("title", "license", "homepage", "path", "url", "sha256", "file", "drums"):
        if key in raw and not isinstance(raw[key], str):
            raise ValueError(f"{where}: {key!r} must be a string")
    path, url = raw.get("path", ""), raw.get("url", "")
    if bool(path) == bool(url):
        raise ValueError(f"{where}: give exactly one of 'path' or 'url'")
    if path and not path.startswith("/"):
        raise ValueError(f"{where}: 'path' must be absolute, got {path!r}")
    sha = raw.get("sha256", "")
    if url:
        if urlparse(url).scheme not in ("http", "https"):
            raise ValueError(f"{where}: 'url' must be http or https")
        if not _SHA256_RE.match(sha):
            raise ValueError(f"{where}: a 'url' entry needs 'sha256' as 64 lowercase hex digits")
    elif sha:
        raise ValueError(f"{where}: 'sha256' only applies to a 'url' entry")
    file = raw.get("file", "")
    if file:
        if kind != "sf2" or not url:
            raise ValueError(f"{where}: 'file' only applies to an sf2 entry with a 'url'")
        _relative(where, "file", file)
    elif kind == "sf2" and url and _is_archive(url):
        raise ValueError(f"{where}: an sf2 'url' archive needs 'file', the font inside it")
    programs: dict[int, str] = {}
    drums = raw.get("drums", "")
    if kind == "sf2":
        if "programs" in raw or drums:
            raise ValueError(f"{where}: 'programs' and 'drums' only apply to an sfz entry")
    else:
        if "programs" in raw:
            programs = _programs(where, raw["programs"])
        if drums:
            _relative(where, "drums", drums)
        if not programs and not drums:
            raise ValueError(f"{where}: an sfz entry needs 'programs', 'drums' or both")
    return SoundFont(
        name=name,
        type=kind,
        title=raw.get("title", ""),
        license=raw.get("license", ""),
        homepage=raw.get("homepage", ""),
        path=path,
        url=url,
        sha256=sha,
        file=file,
        programs=programs,
        drums=drums,
    )


def load_registry(path: Path) -> Registry:
    """Read and check a soundfonts.json file. A bad file raises ValueError."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}: not valid JSON: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("soundfonts"), dict):
        raise ValueError(f"{path}: expected an object with a 'soundfonts' object")
    unknown = sorted(set(raw) - {"default", "soundfonts"})
    if unknown:
        raise ValueError(f"{path}: unknown top-level keys {unknown}")
    fonts = {
        name: _entry(f"{path}: soundfont {name!r}", name, entry)
        for name, entry in raw["soundfonts"].items()
    }
    default = raw.get("default", "")
    if not isinstance(default, str) or (default and default not in fonts):
        raise ValueError(f"{path}: 'default' {default!r} is not a soundfont in the file")
    return Registry(soundfonts=fonts, default=default)


def check_settings(reg: Registry) -> None:
    """Check the settings that name registry entries against the registry."""
    known = sorted(reg.soundfonts)
    if config.DEFAULT_SOUNDFONT and config.DEFAULT_SOUNDFONT not in reg.soundfonts:
        raise ValueError(
            f"AUDIOLLA_DEFAULT_SOUNDFONT={config.DEFAULT_SOUNDFONT!r} is not in "
            f"{config.SOUNDFONTS_FILE}; known: {known}"
        )
    wanted = config.SOUNDFONTS_DOWNLOAD
    if "all" in wanted and len(wanted) > 1:
        raise ValueError("AUDIOLLA_SOUNDFONTS_DOWNLOAD: 'all' cannot be combined with names")
    for name in wanted:
        if name == "all":
            continue
        font = reg.soundfonts.get(name)
        if font is None:
            raise ValueError(
                f"AUDIOLLA_SOUNDFONTS_DOWNLOAD names {name!r}, which is not in "
                f"{config.SOUNDFONTS_FILE}; known: {known}"
            )
        if not font.url:
            raise ValueError(
                f"AUDIOLLA_SOUNDFONTS_DOWNLOAD names {name!r}, which has a local 'path' "
                "and nothing to download"
            )


_REGISTRY: Registry | None = None


def registry() -> Registry:
    """The registry from AUDIOLLA_SOUNDFONTS_FILE, loaded and checked once."""
    global _REGISTRY
    if _REGISTRY is None:
        if config.SOUNDFONTS_FILE.is_file():
            reg = load_registry(config.SOUNDFONTS_FILE)
        else:
            log.info("no soundfont registry at %s", config.SOUNDFONTS_FILE)
            reg = Registry(soundfonts={})
        check_settings(reg)
        _REGISTRY = reg
    return _REGISTRY


def from_file(name: str, path: Path) -> SoundFont:
    """A SoundFont for one file: an SF2 or SF3 file, or one SFZ instrument that
    plays every program and the drum channel."""
    if path.suffix.lower() == ".sfz":
        return SoundFont(
            name=name,
            type="sfz",
            path=str(path.parent),
            programs={p: path.name for p in range(128)},
            drums=path.name,
        )
    return SoundFont(name=name, type="sf2", path=str(path))


def get(name: str) -> SoundFont:
    """The registry entry `name`, installed, or a SoundFontError."""
    font = registry().soundfonts.get(name)
    if font is None:
        raise SoundFontError(
            f"unknown soundfont {name!r}; known: {sorted(registry().soundfonts)}"
        )
    require_installed(font)
    return font


def require_installed(font: SoundFont) -> None:
    if font.installed():
        return
    if font.url:
        raise SoundFontError(
            f"soundfont {font.name!r} is not downloaded; add it to "
            "AUDIOLLA_SOUNDFONTS_DOWNLOAD and restart the server"
        )
    raise SoundFontError(f"soundfont {font.name!r} is missing: {font.path} does not exist")


def default_font() -> SoundFont | None:
    """The SoundFont used when a request names none, or None if nothing is set:
    AUDIOLLA_DEFAULT_SOUNDFONT, else AUDIOLLA_SOUNDFONT, else the registry's
    own default."""
    reg = registry()
    if config.DEFAULT_SOUNDFONT:
        return reg.soundfonts[config.DEFAULT_SOUNDFONT]
    if config.SOUNDFONT_PATH:
        return from_file(LEGACY_NAME, Path(config.SOUNDFONT_PATH))
    if reg.default:
        return reg.soundfonts[reg.default]
    return None


def channel_map(raw: dict[str, str] | None) -> dict[int, str]:
    """A request's channel_soundfonts with its keys checked and made integers."""
    out: dict[int, str] = {}
    for key, name in (raw or {}).items():
        key = str(key)
        if not key.isdigit() or not 0 <= int(key) <= 15:
            raise SoundFontError(f"channel_soundfonts: key {key!r} must be a MIDI channel 0-15")
        if not isinstance(name, str) or not name:
            raise SoundFontError(f"channel_soundfonts: channel {key} needs a soundfont name")
        out[int(key)] = name
    return out


def listing() -> dict[str, Any]:
    """What GET /v1/soundfonts returns."""
    default = default_font()
    return {
        "default": default.name if default else None,
        "soundfonts": [font.describe() for font in registry().soundfonts.values()],
    }


# ── Staged SFZ files ─────────────────────────────────────────────────────────

_OPCODE_RE = re.compile(r"<\w+>|([A-Za-z0-9_$]+)=")
_DEFINE_RE = re.compile(r"^\s*#define\s+(\$\w+)\s+(.*?)\s*$")
_INCLUDE_RE = re.compile(r'^\s*#include\s+"([^"]+)"\s*$')


def _inside(base: Path, rel: str, root: Path, what: str) -> Path:
    rel = rel.replace("\\", "/")
    if rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        raise SoundFontError(f"SFZ {what} {rel!r} is an absolute path")
    path = (base / rel).resolve()
    if not path.is_relative_to(root.resolve()):
        raise SoundFontError(f"SFZ {what} {rel!r} points outside the staging area")
    return path


def check_staged_sfz(sfz: Path, root: Path) -> None:
    """Refuse a caller's SFZ file whose samples or #include files resolve outside
    `root`, so a staged instrument cannot read other files on the server.
    Sample paths resolve from the top file's directory, as sfizz resolves them.
    An #include is read in place, like sfizz does, so its #define and
    default_path values hold for the lines after it."""
    _StagedSfzCheck(sfz.parent, root).read(sfz, 0)


class _StagedSfzCheck:
    def __init__(self, base: Path, root: Path) -> None:
        self.base = base
        self.root = root
        self.defines: dict[str, str] = {}
        self.default_path = ""

    def read(self, path: Path, depth: int) -> None:
        if depth > 16:
            raise SoundFontError("SFZ #include nests deeper than 16 files")
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise SoundFontError(f"cannot read SFZ file {path.name}: {exc}") from exc
        text = re.sub(r"/\*.*?\*/", " ", text, flags=re.DOTALL)
        for line in text.splitlines():
            self.line(line.split("//", 1)[0], depth)

    def line(self, line: str, depth: int) -> None:
        for key in sorted(self.defines, key=len, reverse=True):
            line = line.replace(key, self.defines[key])
        define = _DEFINE_RE.match(line)
        if define:
            self.defines[define.group(1)] = define.group(2)
            return
        include = _INCLUDE_RE.match(line)
        if include:
            self.read(_inside(self.base, include.group(1), self.root, "#include"), depth + 1)
            return
        matches = list(_OPCODE_RE.finditer(line))
        for i, match in enumerate(matches):
            opcode = (match.group(1) or "").lower()
            if opcode not in ("sample", "default_path"):
                continue
            end = matches[i + 1].start() if i + 1 < len(matches) else len(line)
            value = line[match.end():end].strip()
            if opcode == "default_path":
                self.default_path = value
                _inside(self.base, value or ".", self.root, "default_path")
            elif value and not value.startswith("*"):
                _inside(self.base, self.default_path + value, self.root, "sample")


# ── Downloads ────────────────────────────────────────────────────────────────


def _is_archive(url: str) -> bool:
    return urlparse(url).path.lower().endswith(_ARCHIVE_SUFFIXES)


def _fetch(url: str, dest: Path, sha256: str) -> int:
    """Stream `url` to `dest` and check its sha256. Returns the size."""
    digest = hashlib.sha256()
    size = 0
    timeout = httpx.Timeout(120.0, connect=30.0)
    with httpx.Client(follow_redirects=True, timeout=timeout) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            with dest.open("wb") as fh:
                for chunk in resp.iter_bytes(_CHUNK):
                    fh.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
    got = digest.hexdigest()
    if got != sha256:
        raise ValueError(f"sha256 mismatch: expected {sha256}, got {got}")
    return size


def _extract(archive: Path, dest: Path) -> Path:
    """Unpack a tar or zip archive into `dest`; returns the content directory,
    which is the archive's single top directory when it has one."""
    if archive.name.endswith(".zip") or zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                target = (dest / info.filename).resolve()
                if not target.is_relative_to(dest.resolve()):
                    raise ValueError(f"archive member {info.filename!r} leaves the directory")
            zf.extractall(dest)
    else:
        with tarfile.open(archive) as tf:
            # The "data" filter refuses absolute paths, '..', links out of
            # dest and device files.
            tf.extractall(dest, filter="data")  # noqa: S202
    children = list(dest.iterdir())
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return dest


def install(font: SoundFont) -> None:
    """Download, check and unpack one registry entry into SOUNDFONTS_DIR."""
    config.SOUNDFONTS_DIR.mkdir(parents=True, exist_ok=True)
    work = config.SOUNDFONTS_DIR / f".{font.name}.part"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    try:
        blob = work / "download"
        t0 = time.monotonic()
        log.info("soundfont download start", extra={"soundfont": font.name})
        size = _fetch(font.url, blob, font.sha256)
        content = work / "content"
        content.mkdir()
        if _is_archive(font.url):
            content = _extract(blob, content)
            blob.unlink()
        else:
            blob.rename(content / PurePosixPath(urlparse(font.url).path).name)
        missing = [
            rel
            for rel in ([font.file] if font.type == "sf2" and font.file else [])
            + sorted(set(font.programs.values()) | ({font.drums} - {""}))
            if not (content / rel).is_file()
        ]
        if missing:
            raise ValueError(f"the download lacks {missing}")
        (content / _MARKER).write_text(font.sha256 + "\n", encoding="utf-8")
        dest = font.root
        if dest.exists():
            shutil.rmtree(dest)
        content.rename(dest)
        log.info(
            "soundfont download done",
            extra={
                "soundfont": font.name,
                "bytes": size,
                "seconds": round(time.monotonic() - t0, 1),
            },
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def download(names: list[str]) -> int:
    """Install the named registry entries ("all" for every URL entry) that are
    not installed yet. Returns how many failed; a failure is logged and the
    rest still run."""
    reg = registry()
    if names == ["all"]:
        fonts = [f for f in reg.soundfonts.values() if f.url]
    else:
        fonts = [reg.soundfonts[n] for n in names]
    failed = 0
    for font in fonts:
        if font.installed():
            log.info("soundfont already installed", extra={"soundfont": font.name})
            continue
        try:
            install(font)
        except Exception:  # noqa: BLE001
            # The server still starts; the font reports installed: false.
            log.exception("soundfont download failed", extra={"soundfont": font.name})
            failed += 1
    return failed


def main(argv: list[str]) -> int:
    from .logging import configure

    configure()
    if argv[1:] != ["download"]:
        log.error("usage: python3 -m audiolla.soundfonts download")
        return 2
    registry()
    if not config.SOUNDFONTS_DOWNLOAD:
        log.info("AUDIOLLA_SOUNDFONTS_DOWNLOAD is empty; nothing to download")
        return 0
    failed = download(config.SOUNDFONTS_DOWNLOAD)
    if failed:
        log.warning("soundfont downloads failed", extra={"failed": failed})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
