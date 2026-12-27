"""Compare versioned Flyway SQL in two local JARs without executing SQL."""

import argparse
import copy
import hashlib
import json
import os
import re
import stat
import struct
import sys
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

MIB = 1024 * 1024
MAX_JAR = 512 * MIB
MAX_INDEX = 4 * MIB
MAX_ENTRIES = 20_000
MAX_SQL = MIB
MAX_TOTAL = 4 * MIB
ROOTS = ("BOOT-INF/classes/db/migration/", "db/migration/")
NAME = re.compile(r"V([0-9]+(?:[._][0-9]+)*)__[A-Za-z0-9_-]+\.sql")
CODES = {"SAME_ARTIFACT": 0, "BLOCKED": 1, "INVALID": 2, "REVIEW": 3, "ERROR": 4}


class InvalidJar(ValueError):
    """A safe, actionable message that never includes input bytes or paths."""


@dataclass(frozen=True)
class Artifact:
    sha256: str
    root: str
    migrations: dict[str, str]


def version(name: str) -> tuple[int, ...]:
    match = NAME.fullmatch(name) if len(name) <= 200 else None
    if not match:
        raise InvalidJar("Expected a flat V1_2__description.sql migration.")
    parts = [int(n) for n in re.split(r"[._]", match[1])]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def check_index(stream: BinaryIO, size: int) -> int:
    """Bound the classic ZIP central directory before ZipFile loads it."""
    # End of central directory (EOCD) and the maximum possible ZIP comment.
    footer = struct.Struct("<4s4H2IH")
    stream.seek(max(0, size - footer.size - 65535))
    tail = stream.read(footer.size + 65535)
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or pos + footer.size > len(tail):
        raise InvalidJar("Missing ZIP directory. Check for a truncated JAR.")
    _, disk, start, count, total, length, offset, comment = footer.unpack_from(tail, pos)
    if (
        disk
        or start
        or count != total
        or total > MAX_ENTRIES
        or length > MAX_INDEX
        or pos + footer.size + comment != len(tail)
        or offset + length + footer.size + comment != size
    ):
        raise InvalidJar("Expected a bounded single-disk JAR without ZIP64.")
    # Do not let an alternate ZIP64 directory override the checked limits.
    stream.seek(max(0, offset + length - 20))
    if stream.read(4) == b"PK\x06\x07":
        raise InvalidJar("ZIP64 is unsupported.")
    return total


def read_migrations(archive: zipfile.ZipFile) -> tuple[str, dict[str, str]]:
    names: set[str] = set()
    versions: set[tuple[int, ...]] = set()
    hashes: dict[str, str] = {}
    root = ""
    total = 0
    for entry in archive.infolist():
        path = entry.orig_filename
        if (
            path in names
            or path != entry.filename
            or "\\" in path
            or any(part in ("", ".", "..") for part in path.removesuffix("/").split("/"))
            or re.match(r"^[A-Za-z]:", path)
            or stat.S_ISLNK(entry.external_attr >> 16)
            or entry.flag_bits & 1
        ):
            raise InvalidJar("Duplicate, unsafe or encrypted JAR entry.")
        names.add(path)
        prefix = next((p for p in ROOTS if path.startswith(p)), None)
        if not prefix or path == prefix:
            continue
        if root and prefix != root:
            raise InvalidJar("Multiple migration roots. Use one layout.")
        root = prefix
        name = path[len(root) :]
        key = version(name)
        if key in versions:
            raise InvalidJar("Duplicate migration version after normalization.")
        versions.add(key)
        total += entry.file_size
        if entry.file_size > MAX_SQL or total > MAX_TOTAL or entry.compress_size > 2 * MIB:
            raise InvalidJar("Migration size limit exceeded.")
        if entry.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED):
            raise InvalidJar("Use stored or deflated SQL entries.")
        # ZipExtFile clips data at the advertised size before checking CRC.
        # Read up to one extra byte so a valid prefix cannot mask more SQL.
        probe = copy.copy(entry)
        probe.file_size = entry.file_size + 1
        with archive.open(probe) as member:
            data = member.read(probe.file_size)
        if len(data) != entry.file_size:
            raise InvalidJar("Incorrect migration size.")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidJar("Migration content must be UTF-8.") from exc
        hashes[name] = hashlib.sha256(data).hexdigest()
    return root, hashes


def inspect_jar(path: Path) -> Artifact:
    if path.suffix.lower() != ".jar" or path.is_symlink() or not path.is_file():
        raise InvalidJar("Provide a regular, non-symlink .jar file.")
    with path.open("rb") as stream:
        start = os.fstat(stream.fileno())
        if start.st_size > MAX_JAR:
            raise InvalidJar("JAR exceeds 512 MiB.")
        try:
            count = check_index(stream, start.st_size)
            with zipfile.ZipFile(stream) as archive:
                if not count or len(archive.infolist()) != count:
                    raise InvalidJar("Empty or inconsistent JAR index.")
                root, hashes = read_migrations(archive)
        except (
            zipfile.BadZipFile,
            zlib.error,
            EOFError,
            UnicodeError,
            NotImplementedError,
            struct.error,
            OverflowError,
        ) as exc:
            raise InvalidJar("Corrupt or unsupported ZIP data. Rebuild the JAR.") from exc
        stream.seek(0)
        digest = hashlib.sha256()
        remaining = start.st_size
        while remaining:
            chunk = stream.read(min(MIB, remaining))
            if not chunk:
                raise InvalidJar("JAR truncated during inspection.")
            digest.update(chunk)
            remaining -= len(chunk)
        end = path.stat()
        if (
            not os.path.samestat(start, end)
            or start.st_mtime_ns != end.st_mtime_ns
            or start.st_size != end.st_size
        ):
            raise InvalidJar("JAR changed during inspection. Retry with a stable copy.")
        return Artifact(digest.hexdigest(), root, hashes)


def compare(previous: Artifact, candidate: Artifact) -> dict:
    """Compare historical filenames and bytes against the original high-water mark."""
    old, new = previous.migrations, candidate.migrations
    if not old:
        raise InvalidJar("Previous JAR has no supported migrations.")
    if new and previous.root != candidate.root:
        raise InvalidJar("Migration layout changed. Compare matching layouts.")
    last = max(map(version, old))
    removed = sorted(old.keys() - new.keys(), key=version)
    changed = sorted((n for n in old.keys() & new.keys() if old[n] != new[n]), key=version)
    unchanged = sorted((n for n in old.keys() & new.keys() if old[n] == new[n]), key=version)
    added = sorted(new.keys() - old.keys(), key=version)
    out_of_order = [name for name in added if version(name) <= last]
    decision = "SAME_ARTIFACT" if previous.sha256 == candidate.sha256 else "REVIEW"
    if removed or changed or out_of_order:
        decision = "BLOCKED"
    return {
        "schema_version": 1,
        "decision": decision,
        "previous_sha256": previous.sha256,
        "candidate_sha256": candidate.sha256,
        "root": previous.root,
        "previous_count": len(old),
        "candidate_count": len(new),
        "unchanged": unchanged,
        "removed": removed,
        "changed": changed,
        "added": added,
        "out_of_order": out_of_order,
    }


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise InvalidJar("Expected PREVIOUS.jar CANDIDATE.jar [--json]. See --help.")


def render(report: dict) -> str:
    lines = [
        f"{report['decision']} | migrations: "
        f"{report['previous_count']} -> {report['candidate_count']}"
    ]
    for field in ("removed", "changed", "added", "out_of_order"):
        for name in report[field]:
            lines.append(f"  {field.replace('_', ' ')}: {name}")
    if report["decision"] == "REVIEW":
        lines.append("Artifact differs. Review changes and rehearse before deployment.")
    lines.append("No SQL was executed. Database compatibility is unknown.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    parser = Parser(
        description=__doc__,
        allow_abbrev=False,
        epilog="Exit: 0 identical, 1 blocked, 2 invalid, 3 review, 4 error. "
        "Example: python sql_migration_validator.py old.jar new.jar --json",
    )
    parser.add_argument("previous", type=Path, help="previously distributed .jar")
    parser.add_argument("candidate", type=Path, help="proposed .jar")
    parser.add_argument("--json", action="store_true", help="emit a single JSON object")
    stage = "arguments"
    try:
        options = parser.parse_args(args)
        stage = "previous"
        previous = inspect_jar(options.previous)
        stage = "candidate"
        candidate = inspect_jar(options.candidate)
        stage = "comparison"
        report = compare(previous, candidate)
    except InvalidJar as exc:
        decision, message = "INVALID", str(exc)
    except OSError:
        decision, message = "ERROR", "Cannot read JAR. Check access and retry."
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130
    else:
        print(json.dumps(report, sort_keys=True) if options.json else render(report))
        return CODES[report["decision"]]

    error = {"schema_version": 1, "decision": decision, "stage": stage, "error": message}
    print(
        json.dumps(error, sort_keys=True)
        if "--json" in args
        else f"{decision} ({stage}): {message}",
        file=sys.stderr,
    )
    return CODES[decision]


if __name__ == "__main__":
    sys.exit(main())
