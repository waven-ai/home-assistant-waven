"""Constants for the Waven Home Assistant integration.

This module is intentionally free of any `homeassistant` imports so the
constants — and the small pure helpers that depend on them (see
``routing.py``, ``quota.py``, ``audio_util.py``) — can be unit-tested
without a Home Assistant runtime.

The integration plugs Waven's hosted STT + TTS into HA's Assist voice
pipeline. Wake word, VAD and intent matching stay local; only the
post-wake utterance (STT) and the response text (TTS) cross the WAN.
See ``docs/home-assistant-integration-spec.md`` in the monorepo for the
product rationale.
"""

from __future__ import annotations

from typing import Final

DOMAIN: Final = "waven"

# --- API surface (verified against backend/app/routers) ----------------------
# Base hosts per region. Only `us` is live today; `eu` is a placeholder so the
# region picker is a one-line change once the EU edge ships (spec §6). The
# config flow only offers regions whose host is non-empty.
REGION_HOSTS: Final[dict[str, str]] = {
    "us": "https://api.waven.ai",
    # "eu": "https://eu.api.waven.ai",  # gated until the EU region exists
}
DEFAULT_REGION: Final = "us"

# Endpoint paths (all relative to the region host).
PATH_USER: Final = "/api/v1/user"  # GET — validate key + tier + quota
PATH_HA_AUDIT: Final = "/api/v1/usage/ha-audit"  # GET — HA events + UTC-day cap
PATH_VOICE_GALLERY: Final = "/api/v1/voice-gallery"  # GET — list cloned/gallery voices
PATH_VOICES: Final = "/api/v1/voices"  # GET — stock (Kokoro) voice catalogue
PATH_GENERATE: Final = "/api/v1/generate"  # POST (multipart) — TTS
PATH_STT_STREAM: Final = "/api/v1/stt/transcribe/stream"  # WS — streaming STT
PATH_STT_BATCH: Final = (
    "/api/v1/stt/transcribe"  # POST (multipart) — batch STT fallback
)

# Header the integration stamps on every request. The backend READS it today
# (spec §4 — display-only attribution, never gates admission and never splits
# the quota pool): `backend/app/request_source.normalize_source` allowlists it
# and folds it into the stored `source="ha"` column on the Generation /
# Transcription row, which surfaces as `usage.source_breakdown.ha` in
# `GET /api/v1/user`.
#
# SOURCE_VALUE is therefore a WIRE CONTRACT, not a free-form label. The backend
# allowlist recognises exactly "home-assistant" (this integration) and
# "home-assistant-wyoming" (the Wyoming proxy); `normalize_source` maps anything
# else — including a plausible-looking rename like "homeassistant" or "ha" — to
# None, i.e. the NULL "not attributed" bucket. Renaming this constant would not
# error anywhere: it would silently zero the user's Home Assistant usage
# breakdown. Change it only together with `_SOURCE_MAP` in request_source.py.
SOURCE_HEADER: Final = "X-Waven-Source"
SOURCE_VALUE: Final = "home-assistant"
# Per-request retention opt-out (spec §6). ENFORCED SERVER-SIDE: the backend
# reads this header (`backend/app/request_source.retention_opted_out`) and, for
# a flagged POST /api/v1/generate, deletes the synthesized clip as soon as this
# integration has downloaded it in full. A *ranged* read (HTTP Range) does not
# burn the clip — a media player probing the file must not be able to destroy
# it — and `api._fetch_audio` never sends one, so every fetch we make is the
# burning kind.
#
# A clip that is never downloaded falls to the cleanup sweep, which drops it
# once it is older than `NO_RETAIN_AUDIO_TTL_MINUTES` (default 10) rather than
# the standard `AUDIO_TTL_HOURS` (72 h) that unflagged clips get. The worst
# case is NOT 10 minutes: 10 (TTL) + `AUDIO_CLEANUP_MIN_INTERVAL_SECONDS`
# (3600, the minimum gap between sweeps) + one `CLEANUP_INTERVAL_SECONDS`
# (300) tick to notice that gap has elapsed ≈ 75 minutes at the defaults. A
# sweep that stops running entirely is alerted on at 2 h (CleanupWedged).
#
# Scope: /generate, sync /generate-long and async long-form TTS jobs all
# honour the header. Sync STT and the STT WS do not keep utterance audio once
# processing ends (it can sit in temp files while processed; #1039 VR1.1). Plain async STT jobs use the disk spool with a short
# NO_RETAIN_JOB_AUDIO_TTL_SECONDS (default 600) deadline when flagged, plus
# deletion after processing. Queued diarization keeps its separate spool
# policy. Gallery-voice references are user-managed persistent storage —
# deleting the voice removes them.
RETENTION_HEADER: Final = "X-Waven-Retain-Audio"

# --- Config / options keys ---------------------------------------------------
CONF_API_KEY: Final = "api_key"
CONF_REGION: Final = "region"

CONF_STT_MODE: Final = "stt_mode"
CONF_STT_LANGUAGE: Final = "stt_language"

# Hybrid voice routing (spec §5): a voice per response category.
CONF_VOICE_ACK: Final = "voice_ack"
CONF_VOICE_CONFIRMATION: Final = "voice_confirmation"
CONF_VOICE_ANNOUNCEMENT: Final = "voice_announcement"
CONF_VOICE_ERROR: Final = "voice_error"
CONF_NOTIFICATION_VOICES: Final = "notification_voices"

CONF_TTS_FORMAT: Final = "tts_format"

CONF_SPEECH_SPEED: Final = "speech_speed"
CONF_DAILY_CAP_MINUTES: Final = "daily_cap_minutes"
CONF_RETAIN_AUDIO: Final = "retain_audio"
CONF_AUDIT_ENABLED: Final = "audit_enabled"

# Only connection / pipeline settings need an entry reload. Voice, cap and
# privacy options are read live and only need to notify the entities.
_RELOAD_KEYS: Final = frozenset(
    {
        CONF_API_KEY,
        CONF_REGION,
        CONF_STT_MODE,
        CONF_STT_LANGUAGE,
        CONF_TTS_FORMAT,
    }
)

# --- STT modes ---------------------------------------------------------------
# Maps the user-facing mode onto the backend streaming config frame's
# `latency_mode`. "auto" omits latency_mode and lets the backend resolve an
# engine from the language (resolve_stt_stream_engine).
STT_MODE_AUTO: Final = "auto"
# Retired: "fast" was the Moonshine tier (docs/adr/0008-stt-model-unification.md).
# The backend still accepts latency_mode="fast" as a deprecated alias of
# parakeet, identical to "accurate", until no client sends it. The integration
# never does: async_migrate_entry (entry 1.2) rewrites a saved "fast" to
# "accurate", and the API client maps any leftover value the same way.
STT_MODE_FAST: Final = "fast"
STT_MODE_MULTILINGUAL: Final = "multilingual"  # the multilingual engine (Cohere)
STT_MODE_ACCURATE: Final = "accurate"  # parakeet (highest WER quality, English)
STT_MODE_OPTIONS: Final = (
    STT_MODE_AUTO,
    STT_MODE_MULTILINGUAL,
    STT_MODE_ACCURATE,
)
DEFAULT_STT_MODE: Final = STT_MODE_AUTO
DEFAULT_STT_LANGUAGE: Final = "en"
# STT languages the integration once offered and no longer does. A saved one
# is rewritten to DEFAULT_STT_LANGUAGE by async_migrate_entry (entry 1.3).
RETIRED_STT_LANGUAGES: Final = frozenset({"hi"})

# Languages we advertise to Assist for STT: the multilingual engine's published
# list (backend/app/engines/stt_cohere.py PUBLISHED_LANGUAGES, same order; see
# tests/test_stt_contract.py), also used for streaming. English is also served
# by Parakeet. Hindi is not offered (RETIRED_STT_LANGUAGES); it stays a TTS
# language.
STT_SUPPORTED_LANGUAGES: Final = [
    "en",
    "de",
    "es",
    "fr",
    "it",
    "nl",
    "pt",
    "ar",
    "el",
    "ja",
    "ko",
    "pl",
    "vi",
    "zh",
]

# --- Audio formats -----------------------------------------------------------
# HA's Assist pipeline hands STT raw PCM: 16-bit signed LE, 16 kHz, mono.
# Waven's streaming STT wants 32-bit float LE ("pcm_f32le") at the same rate.
STT_WS_FORMAT: Final = "pcm_f32le"

# TTS output container we ask the backend for. WAV plays everywhere in HA and
# avoids a transcode round-trip on the backend; mp3/ogg are also accepted.
TTS_FORMAT_WAV: Final = "wav"
TTS_FORMATS: Final = ("wav", "mp3", "ogg")
DEFAULT_TTS_FORMAT: Final = TTS_FORMAT_WAV

# Languages we advertise to Assist for TTS. Kokoro covers en variants; the
# Chatterbox cloning engine covers CHATTERBOX_LANGUAGES. Keep this curated —
# Assist only needs the codes a household is likely to select. Every entry must
# stay inside CHATTERBOX_LANGUAGES so a clone can speak every advertised language
# (tests/test_routing.py locks that).
TTS_SUPPORTED_LANGUAGES: Final = [
    "en",
    "fr",
    "de",
    "es",
    "it",
    "pt",
    "nl",
    "ja",
    "zh",
    "hi",
]
DEFAULT_TTS_LANGUAGE: Final = "en"

# --- TTS models + voices -----------------------------------------------------
MODEL_KOKORO: Final = (
    "kokoro"  # stock voices, low latency (spec: acks/confirmations/errors)
)
MODEL_CHATTERBOX: Final = (
    "chatterbox"  # voice cloning via gallery (spec: long announcements)
)
# The server retired OmniVoice (the previous cloning engine): `/api/v1/generate`
# answers model=omnivoice with HTTP 400 {"detail": {"error": "model_retired"}}.
ERROR_MODEL_RETIRED: Final = "model_retired"

# Languages the Chatterbox Multilingual cloning engine accepts (ISO 639-1). A
# cloned voice is sent one of these or "Auto"; anything else would 400.
CHATTERBOX_LANGUAGES: Final = frozenset(
    {
        "ar",
        "da",
        "de",
        "el",
        "en",
        "es",
        "fi",
        "fr",
        "he",
        "hi",
        "it",
        "ja",
        "ko",
        "ms",
        "nl",
        "no",
        "pl",
        "pt",
        "ru",
        "sv",
        "sw",
        "tr",
        "zh",
    }
)

# A voice is encoded as "<kind>:<id>" so a single options field round-trips both
# stock and cloned voices. parse_voice_value()/format_voice_value() in
# routing.py own the encoding.
VOICE_KIND_KOKORO: Final = "kokoro"
VOICE_KIND_GALLERY: Final = "gallery"
# Chatterbox without a clone. It has one built-in voice, so the id is ignored.
VOICE_KIND_CHATTERBOX: Final = "chatterbox"
CHATTERBOX_VOICE_VALUE: Final = f"{VOICE_KIND_CHATTERBOX}:default"
CHATTERBOX_VOICE_LABEL: Final = "Chatterbox — natural, slower (built-in voice)"

DEFAULT_KOKORO_VOICE: Final = "af_heart"
DEFAULT_VOICE_VALUE: Final = f"{VOICE_KIND_KOKORO}:{DEFAULT_KOKORO_VOICE}"

# Kokoro stock voices — the OFFLINE FALLBACK only. The live roster comes from
# `GET /api/v1/voices` (backend/app/tts/voice_catalogue.py, which lists more
# voices than this) and is cached on the coordinator for
# STOCK_VOICES_TTL_SECONDS; this tuple is used until the first successful
# fetch and whenever the catalogue is unreachable. It must stay a strict
# subset of the backend catalogue (tests/test_backend_catalogue_parity.py).
# The container accepts any `<lang><gender>_<name>` id and falls back to
# af_heart for unknowns (tts/kokoro/README.md). `gender`/`language` drive the
# spec's "pick a stock voice that roughly matches the clone's gender/accent"
# routing.
KOKORO_VOICES: Final[tuple[dict[str, str], ...]] = (
    {
        "id": "af_heart",
        "label": "Heart — US English, female",
        "gender": "female",
        "language": "en",
    },
    {
        "id": "af_bella",
        "label": "Bella — US English, female",
        "gender": "female",
        "language": "en",
    },
    {
        "id": "af_nicole",
        "label": "Nicole — US English, female",
        "gender": "female",
        "language": "en",
    },
    {
        "id": "af_sarah",
        "label": "Sarah — US English, female",
        "gender": "female",
        "language": "en",
    },
    {
        "id": "am_michael",
        "label": "Michael — US English, male",
        "gender": "male",
        "language": "en",
    },
    {
        "id": "am_adam",
        "label": "Adam — US English, male",
        "gender": "male",
        "language": "en",
    },
    {
        "id": "am_fenrir",
        "label": "Fenrir — US English, male",
        "gender": "male",
        "language": "en",
    },
    {
        "id": "bf_emma",
        "label": "Emma — UK English, female",
        "gender": "female",
        "language": "en",
    },
    {
        "id": "bf_isabella",
        "label": "Isabella — UK English, female",
        "gender": "female",
        "language": "en",
    },
    {
        "id": "bm_george",
        "label": "George — UK English, male",
        "gender": "male",
        "language": "en",
    },
    {
        "id": "bm_lewis",
        "label": "Lewis — UK English, male",
        "gender": "male",
        "language": "en",
    },
    {
        "id": "ef_dora",
        "label": "Dora — Spanish, female",
        "gender": "female",
        "language": "es",
    },
    {
        "id": "ff_siwis",
        "label": "Siwis — French, female",
        "gender": "female",
        "language": "fr",
    },
)

# Kokoro voice ids are `<lang_code><gender>_<name>`; the first letter is the
# voice's language AND accent. Mirrors CODE_TO_LANG in tts/kokoro/voices.py
# (lowercased; every value is a key of its LANG_TO_CODE). Sending the voice's
# own locale is what keeps a UK voice British: the container gives an explicit
# language precedence over the voice, so "en" + bf_emma resolved to the
# American lang_code and swapped the voice for af_heart.
KOKORO_PREFIX_LOCALES: Final[dict[str, str]] = {
    "a": "en-us",
    "b": "en-gb",
    "e": "es",
    "f": "fr",
    "h": "hi",
    "i": "it",
    "p": "pt",
    "j": "ja",
    "z": "zh",
}

# --- Hybrid voice-routing categories (spec §5) -------------------------------
CATEGORY_ACK: Final = "ack"  # "OK", "Done", "I didn't catch that"
CATEGORY_CONFIRMATION: Final = "confirmation"  # "Turning off the kitchen lights"
CATEGORY_ANNOUNCEMENT: Final = "announcement"  # morning briefing, story mode
CATEGORY_ERROR: Final = "error"  # "Something went wrong"
CATEGORIES: Final = (
    CATEGORY_ACK,
    CATEGORY_CONFIRMATION,
    CATEGORY_ANNOUNCEMENT,
    CATEGORY_ERROR,
)
# Default per-category voices. Quick/transactional/error responses use a fast
# Kokoro stock voice; long announcements use the cloned gallery voice once the
# user has assigned one (spec's hybrid policy keeps first-run impressions snappy).
DEFAULT_CATEGORY_VOICES: Final[dict[str, str]] = {
    CATEGORY_ACK: DEFAULT_VOICE_VALUE,
    CATEGORY_CONFIRMATION: DEFAULT_VOICE_VALUE,
    CATEGORY_ANNOUNCEMENT: DEFAULT_VOICE_VALUE,
    CATEGORY_ERROR: DEFAULT_VOICE_VALUE,
}
CONF_VOICE_BY_CATEGORY: Final[dict[str, str]] = {
    CATEGORY_ACK: CONF_VOICE_ACK,
    CATEGORY_CONFIRMATION: CONF_VOICE_CONFIRMATION,
    CATEGORY_ANNOUNCEMENT: CONF_VOICE_ANNOUNCEMENT,
    CATEGORY_ERROR: CONF_VOICE_ERROR,
}
DEFAULT_CATEGORY: Final = CATEGORY_CONFIRMATION

# TTS option keys callers can pass via the `tts.speak` service `options:` map.
OPTION_CATEGORY: Final = "category"  # one of CATEGORIES — selects the hybrid slot
OPTION_VOICE: Final = "voice"  # explicit "<kind>:<id>" override or a bare voice id
OPTION_SPEED: Final = "speed"  # per-call speech speed; 1.0 = the voice's own pace
OPTION_NOTIFICATION_TARGET: Final = (
    "notification_target"  # configured notification source/target
)
OPTION_NONCE: Final = (
    "waven_nonce"  # routing revision by default; unique per waven.speak call
)

# --- Daily cap (spec §7) -----------------------------------------------------
# Speech speed factor. Narrower than the backend's 0.25-4.0: outside this range
# speech is hard to follow.
DEFAULT_SPEECH_SPEED: Final = 1.0
MIN_SPEECH_SPEED: Final = 0.5
MAX_SPEECH_SPEED: Final = 2.0
DEFAULT_DAILY_CAP_MINUTES: Final = 30
MIN_DAILY_CAP_MINUTES: Final = 5
MAX_DAILY_CAP_MINUTES: Final = 1440  # a full day; the plan's monthly pool caps the rest
CAP_NOTIFY_PERCENTS: Final = (80, 100)

# How many recent requests the in-house audit ring buffer keeps. This is the
# "what did Waven hear last night?" card (spec §6); it is entirely client-side
# and remains available when the optional server audit endpoint is unreachable.
AUDIT_LOG_MAX_ROWS: Final = 200

# --- Coordinator -------------------------------------------------------------
# How long a fetched stock-voice catalogue is reused before the next poll
# refetches it. The roster changes on deploy cadence and the endpoint sends
# `Cache-Control: max-age=3600`; a failed fetch keeps the previous roster.
STOCK_VOICES_TTL_SECONDS: Final = 6 * 3600
# Usage/quota poll interval. Usage moves slowly; 15 min is plenty and keeps us
# well under any per-account rate limit.
UPDATE_INTERVAL_SECONDS: Final = 900
# A cloud round-trip older than this flips the "cloud reachable" indicator
# (binary sensor + diagnostics); nothing else reads it. Spec §8's local-fallback
# path was never built: HA has no second engine to fall back to.
#
# MUST exceed UPDATE_INTERVAL_SECONDS: the poll is the only thing that
# refreshes `last_contact` on an idle household, so a 120 s window under a
# 900 s poll reported "offline" for ~13 of every 15 minutes. A failed poll
# (or live request) already flips reachability immediately via
# `reachable = False`; staleness only has to catch polling having stopped, so
# allow one missed/late poll plus slack before calling it stale.
REACHABLE_STALE_SECONDS: Final = 2 * UPDATE_INTERVAL_SECONDS + 60

# Persistent-notification ids (so repeated fires replace rather than stack).
NOTIFY_CAP_80: Final = f"{DOMAIN}_cap_80"
NOTIFY_CAP_100: Final = f"{DOMAIN}_cap_100"
NOTIFY_CONSENT: Final = f"{DOMAIN}_consent_required"
NOTIFY_SCOPE: Final = f"{DOMAIN}_missing_scope"
NOTIFY_MODEL_RETIRED: Final = f"{DOMAIN}_model_retired"

# Where an account accepts the current Terms/Privacy. The backend's 428 body
# names `/onboarding/consent`, which is not a page on the web app: the
# dashboard's consent gate (frontend components/consent-gate.tsx) is.
CONSENT_URL: Final = "https://waven.ai/dashboard"

ATTRIBUTION: Final = "Speech powered by Waven"
