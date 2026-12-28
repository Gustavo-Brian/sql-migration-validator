# SQL Migration Validator

Before shipping a Java application, check whether its new JAR rewrites SQL migrations
that customers may already have run. This offline Python CLI compares two artifacts,
lists the differences and returns a decision a pipeline can act on.

**Python 3.14 · Standard library only · Offline**

Gustavo Brian developed the original check as part of a larger platform.
This standalone adaptation was built with assistance from Codex.

## Install and run

On Linux, use CPython 3.14 with `venv` and zlib. Clone the source and run
these commands in Bash. After cloning, the validator needs no package
downloads, JVM, Flyway installation, network connection or database.

```bash
git clone https://github.com/Gustavo-Brian/sql-migration-validator.git
cd sql-migration-validator
python3.14 -m venv --without-pip .venv
source .venv/bin/activate
python -I sql_migration_validator.py --help
```

Pass the previously distributed JAR first. Use stable local copies from a trusted
build. Substitute your own paths in this command.

```bash
python -I sql_migration_validator.py "previous build.jar" candidate.jar --json
```

## Two-minute demo

Run these commands individually in an interactive shell. The second comparison
intentionally exits with 1 and the third with 3.

```bash
python -I examples/make_demo.py demo
python -I sql_migration_validator.py demo/previous.jar demo/previous.jar
python -I sql_migration_validator.py demo/previous.jar demo/changed.jar
python -I sql_migration_validator.py demo/previous.jar demo/added.jar --json
```

1. The generator writes three deterministic test archives into a **new** directory.
   It refuses existing destinations. For another run, reuse the JARs or choose a
   fresh directory, including after a partial write.
2. Comparing the same JAR gives `SAME_ARTIFACT` (0).
3. In `changed.jar`, the original table definition uses `BIGINT` in place of `INT`.
   A fresh install and an upgraded database could now disagree. The terminal shows

```text
BLOCKED | migrations: 1 -> 1
  changed: V1__books.sql
No SQL was executed. Database compatibility is unknown.
```

4. In `added.jar`, V1 is intact and V2 adds a title column. The JSON includes these
   fields (excerpt). A later migration can still destroy data.

```json
{
  "schema_version": 1,
  "decision": "REVIEW",
  "unchanged": ["V1__books.sql"],
  "added": ["V2__title.sql"],
  "removed": [],
  "changed": [],
  "out_of_order": []
}
```

## Decision contract

| Exit | Decision | Meaning |
|---:|---|---|
| 0 | `SAME_ARTIFACT` | Both JARs have the same SHA-256 and a supported history. |
| 1 | `BLOCKED` | A previous name disappeared, its bytes changed, or an addition is out of order. |
| 2 | `INVALID` | Bad arguments, missing input, unsupported layout, ambiguous versions or malformed data. |
| 3 | `REVIEW` | Different JAR, no detected historical violation. Review and rehearse the update, even if only packaging changed. |
| 4 | `ERROR` | File access or I/O failed. Check the inputs and retry. |

Completed comparisons go to stdout. With `--json`, schema 1 also includes
`previous_sha256`, `candidate_sha256`, `root`, `previous_count` and `candidate_count`.
The two inventories are `unchanged + changed + removed` and
`unchanged + changed + added`. The `out_of_order` list is a subset of `added`.
Lists use numeric version order. Reports include migration filenames, never SQL text.

On exits 2 and 4, stdout stays empty. The diagnostic goes to stderr. In JSON mode
it contains `schema_version`, `decision`, `stage` and `error`. Use the decision code for
automation. Help exits 0. Interrupts during inspection exit 130.
Treat any unexpected exit as a failure.

## Pipeline example

Use a trusted copy of the script with immutable inputs. This Bash gate stops on
every nonzero result. Route 3 to a separate human review in your CI system.

```bash
status=0
python -I sql_migration_validator.py "$PREVIOUS_JAR" "$CANDIDATE_JAR" --json || status=$?
case "$status" in
  0) echo "Identical artifact" >&2 ;;
  3) echo "Review and rehearsal required" >&2 ;;
  1) echo "Migration history violation" >&2 ;;
  *) echo "Comparison failed" >&2 ;;
esac
exit "$status"
```

The [verification workflow](.github/workflows/verify.yml) tests the tool itself
on pull requests, main pushes and manual dispatch. Its smoke test **expects**
exit 1 for a deliberately modified fixture.

## Rules and limits

- Each input is a regular, non-symlink `.jar` file. Supply one flat migration
  directory, either `BOOT-INF/classes/db/migration/` (Spring Boot) or
  `db/migration/` (plain JAR). Mixing or switching layouts is invalid.
  The baseline must have migrations. A nonempty candidate archive with none
  in scope reports removal of the entire history.
- Names follow `V[0-9]+([._][0-9]+)*__[A-Za-z0-9_-]+\.sql` (200 characters
  maximum). Each numeric component ignores leading zeros. Trailing zero
  components are dropped. Thus `V1`, `V01.0` and `V1_0` collide.
  Repeatable scripts, subdirectories and other files in the migration folder
  are unsupported.
- Identity is the exact filename. Compare raw UTF-8 file bytes by SHA-256,
  including line endings. Renaming removes the old name and adds a new one.
  New versions must exceed the **previous** maximum, even if it was deleted.
  Version gaps are allowed. The order of ZIP entries has no effect.
- Per JAR, allow up to 512 MiB on disk, a 4 MiB central directory and 20,000
  entries. Use classic single-disk ZIP without ZIP64. SQL must be stored or
  deflated, at most 2 MiB compressed per entry, 1 MiB expanded per file and
  4 MiB expanded in total. Duplicate paths, unsafe path components, symlinks
  and encrypted entries are refused. No files are extracted.
- Only selected SQL payloads are decoded and checked. Other entries affect
  the whole-JAR digest. Nested JARs, custom locations, Java migrations and
  the actual Flyway history table are outside scope. This is not a full ZIP
  verifier or a signature check.

**Historical integrity does not guarantee semantic SQL compatibility or successful
execution against a real database.** Validate the actual upgrade separately on an
isolated copy of representative data.

## Tests

```bash
python -B -m unittest discover -s tests -v
```

Tests create temporary archives, check the comparison rules and run the CLI in
subprocesses. Optional maintainer checks with Ruff 0.14.10 are
`ruff check --no-cache .` and `ruff format --check --no-cache .`.
Run `deactivate` when finished. The CLI leaves no service running.

## Project Background

This started as an update check inside a local software development platform.
It used to require a complete runtime bundle with manifests and deployment files.
The independent tool accepts two JARs directly. The archive reader checks names,
limits and hashes. A pure comparison function evaluates the history, and the CLI
renders the result. That separation lets the same rules drive a terminal session
and a CI gate without starting the application.
