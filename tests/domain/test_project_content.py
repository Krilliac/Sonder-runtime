"""Content sniffing and content_hash (design section 5.3 / B2 / NB18)."""

from __future__ import annotations

import hashlib
import json

import pytest

from sonder_runtime.domain.projects import content as C


@pytest.mark.parametrize(
    ("data", "kind"),
    [
        (b"MZ\x90\x00\x03", "pe"),
        (b"MZ", "pe"),
        (b"\x7fELF\x02\x01", "elf"),
        (b"\xfe\xed\xfa\xce....", "macho"),
        (b"\xfe\xed\xfa\xcf....", "macho"),
        (b"\xce\xfa\xed\xfe....", "macho"),
        (b"\xcf\xfa\xed\xfe....", "macho"),
        (b"\xca\xfe\xba\xbe\x00\x00\x00\x02", "cafebabe"),  # fat Mach-O, 2 archs
        (b"\xca\xfe\xba\xbe\x00\x00\x00\x34", "cafebabe"),  # Java class file: refused too, no heuristic
        (b"\xca\xfe\xba\xbe", "cafebabe"),
        (b"\xca\xfe\xba\xbf\x00\x00\x00\x02", "macho"),  # fat64
        (b"L\x00\x00\x00\x01\x14\x02\x00", "lnk"),
    ],
)
def test_sniff_executables(data: bytes, kind: str) -> None:
    assert C.sniff_executable(data) == kind


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"M",
        b"hello",
        b"<!doctype html>",
        b"L\x00",
        b"mz",
    ],
)
def test_sniff_passes_non_executables(data: bytes) -> None:
    assert C.sniff_executable(data) is None


def test_check_content_refuses_executable_whatever_the_extension() -> None:
    for name in ("notes.txt", "logo.png", "run.js", "x"):
        res = C.check_content(name, b"MZ\x90\x00")
        assert not res.ok
        assert res.code == "executable_content"
        assert "PE" in res.reason or "executable" in res.reason
        assert name in res.reason


def test_check_content_text_must_be_utf8() -> None:
    assert C.check_content("a.js", "caf\u00e9".encode("utf-8")).ok
    bad = C.check_content("a.js", b"\xff\xfe\x00bad")
    assert not bad.ok and bad.code == "not_utf8"
    assert C.check_content("a.js", b"").ok


def test_binary_assets_by_extension() -> None:
    assert C.is_binary_path("img/Logo.PNG")
    assert C.is_binary_path("a.woff2")
    assert C.is_binary_path("s.ogg")
    assert not C.is_binary_path("a.js")
    assert not C.is_binary_path("README")
    assert C.check_content("a.png", b"\x89PNG\r\n\x1a\n\xff\xff").ok
    assert C.check_content("a.svg", b"<svg/>").ok  # svg is text, utf-8 enforced
    assert not C.is_binary_path("a.svg")


def test_binary_asset_executable_still_refused() -> None:
    assert C.check_content("a.png", b"\x7fELF....").code == "executable_content"


def _hash(files, **kw):
    return C.compute_content_hash(files, **kw)


def test_hash_is_order_independent_and_documented_encoding() -> None:
    files = [("b.txt", b"two"), ("a/x.txt", b"one")]
    res = _hash(files)
    assert res.ok and res.file_count == 2 and res.total_bytes == 6
    assert res.content_hash == _hash(list(reversed(files))).content_hash

    h = hashlib.sha256()
    h.update(b"sonder-project-content/1\n")
    h.update(b"files\n")
    for rel, data in (("a/x.txt", b"one"), ("b.txt", b"two")):
        h.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(data).hexdigest().encode("ascii") + b"\0" + str(len(data)).encode("ascii") + b"\n")
    h.update(b"launch\n\x00")
    h.update(b"root\n\x00")
    assert res.content_hash == h.hexdigest()


def test_hash_changes_with_content_name_size() -> None:
    base = _hash([("a.txt", b"x")]).content_hash
    assert _hash([("a.txt", b"y")]).content_hash != base
    assert _hash([("b.txt", b"x")]).content_hash != base
    assert _hash([("a.txt", b"x"), ("c.txt", b"")]).content_hash != base


def test_hash_includes_launch_plan_and_real_path() -> None:
    f = [("a.txt", b"x")]
    plain = _hash(f).content_hash
    with_plan = _hash(f, launch_plan={"exe": "C:\\py\\python.exe", "argv": ["a"]}).content_hash
    assert with_plan != plain
    reordered = _hash(f, launch_plan={"argv": ["a"], "exe": "C:\\py\\python.exe"}).content_hash
    assert reordered == with_plan  # canonical JSON: sorted keys
    assert _hash(f, real_path="D:\\p").content_hash != _hash(f, real_path="D:\\q").content_hash
    assert json.loads(C.canonical_json({"b": 1, "a": "\u00e9"})) == {"a": "\u00e9", "b": 1}
    assert C.canonical_json({"b": 1, "a": "\u00e9"}) == '{"a":"\\u00e9","b":1}'


def test_hash_covers_every_file_including_sonder_dirs() -> None:
    base = _hash([("a.py", b"1")]).content_hash
    extras = (
        "bin/game.exe",
        "src/__pycache__/a.cpython-312.pyc",
        "sonder-project.json",
        "obj/x.o",
        "node_modules/p/i.js",
        ".sonder/stage2.py",
        ".SONDER/y",
        ".ſonder/z",  # long s: a different directory on NTFS
        "pkg/.sonder/p.js",
    )
    for extra in extras:
        res = _hash([("a.py", b"1"), (extra, b"z")])
        assert res.content_hash != base, extra
        assert res.file_count == 2, extra


def test_links_under_sonder_dir_are_flagged() -> None:
    spec = C.FileSpec
    for rel in (".sonder/l.py", ".SONDER/l.py", ".ſonder/l.py"):
        res = _hash([spec("a.txt", size=1), spec(rel, size=1, is_link=True)], reader=lambda r: b"x")
        assert not res.ok and res.links == (rel,), rel
        res = _hash([spec(rel, size=1, nlink=2)], reader=lambda r: b"x")
        assert res.links == (rel,)


def test_no_ambiguity_between_launch_plan_and_real_path() -> None:
    f = [("a.txt", b"x")]
    one = _hash(f, launch_plan="X\nroot\nY", real_path=None).content_hash
    two = _hash(f, launch_plan="X", real_path="Y\nroot\n-").content_hash
    assert one != two
    assert _hash(f, real_path=None).content_hash != _hash(f, real_path="-").content_hash
    assert _hash(f, launch_plan=None).content_hash != _hash(f, launch_plan="-").content_hash


def test_control_character_file_names_give_a_refusal_not_an_exception() -> None:
    for name in ("a\u2028b.txt", "a\u0085b.txt", "a\u2029b", "a\nb", "a\x00b"):
        res = _hash([("ok.txt", b"1"), (name, b"x")])
        assert not res.ok
        assert res.content_hash == ""
        assert "file name" in res.refusal
    res = _hash([C.FileSpec("a\u2028b.txt", size=1)], reader=lambda r: b"x")
    assert not res.ok and res.content_hash == ""


def test_links_and_hard_links_are_flagged() -> None:
    spec = C.FileSpec
    files = [spec("a.txt", size=1), spec("l.txt", size=1, is_link=True), spec("h.txt", size=1, nlink=2)]
    res = _hash(files, reader=lambda rel: b"x")
    assert not res.ok
    assert res.links == ("h.txt", "l.txt")
    assert res.refusal == "project contains links or hard links"
    assert res.content_hash  # still computed for display; verify and Play must refuse on `ok`


def test_too_many_files_or_bytes_refuse_before_reading() -> None:
    read: list[str] = []

    def reader(rel: str) -> bytes:
        read.append(rel)
        return b"x"

    many = [C.FileSpec(f"f{i}.txt", size=1) for i in range(5)]
    res = _hash(many, reader=reader, max_files=4)
    assert not res.ok and res.content_hash == ""
    assert res.refusal == "project folder too large to fingerprint"
    assert read == []
    big = [C.FileSpec("a.bin", size=600), C.FileSpec("b.bin", size=600)]
    res = _hash(big, reader=reader, max_bytes=1000)
    assert res.content_hash == "" and res.refusal == "project folder too large to fingerprint"
    assert read == []


def test_reader_is_used_for_filespecs_and_must_match_size() -> None:
    res = _hash([C.FileSpec("a.txt", size=3)], reader=lambda rel: b"abc")
    assert res.ok
    assert res.content_hash == _hash([("a.txt", b"abc")]).content_hash
    with pytest.raises(ValueError):
        _hash([C.FileSpec("a.txt", size=3)], reader=lambda rel: b"abcd")
    with pytest.raises(ValueError):
        _hash([C.FileSpec("a.txt", size=3)])  # no reader


def test_hash_rejects_bad_relpaths_and_duplicates() -> None:
    for bad in ("a\\b.txt", "/abs", "../x", "a//b"):
        with pytest.raises(ValueError):
            _hash([(bad, b"x")])
    with pytest.raises(ValueError):
        _hash([("a.txt", b"x"), ("a.txt", b"y")])


def test_hash_does_not_normalise_or_fold_names() -> None:
    assert _hash([("A.txt", b"x")]).content_hash != _hash([("a.txt", b"x")]).content_hash
    assert _hash([("caf\u00e9", b"x")]).content_hash != _hash([("cafe\u0301", b"x")]).content_hash


def test_sha256_helper() -> None:
    assert C.sha256_hex(b"abc") == hashlib.sha256(b"abc").hexdigest()
