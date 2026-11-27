# Videos made on a friend's PC - design

## Intent

The operator (the boss, `admin`) wants a friend to work on CROS from the
friend's own PC: the friend downloads a program, signs in with his own
account, and **the videos are made on his machine, not the operator's**. The
operator stays the big admin who sees and controls everything. Making a video
from an account must be simpler than today's Montage page, where every step of
every source is its own button. Asked on 2026-11-27: *"i want my friend to
download it in his pc and use his pc not mine ... the videos creation are gonna
be in his pc ... improve the video creation from the account and put it more
simple"*.

Standing rule this builds on (2026-10-22): friends get the interface, never
the code. What runs on a friend's PC is a packaged agent that does the heavy
work and carries no decision engine and no database access.

## Goals

- A new role, `maker`, for friends. A maker sees what a member sees, and may
  press only on the Make-a-video page and his own PC connection.
- A campaign records **who makes its videos** (`campaigns.maker_id`).
- The heavy video work of a maker's campaign runs on that maker's PC:
  transcription, the sound/face/text scans, probing and rendering.
- A Windows program (`CROS-Agent`) the maker downloads from his account page,
  starts, and pastes two things into: the dashboard link and his PC key.
- A Make-a-video page (`/make`): one line per campaign ready for video, one
  button, a link box when the campaign has no footage, a progress sentence, and
  the finished video playing inline.
- If the maker's PC is off, his videos wait and carry on by themselves when it
  reconnects.

## Non-goals (this round)

- Downloading the source footage on the friend's PC: the operator's PC still
  fetches the link and stores the file; the agent downloads it once and keeps
  it in a local cache.
- The AI judge and the model edit stay on the operator's PC (one call per
  source; the CPU-heavy part is transcription, scans and rendering).
- Publishing from the friend's own social accounts.
- A fixed public address. The agent's server address is a setting; a fixed one
  (Tailscale Funnel, or a domain on a free Cloudflare account) is the
  operator's later decision - Funnel is free on every plan but in beta, and the
  free plan is for non-commercial use.

## Anti-goals

- The agent carries `cros.campaign`, the gates, scoring, the API or any
  database code. A test enforces the import boundary.
- A maker's video is silently made worse because his PC went offline halfway
  (a scan that cannot run must stop the step, not degrade it).
- The campaign card grows a button. It stays Approve and Reject only.
- Any paid service.

## Approaches considered

1. **Remote ports (chosen).** Every heavy step already calls a port
   (`TranscriptionClient`, `LoudnessProbe`, `SalienceScanner`, `TextScanner`,
   `VideoRenderer`), and every adapter reads media through `StorageProvider`.
   On the server, a routing adapter sends a port call to the maker's agent as
   a queued call and waits for its answer; the agent runs the same local
   adapters it would run here, over an HTTP storage that downloads from the
   server and uploads the finished clip. The step code - and its 3500 tests -
   is untouched.
2. **Agent runs whole steps.** One round trip per step, but every step must be
   split into prepare / compute / commit, and the agent needs the planners and
   policies. A re-architecture the project has said no to.
3. **The friend runs a full worker on a private network.** Needs the database
   and object store reachable from his PC and ships the whole image - the
   source and the credentials. Ruled out by the standing rule.

## Shape

- **Server**: tables `agents` (one per connected PC: owner, key hash, last
  seen, capabilities) and `agent_calls` (kind, request, state
  queued/claimed/done/failed, result, error, lease). Routes under `/agent/*`
  with a bearer PC key: hello, next (long poll), result, media download, stat,
  and an upload accepted only for the output of a render call that agent
  holds. Celery routes any task whose campaign has a maker to queue
  `cros.remote`, consumed by a `worker-remote` service; a pre-run hook binds
  the maker's agent so the routed adapters go remote, and refuses up front
  when that agent is offline.
- **Agent** (`cros.agent`): config in `%APPDATA%\CROS-Agent\agent.json`, an
  HTTP storage with a disk cache verified by size and checksum, an executor
  mapping call kinds to the local adapters, and a loop that says hello every
  30 s and long-polls for work. Packaged with PyInstaller and FFmpeg into a zip
  the account page serves.
- **Simple page** (`/make`): campaigns that are approved or already have
  footage, each with one button "Make the video", and for an admin a choice of
  who makes it.

## Left to the builder

Names of internal helpers, the long-poll interval within 25 s, the agent's
console wording, and the page's layout within the board's existing CSS.
