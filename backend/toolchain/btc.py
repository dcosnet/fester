"""BTC.sh (Build Tool Chain) integration for Fester.

BTC.sh produces a self-hosted, forensically-stamped GCC toolchain with:
  - .note.BTC ELF note section (Silicon Birth Certificate)
  - xattr stamps (user.btc.identity, .hash, .sig.tier, .sig.token)
  - Separated debug symbols with GNU debug links
  - Thermal + entropy sentinel during the build
  - Multi-architecture cross-compilation support (BTC-0.4.0+)

Supported target families (BTC-0.4.0+):
  x86_64: haswell, haswell-ep, broadwell, broadwell-ep,
          skylake, skylake-x, skylake-server,
          znver1, znver2, znver3, znver4,
          apu-zn1, apu-zn2, apu-zn3, apu-zn4,
          atom-silvermont, atom-goldmont, atom-tremont, atom-sierraforest
  mipsel: mipselr2 (MIPS32R2 LE, o32 ABI, musl)
  arm:    armv7 (Cortex-A NEON hard-float, musl)
  tilegx: tilegx (Tilera TILE-Gx72, musl)

This module allows Fester to:
  1. Detect BTC golden images on nodes (via manifest JSON or filename)
  2. Use BTC as a cross-compiler for the node's configured target
  3. Verify BTC forensic stamps on build outputs
  4. Pass BTC-aware build environments to executors
  5. Track BTC SYS_LABEL for cross-node provenance

The marker format is defined by BTC.sh (f_stamp_binary) and described in
"File Markers" in BTC.sh-Technical-Reference.md. sorcery-go reads and writes
the same format in pkg/toolchain/btcstamp.go. Change all three together.
"""

import hashlib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# SYS_LABEL parsing
# ---------------------------------------------------------------------------
# Native format: DCOSNET-{TARGET_ID}-{ISA}-LTO
#   Examples: DCOSNET-HASWELL-AVX2-LTO, DCOSNET-ATOM-GOLDMONT-SSE4_2-LTO
# Cross format:  DCOSNET-{FAMILY}-{TARGET_ID}-{ISA}-CROSS
#   Example: DCOSNET-MIPS-MIPSELR2-MIPS32-CROSS
# Target IDs and families may contain "-" (HASWELL-EP, AMD-APU), so the ISA
# tag is what the label is split on.
_SYS_LABEL_RE = re.compile(
    r"^DCOSNET-([A-Z0-9-]+)-(AVX2|AVX512|SSE4_2|NEON|MIPS32|TILE)-(LTO|CROSS)$"
)

# Architecture families of the BTC targets, longest first.
_FAMILIES = ("amd-apu", "intel", "amd", "atom", "mips", "arm", "tile")

# Golden image filename pattern
_GOLDEN_RE = re.compile(r"^(.+)-toolchain-golden\.tar\.xz$")

# Manifest filename pattern: {SYS_LABEL}-manifest.json
_MANIFEST_RE = re.compile(r"^(.+)-manifest\.json$")

# The .note.BTC note: owner, type, and the fields of its text.
_NOTE_SECTION = ".note.BTC"
_NOTE_OWNER = b"DCOSNET"
_NOTE_TYPE = 0xB7C
# Written by Fester up to 0.3.0, sorcery-go up to 1.2.1 and old BTC.sh
# releases. Still read, never written.
_OLD_NOTE_OWNER = b"BTC"

_NOTE_KEY_MAP = {
    "Org": "org",
    "K": "kernel",
    "Arch": "arch",
    "Label": "label",
    "SigTier": "sig_tier",
    "Sig": "sig_token",
}

# ISA flag table — maps ISA tag (uppercase) to compiler flags.
# Table-driven lookup replaces if/elif chains (PEP 868).
_ISA_FLAGS: Dict[str, str] = {
    "AVX2": " -mavx2",
    "AVX512": " -mavx512f -mavx512dq -mavx512vl -mavx512bw",
    "SSE4_2": " -msse4.2",
    "NEON": " -mfpu=neon -mfloat-abi=hard",
    "MIPS32": "",
    "TILE": "",
}

# Known x86_64 microarchitecture march values — these can be passed
# directly to -march=.  Non-x86 targets use their target_march from
# the manifest instead.
_KNOWN_MARCH = {
    "haswell", "broadwell", "sandybridge", "ivybridge", "skylake",
    "skylake-avx512", "skylake-server", "znver1", "znver2", "znver3",
    "znver4", "haswell-ep",
}


def _parse_sys_label(label: str) -> Dict[str, str]:
    """Parse a SYS_LABEL into its component parts.

    DCOSNET-HASWELL-EP-AVX2-LTO
      -> family=haswell-ep, target_id=haswell-ep, isa=avx2, opt=lto

    DCOSNET-MIPS-MIPSELR2-MIPS32-CROSS
      -> family=mips, target_id=mipselr2, isa=mips32, cross=1

    Returns a dict with keys: full, family, target_id, isa, opt, cross.
    A label in another format gives only "full".
    """
    m = _SYS_LABEL_RE.match(label)
    if not m:
        return {"full": label}
    target, isa, tail = (g.lower() for g in m.groups())
    family = target
    if tail == "cross":
        for name in _FAMILIES:
            if target.startswith(name + "-"):
                family, target = name, target[len(name) + 1:]
                break
    return {
        "full": label,
        "family": family,
        "target_id": target,
        "isa": isa,
        "opt": "" if tail == "cross" else tail,
        "cross": "1" if tail == "cross" else "0",
    }


def _run(cmd: list, timeout: int = 30) -> Tuple[int, str]:
    """Run a subprocess command, returning (rc, stdout+stderr).

    Any exception is caught and returned as rc=-1.
    """
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout + proc.stderr
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
        logger.debug("btc: command failed: %s -- %s", cmd, exc)
        return -1, ""


def _load_manifest(btc_root: str, sys_label: str) -> Optional[Dict[str, Any]]:
    """Try to load the BTC manifest JSON for a given SYS_LABEL.

    BTC 0.4.0+ writes a {SYS_LABEL}-manifest.json sidecar alongside the
    golden image.  This contains structured metadata (target_id, arch,
    clib, triple, cflags, etc.) that is more reliable than parsing
    filenames.

    Returns the parsed JSON dict, or None if not found.
    """
    manifest_path = Path(btc_root) / f"{sys_label}-manifest.json"
    if not manifest_path.is_file():
        return None
    try:
        with open(manifest_path, "r") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("btc: failed to load manifest %s: %s", manifest_path, exc)
        return None


# ---------------------------------------------------------------------------
# 1. probe_btc -- detect BTC on a node
# ---------------------------------------------------------------------------

def probe_btc(
    btc_root: str = "/opt/BTC",
    target_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """Check whether BTC is available on this node.

    Looks for ``*-toolchain-golden.tar.xz`` inside *btc_root*, parses
    the SYS_LABEL from the filename, and checks for the BTC.sh script.
    If a *target_filter* is given, only matches a golden image whose
    SYS_LABEL contains the filter string (useful for selecting a
    specific cross-compiler among multiple installed targets).

    If a manifest JSON is found, its structured fields are merged into
    the result (target_id, arch, clib, triple, cross_mode, etc.).

    Returns a dict:
        available    (bool)  - True if a golden image is found
        sys_label    (str)   - parsed SYS_LABEL, or empty string
        golden_image (str)   - absolute path of the golden tar.xz, or None
        btc_path     (str)   - absolute path of BTC.sh, or None
        arch         (str)   - base architecture (x86_64, arm, mipsel, tilegx)
        family       (str)   - architecture family from SYS_LABEL
        target_id    (str)   - BTC target identifier (haswell, znver3, armv7, etc.)
        isa          (str)   - ISA tag (avx2, avx512, neon, mips32, tile)
        opt          (str)   - optimisation tag (lto)
        cross        (str)   - "1" for cross-compile, "0" for native
        clib         (str)   - C library (glibc or musl), from manifest
        triple       (str)   - GCC target triple, from manifest
        target_march (str)   - -march value, from manifest
        manifest     (dict)  - full manifest JSON contents, or None
    """
    root = Path(btc_root)
    result: Dict[str, Any] = {
        "available": False,
        "sys_label": "",
        "golden_image": None,
        "btc_path": None,
        "arch": "",
        "family": "",
        "target_id": "",
        "isa": "",
        "opt": "",
        "cross": "0",
        "clib": "",
        "triple": "",
        "target_march": "",
        "manifest": None,
    }

    # Locate golden image(s) — if multiple exist, prefer one matching target_filter
    golden = None
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            m = _GOLDEN_RE.match(entry.name)
            if not m:
                continue
            label = entry.name[: -len("-toolchain-golden.tar.xz")]
            if target_filter:
                # Case-insensitive substring match against the full label
                if target_filter.lower() not in label.lower():
                    continue
            golden = entry
            break

    if golden is None:
        logger.debug("btc: no golden image found in %s", btc_root)
        return result

    result["golden_image"] = str(golden.resolve())

    # Parse SYS_LABEL from filename prefix
    label = golden.name[: -len("-toolchain-golden.tar.xz")]
    parsed = _parse_sys_label(label)
    result["sys_label"] = parsed["full"]
    result["family"] = parsed.get("family", "")
    result["target_id"] = parsed.get("target_id", "")
    result["isa"] = parsed.get("isa", "")
    result["opt"] = parsed.get("opt", "")
    result["cross"] = parsed.get("cross", "0")
    # For backward compat: "arch" used to hold the SYS_LABEL arch segment
    result["arch"] = parsed.get("family", "")

    # Try to load the manifest for richer metadata
    manifest = _load_manifest(btc_root, parsed["full"])
    if manifest:
        result["manifest"] = manifest
        result["clib"] = manifest.get("clib", "")
        result["triple"] = manifest.get("target_triple", "")
        result["target_march"] = manifest.get("target_march", "")
        result["target_id"] = manifest.get("target_id", result["target_id"])
        result["arch"] = manifest.get("target_arch", result["arch"])
        result["cross"] = str(int(manifest.get("cross_mode", result["cross"])))

    # Check for BTC.sh in common locations
    for candidate in [root / "BTC.sh", Path("/usr/bin/btc.sh"), Path("/usr/local/bin/BTC.sh")]:
        if candidate.is_file():
            result["btc_path"] = str(candidate.resolve())
            break

    if result["btc_path"]:
        result["available"] = True
    elif result.get("golden_image"):
        # Golden image exists but BTC.sh is not installed — BTC toolchain
        # is usable for builds but cannot be rebuilt.
        result["available"] = True
        logger.warning("btc: golden image found but BTC.sh is missing; "
                       "toolchain is usable but a rebuild is not available")
    else:
        logger.debug("btc: no golden image or BTC.sh found")

    return result


# ---------------------------------------------------------------------------
# 2. btc_build_env -- produce a BTC-aware environment dict
# ---------------------------------------------------------------------------

def _btc_sysroot(btc_root: str, sys_label: str) -> str:
    """Return the expected extracted sysroot path for a given SYS_LABEL.

    BTC.sh extracts the toolchain into the cleanroom during the build,
    then packages it.  After extraction, the sysroot lives at
    ``{btc_root}/{SYS_LABEL}-cleanroom/`` or wherever the operator
    extracted the golden image.
    """
    # Try the cleanroom path first (where BTC.sh builds it), then
    # a simple extraction path.
    cleanroom = os.path.join("/usr/src", f"{sys_label}-cleanroom")
    if os.path.isdir(cleanroom):
        return cleanroom
    return os.path.join(btc_root, sys_label)


def btc_build_env(
    project: Dict[str, Any],
    node_config: Dict[str, Any],
    btc_root: str = "/opt/BTC",
    target: Optional[str] = None,
) -> Dict[str, str]:
    """Return a BTC-aware build environment dictionary.

    If BTC is available on the node, CC/CXX point at the BTC
    cross-compiler inside the extracted sysroot and optimisation
    flags are derived from the SYS_LABEL or manifest metadata.
    If BTC is not available, falls back to standard ``ccache gcc`` / ``ccache g++``.

    For cross-compiled toolchains (BTC 0.4.0+), the compiler is named
    ``{triple}-gcc`` and ``{triple}-g++`` in the sysroot bin/ directory.

    The *target* parameter allows selecting a specific cross-compiler
    by target ID (e.g., "armv7") when multiple golden images exist.

    The returned env is intended to be merged *on top of* the
    ccache/distcc env produced by :func:`build_ccache_env`.
    """
    probe = probe_btc(btc_root, target_filter=target)
    env: Dict[str, str] = {}

    if probe["available"]:
        sysroot = _btc_sysroot(btc_root, probe["sys_label"])
        target_id = probe.get("target_id", "") or "native"
        triple = probe.get("triple", "")
        target_march = probe.get("target_march", "") or target_id

        # Determine the compiler binary names.
        # Cross-toolchains (BTC 0.4.0+) use {triple}-gcc naming.
        # Native toolchains use plain gcc/g++.
        bin_dir = os.path.join(sysroot, "bin")
        if os.path.isdir(bin_dir) and triple:
            gcc_path = os.path.join(bin_dir, f"{triple}-gcc")
            gxx_path = os.path.join(bin_dir, f"{triple}-g++")
            if not os.path.isfile(gcc_path):
                gcc_path = os.path.join(bin_dir, "gcc")
            if not os.path.isfile(gxx_path):
                gxx_path = os.path.join(bin_dir, "g++")
        elif os.path.isdir(bin_dir):
            gcc_path = os.path.join(bin_dir, "gcc")
            gxx_path = os.path.join(bin_dir, "g++")
            if not os.path.isfile(gcc_path):
                gcc_path = "gcc"
            if not os.path.isfile(gxx_path):
                gxx_path = "g++"
        else:
            gcc_path = "gcc"
            gxx_path = "g++"

        env["CC"] = gcc_path
        env["CXX"] = gxx_path

        # Select the correct march value.
        # For x86_64 microarchs, use the target_id or target_march directly.
        # For non-x86 targets, the manifest provides the correct -march value.
        march = target_march
        if march in _KNOWN_MARCH:
            pass  # Already a valid -march= value
        elif probe.get("target_march"):
            march = probe["target_march"]
        else:
            march = target_id

        # ISA-specific flags (table-driven lookup, PEP 868)
        isa_upper = probe.get("isa", "").upper()
        isa_flags = _ISA_FLAGS.get(isa_upper, "")

        # LTO flags
        opt = probe.get("opt", "").lower()
        lto_flags = " -flto -ffat-lto-objects" if opt == "lto" else ""

        # sysroot flag
        sysroot_flag = f" --sysroot={sysroot}" if os.path.isdir(sysroot) else ""

        env["CFLAGS"] = f"-O3 -march={march}{isa_flags}{lto_flags}{sysroot_flag} -pipe"
        env["CXXFLAGS"] = env["CFLAGS"]
        env["LDFLAGS"] = f"-Wl,-O1 -Wl,--as-needed{lto_flags}{sysroot_flag}"

        env["BTC_MODE"] = "1"
        env["BTC_SYS_LABEL"] = probe["sys_label"]
        env["BTC_TARGET_ID"] = target_id
        env["BTC_CROSS"] = probe.get("cross", "0")

        # Propagate C library info so executors can make informed decisions
        # (e.g., linking against -lcrypt for glibc vs. built-in for musl).
        clib = probe.get("clib", "")
        if clib:
            env["BTC_CLIB"] = clib

        # For cross-compiles, also set the target triple so executors
        # can use it for configure --host= and similar.
        if triple and probe.get("cross") == "1":
            env["BTC_TARGET_TRIPLE"] = triple
    else:
        # Fallback: standard ccache gcc
        env["CC"] = "ccache gcc"
        env["CXX"] = "ccache g++"
        env["BTC_MODE"] = "0"

    return env


# ---------------------------------------------------------------------------
# 3. verify_btc_stamp -- read forensic stamps from a binary
# ---------------------------------------------------------------------------

def _elf_section(data: bytes, wanted: str) -> Optional[bytes]:
    """Return the bytes of a section of an ELF image, or None."""
    try:
        wide = {1: False, 2: True}[data[4]]
        end = {1: "<", 2: ">"}[data[5]]
        if wide:
            shoff, = struct.unpack_from(end + "Q", data, 0x28)
            entsize, count, names = struct.unpack_from(end + "HHH", data, 0x3A)
        else:
            shoff, = struct.unpack_from(end + "I", data, 0x20)
            entsize, count, names = struct.unpack_from(end + "HHH", data, 0x2E)
        if not shoff:
            return None

        def header(i: int) -> Tuple[int, int, int, int, int]:
            base = shoff + i * entsize
            if wide:
                name, _, _, _, off, size, link = struct.unpack_from(end + "IIQQQQI", data, base)
            else:
                name, _, _, _, off, size, link = struct.unpack_from(end + "IIIIIII", data, base)
            return name, off, size, link, i

        # Files with very many sections keep the real numbers in header 0.
        if count == 0:
            count = header(0)[2]
        if names == 0xFFFF:
            names = header(0)[3]
        _, str_off, str_size, _, _ = header(names)
        table = data[str_off:str_off + str_size]
        for i in range(1, count):
            name, off, size, _, _ = header(i)
            if table[name:table.index(b"\0", name)] == wanted.encode():
                return data[off:off + size]
    except (KeyError, IndexError, ValueError, struct.error):
        pass
    return None


def _is_elf(path: str) -> bool:
    with open(path, "rb") as f:
        return f.read(4) == b"\x7fELF"


def _parse_note_text(text: str) -> Dict[str, str]:
    """Split "Org: dcos.net|K:7.4|..." into result fields.

    The build step always follows Label; it is taken by position because
    older tools gave the field other names.
    """
    fields: Dict[str, str] = {}
    step_next = False
    for part in text.rstrip("\0").split("|"):
        key, sep, value = part.partition(":")
        name = "step" if step_next else _NOTE_KEY_MAP.get(key.strip())
        if sep and name:
            fields[name] = value.strip()
            step_next = name == "label"
    return fields if fields.get("org") and fields.get("label") else {}


def _decode_note(data: bytes, end: str) -> Dict[str, str]:
    """Find the BTC note in the bytes of a .note.BTC section."""
    if data.startswith(b"\x7fELF"):
        # Old tools stored the whole assembled object in the section.
        inner = _elf_section(data, _NOTE_SECTION)
        if not inner or inner.startswith(b"\x7fELF"):
            return {}
        return _decode_note(inner, _byte_order(data))
    pos = 0
    while pos + 12 <= len(data):
        name_size, desc_size, kind = struct.unpack_from(end + "III", data, pos)
        desc_at = pos + 12 + (name_size + 3) // 4 * 4
        if desc_at + desc_size > len(data):
            break
        owner = data[pos + 12:pos + 12 + name_size].rstrip(b"\0")
        if (owner == _NOTE_OWNER and kind == _NOTE_TYPE) or owner == _OLD_NOTE_OWNER:
            fields = _parse_note_text(data[desc_at:desc_at + desc_size].decode("utf-8", "replace"))
            if fields:
                return fields
        pos = desc_at + (desc_size + 3) // 4 * 4
    return {}


def _byte_order(data: bytes) -> str:
    return ">" if data[5:6] == b"\x02" else "<"


def _read_note(path: str) -> Dict[str, str]:
    """Return the fields of a file's .note.BTC note, {} when it has none."""
    if not _is_elf(path):
        return {}
    with open(path, "rb") as f:
        data = f.read()
    section = _elf_section(data, _NOTE_SECTION)
    return _decode_note(section, _byte_order(data)) if section else {}


def _get_xattr(path: str, name: str) -> str:
    try:
        return os.getxattr(path, name).decode("utf-8", "replace").rstrip("\0")
    except OSError:
        return ""


def _file_sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify_btc_stamp(binary_path: str) -> Dict[str, Any]:
    """Read BTC forensic stamps from a compiled binary.

    Reads the ``.note.BTC`` section and the ``user.btc.*`` extended
    attributes, and checks the file's SHA-256 against ``user.btc.hash``.

    Returns a dict with:
        has_note  (bool)  - .note.BTC note was found
        has_xattr (bool)  - xattr stamps were found
        org       (str)   - organisation field, or empty
        kernel    (str)   - kernel version field, or empty
        arch      (str)   - BTC target ID, or empty
        label     (str)   - SYS_LABEL field, or empty
        step      (str)   - build step field, or empty
        sig_tier  (str)   - signature tier (cluster, tpm, poly), or empty
        sig_token (str)   - signature token, or empty
        identity  (str)   - user.btc.identity xattr value, or empty
        hash      (str)   - user.btc.hash xattr value, or empty
        valid     (bool)  - True if the computed SHA-256 matches the stamp
    """
    result: Dict[str, Any] = {
        "has_note": False,
        "has_xattr": False,
        "org": "",
        "kernel": "",
        "arch": "",
        "label": "",
        "step": "",
        "sig_tier": "",
        "sig_token": "",
        "identity": "",
        "hash": "",
        "valid": False,
    }

    if not os.path.isfile(binary_path):
        logger.debug("btc: verify: binary not found: %s", binary_path)
        return result

    try:
        note = _read_note(binary_path)
        result.update(note)
        result["has_note"] = bool(note)

        result["identity"] = _get_xattr(binary_path, "user.btc.identity")
        result["hash"] = _get_xattr(binary_path, "user.btc.hash")
        result["has_xattr"] = bool(result["identity"] or result["hash"])
        for field, name in (("sig_tier", "user.btc.sig.tier"),
                            ("sig_token", "user.btc.sig.token")):
            result[field] = result[field] or _get_xattr(binary_path, name)

        if result["hash"]:
            computed = _file_sha256(binary_path)
            result["valid"] = computed == result["hash"].removeprefix("sha256:")
            if not result["valid"]:
                logger.warning("btc: hash mismatch for %s: computed=%s stamp=%s",
                               binary_path, computed, result["hash"])
    except OSError as exc:
        logger.warning("btc: could not read %s: %s", binary_path, exc)

    return result


# ---------------------------------------------------------------------------
# 4. apply_btc_stamp -- write forensic stamps to a binary
# ---------------------------------------------------------------------------

def btc_signature(btc_root: str = "/opt/BTC",
                  manifest: Optional[Dict[str, Any]] = None) -> Tuple[str, str]:
    """Return this machine's signature tier and token.

    Same order as BTC.sh: cluster token, TPM seal, per-machine salt. The
    full TPM token is not stored on disk, so a sealed toolchain gives the
    preview from its manifest. ("none", "") when there is no signature.
    """
    def read(name: str) -> str:
        try:
            return (Path(btc_root) / name).read_text().strip()
        except OSError:
            return ""

    token = read(".btc-cluster-token")
    if token:
        return "cluster", token
    if manifest and manifest.get("sig_tier") == "tpm":
        return "tpm", str(manifest.get("sig_token_preview", "")).removesuffix("...")
    token = read(".btc-salt")
    return ("poly", token) if token else ("none", "")


def apply_btc_stamp(
    binary_path: str,
    step: str,
    sys_label: str,
    kernel_ver: str = "",
    arch: str = "haswell",
    btc_root: str = "/opt/BTC",
    manifest: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Write the BTC markers to a compiled binary, the way BTC.sh does.

    Replaces the ``.note.BTC`` note, optionally separates the debug
    symbols (when ``BTC_STRIP_MODE=1``), then hashes the final file and
    sets the extended attributes. *kernel_ver* defaults to the kernel in
    the toolchain's manifest, else the running one.

    Errors are logged as warnings but never cause the build to fail --
    stamping is a best-effort post-build enhancement.

    Returns a dict:
        success  (bool) - True if the note section was injected
        stripped (bool) - True if debug symbols were separated
        error    (str)  - error message, or empty on success
    """
    result: Dict[str, Any] = {
        "success": False,
        "stripped": False,
        "error": "",
    }

    if not os.path.isfile(binary_path):
        result["error"] = f"binary not found: {binary_path}"
        logger.warning("btc: stamp: %s", result["error"])
        return result

    kernel_ver = kernel_ver or (manifest or {}).get("kernel", "") or os.uname().release
    tier, token = btc_signature(btc_root, manifest)
    text = (
        f"Org: dcos.net|K:{kernel_ver}|Arch:{arch}|Label:{sys_label}"
        f"|Step:{step}|SigTier:{tier}|Sig:{token}"
    )

    try:
        if not _is_elf(binary_path):
            result["error"] = "not an ELF file"
            logger.warning("btc: stamp: %s: %s", binary_path, result["error"])
            return result
        result["error"] = _write_note(binary_path, text)
        if result["error"]:
            logger.warning("btc: stamp: %s", result["error"])
            return result
        result["success"] = True

        if os.environ.get("BTC_STRIP_MODE", "0") == "1":
            result["stripped"] = _separate_debug_symbols(binary_path)

        # Last, so the hash is that of the finished file.
        for name, value in (
            ("user.btc.identity", f"BTC-{sys_label}-{kernel_ver}-{tier}"),
            ("user.btc.hash", _file_sha256(binary_path)),
            ("user.btc.sig.tier", tier),
            ("user.btc.sig.token", token),
        ):
            try:
                os.setxattr(binary_path, name, value.encode())
            except OSError as exc:
                logger.warning("btc: failed to set %s on %s: %s", name, binary_path, exc)
    except OSError as exc:
        result["error"] = str(exc)
        logger.warning("btc: stamp: %s", result["error"])

    return result


def _encode_note(text: str, end: str) -> bytes:
    """Build the section bytes: name size, text size, type, name, text."""
    name, desc = _NOTE_OWNER + b"\0", text.encode()
    out = struct.pack(end + "III", len(name), len(desc), _NOTE_TYPE)
    for part in (name, desc):
        out += part + b"\0" * (-len(part) % 4)
    return out


def _write_note(binary_path: str, text: str) -> str:
    """Replace the .note.BTC section; return an error message or "".

    The work is done on a copy, so a failure leaves the file as it was.
    """
    with open(binary_path, "rb") as f:
        end = _byte_order(f.read(6))
    with tempfile.TemporaryDirectory(prefix=".btc-stamp-",
                                     dir=os.path.dirname(os.path.abspath(binary_path))) as tmp:
        note, plain, stamped = (os.path.join(tmp, n) for n in ("note.bin", "plain", "stamped"))
        Path(note).write_bytes(_encode_note(text, end))
        for cmd in (
            ["objcopy", "--remove-section", _NOTE_SECTION, binary_path, plain],
            ["objcopy", "--add-section", f"{_NOTE_SECTION}={note}",
             "--set-section-flags", f"{_NOTE_SECTION}=readonly", plain, stamped],
            ["objcopy", "--set-section-alignment", f"{_NOTE_SECTION}=4", stamped],
        ):
            rc, out = _run(cmd)
            if rc != 0:
                return f"objcopy {cmd[1]} failed: {out.strip()}"
        shutil.copymode(binary_path, stamped)
        os.replace(stamped, binary_path)
    return ""


def _separate_debug_symbols(binary_path: str) -> bool:
    """Separate debug symbols from *binary_path*.

    Uses the standard objcopy/strip/add-gnu-debuglink sequence:
      1. objcopy --only-keep-debug -> {path}.debug
      2. strip --strip-unneeded on the original
      3. objcopy --add-gnu-debuglink={path}.debug

    Returns True on success, False on any failure.
    """
    debug_path = binary_path + ".debug"
    try:
        # A file that already has a debug link is only stripped, so the
        # symbols split off earlier are not replaced by empty ones.
        with open(binary_path, "rb") as f:
            if _elf_section(f.read(), ".gnu_debuglink") is not None:
                return _run(["strip", "--strip-unneeded", binary_path])[0] == 0

        rc, _ = _run([
            "objcopy", "--only-keep-debug", binary_path, debug_path,
        ])
        if rc != 0:
            return False

        rc, _ = _run(["strip", "--strip-unneeded", binary_path])
        if rc != 0:
            return False

        rc, _ = _run([
            "objcopy", "--add-gnu-debuglink=" + debug_path, binary_path,
        ])
        if rc != 0:
            return False

        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# 5. list_btc_targets -- enumerate available golden images
# ---------------------------------------------------------------------------

def list_btc_targets(btc_root: str = "/opt/BTC") -> List[Dict[str, Any]]:
    """List all BTC golden images and their target metadata.

    Scans *btc_root* for ``*-toolchain-golden.tar.xz`` files and
    ``*-manifest.json`` sidecars.  Returns a list of dicts, one per
    golden image, with parsed SYS_LABEL components and manifest data.

    This is useful for the Fester API to show operators which
    cross-compilers are available on each node.
    """
    root = Path(btc_root)
    targets: List[Dict[str, Any]] = []

    if not root.is_dir():
        return targets

    for entry in sorted(root.iterdir()):
        m = _GOLDEN_RE.match(entry.name)
        if not m:
            continue

        label = entry.name[: -len("-toolchain-golden.tar.xz")]
        parsed = _parse_sys_label(label)

        entry_info: Dict[str, Any] = {
            "golden_image": str(entry.resolve()),
            "sys_label": parsed["full"],
            "family": parsed.get("family", ""),
            "target_id": parsed.get("target_id", ""),
            "isa": parsed.get("isa", ""),
            "opt": parsed.get("opt", ""),
            "cross": parsed.get("cross", "0"),
        }

        # Merge manifest if available
        manifest = _load_manifest(btc_root, parsed["full"])
        if manifest:
            entry_info["manifest"] = manifest
            entry_info["clib"] = manifest.get("clib", "")
            entry_info["triple"] = manifest.get("target_triple", "")
            entry_info["description"] = manifest.get("description", "")

        targets.append(entry_info)

    return targets


# ---------------------------------------------------------------------------
# 6. merge_compiler_env -- main entry point for the executor
# ---------------------------------------------------------------------------

def merge_compiler_env(
    project: Dict[str, Any],
    node_config: Optional[Dict[str, Any]] = None,
    btc_root: str = "/opt/BTC",
) -> Dict[str, str]:
    """Build a merged compiler environment combining ccache/distcc + BTC.

    1. Calls :func:`build_ccache_env` for the standard environment.
    2. Probes for BTC on this node.
    3. If BTC is available, overlays BTC-specific CC/CXX/CFLAGS/CXXFLAGS/
       LDFLAGS on top of the ccache env (BTC takes precedence).
    4. Adds a ``toolchain_source`` key: ``"btc"``, ``"btc-fallback-gcc"``,
       or ``"gcc"``.

    If the node_config contains a ``btc.target`` key, it is used to
    select a specific cross-compiler golden image when multiple are
    installed.

    Returns the fully merged environment dict.
    """
    from backend.compiler_env import build_ccache_env

    node_config = node_config or {}
    env = build_ccache_env(project)

    # Allow per-node target selection via node config
    target = node_config.get("btc", {}).get("target") if isinstance(node_config.get("btc"), dict) else None

    probe = probe_btc(btc_root, target_filter=target)
    if not probe["available"]:
        env["toolchain_source"] = "gcc"
        return env

    btc_env = btc_build_env(project, node_config, btc_root, target=target)

    if btc_env.get("BTC_MODE") == "1":
        # BTC takes precedence for compiler and flags
        for key in ("CC", "CXX", "CFLAGS", "CXXFLAGS", "LDFLAGS",
                     "BTC_MODE", "BTC_SYS_LABEL", "BTC_TARGET_ID",
                     "BTC_CROSS", "BTC_CLIB", "BTC_TARGET_TRIPLE"):
            if key in btc_env:
                env[key] = btc_env[key]
        env["toolchain_source"] = "btc"
    else:
        env["toolchain_source"] = "btc-fallback-gcc"

    return env