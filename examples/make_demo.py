"""Write three deterministic synthetic JARs in a new directory."""

import argparse
import zipfile
from pathlib import Path

BASE = {"V1__books.sql": "CREATE TABLE books (id INT PRIMARY KEY);\n"}
CASES = {
    "previous.jar": BASE,
    "changed.jar": {"V1__books.sql": "CREATE TABLE books (id BIGINT PRIMARY KEY);\n"},
    "added.jar": {**BASE, "V2__title.sql": "ALTER TABLE books ADD title TEXT;\n"},
}


def generate(destination: Path) -> None:
    destination.mkdir()
    for filename, migrations in CASES.items():
        with zipfile.ZipFile(destination / filename, "x") as jar:
            for name, sql in migrations.items():
                entry = zipfile.ZipInfo("BOOT-INF/classes/db/migration/" + name)
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                jar.writestr(entry, sql.encode("utf-8"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path, help="new folder, e.g. demo")
    args = parser.parse_args()
    try:
        generate(args.destination)
    except OSError:
        parser.exit(
            2, "Use a new directory under a writable parent. Existing files are kept.\n"
        )
