---
name: cros-stack
description: Rebuild and restart CROS's docker services without killing work in flight, and verify what a container is actually running. Use before any `docker compose build`, `up`, or `restart`, and whenever you need to know whether a source change has reached a running service. Encodes two lessons that each cost a session - a build log is not evidence, and the build context is the working tree, not HEAD.
---

# The stack

Nine services: `api`, `worker`, `beat`, `postgres`, `redis`, `minio`,
`backup`, `backup-media`, and a `jarvis-pgtest` that belongs to something else.
`api` serves the dashboard and the board on `127.0.0.1:8000` and is the whole
operator interface.

## Rebuild one service, not the stack

```bash
docker compose up -d --build --no-deps api
```

**`--no-deps` is not optional when anything is in flight.** Without it compose
recreates the dependencies too, and `worker` going down mid-campaign costs
whatever it was walking. A re-parse pass runs for hours: check for
`.reparse_running` and read `reparse_*.log`'s last line before touching
`worker` or `beat`. `api` alone is always safe - nothing long-running lives
there.

## A build log is not evidence

This project has shipped a worker image a day behind the fix it was supposed to
carry, with a clean build log. **Check inside the container:**

```bash
docker compose exec -T api python -c "
import inspect, cros.api.board as b
src = inspect.getsource(b)
print('parse_now:', 'parse_now' in src)
"
```

For a route, ask the running service rather than the source:

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:8000/board/pulse
```

Note what a status code does and does not prove. On the board, a missing token
gives `401` and a missing route gives `404`, so an unauthenticated `404` is
evidence the route is gone - but only because the auth check would have fired
first. Reason about the specific handler before reading a code as proof.

**And `find_spec` is not evidence either, because an empty directory is a
package.** Checking the Telegram removal on the 30th, `worker` answered that
`cros.infrastructure.telegram` was *present* while `cros.cli.control` and
`cros.core.notify` were gone. The package's files had been deleted in
`c4b8b9e`; the directory had not, git does not track an empty one, and Python
imports any directory as a namespace package - so `COPY` carried the ghost into
every image. `rmdir` and rebuild. When a module has to be *absent*, ask for an
attribute rather than a spec:

```bash
find src tests -type d -empty      # before believing a deletion shipped
```

## The build context is the working tree

`docker compose build` copies the working directory, not `HEAD`. **Uncommitted
edits ship.** This has already happened here: a rebuild for one change carried
a second, unrelated, uncommitted change into production a day early. Before
building, run `git status --short` and know what is going along for the ride.

The converse trap is the same fact from the other side: a change you committed
but did not rebuild is not running. Committed and deployed are two separate
facts about this project and both have to be stated separately.

**And it copies the tree at the moment `COPY` runs, not at the moment you typed
the command.** A build started in the background while you are still writing
code copies whatever existed when it reached that layer - which on 2026-10-02
was an `api` image with no `montage.py` in it, built from a log full of `DONE`
and recreated without complaint. The `apt` layer here takes five minutes on a
160 kB/s mirror, so the gap between "I started the build" and "it copied my
files" is long enough to lose a whole module in. **Finish editing, then build**,
and check inside the container afterwards:

```bash
docker compose exec -T api python -c "import cros.api.montage; print('ok')"
```

**A fresh `exec python -c` is not the serving process, either.** It does not run
the FastAPI lifespan, so anything wired at start-up - `configure_providers_from_settings`,
which is what makes the ethical gate answerable - is unwired in it. On
2026-10-02 that made `TaskEthicalReleaser.releasable` raise "No ethical gate is
configured" in a probe while the serving process was wired correctly all along.
Use `exec` to ask what *code* is in the image; ask the running service, or read
what it wrote to the database, for what is *configured*.

## After a rebuild

```bash
docker ps --format "{{.Names}} {{.Status}}"
curl -s -o /dev/null -w "health=%{http_code}\n" http://127.0.0.1:8000/health
```

`api` reports `(healthy)` via its own healthcheck; give it ~12s. If a pass was
running, confirm it moved: `grep -E '^[0-9]{2}:' reparse_*.log | tail -2`.

## Sleep takes the stack with it

The machine sleeping has killed three passes. Containers do come back on wake;
a host shell does not, which is why a pass dies and the stack survives.

The two recorded kills were **not** idle timeouts - `Get-WinEvent` Id 42 gave
`Application API` and `Button or Lid` - so `scripts/_keep_awake.ps1`, which
suppresses only the idle path via `SetThreadExecutionState`, could not have
stopped either.

**Check the settings rather than repeating them.** `NEXT_SESSION.md` asserted
for several sessions that AC standby here was already `never`. Measured
2026-09-30, it was `0x0e10` - 3600s, **sixty minutes** - so an idle path was
armed the whole time and the only thing closing it was a userland script:

```powershell
$g = '381b4222-f694-41f0-9685-ff5bb260df2e'
powercfg /query $g SUB_SLEEP STANDBYIDLE | Select-String 'Index'
powercfg /change standby-timeout-ac 0      # never; 60 restores it
```

Re-measured 2026-09-30: AC is `0`, as claimed. **The DC index is still
`0x0e10` - sixty minutes on battery**, so a long walk on an unplugged machine
has the idle path armed whatever AC says. `powercfg /change standby-timeout-dc 0`
closes it; it is left alone here because nothing has asked for a walk on
battery. The **lid** setting is hidden on this machine - the query for
`5ca83367-6e45-459f-a27b-476b1d01c936` returns only the scheme header - so do
not blind-write it. That leaves closing the lid as the one open path: for a long
walk, leave the machine open.

The durable fix, named in the session log (`docs/history/`) and not built, is to move the loop
into the stack as a `restart: unless-stopped` service.
