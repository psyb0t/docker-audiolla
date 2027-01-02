"""Unit tests for the SoundFont registry, staged SFZ checks and downloads."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from audiolla import soundfonts
from audiolla.soundfonts import Registry, SoundFont, SoundFontError

_ROOT = Path(__file__).resolve().parent.parent
_SHA = "a" * 64


def _write(tmp_path: Path, fonts: dict, default: str = "") -> Path:
    path = tmp_path / "soundfonts.json"
    body: dict = {"soundfonts": fonts}
    if default:
        body["default"] = default
    path.write_text(json.dumps(body))
    return path


@pytest.fixture
def settings(monkeypatch, tmp_path):
    """Isolate the settings and the cached registry for one test."""
    monkeypatch.setattr(soundfonts.config, "DEFAULT_SOUNDFONT", "")
    monkeypatch.setattr(soundfonts.config, "SOUNDFONT_PATH", "")
    monkeypatch.setattr(soundfonts.config, "SOUNDFONTS_DOWNLOAD", [])
    monkeypatch.setattr(soundfonts.config, "SOUNDFONTS_DIR", tmp_path / "soundfonts")
    monkeypatch.setattr(soundfonts, "_REGISTRY", None)
    return soundfonts.config


def _use(monkeypatch, reg: Registry) -> None:
    monkeypatch.setattr(soundfonts, "_REGISTRY", reg)


# ── the shipped registry ─────────────────────────────────────────────────────


def test_shipped_registry_loads_with_musescore_as_default():
    reg = soundfonts.load_registry(_ROOT / "soundfonts.json")
    assert reg.default == "musescore-general"
    assert reg.soundfonts["musescore-general"].type == "sf2"
    assert reg.soundfonts["fluidr3-gm"].path == "/usr/share/sounds/sf2/FluidR3_GM.sf2"
    for name in ("generaluser-gs", "vsco2-ce", "sonatina", "salamander-piano"):
        font = reg.soundfonts[name]
        assert font.url.startswith("https://") and len(font.sha256) == 64
    assert reg.soundfonts["vsco2-ce"].drums == "GM-StylePerc.sfz"
    assert reg.soundfonts["salamander-piano"].programs == {
        p: "Salamander Grand Piano V3.sfz" for p in range(8)
    }


# ── entry checks ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "entry, message",
    [
        ({"type": "sf3", "path": "/a.sf2"}, "'type' must be one of"),
        ({"type": "sf2"}, "exactly one of 'path' or 'url'"),
        ({"type": "sf2", "path": "/a.sf2", "url": "https://x/a.sf2"}, "exactly one"),
        ({"type": "sf2", "path": "a.sf2"}, "must be absolute"),
        ({"type": "sf2", "url": "https://x/a.sf2"}, "needs 'sha256'"),
        ({"type": "sf2", "url": "ftp://x/a.sf2", "sha256": _SHA}, "http or https"),
        ({"type": "sf2", "path": "/a.sf2", "sha256": _SHA}, "only applies to a 'url'"),
        ({"type": "sf2", "url": "https://x/a.tar.gz", "sha256": _SHA}, "needs 'file'"),
        ({"type": "sf2", "path": "/a.sf2", "programs": {"0": "a.sfz"}}, "only apply to an sfz"),
        ({"type": "sfz", "path": "/lib"}, "needs 'programs', 'drums'"),
        ({"type": "sfz", "path": "/lib", "programs": {"128": "a.sfz"}}, "program key '128'"),
        ({"type": "sfz", "path": "/lib", "programs": {"7-3": "a.sfz"}}, "program key '7-3'"),
        ({"type": "sfz", "path": "/lib", "programs": {"0-4": "a.sfz", "3": "b.sfz"}},
         "program 3 is mapped twice"),
        ({"type": "sfz", "path": "/lib", "programs": {"0": "../a.sfz"}}, "relative path"),
        ({"type": "sfz", "path": "/lib", "drums": "/etc/kit.sfz"}, "relative path"),
        ({"type": "sf2", "path": "/a.sf2", "colour": "red"}, "unknown keys"),
    ],
)
def test_bad_entries_stop_loading(tmp_path, entry, message):
    with pytest.raises(ValueError, match=message):
        soundfonts.load_registry(_write(tmp_path, {"font": entry}))


def test_bad_name_stops_loading(tmp_path):
    with pytest.raises(ValueError, match="name must be lowercase"):
        soundfonts.load_registry(_write(tmp_path, {"My Font": {"type": "sf2", "path": "/a"}}))


def test_default_must_name_an_entry(tmp_path):
    path = _write(tmp_path, {"a": {"type": "sf2", "path": "/a.sf2"}}, default="b")
    with pytest.raises(ValueError, match="'default' 'b'"):
        soundfonts.load_registry(path)


def test_not_json_stops_loading(tmp_path):
    path = tmp_path / "soundfonts.json"
    path.write_text("{nope")
    with pytest.raises(ValueError, match="not valid JSON"):
        soundfonts.load_registry(path)


def test_program_ranges_expand(tmp_path):
    path = _write(tmp_path, {"lib": {
        "type": "sfz", "path": "/lib", "programs": {"0-2": "piano.sfz", "40": "violin.sfz"},
    }})
    font = soundfonts.load_registry(path).soundfonts["lib"]
    assert font.programs == {0: "piano.sfz", 1: "piano.sfz", 2: "piano.sfz", 40: "violin.sfz"}


# ── settings that name entries ───────────────────────────────────────────────

_REG = Registry(
    soundfonts={
        "local": SoundFont(name="local", type="sf2", path="/a.sf2"),
        "remote": SoundFont(name="remote", type="sf2", url="https://x/r.sf2", sha256=_SHA),
    },
    default="local",
)


@pytest.mark.parametrize(
    "setting, value, message",
    [
        ("DEFAULT_SOUNDFONT", "missing", "AUDIOLLA_DEFAULT_SOUNDFONT='missing'"),
        ("SOUNDFONTS_DOWNLOAD", ["missing"], "names 'missing'"),
        ("SOUNDFONTS_DOWNLOAD", ["local"], "nothing to download"),
        ("SOUNDFONTS_DOWNLOAD", ["all", "remote"], "'all' cannot be combined"),
    ],
)
def test_settings_are_checked_against_the_registry(settings, monkeypatch, setting, value,
                                                   message):
    monkeypatch.setattr(settings, setting, value)
    with pytest.raises(ValueError, match=message):
        soundfonts.check_settings(_REG)


def test_accepted_download_settings(settings, monkeypatch):
    for value in (["all"], ["remote"], []):
        monkeypatch.setattr(settings, "SOUNDFONTS_DOWNLOAD", value)
        soundfonts.check_settings(_REG)


def test_missing_registry_file_at_the_default_path_is_empty(settings, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "SOUNDFONTS_FILE", tmp_path / "absent.json")
    assert soundfonts.registry().soundfonts == {}
    assert soundfonts.default_font() is None


# ── the default font ─────────────────────────────────────────────────────────


def test_default_comes_from_the_registry(settings, monkeypatch):
    _use(monkeypatch, _REG)
    assert soundfonts.default_font().name == "local"


def test_default_setting_wins_over_the_registry(settings, monkeypatch):
    _use(monkeypatch, _REG)
    monkeypatch.setattr(settings, "DEFAULT_SOUNDFONT", "remote")
    monkeypatch.setattr(settings, "SOUNDFONT_PATH", "/legacy.sf2")
    assert soundfonts.default_font().name == "remote"


def test_legacy_path_wins_over_the_registry_default(settings, monkeypatch):
    _use(monkeypatch, _REG)
    monkeypatch.setattr(settings, "SOUNDFONT_PATH", "/legacy.sf2")
    font = soundfonts.default_font()
    assert font.name == soundfonts.LEGACY_NAME
    assert font.sf2_file() == Path("/legacy.sf2")


def test_listing_reports_the_default_and_installed_state(settings, monkeypatch, tmp_path):
    sf2 = tmp_path / "a.sf2"
    sf2.write_bytes(b"RIFF")
    reg = Registry(soundfonts={
        "here": SoundFont(name="here", type="sf2", path=str(sf2)),
        "gone": SoundFont(name="gone", type="sf2", path=str(tmp_path / "gone.sf2")),
    }, default="here")
    _use(monkeypatch, reg)
    listing = soundfonts.listing()
    assert listing["default"] == "here"
    assert [(f["name"], f["installed"]) for f in listing["soundfonts"]] == [
        ("here", True), ("gone", False),
    ]


def test_get_refuses_unknown_and_missing_fonts(settings, monkeypatch):
    _use(monkeypatch, _REG)
    with pytest.raises(SoundFontError, match="unknown soundfont 'nope'"):
        soundfonts.get("nope")
    with pytest.raises(SoundFontError, match="is missing"):
        soundfonts.get("local")
    with pytest.raises(SoundFontError, match="AUDIOLLA_SOUNDFONTS_DOWNLOAD"):
        soundfonts.get("remote")


# ── files and instruments ────────────────────────────────────────────────────


def test_from_file_makes_one_sfz_instrument_play_everything(tmp_path):
    font = soundfonts.from_file("staged:x", tmp_path / "kit.sfz")
    assert font.type == "sfz"
    assert font.instrument(0, 0) == tmp_path / "kit.sfz"
    assert font.instrument(3, 127) == tmp_path / "kit.sfz"
    assert font.instrument(9, 0) == tmp_path / "kit.sfz"
    assert soundfonts.from_file("staged:y", tmp_path / "gm.sf3").type == "sf2"


def test_instrument_uses_programs_and_the_drum_kit(tmp_path):
    font = SoundFont(name="lib", type="sfz", path=str(tmp_path),
                     programs={40: "violin.sfz"}, drums="kit.sfz")
    assert font.instrument(0, 40) == tmp_path / "violin.sfz"
    assert font.instrument(0, 41) is None
    assert font.instrument(9, 40) == tmp_path / "kit.sfz"


@pytest.mark.parametrize("raw, expected", [
    (None, {}),
    ({"0": "a", "15": "b"}, {0: "a", 15: "b"}),
])
def test_channel_map(raw, expected):
    assert soundfonts.channel_map(raw) == expected


@pytest.mark.parametrize("raw", [{"16": "a"}, {"x": "a"}, {"-1": "a"}, {"2": ""}])
def test_channel_map_refuses_bad_entries(raw):
    with pytest.raises(SoundFontError, match="channel_soundfonts"):
        soundfonts.channel_map(raw)


# ── staged SFZ files ─────────────────────────────────────────────────────────


def _sfz(root: Path, text: str, name: str = "inst/piano.sfz") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_staged_sfz_with_samples_in_staging_passes(tmp_path):
    _sfz(tmp_path, "<region> sample=b.wav", "inst/parts/extra.sfz")
    sfz = _sfz(tmp_path, (
        "// a piano\n#define $EXT wav\n<control> default_path=samples\\\n"
        "<region> sample=c4.$EXT lokey=0 hikey=127 <region> sample=*sine\n"
        '#include "parts/extra.sfz"\n'
    ))
    soundfonts.check_staged_sfz(sfz, tmp_path)


@pytest.mark.parametrize("text, message", [
    ("<region> sample=../../etc/passwd", "points outside"),
    ("<region> sample=/etc/passwd", "absolute path"),
    ("<region> sample=C:\\\\x.wav", "absolute path"),
    ("<control> default_path=../../../ <region> sample=a.wav", "outside"),
    ('#include "../../secret.sfz"', "points outside"),
    ("#define $UP ../../..\n<region> sample=$UP/etc/passwd", "points outside"),
])
def test_staged_sfz_reaching_outside_staging_is_refused(tmp_path, text, message):
    root = tmp_path / "files"
    sfz = _sfz(root, text)
    with pytest.raises(SoundFontError, match=message):
        soundfonts.check_staged_sfz(sfz, root)


def test_staged_sfz_include_is_checked_too(tmp_path):
    root = tmp_path / "files"
    _sfz(root, "<region> sample=../../../../etc/passwd", "inst/evil.sfz")
    sfz = _sfz(root, '#include "evil.sfz"')
    with pytest.raises(SoundFontError, match="points outside"):
        soundfonts.check_staged_sfz(sfz, root)


def test_staged_sfz_define_from_an_include_applies_to_later_lines(tmp_path):
    """sfizz reads an #include in place, so its #define holds for the lines after it."""
    root = tmp_path / "files"
    _sfz(root, "#define $UP ../../../..", "inst/defs.sfz")
    sfz = _sfz(root, '#include "defs.sfz"\n<region> sample=$UP/etc/passwd')
    with pytest.raises(SoundFontError, match="points outside"):
        soundfonts.check_staged_sfz(sfz, root)


def test_staged_sfz_include_cycle_is_refused(tmp_path):
    sfz = _sfz(tmp_path, '#include "a.sfz"', "inst/a.sfz")
    with pytest.raises(SoundFontError, match="deeper than 16"):
        soundfonts.check_staged_sfz(sfz, tmp_path)


def test_staged_sfz_default_path_from_an_include_applies_to_later_lines(tmp_path):
    root = tmp_path / "files"
    _sfz(root, "<control> default_path=../", "inst/ctl.sfz")
    # inst/../etc is inside staging; inst/../../etc is not.
    sfz = _sfz(root, '#include "ctl.sfz"\n<region> sample=../etc/passwd')
    with pytest.raises(SoundFontError, match="points outside"):
        soundfonts.check_staged_sfz(sfz, root)


# ── downloads ────────────────────────────────────────────────────────────────


def _tarball(path: Path, members: dict[str, bytes], top: str = "lib-abc123") -> None:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in members.items():
            info = tarfile.TarInfo(f"{top}/{name}" if top else name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))


def _fake_fetch(source: Path):
    def fetch(url: str, dest: Path, sha256: str) -> int:
        dest.write_bytes(source.read_bytes())
        return dest.stat().st_size
    return fetch


def test_install_unpacks_an_sfz_archive_without_its_top_directory(settings, monkeypatch,
                                                                  tmp_path):
    archive = tmp_path / "lib.tar.gz"
    _tarball(archive, {"violin.sfz": b"<region> sample=v.wav", "v.wav": b"RIFF",
                       "kit.sfz": b"<region>"})
    monkeypatch.setattr(soundfonts, "_fetch", _fake_fetch(archive))
    font = SoundFont(name="lib", type="sfz", url="https://x/lib.tar.gz", sha256=_SHA,
                     programs={40: "violin.sfz"}, drums="kit.sfz")
    assert not font.installed()

    soundfonts.install(font)

    assert font.installed()
    assert (settings.SOUNDFONTS_DIR / "lib" / "violin.sfz").is_file()
    assert font.instrument(0, 40).is_file()
    assert not list(settings.SOUNDFONTS_DIR.glob(".*.part"))


def test_install_keeps_a_bare_sf2_under_its_file_name(settings, monkeypatch, tmp_path):
    src = tmp_path / "src.sf2"
    src.write_bytes(b"RIFFsfbk")
    monkeypatch.setattr(soundfonts, "_fetch", _fake_fetch(src))
    font = SoundFont(name="gm", type="sf2", url="https://x/dl/Big.sf2", sha256=_SHA)

    soundfonts.install(font)

    assert font.sf2_file() == settings.SOUNDFONTS_DIR / "gm" / "Big.sf2"
    assert font.sf2_file().read_bytes() == b"RIFFsfbk"
    assert font.installed()


def test_install_refuses_an_archive_missing_a_mapped_file(settings, monkeypatch, tmp_path):
    archive = tmp_path / "lib.tar.gz"
    _tarball(archive, {"violin.sfz": b""})
    monkeypatch.setattr(soundfonts, "_fetch", _fake_fetch(archive))
    font = SoundFont(name="lib", type="sfz", url="https://x/lib.tar.gz", sha256=_SHA,
                     programs={40: "violin.sfz", 42: "cello.sfz"})

    with pytest.raises(ValueError, match="cello.sfz"):
        soundfonts.install(font)
    assert not (settings.SOUNDFONTS_DIR / "lib").exists()
    assert not list(settings.SOUNDFONTS_DIR.glob(".*.part"))


def test_install_refuses_an_archive_that_escapes(settings, monkeypatch, tmp_path):
    archive = tmp_path / "lib.tar.gz"
    _tarball(archive, {"../../escape.sfz": b""}, top="")
    monkeypatch.setattr(soundfonts, "_fetch", _fake_fetch(archive))
    font = SoundFont(name="lib", type="sfz", url="https://x/lib.tar.gz", sha256=_SHA,
                     drums="escape.sfz")

    with pytest.raises(tarfile.TarError):
        soundfonts.install(font)
    assert not (tmp_path / "escape.sfz").exists()


def test_download_skips_installed_fonts_and_counts_failures(settings, monkeypatch, tmp_path):
    done = SoundFont(name="done", type="sf2", url="https://x/d.sf2", sha256=_SHA)
    (settings.SOUNDFONTS_DIR / "done").mkdir(parents=True)
    (settings.SOUNDFONTS_DIR / "done" / "d.sf2").write_bytes(b"RIFF")
    (settings.SOUNDFONTS_DIR / "done" / ".audiolla-sha256").write_text(_SHA + "\n")
    broken = SoundFont(name="broken", type="sf2", url="https://x/b.sf2", sha256=_SHA)
    _use(monkeypatch, Registry(soundfonts={"done": done, "broken": broken}))
    calls = []

    def fail(font):
        calls.append(font.name)
        raise ValueError("sha256 mismatch")

    monkeypatch.setattr(soundfonts, "install", fail)
    assert soundfonts.download(["all"]) == 1
    assert calls == ["broken"]


def test_fetch_refuses_a_wrong_sha256(monkeypatch, tmp_path):
    import httpx

    def handler(request):
        return httpx.Response(200, content=b"not the font")

    real_client = httpx.Client
    monkeypatch.setattr(
        soundfonts.httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    with pytest.raises(ValueError, match="sha256 mismatch"):
        soundfonts._fetch("https://x/a.sf2", tmp_path / "a", _SHA)
