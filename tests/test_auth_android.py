"""Tests for the clean-room offline Android shared_prefs credential loader.

All fixtures are strictly synthetic and non-hex/short-placeholder shaped so
they satisfy ``scripts/redline_scan.py`` with zero violations.
"""

from __future__ import annotations

import copy
import json
import os
import pickle
from pathlib import Path

import pytest

from xpengmate.auth.android import (
    MAX_XML_BYTES,
    AndroidDeviceFileSource,
    AndroidPrefsResult,
    describe_android_extract,
    load_android_shared_prefs,
    to_credentials,
)
from xpengmate.credentials import Credentials
from xpengmate.errors import ConfigurationError

# Synthetic placeholders (deliberately non-JWT, non-VIN, non-32-hex, non-UUID).
SYNTH_ACCESS = "synth-access-tok-alpha-01"
SYNTH_REFRESH = "synth-refresh-tok-beta-02"
SYNTH_PTOKEN = "synth-ptoken-gamma-03"
SYNTH_UID = "88001234"
SYNTH_CLIENT_ID = "synth-mqtt-client-09"
SYNTH_DEV_XMLXML = "dev-xmlxml-primary-01"
SYNTH_DEV_XML = "dev-xml-secondary-02"
SYNTH_DEV_FALLBACK = "dev-other-fallback-03"
SYNTH_DEV_UTDID = "dev-utdid-lowprio-04"
SYNTH_DEV_INSTALL = "dev-installation-wrong-99"


def _write_xml(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n" + body,
        encoding="utf-8",
    )
    return path


class TestValidXmlExtraction:
    """Happy paths across <string>, <long>, <int>, and both directory layouts."""

    def test_extracts_all_fields_from_root_with_shared_prefs(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        _write_xml(
            prefs / "device_id.xml.xml",
            f'<map><string name="device_id">{SYNTH_DEV_XMLXML}</string></map>',
        )
        _write_xml(
            prefs / "session_prefs.xml",
            f"""<map>
                <string name="ACCESS_TOKEN">{SYNTH_ACCESS}</string>
                <string name="REFRESHTOKEN">{SYNTH_REFRESH}</string>
                <long name="UID" value="{SYNTH_UID}" />
                <string name="PTOKEN">{SYNTH_PTOKEN}</string>
                <string name="client_id">{SYNTH_CLIENT_ID}</string>
            </map>""",
        )

        res = load_android_shared_prefs(tmp_path)
        assert isinstance(res, AndroidPrefsResult)
        assert res.access_token == SYNTH_ACCESS
        assert res.refresh_token == SYNTH_REFRESH
        assert res.uid == SYNTH_UID
        assert res.device_id == SYNTH_DEV_XMLXML
        assert res.ptoken == SYNTH_PTOKEN
        assert res.client_id == SYNTH_CLIENT_ID
        assert res.field_sources["device_id"] == "shared_prefs/device_id.xml.xml"
        assert res.field_sources["access_token"] == "shared_prefs/session_prefs.xml"
        assert res.skipped_files == ()
        assert "shared_prefs/device_id.xml.xml" in res.scanned_files
        assert "shared_prefs/session_prefs.xml" in res.scanned_files

    def test_accepts_direct_shared_prefs_directory(self, tmp_path: Path):
        _write_xml(
            tmp_path / "device_id.xml",
            f'<map><string name="KEY_DEVICEID">{SYNTH_DEV_XML}</string></map>',
        )
        _write_xml(
            tmp_path / "auth.xml",
            f"""<map>
                <string name="accessToken">{SYNTH_ACCESS}</string>
                <string name="refreshToken">{SYNTH_REFRESH}</string>
                <int name="user_id" value="{SYNTH_UID}" />
                <string name="xp_ptoken">{SYNTH_PTOKEN}</string>
                <string name="mqttClientId">{SYNTH_CLIENT_ID}</string>
            </map>""",
        )

        res = load_android_shared_prefs(tmp_path)
        assert res.device_id == SYNTH_DEV_XML
        assert res.access_token == SYNTH_ACCESS
        assert res.refresh_token == SYNTH_REFRESH
        assert res.uid == SYNTH_UID
        assert res.ptoken == SYNTH_PTOKEN
        assert res.client_id == SYNTH_CLIENT_ID
        assert res.field_sources["device_id"] == "device_id.xml"

    def test_long_text_fallback_and_zero_uid_ignored(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        _write_xml(
            prefs / "a_empty_uid.xml",
            '<map><long name="uid" value="0" /><int name="UID" value="-1" /></map>',
        )
        _write_xml(
            prefs / "b_real_uid.xml",
            f'<map><long name="uid">{SYNTH_UID}</long></map>',
        )

        res = load_android_shared_prefs(tmp_path)
        assert res.uid == SYNTH_UID
        assert res.field_sources["uid"] == "shared_prefs/b_real_uid.xml"

    def test_to_credentials_and_device_file_source_dir(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        _write_xml(
            prefs / "device_id.xml.xml",
            f'<map><string name="device_id">{SYNTH_DEV_XMLXML}</string></map>',
        )
        _write_xml(
            prefs / "tokens.xml",
            f"""<map>
                <string name="ACCESS_TOKEN">{SYNTH_ACCESS}</string>
                <string name="REFRESH_TOKEN">{SYNTH_REFRESH}</string>
                <long name="UID" value="{SYNTH_UID}" />
            </map>""",
        )

        res = load_android_shared_prefs(tmp_path)
        creds = to_credentials(res)
        assert isinstance(creds, Credentials)
        assert creds.access_token == SYNTH_ACCESS
        assert creds.refresh_token == SYNTH_REFRESH
        assert creds.uid == SYNTH_UID
        assert creds.device_id == SYNTH_DEV_XMLXML
        assert any("tee_pool" in note for note in creds.degraded)

        # AndroidDeviceFileSource accepts directories and stays fail-closed on files.
        creds_via_source = AndroidDeviceFileSource(tmp_path).provide()
        assert creds_via_source.access_token == SYNTH_ACCESS
        assert creds_via_source.device_id == SYNTH_DEV_XMLXML

        single_file = tmp_path / "mmkv_blob.bin"
        single_file.write_bytes(b"\x01\x02\x03\x04")
        with pytest.raises(NotImplementedError):
            AndroidDeviceFileSource(single_file).provide()


class TestDeviceIdPrecedenceAndInstallationPitfall:
    """device_id.xml.xml > device_id.xml > other XML; files/INSTALLATION ignored."""

    def test_device_id_xml_xml_outranks_device_id_xml_and_other_xml(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        # Alphabetically earlier file with explicit KEY_DEVICEID must still lose.
        _write_xml(
            prefs / "aaa_tokens.xml",
            f"""<map>
                <string name="KEY_DEVICEID">{SYNTH_DEV_FALLBACK}</string>
                <string name="SP_KEY_UTDID">{SYNTH_DEV_UTDID}</string>
            </map>""",
        )
        _write_xml(
            prefs / "device_id.xml",
            f'<map><string name="device_id">{SYNTH_DEV_XML}</string></map>',
        )
        _write_xml(
            prefs / "device_id.xml.xml",
            f'<map><string name="device_id">{SYNTH_DEV_XMLXML}</string></map>',
        )

        res = load_android_shared_prefs(tmp_path)
        assert res.device_id == SYNTH_DEV_XMLXML
        assert res.field_sources["device_id"] == "shared_prefs/device_id.xml.xml"

    def test_device_id_xml_outranks_other_xml_when_xml_xml_absent(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        _write_xml(
            prefs / "aaa_other.xml",
            f'<map><string name="device_id">{SYNTH_DEV_FALLBACK}</string></map>',
        )
        _write_xml(
            prefs / "device_id.xml",
            f'<map><string name="uuid">{SYNTH_DEV_XML}</string></map>',
        )

        res = load_android_shared_prefs(tmp_path)
        assert res.device_id == SYNTH_DEV_XML
        assert res.field_sources["device_id"] == "shared_prefs/device_id.xml"

    def test_uuid_in_unrelated_xml_does_not_hijack_device_id(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        _write_xml(
            prefs / "third_party_sdk.xml",
            '<map><string name="uuid">sdk-noise-01</string></map>',
        )

        res = load_android_shared_prefs(tmp_path)
        assert res.device_id == ""

    def test_files_installation_is_never_read_as_device_id(self, tmp_path: Path):
        files_dir = tmp_path / "files"
        files_dir.mkdir()
        (files_dir / "INSTALLATION").write_text(SYNTH_DEV_INSTALL, encoding="utf-8")
        prefs = tmp_path / "shared_prefs"
        prefs.mkdir()
        _write_xml(
            prefs / "tokens.xml",
            f'<map><string name="ACCESS_TOKEN">{SYNTH_ACCESS}</string></map>',
        )

        res = load_android_shared_prefs(tmp_path)
        assert res.device_id == ""
        assert SYNTH_DEV_INSTALL not in repr(res)
        assert any("INSTALLATION" in note for note in res.diagnostics)

        report = describe_android_extract(tmp_path)
        assert report["installation_file_ignored"] is True
        assert report["fields"]["device_id"]["present"] is False

    def test_fallback_device_id_records_diagnostic_warning(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        _write_xml(
            prefs / "tokens.xml",
            f'<map><string name="SP_KEY_UTDID">{SYNTH_DEV_UTDID}</string></map>',
        )

        res = load_android_shared_prefs(tmp_path)
        assert res.device_id == SYNTH_DEV_UTDID
        assert any("device_id.xml.xml" in note for note in res.diagnostics)

        report = describe_android_extract(tmp_path)
        assert report["fields"]["device_id"]["present"] is True
        assert report["fields"]["device_id"]["authoritative_source"] is False


class TestEncryptedAndMissingFallback:
    """Fail-closed on EncryptedSharedPreferences, MMKV, and missing/empty inputs."""

    def test_skips_encrypted_shared_prefs_with_diagnostic(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        _write_xml(
            prefs / "secure_prefs.xml",
            """<map>
                <string name="__androidx_security_crypto_encrypted_prefs_key_keyset__">opaque-keyset-a</string>
                <string name="__androidx_security_crypto_encrypted_prefs_value_keyset__">opaque-keyset-b</string>
                <string name="ACCESS_TOKEN">ciphertext-must-never-load</string>
            </map>""",
        )
        _write_xml(
            prefs / "device_id.xml.xml",
            f'<map><string name="device_id">{SYNTH_DEV_XMLXML}</string></map>',
        )

        res = load_android_shared_prefs(tmp_path)
        assert res.access_token == ""
        assert res.device_id == SYNTH_DEV_XMLXML
        assert any(s.reason == "encrypted_shared_prefs" for s in res.skipped_files)
        assert any("EncryptedSharedPreferences" in d for d in res.diagnostics)

        creds = to_credentials(res)
        assert any("encrypted_shared_prefs" in note for note in creds.degraded)

        report = describe_android_extract(tmp_path)
        assert report["has_encrypted_stores"] is True

    def test_detects_mmkv_store_and_binary_files_without_decryption(self, tmp_path: Path):
        mmkv_dir = tmp_path / "files" / "mmkv"
        mmkv_dir.mkdir(parents=True)
        (mmkv_dir / "tee").write_bytes(b"\x10\x00\x00\x00\x00\x00\x00\x00binary-mmkv")
        (mmkv_dir / "tee.crc").write_bytes(b"\x00" * 32)

        prefs = tmp_path / "shared_prefs"
        prefs.mkdir()
        (prefs / "mmkv.default.crc").write_bytes(b"\x00" * 16)
        (prefs / "corrupt.xml").write_bytes(b"\x00\x01\x02\x03not-xml")

        res = load_android_shared_prefs(tmp_path)
        reasons = {s.reason for s in res.skipped_files}
        assert "mmkv_store" in reasons
        assert "binary_or_non_xml" in reasons
        assert res.access_token == ""

        report = describe_android_extract(tmp_path)
        assert report["has_encrypted_stores"] is True

    def test_missing_or_file_root_raises_configuration_error(self, tmp_path: Path):
        with pytest.raises(ConfigurationError):
            load_android_shared_prefs(tmp_path / "does_not_exist")

        not_a_dir = tmp_path / "plain.txt"
        not_a_dir.write_text("hello", encoding="utf-8")
        with pytest.raises(ConfigurationError):
            load_android_shared_prefs(not_a_dir)

    def test_empty_shared_prefs_returns_empty_result_with_diagnostic(self, tmp_path: Path):
        (tmp_path / "shared_prefs").mkdir()
        res = load_android_shared_prefs(tmp_path)
        assert res.access_token == ""
        assert res.device_id == ""
        assert res.scanned_files == ()
        assert any("No plain-text" in d for d in res.diagnostics)

    def test_malformed_and_non_map_xml_skipped_gracefully(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        prefs.mkdir()
        (prefs / "broken.xml").write_text("<map><string name='UID'>unclosed", encoding="utf-8")
        _write_xml(prefs / "wrong_root.xml", "<settings><string name='UID'>123</string></settings>")

        res = load_android_shared_prefs(tmp_path)
        reasons = {s.path: s.reason for s in res.skipped_files}
        assert reasons["shared_prefs/broken.xml"] == "malformed_xml"
        assert reasons["shared_prefs/wrong_root.xml"] == "not_shared_prefs_map"
        assert res.uid == ""


class TestXmlSecurityHardening:
    """XXE/DOCTYPE rejection, 256 KiB cap, and symlink traversal refusal."""

    def test_rejects_doctype_and_entity_declarations(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        prefs.mkdir()
        (prefs / "xxe.xml").write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<!DOCTYPE map [ <!ENTITY xxe SYSTEM "file:///etc/hosts"> ]>'
            '<map><string name="ACCESS_TOKEN">&xxe;</string></map>',
            encoding="utf-8",
        )
        (prefs / "billion_laughs.xml").write_text(
            '<?xml version="1.0"?>'
            '<!doctype map [ <!entity a "AAAAAAAAAA"> ]>'
            '<map><string name="UID">&a;</string></map>',
            encoding="utf-8",
        )
        # UTF-16 smuggling attempt with <!DOCTYPE must also be rejected.
        (prefs / "utf16_dtd.xml").write_bytes(
            (
                '<?xml version="1.0" encoding="utf-16"?>'
                '<!DOCTYPE map><map><string name="UID">999</string></map>'
            ).encode("utf-16")
        )

        res = load_android_shared_prefs(tmp_path)
        assert res.access_token == ""
        assert res.uid == ""
        reasons = {s.path: s.reason for s in res.skipped_files}
        assert reasons["shared_prefs/xxe.xml"] == "unsafe_xml_dtd"
        assert reasons["shared_prefs/billion_laughs.xml"] == "unsafe_xml_dtd"
        assert reasons["shared_prefs/utf16_dtd.xml"] == "unsafe_xml_dtd"

    def test_rejects_oversized_xml_over_256_kib(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        prefs.mkdir()
        # Exactly MAX_XML_BYTES is accepted.
        prefix = f'<map><string name="ACCESS_TOKEN">{SYNTH_ACCESS}</string><string name="p">'
        suffix = "</string></map>"
        exact_pad = "B" * (MAX_XML_BYTES - len(prefix) - len(suffix))
        (prefs / "exact_limit.xml").write_text(prefix + exact_pad + suffix, encoding="utf-8")
        assert (prefs / "exact_limit.xml").stat().st_size == MAX_XML_BYTES

        # MAX_XML_BYTES + 1 is rejected.
        over_pad = "A" * (MAX_XML_BYTES - len(prefix) - len(suffix) + 1)
        (prefs / "over_limit.xml").write_text(prefix + over_pad + suffix, encoding="utf-8")
        assert (prefs / "over_limit.xml").stat().st_size == MAX_XML_BYTES + 1

        res = load_android_shared_prefs(tmp_path)
        assert res.access_token == SYNTH_ACCESS
        assert res.field_sources["access_token"] == "shared_prefs/exact_limit.xml"
        assert len(res.skipped_files) == 1
        assert res.skipped_files[0].path == "shared_prefs/over_limit.xml"
        assert res.skipped_files[0].reason == "oversized"

    def test_refuses_file_symlink_escaping_root_dir(self, tmp_path: Path):
        outside = tmp_path / "outside"
        outside.mkdir()
        secret_xml = _write_xml(
            outside / "stolen.xml",
            f'<map><string name="ACCESS_TOKEN">{SYNTH_ACCESS}</string></map>',
        )

        export_root = tmp_path / "export"
        prefs = export_root / "shared_prefs"
        prefs.mkdir(parents=True)
        os.symlink(secret_xml, prefs / "escape.xml")
        os.symlink(prefs / "escape.xml", prefs / "chained_escape.xml")
        os.symlink(outside / "nonexistent.xml", prefs / "dangling_escape.xml")

        # Intra-root symlink to a sibling file inside export_root is permitted.
        real_dev = _write_xml(
            prefs / "device_id.xml.xml",
            f'<map><string name="device_id">{SYNTH_DEV_XMLXML}</string></map>',
        )
        os.symlink(real_dev, prefs / "alias_inside.xml")

        res = load_android_shared_prefs(export_root)
        assert res.access_token == ""
        assert res.device_id == SYNTH_DEV_XMLXML
        reasons = {s.path: s.reason for s in res.skipped_files}
        assert reasons["shared_prefs/escape.xml"] == "symlink_outside_root"
        assert reasons["shared_prefs/chained_escape.xml"] == "symlink_outside_root"
        assert reasons["shared_prefs/dangling_escape.xml"] == "symlink_outside_root"
        assert "shared_prefs/alias_inside.xml" in res.scanned_files

    def test_refuses_shared_prefs_dir_symlink_escaping_root_dir(self, tmp_path: Path):
        outside_prefs = tmp_path / "outside_prefs"
        _write_xml(
            outside_prefs / "tokens.xml",
            f'<map><string name="ACCESS_TOKEN">{SYNTH_ACCESS}</string></map>',
        )
        export_root = tmp_path / "export"
        export_root.mkdir()
        os.symlink(outside_prefs, export_root / "shared_prefs")

        res = load_android_shared_prefs(export_root)
        assert res.access_token == ""
        assert any(
            s.path == "shared_prefs" and s.reason == "symlink_outside_root"
            for s in res.skipped_files
        )


class TestRedactionAndSerializationSafety:
    """repr(), describe_android_extract(), and __getstate__ never leak raw tokens."""

    def test_repr_and_describe_never_expose_raw_tokens(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        _write_xml(
            prefs / "device_id.xml.xml",
            f'<map><string name="device_id">{SYNTH_DEV_XMLXML}</string></map>',
        )
        _write_xml(
            prefs / "tokens.xml",
            f"""<map>
                <string name="ACCESS_TOKEN">{SYNTH_ACCESS}</string>
                <string name="REFRESHTOKEN">{SYNTH_REFRESH}</string>
                <string name="PTOKEN">{SYNTH_PTOKEN}</string>
                <long name="UID" value="{SYNTH_UID}" />
                <string name="client_id">{SYNTH_CLIENT_ID}</string>
            </map>""",
        )

        res = load_android_shared_prefs(tmp_path)
        res_repr = repr(res)
        for secret in (SYNTH_ACCESS, SYNTH_REFRESH, SYNTH_PTOKEN):
            assert secret not in res_repr
        assert "***" in res_repr

        creds = to_credentials(res)
        creds_repr = repr(creds)
        assert SYNTH_ACCESS not in creds_repr
        assert SYNTH_REFRESH not in creds_repr

        report = describe_android_extract(tmp_path)
        serialized = json.dumps(report)
        for value in (
            SYNTH_ACCESS,
            SYNTH_REFRESH,
            SYNTH_PTOKEN,
            SYNTH_UID,
            SYNTH_DEV_XMLXML,
            SYNTH_CLIENT_ID,
        ):
            assert value not in serialized

        assert report["fields"]["access_token"]["present"] is True
        assert report["fields"]["access_token"]["length"] == len(SYNTH_ACCESS)
        assert len(report["fields"]["access_token"]["sha256_prefix"]) == 12
        assert report["fields"]["device_id"]["authoritative_source"] is True

    def test_result_refuses_pickle_and_deepcopy(self, tmp_path: Path):
        prefs = tmp_path / "shared_prefs"
        _write_xml(
            prefs / "tokens.xml",
            f'<map><string name="ACCESS_TOKEN">{SYNTH_ACCESS}</string></map>',
        )
        res = load_android_shared_prefs(tmp_path)

        with pytest.raises(ConfigurationError):
            pickle.dumps(res)
        with pytest.raises(ConfigurationError):
            copy.deepcopy(res)

    def test_to_credentials_rejects_wrong_type(self):
        with pytest.raises(TypeError):
            to_credentials({"access_token": SYNTH_ACCESS})  # type: ignore[arg-type]
