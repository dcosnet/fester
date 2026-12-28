"""The BTC markers: written as BTC.sh writes them, and read back."""

import os
import shutil
import struct
import subprocess

import pytest

from backend.toolchain import btc

LABEL = "DCOSNET-HASWELL-EP-AVX2-LTO"
TOKEN = "00112233445566778899aabbccddeeff"
TEXT = f"Org: dcos.net|K:7.4|Arch:haswell-ep|Label:{LABEL}|Step:gcc|SigTier:poly|Sig:{TOKEN}"

needs_tools = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("gcc", "as", "objcopy", "strip")),
    reason="needs gcc and binutils")


def run(*cmd):
    subprocess.run([str(c) for c in cmd], check=True, capture_output=True)


@pytest.fixture
def program(tmp_path):
    src = tmp_path / "t.c"
    src.write_text("int main(void) { return 0; }\n")
    run("gcc", "-g", "-o", tmp_path / "t", src)
    return tmp_path / "t"


@needs_tools
def test_note_matches_assembler(tmp_path):
    """The section bytes are those BTC.sh's assembler source gives."""
    src = tmp_path / "n.s"
    src.write_text(
        '.section .note.BTC,"a",%note\n.long 2f - 1f\n.long 4f - 3f\n.long 0xB7C\n'
        f'1: .asciz "DCOSNET"\n2: .align 4\n3: .ascii "{TEXT}"\n4: .align 4\n')
    run("as", "-o", tmp_path / "n.o", src)
    run("objcopy", "-O", "binary", "--only-section=.note.BTC", tmp_path / "n.o", tmp_path / "n.bin")
    assert btc._encode_note(TEXT, "<") == (tmp_path / "n.bin").read_bytes()


@needs_tools
@pytest.mark.parametrize("strip", ["0", "1"])
def test_stamp_round_trip(program, tmp_path, monkeypatch, strip):
    monkeypatch.setenv("BTC_STRIP_MODE", strip)
    (tmp_path / ".btc-salt").write_text(TOKEN + "\n")
    for _ in range(2):  # stamping twice replaces the note
        done = btc.apply_btc_stamp(str(program), "gcc", LABEL, arch="haswell-ep",
                                   btc_root=str(tmp_path), manifest={"kernel": "7.4"})
        assert done["success"], done
        assert done["stripped"] == (strip == "1")
    run(program)
    seen = btc.verify_btc_stamp(str(program))
    assert seen["has_note"]
    assert [seen[k] for k in ("org", "kernel", "arch", "label", "step", "sig_tier", "sig_token")] == [
        "dcos.net", "7.4", "haswell-ep", LABEL, "gcc", "poly", TOKEN]
    if not seen["has_xattr"]:
        pytest.skip("no user attributes on this filesystem")
    assert seen["identity"] == f"BTC-{LABEL}-7.4-poly"
    assert seen["valid"]
    with open(program, "ab") as f:
        f.write(b"x")
    assert not btc.verify_btc_stamp(str(program))["valid"]


@needs_tools
def test_reads_old_notes(program, tmp_path):
    """Old tools stored the assembled object, owner "BTC", other step names."""
    text = "Org: dcos.net|K:7.1|Arch:haswell|Label:DCOSNET-HASWELL-AVX2-LTO|Stage:make"
    src = tmp_path / "o.s"
    src.write_text(f'.section .note.BTC,"a",@note\n.long 4\n.long 2f - 1f\n.long 1\n'
                   f'.asciz "BTC"\n1: .asciz "{text}"\n2: .align 4\n')
    run("as", "-o", tmp_path / "o.o", src)
    run("objcopy", "--add-section", f".note.BTC={tmp_path / 'o.o'}", program, tmp_path / "old")
    seen = btc.verify_btc_stamp(str(tmp_path / "old"))
    assert (seen["has_note"], seen["kernel"], seen["step"]) == (True, "7.1", "make")


@needs_tools
def test_unstamped_program(program):
    seen = btc.verify_btc_stamp(str(program))
    assert not seen["has_note"] and not seen["has_xattr"] and not seen["valid"]


def test_other_files(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("Label: this is not a stamp")
    assert not btc.verify_btc_stamp(str(path))["has_note"]
    assert btc.apply_btc_stamp(str(path), "make", LABEL)["error"] == "not an ELF file"
    assert path.read_text() == "Label: this is not a stamp"


@pytest.mark.parametrize("end", ["<", ">"])
def test_byte_order_and_damage(end):
    note = btc._encode_note(TEXT, end)
    assert btc._decode_note(note, end)["sig_token"] == TOKEN
    for size in range(len(note) - 3):
        assert btc._decode_note(note[:size], end) == {}
    assert btc._decode_note(struct.pack(end + "II", 0xFFFFFFFF, 0xFFFFFFFF) + note[8:], end) == {}


def test_signature_order(tmp_path):
    assert btc.btc_signature(str(tmp_path)) == ("none", "")
    (tmp_path / ".btc-salt").write_text("salt\n")
    assert btc.btc_signature(str(tmp_path)) == ("poly", "salt")
    sealed = {"sig_tier": "tpm", "sig_token_preview": "tpm:0123456789ab..."}
    assert btc.btc_signature(str(tmp_path), sealed) == ("tpm", "tpm:0123456789ab")
    (tmp_path / ".btc-cluster-token").write_text("abc\n")
    assert btc.btc_signature(str(tmp_path), sealed) == ("cluster", "abc")


@pytest.mark.parametrize("label, family, target, isa, cross", [
    ("DCOSNET-HASWELL-AVX2-LTO", "haswell", "haswell", "avx2", "0"),
    (LABEL, "haswell-ep", "haswell-ep", "avx2", "0"),
    ("DCOSNET-ATOM-GOLDMONT-SSE4_2-LTO", "atom-goldmont", "atom-goldmont", "sse4_2", "0"),
    ("DCOSNET-MIPS-MIPSELR2-MIPS32-CROSS", "mips", "mipselr2", "mips32", "1"),
    ("DCOSNET-AMD-APU-APU-ZN1-AVX2-CROSS", "amd-apu", "apu-zn1", "avx2", "1"),
])
def test_labels(label, family, target, isa, cross):
    got = btc._parse_sys_label(label)
    assert (got["family"], got["target_id"], got["isa"], got["cross"]) == (family, target, isa, cross)


def test_unknown_label():
    assert btc._parse_sys_label("SOMETHING-ELSE") == {"full": "SOMETHING-ELSE"}
