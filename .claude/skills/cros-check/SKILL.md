---
name: cros-check
description: Run CROS's lint, types and tests the way they actually pass - use whenever you are about to run pytest, ruff, mypy, or report that the suite is green. Encodes the four traps that each cost this project a session: the wrong Python, an unset test-database URL that turns 451 tests into silent skips, a piped pytest whose exit status lies, and the docker-internal hostname that cannot be reached from the host.
---

# Running the checks

**One command does all of it:**

```powershell
.\scripts\check.ps1              # ruff, ruff format, mypy, and the full suite
.\scripts\check.ps1 -Fast        # skips the integration tests
.\scripts\check.ps1 -Setup       # creates and migrates cros_test, then runs
```

Use it. It reads the password out of `.env`, builds the test URL, sets
`CROS_TEST_DATABASE_URL` for the pytest step only, and checks `$LASTEXITCODE`
against each command rather than a pipeline. Reaching for raw `pytest` instead
is how every trap below gets re-discovered.

Four steps: `ruff check` and `ruff format --check` over
`src tests migrations scripts`, `mypy src scripts`, then the suite. `make
check` is the POSIX equivalent and has the same four.

`make check` calls `.venv/bin/python`, the POSIX layout, which does not exist
on this machine. On Windows, `check.ps1` is the one that runs.

## The four traps

**1. The system Python is not this project's Python.** `python -m pytest` fails
at `ModuleNotFoundError: No module named 'structlog'` before collecting
anything. Always `.venv\Scripts\python.exe -m ...`.

**2. An unset `CROS_TEST_DATABASE_URL` makes the suite lie green.** The
integration tests skip themselves and the summary is a wall of `s` with no
failures. Measured 2026-09-30: **2728 passed / 451 skipped and exit 0** without
the URL, against **3178 passed / 1 skipped and exit 0** with it. Those two runs
are indistinguishable if you only read the exit status. A run reported as
passing on the first has tested none of the stores, none of the routes, and
none of the state machine. If you did not set the URL, say "unit tests only",
never "the suite passes".

**3. The suite needs its own database, and `conftest` enforces it.** Pointed at
`cros` it would commit rows into the working data and read the operator's real
campaigns, corrupting both the data and its own verdicts. It refuses anything
not named like a test database:

```
ERROR: CROS_TEST_DATABASE_URL points at 'cros', which does not look like a
test database.
```

`cros_test` already exists on this machine. `-Setup` creates and migrates it
where it does not.

**4. `@postgres:5432` works only inside the stack.** That hostname is
docker-internal; from the host it fails to resolve and every integration test
errors at fixture setup. From the host it is `127.0.0.1:5432` - and
`127.0.0.1`, not `localhost`, because the compose override publishes on IPv4
only and `localhost` resolves to `::1` first, so psycopg waits on IPv6 and the
command looks like it hung.

## Doing it by hand anyway

When you need one file rather than the suite:

```bash
# from Git Bash, at the repo root
export CROS_TEST_DATABASE_URL="$(grep '^CROS_DATABASE_URL=' .env | cut -d= -f2- \
  | sed 's#@postgres:#@127.0.0.1:#; s#/cros$#/cros_test#')"
.venv/Scripts/python.exe -m pytest tests/integration/test_board.py -q
```

## Reporting a run: do not pass `-q`

`pyproject.toml` already sets `addopts = "-q --strict-markers"`. A `-q` on the
command line makes it **`-qq`, which suppresses the summary line entirely** - so
`pytest -q` ends at `[100%]` and there is no "3178 passed" to read. That absence
is what makes it tempting to report a count from memory.

```bash
.venv/Scripts/python.exe -m pytest                    # "3178 passed, 1 skipped in ..."
.venv/Scripts/python.exe -m pytest -q                 # ends at [100%], no count
```

So just leave `-q` off and read the line. If you already have a `-qq` run and
want the breakdown without re-running, count the result characters:

```bash
grep -o '[.sFE]' out.txt | sort | uniq -c
```

**And never pipe pytest into `tail` and then read `$?`** - that is `tail`'s
status, not pytest's, and it is `0` whatever pytest did. Redirect to a file and
check the status on its own, or use `check.ps1`, which checks `$LASTEXITCODE`
against each command for exactly this reason.

Current baseline (2026-10-22): **3409 passed, 1 skipped, exit 0**; `mypy src
scripts` clean on 269 files; `ruff check` and `ruff format --check` clean on
`src tests migrations scripts`.

**A fresh clone has no `.venv`.** Create it with
`uv venv .venv --python 3.11` then
`uv pip install --python .venv/Scripts/python.exe -c constraints.txt -e ".[dev,vision]"`.
SQLAlchemy is pinned to 2.1 because an unpinned install resolved 2.1 on
2026-10-21 and turned the gate red on deprecation warnings; a red gate on a
fresh clone is a version drift before it is a regression.
