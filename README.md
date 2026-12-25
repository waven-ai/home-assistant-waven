# Waven for Home Assistant

Cloud-quality speech for Home Assistant's Assist — your own **cloned voice**,
**streaming multilingual** transcription, and **per-pipeline model choice** —
running on Waven's GPUs so an HA Green or a Pi 4 doesn't need an NVIDIA box in
the closet.

> **For example:** say a French sentence into an English Assist pipeline and
> the transcript keeps up; have Home Assistant read a bedtime story in your own
> cloned voice.

Wake word, voice activity detection and intent matching stay **local**. Only the
post-wake utterance (transcribed) and the response text (synthesised) ever reach
Waven.

## Two ways to install

| | [`custom_components/waven/`](./custom_components/waven) | [`waven-wyoming-proxy`](https://github.com/waven-ai/waven-wyoming-proxy) |
|---|---|---|
| **What** | Native HACS integration (runs inside HA) | Standalone Wyoming add-on / Docker image |
| **For** | Most people — five clicks, full options | Privacy-minded, HA Core in a venv, or non-HA Wyoming clients (Rhasspy) |
| **STT** | **Streaming** WebSocket (partials decode live) | Batch (single final transcript per utterance) |
| **Voice routing** | Category and notification voices + per-call override | Single default voice |
| **Daily cap + audit card** | Yes, in HA with notifications | Process-local cap |
| **Setup** | Settings → Devices & Services → **Waven** → paste key | Add-on Store → add our repository → install → Wyoming Protocol |

Both speak to the same Waven account and the same minute pool. Pick the
integration unless you specifically want our code out of HA's process.

### Custom integration (recommended)

1. Add this repository as a [HACS](https://hacs.xyz) custom repository (category
   *Integration*), install **Waven**, and restart Home Assistant.
2. **Settings → Devices & Services → Add Integration → Waven**, paste your
   `wvn_…` API key from **Account → API keys** in the Waven dashboard.
3. Open the integration's **Configure** panel to assign voices per response
   category, choose the STT model, and set the daily cap.
4. In your **Assist pipeline**, pick *Waven* for speech-to-text and
   text-to-speech.

> **One-time prerequisite:** make sure the Waven account has accepted the
> current Terms of Service and Privacy Policy in the dashboard
> (<https://waven.ai/dashboard>). **Text-to-speech (HTTP 428) and
> speech-to-text (streaming close 1008 `consent_required`) are blocked until
> the terms are accepted** — the integration posts a Home Assistant
> notification with that link the first time it happens.
>
> A **restricted (scoped) API key** needs `account:read`, `tts:generate`,
> `stt:stream`, `stt:transcribe` and `voices:read`. A missing scope is reported
> as its own notification naming the scope; it does not start re-authentication,
> since the same key would be refused again.

### Wyoming add-on

1. **Settings → Add-ons → Add-on Store → ⋮ → Repositories**, add
   `https://github.com/waven-ai/waven-wyoming-proxy` — a Home Assistant add-on
   repository — then install **Waven Wyoming Proxy** from the store.
2. Paste your `wvn_…` API key in the add-on's **Configuration** tab, pick a
   default voice, and start it.
3. **Settings → Devices & Services**: the add-on (0.3.1+) announces itself, so
   configure the **Wyoming Protocol** card under *Discovered*, then select the
   STT and TTS services it advertises in your Assist pipeline.

The add-on also maps port `10300` on the host, and Wyoming has no
authentication, so anything on your LAN can use your Waven minutes through it.
Home Assistant does not need that mapping; clear it in the add-on's
**Network** settings unless a client outside HA connects to it.

Every option, the plain-Docker path, and the manual `/addons`-copy fallback are
in the [`waven-wyoming-proxy` README](https://github.com/waven-ai/waven-wyoming-proxy#readme).

## Voice cloning — the hybrid policy

> **0.3.0 is a required update.** The Waven server retired OmniVoice, the
> cloning engine 0.2.0 and older use, and refuses it with HTTP 400
> `model_retired` — on an old release every cloned-voice response is silent.
> 0.3.0 routes clones to Chatterbox; nothing needs reconfiguring. See
> [`CHANGELOG.md`](./CHANGELOG.md).

Cloning (Chatterbox) is heavier than the stock Kokoro voices, so by default the
integration routes by **response category** to keep first impressions snappy:

| Response type | Default voice | Why |
|---|---|---|
| Quick acks ("OK", "Done") | Kokoro stock | Must feel instant. |
| Confirmations ("Turning off the kitchen lights") | Kokoro stock | Sub-second matters here. |
| Long announcements (morning briefing, bedtime story) | Your cloned voice | The ~600 ms clone overhead amortises over a long utterance — this is the magic moment. |
| Errors | Kokoro stock | Errors should be instant. |

The voice you pick decides the model. Stock voices use **Kokoro** (about 0.3 s
for a short sentence). **Chatterbox — natural, slower** and your clones use
**Chatterbox** (about 1.4 s, more expressive). Those times are the model alone.

Assign each slot in the **Configure** panel. You can also override per call with
the standard `voice:` option on `tts.speak` (e.g. `gallery:<your-voice-id>`), or
set every slot to your clone if you want it always.

To use different voices for calendar reminders, security alerts or a named
notify target, enable **Configure notification voices** in that panel. Choose
or enter a source/target name, then select a stock or gallery voice. You can
configure several assignments in one visit. Closing a later picker keeps
the settings and voice assignments you already submitted. To remove an
assignment, select its name and choose **Use category voice (no override)**.
Assignments belong to that Waven household and take effect without reloading it.

Pass that name as `notification_target` in `waven.speak`, or under `options`
in `tts.speak`. Names ignore case and surrounding spaces. Voice selection is:
explicit `voice` → configured notification voice → category voice. Unknown
names use the category voice. The name is an automation label: Waven does
not infer the originating calendar/security integration or invoke a `notify`
service from it. The media player still controls where the speech plays.

A cloned voice speaks the 23 languages Chatterbox Multilingual supports (ar, da,
de, el, en, es, fi, fr, he, hi, it, ja, ko, ms, nl, no, pl, pt, ru, sv, sw, tr,
zh). Any other pipeline language is sent as `Auto`.

The device also exposes four **Voice** select entities and two number entities:
**Daily voice cap** and **Speech speed** (0.5 to 2; 1 is the voice's own pace,
higher is faster). Changes take effect immediately. Connection and pipeline options
(API key, region, STT mode/language, TTS format) reload the entry.

### Automation services

`waven.speak` takes `message`, `media_player_entity_id`, optional `category`
(`ack`, `confirmation`, `announcement`, `error`), optional `notification_target`,
optional `voice` (`kokoro:<speaker>`, `chatterbox:default` or `gallery:<voice-id>`) and optional
`speed` (0.5 to 2, instead of the **Speech speed** setting). It uses the household's TTS entity,
notification/category routing and cap, with core `tts.speak` handling playback. Each call
requests fresh synthesis; actual usage is recorded once by the TTS entity.

After assigning a voice to `calendar`, an automation can use:

```yaml
action: waven.speak
data:
  message: "Your next meeting starts in five minutes."
  media_player_entity_id: media_player.kitchen
  category: announcement
  notification_target: calendar
```

For direct `tts.speak` calls, put `notification_target: calendar` under
`data.options`. Voice-setting changes also update the audio cache key, so an
identical reminder uses its newly selected voice. `waven.speak` additionally
chooses the language from the selected voice; direct `tts.speak` calls use
the requested TTS language.

`waven.transcribe` takes exactly one `media_id` (a `media-source://` identifier)
or HTTP(S) `url`, optional `language`, and `model` (`auto`, `parakeet` or
`cohere`).
Uploads are bounded to 25 MiB. It returns `{entry_id, text, audio_seconds, model}`
and fires `waven_transcription` with the same fields; use `response_variable`
in automations. The event and response include transcript text, while the local
audit remains metadata-only. A completed file can cross the daily cap because
its duration is not known before transcription; subsequent requests are blocked.

**Reloads mid-request.** Changing connection or pipeline options reloads the
entry, which cancels any service call in flight. `waven.transcribe` is safe to
retry: it is stopped before anything is transcribed, recorded or billed, and
raises "Waven entry reloaded during the request; retry". `waven.speak` cannot
promise that — the reload can land after the announcement was synthesized and
played — so it raises "…the announcement may already have played — retry only
if it did not". Audio that already exists is charged once, and its usage is
recorded on the reloaded household rather than lost.

Both services accept `entry_id` or `device_id`. Select one explicitly when more
than one household is loaded. Missing/ambiguous targets and an exhausted local
cap raise a Home Assistant error. The number entity controls only the local cap;
**Server household voice cap** shows the calling key's separate UTC-day cap in
minutes, with `used_seconds`, `scope` and `uncapped` attributes. It is unavailable
on older backends or failed audit polls. An uncapped key has an unknown numeric
state with `uncapped: true`; missing Redis usage remains `null`.

```yaml
action: waven.speak
data:
  message: Dinner is ready.
  category: announcement
  media_player_entity_id: media_player.kitchen
```

```yaml
action: waven.transcribe
data:
  media_id: media-source://media_source/local/command.wav
  model: parakeet
  language: en
response_variable: transcription
```

## The daily cap

A stuck microphone or a runaway capture automation could otherwise stream hours
of audio. The integration enforces a **per-household daily cap** (default
30 min combined STT + TTS, adjustable). At 80 % it posts a Home Assistant
notification; at 100 % cloud voice **pauses until local midnight** — but your
automations keep running and your lights still turn off. The cap, the usage
accounting, and the "what did Waven hear?" audit card live **in Home Assistant**,
along with persistent storage and notifications. The backend also supports an
optional daily backstop keyed on the API-key row, resetting at **UTC midnight**.
Existing keys have no server cap; the local setting is not automatically synced
to the backend. The two caps have independent day boundaries.

A spoken response reserves an estimated second per 21 characters, with a
one-second minimum. Other requests see the reduced balance while synthesis is
in progress. A longer response can take usage over the cap, and a reply that
has started is allowed to finish. A streaming
utterance holds nothing, because its length is unknown until it ends.
**Voice remaining today** counts these holds. **Voice used today** and
**Daily cap reached** count only finished requests.

### Set the server cap

Use `PUT /api/v1/keys/{key_id}/household-cap` with a JSON body such as
`{"ha_daily_cap_minutes": 30}`. The value is whole minutes, matching HA's local
option, from 1 to 1440 (24 hours). Send `{"ha_daily_cap_minutes": null}` to clear
it. The response, key listing and key creation response expose the nullable
`ha_daily_cap_seconds` value (1800 for 30 minutes); new keys remain uncapped.

Authenticate with the owner's dashboard JWT, Waven session token or unrestricted
API key, as for other key-management routes. Scoped and sandbox API keys cannot
manage caps. Unknown, foreign, revoked and expired target keys return 404.
Updating the cap preserves the key's usage already counted today. This changes
only the optional UTC-day server backstop; HA's local cap remains independent.

## "Why not just run Whisper locally?"

- **Speed on Pi-class hardware is bad.** Whisper-tiny on a Pi 4 is several times
  slower than real time for noisy utterances; the user notices every command.
- **Quality on Pi-class hardware is bad.** Whisper-tiny WER on conversational
  speech with a mid-quality mic is well above 10 %; commands miss often enough
  that people give up.
- **Local voice cloning doesn't exist.** Local TTS is Piper-class — no
  open-weight cloning model runs comfortably on a Pi.

"Whisper-large on a 3090 in the closet" is a fine answer — for the small,
technical audience that already built it. This integration is for everyone else:
cloud-quality voice without the GPU.

## Privacy

- **What never leaves the house:** wake-word audio, VAD audio between wake
  events, intent decisions, sensor/automation state, your device list.
- **Retention:** Waven does not keep the utterance audio Home Assistant sends
  for speech-to-text once processing ends. While it is processed, our servers
  can write the audio to temporary files; the English recognizer always does.
  Those files are deleted when processing finishes, which can be shortly after
  you cancel. A crash, a stuck decode or a failed cleanup can leave a file
  behind. This audio never enters Waven's output cache.
  Synthesized responses sit in Waven's standard 72-hour output cache. Turning
  off *Allow Waven's short-term audio cache* in options stamps every request
  with `X-Waven-Retain-Audio: false`, **which the backend enforces**: each
  flagged clip is deleted as soon as Home Assistant has downloaded it, and a
  clip that is never downloaded is removed by the hourly server-side cleanup
  sweep — normally within minutes of that sweep, and in the worst case a little
  over an hour after it was rendered. The trade-off rides on the same switch:
  because the clip is gone after the first download, a response whose download
  is interrupted is lost (not retried) rather than kept, and Home Assistant
  stays silent for that one utterance. Reference audio for cloned voices you
  saved to your gallery is user-managed persistent storage and is not affected
  by this toggle — delete the voice in the dashboard to remove it. (See
  `const.RETENTION_HEADER` and `backend/app/request_source.py`.)
- **Audit:** the *Recent voice requests* sensor exposes a local log (timestamp,
  model, duration) so you can answer "what did Waven hear last night?" without
  leaving HA.

## For developers

```
homeassistant/
├── custom_components/waven/    # the HACS integration (native HA stt/tts entities)
├── waven-wyoming-proxy/        # the standalone Wyoming add-on / Docker image
│   └── tests/                  # World C — HA-free Wyoming proxy tests
├── hacs.json                   # HACS metadata (this dir is the integration repo root)
├── pytest.ini                  # HA-free suite config (asyncio auto)
├── tests/                      # World A — HA-free unit tests (api client + pure modules)
└── tests_ha/                   # World B — HA-harness tests (config flow, coordinator, entities)
```

Tests run in **two environments that must stay separate** — the
`pytest-homeassistant-custom-component` plugin and the synthetic-`waven`
bootstrap in `tests/conftest.py` can't share one pytest session:

```bash
cd homeassistant

# Create separate gitignored environments under the monorepo root.
python3.12 -m venv ../.venv/ha-unit
python3.12 -m venv ../.venv/ha-runtime

# Worlds A + C — fast, no Home Assistant install (api client incl. its
# WebSocket path, the Wyoming proxy, and the pure const/audio/quota/routing modules)
../.venv/ha-unit/bin/pip install -r requirements-test.txt
../.venv/ha-unit/bin/python -m pytest tests waven-wyoming-proxy/tests -q

# World B — full HA runtime (config flow, coordinator, entities, diagnostics, setup)
../.venv/ha-runtime/bin/pip install -r requirements-test-ha.txt
../.venv/ha-runtime/bin/python -m pytest tests_ha -q
```

CI gates both as the `ha-integration-test` and `ha-runtime-test` jobs.

### Endpoints used (all verified against `backend/app/routers`)

| Purpose | Call |
|---|---|
| Validate key + tier + quota | `GET /api/v1/user` |
| Probe optional support | `capabilities` in `GET /api/v1/user` (absent flags mean false) |
| Server HA audit + key cap | `GET /api/v1/usage/ha-audit?from=&to=` (only when advertised) |
| List cloned voices | `GET /api/v1/voice-gallery` |
| Stock voice catalogue | `GET /api/v1/voices` (cached 6 h; bundled list as fallback) |
| TTS | `POST /api/v1/generate` (multipart) → `GET /api/v1/audio/{uid}/{file}` |
| Streaming STT | `WS /api/v1/stt/transcribe/stream` (config frame → `pcm_f32le` frames → `{"type":"end"}`) |
| Batch STT (service + proxy) | `POST /api/v1/stt/transcribe` (multipart) |

Auth is `Authorization: Bearer wvn_…` on every call; every request also carries
`X-Waven-Source` — the integration sends `home-assistant` and the Wyoming proxy
sends `home-assistant-wyoming`. The backend allowlists both and folds them into a
single `source="ha"` value on the `Generation` / `Transcription` row (any other
or absent value stays `NULL`, the implicit dashboard/app/API bucket). That slice
surfaces under `usage.source_breakdown.ha` in `GET /api/v1/user` — display-only,
so it never gates admission or changes the shared STT+TTS quota pool.

### Publishing (maintainers)

The monorepo is the single source of truth; two **public GitHub** repos are
downstream mirrors that HACS / GHCR consume:

| Source (here) | GitHub repo | What runs there |
|---|---|---|
| `custom_components/waven/` + `hacs.json` + `README.md` | `waven-ai/home-assistant-waven` | `.github/workflows/validate.yml` (hassfest + HACS); HACS installs from its releases |
| `waven-wyoming-proxy/` | `waven-ai/waven-wyoming-proxy` | `.github/workflows/build-image.yml` → multi-arch `ghcr.io/waven-ai/waven-wyoming-proxy` |

Bump the version in `custom_components/waven/manifest.json` (integration) or
`waven-wyoming-proxy/config.yaml` (proxy) to cut the next release. The test-only
files (`tests/`, `tests_ha/`, `requirements-test*.txt`, `pytest.ini`) are pruned
from the integration mirror.

**Chatterbox switch (integration 0.3.0, proxy 0.2.0).** These are
required releases. The Chatterbox backend has been in production since
2026-10-07 and rejects `model=omnivoice` with a 400 `model_retired`, so an
installed 0.2.0-or-older integration or 0.1.1 proxy speaks nothing for cloned
voices. The integration surfaces a persistent "update the integration"
notification on a `model_retired` refusal; the proxy logs it.

**Release ordering for 0.2.0.** Prefer deploying the D11 backend before the
owner publishes the integration. Diagnostics now probes the account's
`capabilities`; absent support reports false and the server cap sensor stays
unavailable, so an older backend does not block setup. This replaces the 0.1.1
build-time enforcement assertion.

**How to push.** `scripts/ha-mirror/publish.sh` builds both mirror trees
(prunes the test-only files, hoists the add-on's whole `.github/` to the mirror
root, rewrites monorepo-relative links to GitHub URLs), verifies the
versions/URLs agree with `--org`, and — only with `--push` — force-pushes one
squashed commit plus a `v<version>` tag (and a GitHub release for the
integration, which is what HACS lists). Without `--push` it is a dry run you
can execute anywhere. It refuses to move an existing tag to different content,
so a re-publish means a version bump, and it skips a push whose tree is already
byte-identical to what is published. `all` publishes integration then proxy,
matching the ordering above.

The **proxy** publish is deliberately two invocations, because force-pushing
that mirror's `main` *is* the act of advertising the version (Supervisor reads
the add-on repository from its default branch, then pulls `<image>:<version>`).
`--push` sends the tag, which starts the image build; `--advertise` moves
`main`, and refuses unless `ghcr.io/<org>/waven-wyoming-proxy:<version>` is
already **anonymously** pullable — the same request a household's Supervisor
makes, so it catches both "the build isn't done" and "the package is still
private".

Before publishing, the owner checks that each candidate tag is unused on its
public mirror. After the proxy tag build succeeds, verify anonymous pulls of
the versioned image for both `linux/amd64` and `linux/arm64` before running
`--advertise`.

```bash
scripts/ha-mirror/publish.sh                # dry run: build + verify + show plan
scripts/ha-mirror/publish.sh integration --push --as-maintainer   # main + tag + GitHub release
scripts/ha-mirror/publish.sh proxy --push             # tag only -> starts the image build
scripts/ha-mirror/publish.sh proxy --push --advertise # once the image is public: move main
scripts/ha-mirror/publish.sh proxy --push --create    # also create a missing mirror repo
```

The proxy mirror `publish.sh` builds is a full Supervisor **add-on repository**:
`repository.yaml` at the root with the add-on itself in a
`waven-wyoming-proxy/` subdirectory (and the build workflow hoisted to the
mirror root, where Actions reads it) — so households add the repo URL in the
Add-on Store and install one-click. The layout is generated and verified by
`build_proxy()`/`verify_proxy()`; nothing in this monorepo moves.

**One-time after the first image push: make the GHCR package public.** A
package created by a GitHub Actions push starts **private**, and nothing in
`build-image.yml` changes that. Both documented ways to run the add-on — the
Supervisor pulling it for a household, and the plain `docker run` in
`waven-wyoming-proxy/README.md` — pull **anonymously**, so while the package is
private every install fails with an opaque registry error (a `denied` /
`manifest unknown` that names no permission problem) on the user's Pi, with the
image sitting right there in the org. Flip it once, after the first successful
`ghcr.io/waven-ai/waven-wyoming-proxy` push and **before** advertising the
version: the package page → **Package settings → Danger Zone → Change
visibility → Public**. It sticks across later pushes; only a brand-new package
name needs it again.

The mirrors are not wired into CI on purpose: nothing in the monorepo depends
on them — the integration and proxy are fully tested here
(`ha-integration-test` / `ha-runtime-test` in `.gitea/workflows/ci-checks.yml`) — and
a publish is a user-facing release that should follow the ordering above, not
every merge to `main`. The `waven-ai` GitHub org and both mirror repos are live;
version 0.1.1 was published on 2026-09-01.

**Integration release and HACS default store**

1. Keep the four images in [the integration's brand directory](./custom_components/waven/brand).
   [Home Assistant 2026.3 and later](https://contributors.home-assistant.io/blog/2026/02/24/brands-proxy-api/)
   load them directly. Earlier versions can display a generic icon. The
   [HACS brands check](https://www.hacs.xyz/docs/publish/include/#check-brands)
   looks for `brand/icon.png` before consulting the legacy catalog.
   The [image requirements](https://contributors.home-assistant.io/core/integrations/brands/)
   specify the shortest side for a logo. HACS treats image warnings as
   failures. The publisher checks both icons and both logos before pushing.
   Regenerate the 192 px and 384 px logo builds from the source SVG with
   `rsvg-convert --height 192 frontend/public/logo-wordmark.svg` and the
   equivalent command with `--height 384`, saving stdout to the respective
   `logo.png` and `logo@2x.png` files.
2. Verify production backend support, run the local suites and check the
   monorepo's `ha-hassfest` result. Review the integration dry run, including
   the four PNGs, manifest, translations, services and license. The publisher
   checks each integration file byte for byte.
3. On the public mirror, check the description, topics, issue tracker and
   recognized open-source license. From the reviewed checkout, the releasing
   maintainer runs `scripts/ha-mirror/publish.sh integration --push --as-maintainer`
   using their own GitHub account. The flag credits the authenticated user
   on the squashed commit with their GitHub noreply address. The HACS owner
   check uses the repository's contributors even for organization admins.
   The publisher waits for both HACS and hassfest to pass on the new
   commit before creating the GitHub release. A failed check leaves the
   release unpublished. Retry with the same source after a transient failure.
   If files change, choose a new manifest version and update the changelog.
4. Follow the [HACS inclusion guide](https://www.hacs.xyz/docs/publish/include/).
   From a personal fork of [hacs/default](https://github.com/hacs/default),
   branch from `master` and add `waven-ai/home-assistant-waven` alphabetically
   to the `integration` list. Allow maintainer edits. Complete the PR template
   with links to the release and both passing checks, with no checks disabled.
   Until the listing is accepted, use the custom repository installation above.

**Release check with a physical speaker**

Use a test household, a low playback volume and a key with voice access.
The two short requests below use real synthesis. Record the Home Assistant
and Waven versions and note the original daily cap and announcement voice.

1. In **Configure**, change the local daily cap to a value above today's
   usage, choose a stock announcement voice and enable **Configure
   notification voices**. Submit the form. Save a different stock voice for
   an unused target called `speaker-check`. Start another assignment and
   close its picker without submitting it.
2. Reopen **Configure** and confirm that the cap and first assignment
   survived. Reload the Waven entry and check them again.
3. In **Developer Tools → Actions**, run the `waven.speak` example above on
   the test speaker. Use the message “Speaker check” and category
   `announcement`. Run once without a notification target, then again with
   the same text and `notification_target: speaker-check`. Listen for the
   category voice first and the assigned voice second.
4. Remove the temporary assignment and restore the original options. Record
   both playback results and whether the options survived closing the
   picker and reloading. Keep credentials and household identifiers private.

### Backend support

`X-Waven-Source` attribution (a nullable `source` column on `Generation` /
`Transcription` plus the `source_breakdown` block in `GET /api/v1/user`) is
**wired** backend-side, and so is **`X-Waven-Retain-Audio` enforcement**: a
flagged `/generate`, sync `/generate-long`, or async long-form TTS job stamps
a `.noretain` sidecar next to the output
file *before* the bytes are written (a stamp that fails is a 500 with no audio
written — fail closed), the marker follows the clip through the mp3/ogg
transcode, and `GET /audio` deletes clip + sidecar right after the first
**complete** download.

A **ranged** read (HTTP `Range`) deliberately does NOT burn the clip — a
browser or media player probing the file must not be able to destroy it — so a
ranged fetch leaves the clip to the sweep instead; neither HA client sends
`Range`. A full download that dies mid-transfer *does* burn it (the server
cannot tell a finished response from a dropped one), which is exactly why an
interrupted TTS fetch costs one lost utterance rather than being retried:
privacy over retention.

Never-fetched flagged clips fall to the cleanup sweep: it removes them once
they are older than `NO_RETAIN_AUDIO_TTL_MINUTES` (default 10) instead of the
72-hour `AUDIO_TTL_HOURS`. Worst case at the defaults is **≈75 min**, not 10:
10 (TTL) + `AUDIO_CLEANUP_MIN_INTERVAL_SECONDS` (3600, the minimum gap between
sweeps) + one `CLEANUP_INTERVAL_SECONDS` (300) tick to notice that gap has
elapsed. A sweep that stops running altogether is alerted on at 2 h
(`CleanupWedged`). Orphan markers are only swept once they are older than that
same backstop, so a marker stamped mid-request cannot be pulled out from under
it. (See `backend/app/request_source.py`, `routers/audio.py`, `cleanup.py`.)

The STT endpoints the HA clients use (sync `POST /api/v1/stt/transcribe`
and the streaming WS) do not keep utterance audio once processing ends, and it
never reaches the output cache. For the WAV or PCM audio with a language that
Home Assistant sends, processing can touch disk in two ways:

- The English recognizer writes each clip to a temporary WAV. It deletes the
  file when decoding finishes, even after a cancel.
- The backend and the model services spool any upload over 1 MB to an
  already-deleted temporary file, which is gone when the request ends.

Other uploads to the sync endpoint, such as non-WAV files or requests with no
language, can also be converted or probed through temporary files on the
backend; those are deleted when that step finishes. A crash, a stuck decode or
a failed delete can leave a temp file behind until its container is recreated.

Plain **async** transcription jobs submitted to
`POST /api/v1/stt/transcribe/jobs` store uploads on the disk spool. A flagged
upload expires after `NO_RETAIN_JOB_AUDIO_TTL_SECONDS` (default 600, bounded by
the normal 1-hour TTL), and the cleanup sweep removes expired bytes. Workers
also delete inputs after processing. Queued diarization keeps its separate
spool policy. Gallery reference audio is user-managed persistent storage,
out of scope for the toggle by design.

`GET /api/v1/user` advertises static backend `capabilities` for retention,
the household cap and `ha_audit`. `GET /api/v1/usage/ha-audit?from=&to=` returns
only the account's HA event metadata (time, kind, model, seconds, characters,
success), bounded to 31 days and 500 rows, with no transcript, IP or file path.
Its `cap` block describes the calling API key's UTC-day cap and usage; a session
has no household key. The integration continues to keep its local audit buffer.

The optional server cap is stored as `api_keys.ha_daily_cap_seconds` (NULL means
uncapped), with actual completed audio seconds counted per API-key row per UTC
day. It gates `/generate`, sync `/stt/transcribe` and the STT WS for HA traffic.
An exhausted cap returns HTTP 429 with `error.code: household_daily_cap`,
`Retry-After` and `X-Waven-Cap-Scope: household`, or WS close 1008 with reason
`household_daily_cap`. Redis errors let this convenience rail fail open;
monthly quota checks keep their existing behaviour. In-flight requests can
cross the server cap, and the source header is client-reported, so the local
HA cap remains the rail that stops capture at its boundary.
