---
name: cros-reparse
description: Start, watch, or diagnose a CROS re-parse pass over the campaign backlog. Use when asked to re-parse campaigns, when a pass is running and its state matters, or when a pass has died and you need to tell whether the code or the machine killed it. Encodes the frozen-copy convention, the DEDUPED skip, and how to read a FAILED that was not a failure.
---

# A re-parse pass

A pass walks campaigns behind the current parser version and re-derives their
`rules_spec`. On the local model that is **4-10 minutes each** against a warm
ollama, so 40 campaigns is most of a day. Measured on the 29th's third pass:
median 465s, mean 1,529s.

**Those durations are not a clean measure of the model.** The sweeper runs every
ten minutes and `campaign` is one of its kinds, so it parses briefs through the
same ollama throughout. Measured on that pass: 55 specs written between 15:55
and 02:10, of which the pass itself accounts for about 33 - the rest is the
sweeper. A pass never has the model to itself, and `ok in 465s` is a figure for
a contended ollama, not for llama3.1.

## Is one running

```bash
ls .reparse_running                                   # the marker
grep -E '^[0-9]{2}:' reparse_*.log | tail -3          # progress
stat -c '%y' reparse_*.log                            # is it still writing
```

⚠️ **A surviving marker means nothing at all, and it never did.** The launchers
set `trap 'rm -f "$MARKER"' EXIT` and then `exec` the pass - and `exec` replaces
the shell, so the trap never runs. Proven on 2026-10-09 with a two-line script:
with `exec` the marker survives a clean `exit 0`, without it the trap fires.
Every launcher up to `_run_reparse_20261009.sh` has this, so **no pass has ever
removed its own marker**, including the ones that finished. Read the log's last
line; it is the only verdict. New launchers drop the `exec`.

**A leftover marker is not evidence the pass died, so read the log's last line
before believing it.** The 29th's third pass printed
`reparse: 35 reparsed, 0 stalled, 0 failed, of 41 considered` at 02:23:01 and the
machine slept at 02:23:56 - fifty-five seconds later, `Application API`. That
was recorded here as the sleep beating the trap; it was not, because `exec` had
already discarded the trap and the marker was going to survive either way.
Delete the marker and move on; the summary line is the verdict and the marker is
only a lock.

**Never start a second pass while one is running**, and never re-parse a single
campaign by hand during one: ollama holds one model at a time, so the extra
request queues behind the walk and slows it further on top of the sweeper's
share. This is why `scripts/ab_parse.py` reads the local side from the database
instead of re-parsing it. The sweeper's own load is not something to switch off
for a pass - it is what reads the briefs nothing else will, see below.

## Starting one

Two files, by convention, both disposable and both dated:

- `scripts/_run_reparse_<date>.sh` - the launcher. Sets the marker with an
  `EXIT` trap, exports `REPARSE_LOG`, and `exec`s the loop.
- `scripts/_reparse_pass_<date>.sh` - a **frozen copy** of the loop.

**The frozen copy is the point, and it is not optional.** Bash re-reads a
script as it executes it, so running the live `scripts/reparse_backlog.sh`
makes it uneditable for the length of the walk - which is how a bug in it
survived three sessions. Copy it, run the copy, and **do not edit the copy
while it runs.**

## Reading the log

```
17:54:36 [20/41] 01a0c49c... ok in 746s -> s1.1 rate=1 per 1000 (assumed) views
15:55:23  [1/41] 01a0cfc0... reached DEDUPED inside the last 30m - skipped
00:11:29 [21/41] 01a0b9f6... ok in 22611s -> s1.1 ...
```

- **`skipped` at DEDUPED** is correct, not a failure. The campaign moved
  recently, so something may be walking it; the pass defers rather than
  double-parsing. The sweeper takes it, or a later pass does.
- **`(assumed)`** is the script's own label for a rate that came from the
  per-platform entries rather than from a single stated figure. It is **not** a
  lost field: checked on 2026-09-30, all 127 such rows derive their rate from
  the platform entries and 340 of 340 of those carry their basis. Do not report
  it as a parsing defect.
- **A huge `ok in <seconds>`** - 22611s against a 465s median - is a sleep the
  campaign survived rather than a slow parse. Worth noting, not worth chasing.
- **`STALLED`** means the parser version did not move: a step was refused, and
  the reason is in the log body.

## When a pass dies

Four have. **The code was involved in none of them.** Before looking at the
code:

**Check free memory first, because a memory kill leaves no trace on the stack.**
On 2026-10-09 a gate walk died at category 12 of 17 with **1.96 GB free of
32 GB** - ollama holding llama3.1, Docker holding the stack, and a browser
holding the rest. Nothing exited, nothing logged a reason, and the campaign was
left in a resumable state, so it reads exactly like a walk that chose to stop:

```powershell
$os = Get-CimInstance Win32_OperatingSystem
"free {0:N2} GB of {1:N2}" -f ($os.FreePhysicalMemory/1MB), ($os.TotalVisibleMemorySize/1MB)
```

The three sleeps are the other way a pass dies:

```powershell
Get-WinEvent -FilterHashtable @{LogName='System'; Id=42} -MaxEvents 5 |
  Select-Object TimeCreated, Message
```

Id 42 is the sleep, and its reason distinguishes a deliberate sleep
(`Application API`, `Button or Lid`) from an idle timeout. Only the idle path is
what `_keep_awake.ps1` suppresses, so a deliberate sleep going through is not
that script failing.

**A `FAILED in <n>s` right before a kill is usually not a failure.** On the
29th, `[4/39]` read `FAILED in 373s` with four `llm.completed` lines landing
normally, the last two seconds before the kill. Check the JSON events around
the timestamp before believing the verdict:

```bash
tail -5 reparse_<date>.log            # the raw events
docker ps -a --format "{{.Names}} {{.Status}}"   # look for Exited (137)/(143)
```

`Exited (137)` and `(143)` across the stack, plus `service "postgres" is not
running`, is the machine having taken Docker Desktop down - not a code path.

## What would retire this whole skill

Hosted inference. A pass that takes minutes instead of twelve hours does not
need a marker, a frozen copy, or a sleep diagnosis. See the `cros-llm` skill
and the provider section of `docs/history/session-log-2026-08-to-10.md`.
