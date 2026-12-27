import hashlib
import os
import struct
import tempfile
import unittest
import warnings
import zipfile
from pathlib import Path
from unittest.mock import patch

import sql_migration_validator as validator
from sql_migration_validator import Artifact, InvalidJar, compare, inspect_jar, version

BOOT = "BOOT-INF/classes/db/migration/"
BASE = "V1__base.sql"
SQL = b"SELECT 1;"


class PolicyTests(unittest.TestCase):
    def test_versions_use_numbers_and_trim_trailing_zero_components(self):
        for name in ("V01.2__a.sql", "V1_02.0_0__a.sql", "V1.2__a.sql"):
            self.assertEqual(version(name), (1, 2))
        self.assertLess(version("V2__x.sql"), version("V10__x.sql"))
        self.assertEqual(version("V0_0__zero.sql"), (0,))

    def test_bad_names(self):
        for name in (
            "V__a.sql",
            "v1__a.sql",
            "V1.a__x.sql",
            "V1__.sql",
            "V1__a.sql\n",
            "V1__" + "a" * 193 + ".sql",
            "R__view.sql",
            "V١__x.sql",
        ):
            with self.subTest(name=name), self.assertRaises(InvalidJar):
                version(name)

    def test_all_conflicts_reported_against_previous_maximum(self):
        old = Artifact("a", BOOT, {BASE: "a", "V3__end.sql": "b"})
        new = Artifact("b", BOOT, {"V10__ten.sql": "d", BASE: "c", "V2__two.sql": "f"})
        report = compare(old, new)
        self.assertEqual(report["decision"], "BLOCKED")
        self.assertEqual(report["changed"], [BASE])
        self.assertEqual(report["removed"], ["V3__end.sql"])
        self.assertEqual(report["added"], ["V2__two.sql", "V10__ten.sql"])
        self.assertEqual(report["out_of_order"], ["V2__two.sql"])

    def test_rename_is_a_removal_and_an_out_of_order_addition(self):
        report = compare(
            Artifact("a", BOOT, {BASE: "a"}), Artifact("b", BOOT, {"V1.0__b.sql": "a"})
        )
        self.assertEqual(report["out_of_order"], ["V1.0__b.sql"])
        self.assertEqual(report["removed"], [BASE])

    def test_missing_history_is_invalid(self):
        with self.assertRaises(InvalidJar):
            compare(Artifact("a", "", {}), Artifact("b", BOOT, {BASE: "a"}))


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.jar = Path(temp.name) / "data.jar"

    def write(self, entries, compression=zipfile.ZIP_STORED):
        with zipfile.ZipFile(self.jar, "w", compression=compression) as archive:
            for name, data in entries:
                archive.writestr(name, data)

    def test_deflated_boot_jar_hashes_exact_utf8_bytes(self):
        data = "SELECT 'ação';\r\n".encode()
        self.write(
            [(BOOT, b""), ("other.txt", b"ignore"), (BOOT + BASE, data)], zipfile.ZIP_DEFLATED
        )
        result = inspect_jar(self.jar)
        self.assertEqual(result.migrations, {BASE: hashlib.sha256(data).hexdigest()})
        self.assertEqual(result.sha256, hashlib.sha256(self.jar.read_bytes()).hexdigest())

    def test_plain_root_and_layout_switch(self):
        self.write([("db/migration/" + BASE, SQL)])
        plain = inspect_jar(self.jar)
        self.assertEqual(plain.root, "db/migration/")
        with self.assertRaisesRegex(InvalidJar, "layout"):
            compare(plain, Artifact("b", BOOT, {BASE: "a"}))

    def test_version_alias(self):
        self.write([(BOOT + BASE, SQL), (BOOT + "V01_0__duplicate.sql", SQL)])
        with self.assertRaisesRegex(InvalidJar, "version"):
            inspect_jar(self.jar)

    def test_mixed_roots(self):
        self.write([(BOOT + BASE, SQL), ("db/migration/V2__two.sql", SQL)])
        with self.assertRaisesRegex(InvalidJar, "roots"):
            inspect_jar(self.jar)

    def test_duplicate_index_name_even_outside_root(self):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            self.write([("other", SQL), ("other", SQL), (BOOT + BASE, SQL)])
        with self.assertRaisesRegex(InvalidJar, "Duplicate"):
            inspect_jar(self.jar)

    def test_unsafe_paths_or_unsupported_files_abort_whole_jar(self):
        for name in (
            "../x",
            "/x",
            "a//b",
            "a\\b",
            "C:/x",
            "a/./b",
            BOOT + "nested/V2__x.sql",
            BOOT + "R__view.sql",
            BOOT + "note.txt",
        ):
            with self.subTest(name=name):
                self.write([(BOOT + BASE, SQL), (name, SQL)])
                with self.assertRaises(InvalidJar):
                    inspect_jar(self.jar)

    def test_links_refused(self):
        link = zipfile.ZipInfo(BOOT + BASE)
        link.external_attr = 0o120777 << 16
        self.write([(link, SQL)])
        with self.assertRaises(InvalidJar):
            inspect_jar(self.jar)
        alias = self.jar.with_name("alias.jar")
        alias.symlink_to(self.jar)
        with self.assertRaisesRegex(InvalidJar, "regular"):
            inspect_jar(alias)

    def test_invalid_utf8(self):
        self.write([(BOOT + BASE, b"\xff")])
        with self.assertRaisesRegex(InvalidJar, "UTF-8"):
            inspect_jar(self.jar)

    def test_compression_policy(self):
        self.write([(BOOT + BASE, SQL)], zipfile.ZIP_BZIP2)
        with self.assertRaisesRegex(InvalidJar, "deflated"):
            inspect_jar(self.jar)

    def test_individual_and_total_expansion_bounds(self):
        data = b" " * validator.MIB
        self.write([(BOOT + BASE, data + b"x")], zipfile.ZIP_DEFLATED)
        with self.assertRaisesRegex(InvalidJar, "size"):
            inspect_jar(self.jar)
        entries = [(BOOT + f"V{i}__init.sql", data) for i in range(4)]
        self.write(entries, zipfile.ZIP_DEFLATED)
        self.assertEqual(len(inspect_jar(self.jar).migrations), 4)
        self.write([*entries, (BOOT + "V4__extra.sql", b"x")], zipfile.ZIP_DEFLATED)
        with self.assertRaisesRegex(InvalidJar, "size"):
            inspect_jar(self.jar)

    def test_bounds_before_zipfile_initialization(self):
        self.write([(BOOT + BASE, SQL)])
        for limit in ("MAX_JAR", "MAX_INDEX", "MAX_ENTRIES"):
            with (
                self.subTest(limit=limit),
                patch.object(validator, limit, 0),
                patch("zipfile.ZipFile") as reader,
            ):
                with self.assertRaises(InvalidJar):
                    inspect_jar(self.jar)
                reader.assert_not_called()

    def test_corrupt_crc_and_truncated_archive(self):
        self.write([(BOOT + BASE, SQL)])
        source = self.jar.read_bytes()
        for data in (source.replace(SQL, b"SELECT 2;"), source[:-5], b""):
            self.jar.write_bytes(data)
            with self.assertRaises(InvalidJar):
                inspect_jar(self.jar)

    def test_encryption_and_inconsistent_counts(self):
        self.write([(BOOT + BASE, SQL)])
        data = bytearray(self.jar.read_bytes())
        directory = data.index(b"PK\x01\x02")
        data[directory + 8] |= 1
        self.jar.write_bytes(data)
        with self.assertRaisesRegex(InvalidJar, "encrypted"):
            inspect_jar(self.jar)
        struct.pack_into("<HH", data, len(data) - 14, 2, 2)
        self.jar.write_bytes(data)
        with self.assertRaisesRegex(InvalidJar, "index"):
            inspect_jar(self.jar)

    def test_changed_while_inspecting(self):
        self.write([(BOOT + BASE, SQL)])

        def replace(archive):
            os.utime(self.jar, (1, 1))
            return BOOT, {BASE: "digest"}

        with (
            patch.object(validator, "read_migrations", side_effect=replace),
            self.assertRaisesRegex(InvalidJar, "changed"),
        ):
            inspect_jar(self.jar)

    def test_declared_length_cannot_hide_a_sql_suffix(self):
        import zlib

        for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            with self.subTest(method=method):
                self.write([(BOOT + BASE, SQL + b" SELECT 2;")], method)
                raw = bytearray(self.jar.read_bytes())
                index = raw.index(b"PK\x01\x02")
                for offset in (14, index + 16):
                    struct.pack_into("<I", raw, offset, zlib.crc32(SQL))
                    struct.pack_into("<I", raw, offset + 8, len(SQL))
                self.jar.write_bytes(raw)
                with self.assertRaises(InvalidJar):
                    inspect_jar(self.jar)

    def test_empty_zip_and_zip_with_unsupported_disk_number(self):
        self.write([])
        with self.assertRaises(InvalidJar):
            inspect_jar(self.jar)
        self.write([(BOOT + BASE, SQL)])
        raw = bytearray(self.jar.read_bytes())
        raw[-18] = 1
        self.jar.write_bytes(raw)
        with self.assertRaises(InvalidJar):
            inspect_jar(self.jar)

    def test_sql_line_endings_are_historical_bytes(self):
        self.write([(BOOT + BASE, SQL + b"\r\n")])
        before = inspect_jar(self.jar)
        self.write([(BOOT + BASE, SQL + b"\n")])
        report = compare(before, inspect_jar(self.jar))
        self.assertEqual(report["changed"], [BASE])
        self.assertEqual(report["unchanged"], [])
        self.assertEqual(report["decision"], "BLOCKED")
