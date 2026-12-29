"""Clean-room offline Android ``shared_prefs`` credential loader.

Reads owner-extracted plain-text Android ``shared_prefs/*.xml`` directories
strictly offline using the Python standard library.

Security & fail-closed boundaries:

* **Plain-text XML only**: ``EncryptedSharedPreferences`` (AndroidX Security /
  Tink keyset markers) and Tencent MMKV binary/encrypted stores are explicitly
  detected and skipped with clear diagnostic notes. Hardware keystore / TEE
  decryption is **never** attempted.
* **Safe XML parsing**: rejects ``<!DOCTYPE`` and ``<!ENTITY`` declarations
  before invoking :mod:`xml.etree.ElementTree`, enforces a strict 256 KiB
  per-file size limit, ignores non-regular files, and refuses any symlink
  resolving outside ``root_dir``.
* **Authoritative ``device_id`` precedence**: prioritizes
  ``device_id.xml.xml`` (the double-extension file produced when Android code
  passes ``"device_id.xml"`` to ``getSharedPreferences``) and ``device_id.xml``
  ahead of fallback keys in other preference files, and **never** reads
  ``files/INSTALLATION`` (avoiding the ``12010104`` device-binding mismatch
  documented in ``docs/DEPLOYMENT-LESSONS.md``).
* **Redacted representations**: :class:`AndroidPrefsResult` redacts all token
  material in ``repr()`` and refuses ``pickle`` / ``copy.deepcopy``;
  :func:`describe_android_extract` emits presence, length, and truncated
  SHA-256 fingerprints only — never raw secrets.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, NoReturn, Optional, Tuple, Union

from ..credentials import Credentials
from ..errors import ConfigurationError

#: Maximum per-file size accepted for a SharedPreferences XML file (256 KiB).
MAX_XML_BYTES = 256 * 1024

#: Authoritative device-id preference filenames, highest priority first.
DEVICE_ID_PREFS_FILES: Tuple[str, ...] = (
    "device_id.xml.xml",
    "device_id.xml",
)

#: Prefix written by AndroidX ``EncryptedSharedPreferences`` for Tink keysets.
_ENCRYPTED_PREFS_KEY_PREFIX = "__androidx_security_crypto_encrypted_prefs_"

#: Rejects DTD / external or internal entity declarations prior to XML parse.
_FORBIDDEN_DTD_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)

#: Supported value tags in Android SharedPreferences ``<map>`` XML.
_SUPPORTED_VALUE_TAGS = frozenset({"string", "long", "int"})

#: Normalized key name -> (target field, key priority; lower wins).
_GENERAL_KEY_MAP: Dict[str, Tuple[str, int]] = {
    # access_token
    "access_token": ("access_token", 0),
    "accesstoken": ("access_token", 0),
    "xpeng_access_token": ("access_token", 0),
    "key_access_token": ("access_token", 0),
    "sp_key_access_token": ("access_token", 0),
    "user_access_token": ("access_token", 0),
    "kxpappgroupcookieskeyaccesstoken": ("access_token", 0),
    # refresh_token
    "refresh_token": ("refresh_token", 0),
    "refreshtoken": ("refresh_token", 0),
    "xpeng_refresh_token": ("refresh_token", 0),
    "key_refresh_token": ("refresh_token", 0),
    "sp_key_refresh_token": ("refresh_token", 0),
    "user_refresh_token": ("refresh_token", 0),
    "kxpappgroupcookieskeyrefreshtoken": ("refresh_token", 0),
    # uid
    "uid": ("uid", 0),
    "xpeng_uid": ("uid", 0),
    "xp_uid": ("uid", 0),
    "key_uid": ("uid", 0),
    "sp_key_uid": ("uid", 0),
    "kxpappgroupcookieskeyuid": ("uid", 0),
    "user_id": ("uid", 1),
    "userid": ("uid", 1),
    # ptoken
    "ptoken": ("ptoken", 0),
    "p_token": ("ptoken", 0),
    "xp_ptoken": ("ptoken", 0),
    "key_ptoken": ("ptoken", 0),
    "sp_key_ptoken": ("ptoken", 0),
    # client_id
    "client_id": ("client_id", 0),
    "clientid": ("client_id", 0),
    "xp_client_id": ("client_id", 0),
    "key_client_id": ("client_id", 0),
    "sp_key_client_id": ("client_id", 0),
    "mqtt_client_id": ("client_id", 1),
    "mqttclientid": ("client_id", 1),
    # vin (optional non-secret identifier if present in prefs)
    "vin": ("vin", 0),
    "xpeng_vin": ("vin", 0),
    "current_vin": ("vin", 0),
    "car_vin": ("vin", 0),
    "kxpappgroupcookieskeyvin": ("vin", 0),
    # device_id (explicit keys outrank UTDID / push device tokens)
    "device_id": ("device_id", 0),
    "deviceid": ("device_id", 0),
    "key_deviceid": ("device_id", 0),
    "key_device_id": ("device_id", 0),
    "xpeng_device_id": ("device_id", 0),
    "xp_device_id": ("device_id", 0),
    "sp_key_device_id": ("device_id", 0),
    "kkeychainservicenamedevice": ("device_id", 0),
    "kxpappgroupcookieskeywidgetdeviceid": ("device_id", 0),
    "sp_key_utdid": ("device_id", 2),
    "utdid": ("device_id", 2),
    "device_token": ("device_id", 2),
    "devicetoken": ("device_id", 2),
}

#: Keys accepted as ``device_id`` ONLY inside ``device_id.xml.xml`` or
#: ``device_id.xml`` (prevents unrelated SDK UUIDs from hijacking device_id).
_DEVICE_FILE_ONLY_KEYS: Dict[str, int] = {
    "uuid": 1,
    "id": 1,
    "value": 1,
}


@dataclass(frozen=True)
class AndroidSkippedFile:
    """Record of an entry skipped or rejected during Android prefs scanning."""

    path: str
    reason: str
    detail: str

    def __repr__(self) -> str:
        return (
            f"AndroidSkippedFile(path={self.path!r}, "
            f"reason={self.reason!r})"
        )


@dataclass
class AndroidPrefsResult:
    """Extracted plain-text fields and diagnostics from Android ``shared_prefs``.

    Sensitive token fields (``access_token``, ``refresh_token``, ``ptoken``)
    are always redacted in :meth:`__repr__`, and generic serialization via
    ``pickle`` or ``copy.deepcopy`` is refused.
    """

    root_dir: Path
    prefs_dir: Path
    access_token: str = ""
    refresh_token: str = ""
    uid: str = ""
    device_id: str = ""
    ptoken: str = ""
    client_id: str = ""
    vin: str = ""
    field_sources: Dict[str, str] = field(default_factory=dict)
    scanned_files: Tuple[str, ...] = ()
    skipped_files: Tuple[AndroidSkippedFile, ...] = ()
    diagnostics: Tuple[str, ...] = ()

    def __repr__(self) -> str:
        at = "***" if self.access_token else ""
        rt = "***" if self.refresh_token else ""
        pt = "***" if self.ptoken else ""
        return (
            f"AndroidPrefsResult(prefs_dir={str(self.prefs_dir)!r}, "
            f"uid={self.uid!r}, device_id={self.device_id!r}, "
            f"client_id={self.client_id!r}, "
            f"access_token={at!r}, refresh_token={rt!r}, ptoken={pt!r}, "
            f"scanned={len(self.scanned_files)}, "
            f"skipped={len(self.skipped_files)})"
        )

    def __getstate__(self) -> NoReturn:
        raise ConfigurationError(
            "AndroidPrefsResult cannot be pickled or deep-copied because it "
            "holds sensitive token material; convert via to_credentials() or "
            "inspect safely via describe_android_extract()."
        )


def _is_within(child: Path, parent: Path) -> bool:
    """Return True if ``child`` is equal to or inside ``parent``."""
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _rel_display(path: Path, root: Path) -> str:
    """Return a POSIX-style relative path inside ``root``."""
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.name


def _device_file_priority(filename: str) -> int:
    """Return file precedence rank for ``device_id`` (lower is higher priority)."""
    lower = filename.lower()
    if lower == "device_id.xml.xml":
        return 0
    if lower == "device_id.xml":
        return 1
    return 2


def _fingerprint(value: str) -> str:
    """Return a short SHA-256 prefix for non-empty values, else empty string."""
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]


def _decode_safe_xml_bytes(raw: bytes) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Validate raw bytes before XML parsing.

    Returns ``(text, skip_reason, skip_detail)``. Exactly one of ``text`` or
    ``skip_reason`` is non-None.
    """
    if not raw.strip():
        return None, "malformed_xml", "empty XML file"

    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            text = raw.decode("utf-16")
        except UnicodeDecodeError:
            return (
                None,
                "binary_or_non_xml",
                "invalid UTF-16 byte sequence; skipped (plain-text XML only)",
            )
    else:
        if b"\x00" in raw:
            return (
                None,
                "binary_or_non_xml",
                "NUL bytes detected (binary or encrypted store); skipped "
                "(plain-text XML only)",
            )
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            return (
                None,
                "binary_or_non_xml",
                "non-UTF-8 binary payload; skipped (plain-text XML only)",
            )

    if _FORBIDDEN_DTD_RE.search(text):
        return (
            None,
            "unsafe_xml_dtd",
            "rejected XML containing <!DOCTYPE or <!ENTITY declaration "
            "(XXE / entity-expansion protection)",
        )
    return text, None, None


def _extract_elem_value(elem: ET.Element) -> Optional[str]:
    """Extract a normalized scalar string from a ``<string>``, ``<long>``, or ``<int>``."""
    tag = elem.tag
    if tag not in _SUPPORTED_VALUE_TAGS:
        return None
    if tag == "string":
        raw = elem.text if elem.text is not None else ""
    else:
        attr_val = elem.get("value")
        raw = attr_val if attr_val is not None else (elem.text or "")
    value = raw.strip()
    return value or None


def _is_encrypted_shared_prefs(root_elem: ET.Element) -> bool:
    """Detect AndroidX EncryptedSharedPreferences (Tink keyset markers)."""
    for child in root_elem:
        name = (child.get("name") or "").strip()
        if name.startswith(_ENCRYPTED_PREFS_KEY_PREFIX):
            return True
    return False


def _detect_auxiliary_stores(
    root: Path,
    root_resolved: Path,
    skipped: List[AndroidSkippedFile],
    diagnostics: List[str],
) -> None:
    """Inspect sibling extract paths without reading secrets or leaving ``root``."""
    # Warn explicitly when files/INSTALLATION is present so operators never
    # confuse it with shared_prefs/device_id.xml.xml.
    for rel in ("files/INSTALLATION", "INSTALLATION"):
        inst_path = root / rel
        if os.path.lexists(inst_path):
            diagnostics.append(
                f"{rel} detected and intentionally ignored: Android device_id "
                "must come from shared_prefs/device_id.xml.xml or "
                "device_id.xml to avoid 12010104 token-binding mismatches."
            )

    # Detect binary/encrypted MMKV stores (never decrypt via hardware keystore).
    for rel in ("files/mmkv", "mmkv"):
        mmkv_dir = root / rel
        if not os.path.lexists(mmkv_dir):
            continue
        if mmkv_dir.is_symlink():
            target = mmkv_dir.resolve(strict=False)
            if not _is_within(target, root_resolved):
                skipped.append(
                    AndroidSkippedFile(
                        path=rel,
                        reason="symlink_outside_root",
                        detail="MMKV directory symlink resolves outside root_dir; refused",
                    )
                )
                continue
        if mmkv_dir.is_dir():
            try:
                has_entries = any(mmkv_dir.iterdir())
            except OSError:
                has_entries = False
            if has_entries:
                detail = (
                    "MMKV binary/encrypted store detected; skipped by "
                    "plain-text XML loader (hardware keystore decryption is "
                    "never attempted; use scripts/extract/parse_mmkv.py or "
                    "XPENG_AUTH=manual)."
                )
                skipped.append(
                    AndroidSkippedFile(
                        path=rel,
                        reason="mmkv_store",
                        detail=detail,
                    )
                )
                diagnostics.append(f"{rel}: {detail}")


def load_android_shared_prefs(root_dir: Union[str, Path]) -> AndroidPrefsResult:
    """Load plain-text Android ``shared_prefs/*.xml`` credentials offline.

    ``root_dir`` may be either an app-data export directory containing a
    ``shared_prefs/`` subdirectory or the ``shared_prefs/`` directory itself.

    Raises :class:`~xpengmate.errors.ConfigurationError` only when ``root_dir``
    itself does not exist or is not a directory. Malformed, encrypted,
    oversized, DTD-bearing, or out-of-root symlinked files are skipped fail-
    closed and recorded in :attr:`AndroidPrefsResult.skipped_files`.
    """
    root = Path(root_dir)
    if not root.exists():
        raise ConfigurationError(f"Android extract directory not found: {root}")
    if not root.is_dir():
        raise ConfigurationError(
            f"Android extract path must be a directory, not a file: {root}"
        )

    root_resolved = root.resolve(strict=True)
    skipped: List[AndroidSkippedFile] = []
    scanned: List[str] = []
    diagnostics: List[str] = []

    # Locate shared_prefs/ subdirectory if present, enforcing symlink boundary.
    candidate_prefs = root / "shared_prefs"
    scan_prefs = True
    if os.path.lexists(candidate_prefs):
        if candidate_prefs.is_symlink():
            resolved_prefs = candidate_prefs.resolve(strict=False)
            if not _is_within(resolved_prefs, root_resolved):
                skipped.append(
                    AndroidSkippedFile(
                        path="shared_prefs",
                        reason="symlink_outside_root",
                        detail="shared_prefs symlink resolves outside root_dir; refused",
                    )
                )
                diagnostics.append(
                    "shared_prefs is a symlink escaping root_dir and was refused."
                )
                prefs_dir = candidate_prefs
                scan_prefs = False
            elif not candidate_prefs.is_dir():
                skipped.append(
                    AndroidSkippedFile(
                        path="shared_prefs",
                        reason="symlink_broken",
                        detail="shared_prefs symlink target is missing or not a directory",
                    )
                )
                prefs_dir = candidate_prefs
                scan_prefs = False
            else:
                prefs_dir = candidate_prefs
        elif candidate_prefs.is_dir():
            prefs_dir = candidate_prefs
        else:
            skipped.append(
                AndroidSkippedFile(
                    path="shared_prefs",
                    reason="non_regular_file",
                    detail="shared_prefs exists but is not a directory",
                )
            )
            prefs_dir = root
            scan_prefs = False
    else:
        prefs_dir = root

    _detect_auxiliary_stores(root, root_resolved, skipped, diagnostics)

    # Best candidate per field: field -> (rank_tuple, value, rel_path).
    best: Dict[str, Tuple[Tuple[int, int, str], str, str]] = {}

    if scan_prefs:
        try:
            entries = sorted(prefs_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            raise ConfigurationError(
                f"cannot list Android shared_prefs directory {prefs_dir}: {exc}"
            ) from exc

        for entry in entries:
            rel_path = _rel_display(entry, root)
            lower_name = entry.name.lower()

            if lower_name.endswith(".crc"):
                detail = (
                    "MMKV .crc metadata companion detected inside prefs dir; "
                    "skipped (plain-text XML only, never attempts keystore "
                    "decryption)."
                )
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="mmkv_store",
                        detail=detail,
                    )
                )
                diagnostics.append(f"{rel_path}: {detail}")
                continue

            if not lower_name.endswith(".xml"):
                continue

            # 1. Symlink boundary check (before following or reading).
            if entry.is_symlink():
                target = entry.resolve(strict=False)
                if not _is_within(target, root_resolved):
                    skipped.append(
                        AndroidSkippedFile(
                            path=rel_path,
                            reason="symlink_outside_root",
                            detail="symlink resolves outside root_dir; refused",
                        )
                    )
                    continue
                if not entry.exists():
                    skipped.append(
                        AndroidSkippedFile(
                            path=rel_path,
                            reason="symlink_broken",
                            detail="broken symlink; skipped",
                        )
                    )
                    continue

            try:
                resolved = entry.resolve(strict=True)
            except OSError:
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="read_error",
                        detail="cannot resolve XML file path",
                    )
                )
                continue

            if not _is_within(resolved, root_resolved):
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="symlink_outside_root",
                        detail="resolved path escapes root_dir; refused",
                    )
                )
                continue

            # 2. Regular file & size bound check (<= 256 KiB).
            try:
                st = os.stat(resolved)
            except OSError:
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="read_error",
                        detail="cannot stat XML file",
                    )
                )
                continue

            if not stat.S_ISREG(st.st_mode):
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="non_regular_file",
                        detail="not a regular file; skipped",
                    )
                )
                continue

            if st.st_size > MAX_XML_BYTES:
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="oversized",
                        detail=(
                            f"file size {st.st_size} bytes exceeds "
                            f"{MAX_XML_BYTES}-byte limit; skipped"
                        ),
                    )
                )
                continue

            try:
                with open(resolved, "rb") as fh:
                    raw = fh.read(MAX_XML_BYTES + 1)
            except OSError:
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="read_error",
                        detail="cannot read XML file",
                    )
                )
                continue

            if len(raw) > MAX_XML_BYTES:
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="oversized",
                        detail=(
                            f"file exceeds {MAX_XML_BYTES}-byte limit "
                            "during read; skipped"
                        ),
                    )
                )
                continue

            # 3. Binary / DTD / XXE pre-parse gate.
            text, skip_reason, skip_detail = _decode_safe_xml_bytes(raw)
            if skip_reason is not None or text is None:
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason=skip_reason or "malformed_xml",
                        detail=skip_detail or "skipped",
                    )
                )
                continue

            # 4. Safe XML parse.
            try:
                root_elem = ET.fromstring(text)
            except ET.ParseError:
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="malformed_xml",
                        detail="XML parse error; skipped",
                    )
                )
                continue

            if root_elem.tag != "map":
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="not_shared_prefs_map",
                        detail=(
                            f"unexpected XML root tag <{root_elem.tag}> "
                            "(expected <map>); skipped"
                        ),
                    )
                )
                continue

            # 5. EncryptedSharedPreferences fail-closed detection.
            if _is_encrypted_shared_prefs(root_elem):
                detail = (
                    "EncryptedSharedPreferences (AndroidX Tink / "
                    "AndroidKeyStore) detected; skipped — plain-text XML "
                    "only, hardware keystore decryption is never attempted."
                )
                skipped.append(
                    AndroidSkippedFile(
                        path=rel_path,
                        reason="encrypted_shared_prefs",
                        detail=detail,
                    )
                )
                diagnostics.append(f"{rel_path}: {detail}")
                continue

            scanned.append(rel_path)

            dev_file_prio = _device_file_priority(entry.name)
            is_device_file = dev_file_prio < 2

            for elem in root_elem:
                key_name = (elem.get("name") or "").strip()
                if not key_name:
                    continue
                norm_key = key_name.lower()

                mapping = _GENERAL_KEY_MAP.get(norm_key)
                if mapping is not None:
                    target_field, key_prio = mapping
                elif is_device_file and norm_key in _DEVICE_FILE_ONLY_KEYS:
                    target_field = "device_id"
                    key_prio = _DEVICE_FILE_ONLY_KEYS[norm_key]
                else:
                    continue

                value = _extract_elem_value(elem)
                if value is None:
                    continue

                # Uninitialized Android <long name="uid" value="0" /> or -1.
                if target_field == "uid" and elem.tag in ("long", "int"):
                    try:
                        if int(value) <= 0:
                            continue
                    except ValueError:
                        continue

                file_prio = dev_file_prio if target_field == "device_id" else 0
                rank = (file_prio, key_prio, rel_path)
                prev = best.get(target_field)
                if prev is None or rank < prev[0]:
                    best[target_field] = (rank, value, rel_path)

    values: Dict[str, str] = {}
    sources: Dict[str, str] = {}
    for field_name, (_rank, value, src_path) in best.items():
        values[field_name] = value
        sources[field_name] = src_path

    if not scanned and not any(
        s.reason in ("encrypted_shared_prefs", "mmkv_store") for s in skipped
    ):
        diagnostics.append(
            "No plain-text Android SharedPreferences XML files were parsed."
        )

    dev_src = sources.get("device_id")
    if dev_src and Path(dev_src).name.lower() not in DEVICE_ID_PREFS_FILES:
        diagnostics.append(
            f"device_id fell back to {dev_src} because neither "
            "device_id.xml.xml nor device_id.xml supplied one; verify it "
            "matches the token-bound deviceId to avoid 12010104."
        )

    return AndroidPrefsResult(
        root_dir=root,
        prefs_dir=prefs_dir,
        access_token=values.get("access_token", ""),
        refresh_token=values.get("refresh_token", ""),
        uid=values.get("uid", ""),
        device_id=values.get("device_id", ""),
        ptoken=values.get("ptoken", ""),
        client_id=values.get("client_id", ""),
        vin=values.get("vin", ""),
        field_sources=sources,
        scanned_files=tuple(scanned),
        skipped_files=tuple(skipped),
        diagnostics=tuple(diagnostics),
    )


def to_credentials(result: AndroidPrefsResult) -> Credentials:
    """Convert an :class:`AndroidPrefsResult` into a unified :class:`Credentials`.

    Plain-text Android ``shared_prefs`` never carry a decrypted TEE key pool
    (Android ``mmkv/tee`` is AndroidKeyStore-protected; live clients obtain a
    fresh pool via ``teeIndiv4App``), so that capability gap is recorded in
    :attr:`Credentials.degraded`.
    """
    if not isinstance(result, AndroidPrefsResult):
        raise TypeError(
            "to_credentials() expects an AndroidPrefsResult, "
            f"got {type(result).__name__}"
        )

    degraded: List[str] = [
        "tee_pool: not available from plain-text Android shared_prefs "
        "(fetch fresh pool via teeIndiv4App or supply externally)",
    ]
    if not result.device_id:
        degraded.append("device_id: missing from plain-text Android shared_prefs")
    encrypted_reasons = sorted(
        {
            s.reason
            for s in result.skipped_files
            if s.reason in ("encrypted_shared_prefs", "mmkv_store")
        }
    )
    if encrypted_reasons:
        degraded.append(
            "encrypted_stores_skipped: " + ",".join(encrypted_reasons)
        )

    return Credentials(
        access_token=result.access_token,
        refresh_token=result.refresh_token,
        uid=result.uid,
        vin=result.vin,
        device_id=result.device_id,
        degraded=degraded,
        source=str(result.prefs_dir),
    )


def describe_android_extract(root_dir: Union[str, Path]) -> Dict[str, Any]:
    """Return a fully redacted, JSON-serializable presence/diagnostics report.

    Never includes raw ``access_token``, ``refresh_token``, ``ptoken``,
    ``uid``, ``device_id``, or ``client_id`` values — only presence booleans,
    character lengths, truncated SHA-256 prefixes, source filenames, skipped
    entries, and diagnostic messages.
    """
    result = load_android_shared_prefs(root_dir)

    def _field_meta(name: str, value: str) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "present": bool(value),
            "length": len(value),
            "sha256_prefix": _fingerprint(value),
            "source_file": result.field_sources.get(name),
        }
        if name == "device_id":
            src = result.field_sources.get("device_id") or ""
            meta["authoritative_source"] = (
                Path(src).name.lower() in DEVICE_ID_PREFS_FILES
                if src
                else False
            )
        return meta

    return {
        "root_dir": str(result.root_dir),
        "prefs_dir": str(result.prefs_dir),
        "fields": {
            "access_token": _field_meta("access_token", result.access_token),
            "refresh_token": _field_meta("refresh_token", result.refresh_token),
            "uid": _field_meta("uid", result.uid),
            "device_id": _field_meta("device_id", result.device_id),
            "ptoken": _field_meta("ptoken", result.ptoken),
            "client_id": _field_meta("client_id", result.client_id),
        },
        "scanned_files": list(result.scanned_files),
        "skipped_files": [
            {
                "path": item.path,
                "reason": item.reason,
                "detail": item.detail,
            }
            for item in result.skipped_files
        ],
        "diagnostics": list(result.diagnostics),
        "has_encrypted_stores": any(
            s.reason in ("encrypted_shared_prefs", "mmkv_store")
            for s in result.skipped_files
        ),
        "installation_file_ignored": any(
            "INSTALLATION" in note for note in result.diagnostics
        ),
    }


class AndroidDeviceFileSource:
    """Device-file credential source for owner-extracted Android data.

    When pointed at a directory containing plain-text ``shared_prefs/*.xml``,
    loads credentials via :func:`load_android_shared_prefs` and
    :func:`to_credentials`. Single-file or encrypted native stores (MMKV,
    EncryptedSharedPreferences, AndroidKeyStore blobs) remain fail-closed with
    :class:`NotImplementedError`.
    """

    def __init__(self, path: Union[str, Path]) -> None:
        self.path = Path(path)

    def provide(self) -> Credentials:
        if not self.path.exists():
            raise ConfigurationError(f"credential file not found: {self.path}")
        if self.path.is_dir():
            return to_credentials(load_android_shared_prefs(self.path))
        raise NotImplementedError(
            "Android single-file / encrypted device-file extraction is not "
            "supported: pass an owner-extracted plain-text shared_prefs "
            "directory, or use XPENG_AUTH=manual with a JSON credentials file "
            "instead."
        )


__all__ = [
    "AndroidDeviceFileSource",
    "AndroidPrefsResult",
    "AndroidSkippedFile",
    "DEVICE_ID_PREFS_FILES",
    "MAX_XML_BYTES",
    "describe_android_extract",
    "load_android_shared_prefs",
    "to_credentials",
]
