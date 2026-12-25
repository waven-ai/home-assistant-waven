"""Pure helpers for voice encoding, hybrid voice routing, and parsing the
Waven account/voice-gallery JSON. No ``homeassistant`` import — unit-testable.

The hybrid voice-routing policy is the product's wedge (spec §5): quick acks,
confirmations and errors use a fast Kokoro stock voice; long announcements use
the user's cloned gallery voice. The integration's options panel assigns a
voice per category or notification target; this module turns options into the concrete
(model, speaker | gallery_voice_id) tuple a ``/api/v1/generate`` call needs.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from .const import (
    DEFAULT_CATEGORY,
    DEFAULT_CATEGORY_VOICES,
    DEFAULT_KOKORO_VOICE,
    DEFAULT_TTS_LANGUAGE,
    KOKORO_PREFIX_LOCALES,
    KOKORO_VOICES,
    CHATTERBOX_LANGUAGES,
    CHATTERBOX_VOICE_LABEL,
    CHATTERBOX_VOICE_VALUE,
    MODEL_CHATTERBOX,
    MODEL_KOKORO,
    OPTION_NOTIFICATION_TARGET,
    TTS_SUPPORTED_LANGUAGES,
    VOICE_KIND_CHATTERBOX,
    VOICE_KIND_GALLERY,
    VOICE_KIND_KOKORO,
)

_LOGGER = logging.getLogger(__name__)
# Catalogue language hints are free text typed by whoever uploaded the clone,
# so both the English name and the language's own name show up in the wild.
_LANGUAGE_NAMES = {
    "english": "en",
    "american english": "en-us",
    "us english": "en-us",
    "english (us)": "en-us",
    "british english": "en-gb",
    "uk english": "en-gb",
    "english (uk)": "en-gb",
    "french": "fr",
    "français": "fr",
    "francais": "fr",
    "german": "de",
    "deutsch": "de",
    "spanish": "es",
    "español": "es",
    "espanol": "es",
    "italian": "it",
    "italiano": "it",
    "portuguese": "pt",
    "português": "pt",
    "portugues": "pt",
    "dutch": "nl",
    "nederlands": "nl",
    "japanese": "ja",
    "日本語": "ja",
    "chinese": "zh",
    "mandarin": "zh",
    "中文": "zh",
    "hindi": "hi",
    "हिन्दी": "hi",
}
# Keyed on (normalized hint, fallback) so the same junk hint still warns once
# per distinct fallback rather than being swallowed by the first caller's. The
# hints are free text from the catalogue, so the key space is attacker-ish
# (a big gallery of junk hints) rather than bounded: cap it and start over
# instead of growing a set for the life of the process. Crossing the cap costs
# at most one repeated warning per surviving hint.
_MAX_WARNED_LANGUAGE_HINTS = 256
_WARNED_LANGUAGE_HINTS: set[tuple[str, str]] = set()


def normalize_language_hint(hint: str | None) -> str | None:
    """Normalize one free-text catalogue language hint to a language code.

    Maps known language names ("English", "Deutsch", "American English") to
    their code, rewrites ``en_US`` to ``en-US``'s casing-insensitive form, and
    returns ``None`` when there is no usable hint. The result may be a locale
    (``en-us``); callers that only care about the language compare its first
    subtag.
    """
    text = (hint or "").strip().replace("_", "-").lower()
    if not text:
        return None
    return _LANGUAGE_NAMES.get(text, text)


# --- Voice value encoding ----------------------------------------------------
def format_voice_value(kind: str, voice_id: str) -> str:
    """Encode a voice as the ``"<kind>:<id>"`` string stored in options."""
    return f"{kind}:{voice_id}"


_VOICE_KINDS = (VOICE_KIND_KOKORO, VOICE_KIND_GALLERY, VOICE_KIND_CHATTERBOX)


def parse_voice_value(value: str | None) -> tuple[str, str]:
    """Decode a stored/over­ridden voice value into ``(kind, id)``.

    Tolerant of three shapes so the ``tts.speak`` ``options.voice`` override is
    forgiving:
      * ``"kokoro:af_heart"`` / ``"gallery:<uuid>"`` / ``"chatterbox:default"``
        — canonical.
      * a bare Kokoro speaker id like ``"af_heart"`` — treated as kokoro.
      * ``None``/empty — falls back to the default Kokoro voice.
    A ``"gallery:"`` prefix is required to reach the cloning path; a bare id is
    never guessed to be a gallery uuid.
    """
    if not value:
        return VOICE_KIND_KOKORO, DEFAULT_KOKORO_VOICE
    if ":" in value:
        kind, _, voice_id = value.partition(":")
        kind = kind.strip().lower()
        voice_id = voice_id.strip()
        if kind in _VOICE_KINDS and voice_id:
            return kind, voice_id
        # Unknown prefix — treat the whole thing as a bare Kokoro id.
        return VOICE_KIND_KOKORO, value.strip()
    return VOICE_KIND_KOKORO, value.strip()


# --- Hybrid routing ----------------------------------------------------------
@dataclass(frozen=True)
class TtsSelection:
    """The concrete dispatch a TTS request resolves to."""

    model: str
    speaker: str | None = None
    gallery_voice_id: str | None = None
    category: str = DEFAULT_CATEGORY

    @property
    def is_clone(self) -> bool:
        """bool: Whether Chatterbox is selected with a nonempty gallery ID."""
        return self.model == MODEL_CHATTERBOX and bool(self.gallery_voice_id)

    @property
    def voice_value(self) -> str:
        """str: The ``"<kind>:<id>"`` value that resolves back to this selection."""
        if self.is_clone:
            return format_voice_value(VOICE_KIND_GALLERY, self.gallery_voice_id)
        if self.model == MODEL_CHATTERBOX:
            return CHATTERBOX_VOICE_VALUE
        return format_voice_value(VOICE_KIND_KOKORO, self.speaker or "")


def selection_from_voice_value(
    value: str | None, category: str = DEFAULT_CATEGORY
) -> TtsSelection:
    """Turn a single ``"<kind>:<id>"`` value into a :class:`TtsSelection`."""
    kind, voice_id = parse_voice_value(value)
    if kind == VOICE_KIND_GALLERY:
        return TtsSelection(
            model=MODEL_CHATTERBOX, gallery_voice_id=voice_id, category=category
        )
    if kind == VOICE_KIND_CHATTERBOX:
        return TtsSelection(model=MODEL_CHATTERBOX, category=category)
    return TtsSelection(model=MODEL_KOKORO, speaker=voice_id, category=category)


def resolve_tts_request(
    options: dict | None,
    category_voices: dict[str, str],
    notification_voices: dict[str, str] | None = None,
) -> TtsSelection:
    """Resolve a TTS request to a concrete voice.

    Precedence:
      1. An explicit ``options.voice`` override always wins (a power user, an
         automation, or the spec's "always use clone regardless of latency").
      2. A configured ``options.notification_target`` selects the voice for
         that notification source or target (for example ``calendar``).
      3. Otherwise the request's ``options.category`` (default
         ``confirmation``) selects the configured per-category voice.

    ``category_voices`` is the user's options-panel mapping
    (``{category: "<kind>:<id>"}``); missing entries fall back to the
    package defaults. ``notification_voices`` maps normalized source/target
    labels to voices; unknown labels continue through category routing.
    """
    options = options or {}
    category = str(options.get("category") or DEFAULT_CATEGORY).lower()
    if category not in DEFAULT_CATEGORY_VOICES:
        category = DEFAULT_CATEGORY

    explicit = options.get("voice")
    if explicit:
        return selection_from_voice_value(str(explicit), category)

    target = normalize_notification_target(options.get(OPTION_NOTIFICATION_TARGET))
    if target and notification_voices and (voice := notification_voices.get(target)):
        return selection_from_voice_value(voice, category)

    value = category_voices.get(category) or DEFAULT_CATEGORY_VOICES[category]
    return selection_from_voice_value(value, category)


def normalize_notification_target(value: object) -> str | None:
    """Notification labels match without surrounding whitespace or case."""
    if not isinstance(value, str):
        return None
    target = value.strip().casefold()
    return target if 0 < len(target) <= 128 else None


# --- Account + voice-gallery parsing -----------------------------------------
@dataclass
class Account:
    """The slice of ``GET /api/v1/user`` the integration cares about."""

    tier: str = "free"
    active: bool = True
    payg_enabled: bool = False
    tts_remaining: float | None = None
    tts_limit: float | None = None
    stt_remaining: float | None = None
    stt_limit: float | None = None
    email: str = ""
    capabilities: dict = field(default_factory=dict)


def _as_float(value: object) -> float | None:
    try:
        if value is None:
            return None
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def parse_account(data: dict) -> Account:
    """Parse the user/quota JSON defensively. The combined pools are the
    enforced caps; per-engine fields are analytics-only.

    Note the asymmetry in ``GET /api/v1/user``: the TTS pool lives under
    ``usage`` (``tts_combined_*``), but the backend *pops* the STT block out of
    ``usage`` and re-homes it at the TOP LEVEL as ``stt_usage`` (users.py). So
    STT must be read from ``data["stt_usage"]``, not ``usage["stt"]`` — the
    latter is always absent. We keep a fallback to ``usage["stt"]`` for
    forward-compat in case the shape is ever unified."""
    usage = data.get("usage") or {}
    stt = data.get("stt_usage") or usage.get("stt") or {}
    return Account(
        tier=str(data.get("tier") or "free"),
        active=bool(data.get("active", True)),
        payg_enabled=bool(data.get("payg_enabled", False)),
        tts_remaining=_as_float(usage.get("tts_combined_remaining")),
        tts_limit=_as_float(usage.get("tts_combined_monthly_limit")),
        stt_remaining=_as_float(stt.get("combined_remaining")),
        stt_limit=_as_float(stt.get("combined_monthly_limit")),
        email=str(data.get("email") or ""),
        capabilities=dict(data["capabilities"])
        if isinstance(data.get("capabilities"), dict)
        else {},
    )


@dataclass
class GalleryVoice:
    """One cloned voice from ``GET /api/v1/voice-gallery`` (see :func:`parse_gallery`).

    Attributes:
        id (str): Gallery voice id, sent as ``gallery_voice_id``.
        name (str): Display name; the id when the gallery has none.
        gender (str | None): Uploader-supplied gender, if any.
        language (str | None): Free-text ``language_hint``; see normalize_language_hint.
        favorite (bool): Gallery favourite flag; parsed, not used for routing.

    """

    id: str
    name: str
    gender: str | None = None
    language: str | None = None
    favorite: bool = False


def language_for_selection(
    selection: TtsSelection,
    gallery_voices: list[GalleryVoice],
    *,
    supported_languages: list[str] | None = None,
    default_language: str = DEFAULT_TTS_LANGUAGE,
    stock_voices: tuple[dict[str, str], ...] = KOKORO_VOICES,
) -> str:
    """Normalize catalogue hints to a language advertised by the TTS entity."""
    if selection.is_clone:
        language = next(
            (
                voice.language
                for voice in gallery_voices
                if voice.id == selection.gallery_voice_id
            ),
            None,
        )
    else:
        language = next(
            (
                voice["language"]
                for voice in stock_voices
                if voice["id"] == selection.speaker
            ),
            None,
        )
        if language is None and selection.speaker:
            # A voice the roster doesn't list still names its language.
            locale = KOKORO_PREFIX_LOCALES.get(selection.speaker[:1].lower())
            language = locale.split("-")[0] if locale else None
    codes = list(
        TTS_SUPPORTED_LANGUAGES if supported_languages is None else supported_languages
    )
    supported = {code.lower(): code for code in codes}
    # The caller's default only helps if the entity actually advertises it;
    # handing back an unsupported language makes tts.speak raise instead.
    fallback = default_language
    if fallback.lower() not in supported and codes:
        fallback = codes[0]

    normalized = normalize_language_hint(language)
    if normalized is None:
        return fallback
    # Preserve a supported locale (en_US -> en-US); otherwise use its base
    # language, as Waven currently advertises en/fr rather than en-US/fr-CA.
    for candidate in (normalized, normalized.split("-")[0]):
        if candidate in supported:
            return supported[candidate]
    if (normalized, fallback) not in _WARNED_LANGUAGE_HINTS:
        if len(_WARNED_LANGUAGE_HINTS) >= _MAX_WARNED_LANGUAGE_HINTS:
            _WARNED_LANGUAGE_HINTS.clear()
        _WARNED_LANGUAGE_HINTS.add((normalized, fallback))
        _LOGGER.warning(
            "Unsupported Waven voice language %r; using %s", language, fallback
        )
    return fallback


# HA/BCP-47 codes that name a Chatterbox language under another code
# (Norwegian Bokmål/Nynorsk, legacy Hebrew/Indonesian-Malay tags) — the same
# aliases the Chatterbox server resolves.
_CHATTERBOX_ALIASES = {"nb": "no", "nn": "no", "iw": "he", "in": "ms"}


def generate_language(selection: TtsSelection, requested: str | None) -> str:
    """The ``language`` form field for ``POST /api/v1/generate``.

    * **Kokoro stock voice** whose id names its language: when the requested
      language is the voice's own (or none was given) send the voice's locale
      (``bm_george`` -> ``en-gb``). Sending the bare ``en`` HA hands us made
      the container pick the American lang_code and swap a UK voice for
      ``af_heart``. When a *different* language is requested, send that one:
      the text is in it, and Kokoro then uses its native voice for that
      language where it has one (``es`` -> ``ef_dora``).
    * **Chatterbox**, cloned or built-in voice (multilingual): the requested language's base
      code when Chatterbox supports it (:data:`CHATTERBOX_LANGUAGES`), else
      ``Auto`` — the server's own default — rather than a code the engine
      would refuse with a 400.
    * A voice id with no known prefix: the requested language's base code, or
      ``Auto`` when HA gave none.
    """
    tag = (requested or "").strip().replace("_", "-").lower()
    base = tag.split("-")[0]
    if selection.model == MODEL_CHATTERBOX:
        base = _CHATTERBOX_ALIASES.get(base, base)
        if base in CHATTERBOX_LANGUAGES:
            return base
        if base:
            _LOGGER.debug("Chatterbox has no %r; sending Auto", base)
        return "Auto"
    if selection.speaker:
        voice_locale = KOKORO_PREFIX_LOCALES.get(selection.speaker[:1].lower())
        if voice_locale is not None:
            if not base or base == voice_locale.split("-")[0]:
                return voice_locale
            return base
    return base or "Auto"


# Same shape the backend asserts for catalogue ids (voice_catalogue.VOICE_ID_RE).
_STOCK_VOICE_ID_RE = re.compile(r"^[a-z]{2}_[a-z]+$")


def parse_stock_voices(data: object) -> tuple[dict[str, str], ...] | None:
    """Parse ``GET /api/v1/voices`` into :data:`KOKORO_VOICES`-shaped rows.

    Only Kokoro entries with a well-formed id, a label and a language are
    kept; ``None`` means "no usable catalogue" so callers keep their fallback.
    """
    items = data.get("voices") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        voice_id, label, language = (
            item.get("id"),
            item.get("label"),
            item.get("language"),
        )
        if item.get("engine", MODEL_KOKORO) != MODEL_KOKORO:
            continue
        if not (isinstance(voice_id, str) and _STOCK_VOICE_ID_RE.match(voice_id)):
            continue
        if not (
            isinstance(label, str) and label and isinstance(language, str) and language
        ):
            continue
        if voice_id in seen:
            continue
        seen.add(voice_id)
        gender = item.get("gender")
        out.append(
            {
                "id": voice_id,
                "label": label,
                "gender": gender if isinstance(gender, str) else "",
                "language": language.lower(),
            }
        )
    return tuple(out) or None


def parse_gallery(data: dict) -> list[GalleryVoice]:
    """Parse ``GET /api/v1/voice-gallery`` into the fields the picker needs."""
    items = data.get("items") if isinstance(data, dict) else None
    out: list[GalleryVoice] = []
    for item in items or []:
        voice_id = item.get("id")
        if not voice_id:
            continue
        out.append(
            GalleryVoice(
                id=str(voice_id),
                name=str(item.get("name") or voice_id),
                gender=(item.get("gender") or None),
                language=(item.get("language_hint") or None),
                favorite=bool(item.get("favorite", False)),
            )
        )
    return out


# --- Selector option lists ---------------------------------------------------
@dataclass
class VoiceOption:
    """One picker choice built by :func:`build_voice_options`.

    Attributes:
        value (str): Encoded ``"<kind>:<id>"`` voice value stored in options.
        label (str): Picker text; clones read ``Clone: <name> (<language>)``.

    """

    value: str
    label: str


def build_voice_options(
    kokoro_voices: tuple[dict[str, str], ...],
    gallery_voices: list[GalleryVoice] | None = None,
) -> list[VoiceOption]:
    """Build the ``(value, label)`` list for the options-flow voice pickers:
    every Kokoro stock voice, Chatterbox's own, then the user's clones."""
    options: list[VoiceOption] = [
        VoiceOption(
            value=format_voice_value(VOICE_KIND_KOKORO, v["id"]),
            label=v["label"],
        )
        for v in kokoro_voices
    ]
    options.append(
        VoiceOption(value=CHATTERBOX_VOICE_VALUE, label=CHATTERBOX_VOICE_LABEL)
    )
    for gv in gallery_voices or []:
        suffix = f" ({gv.language})" if gv.language else ""
        options.append(
            VoiceOption(
                value=format_voice_value(VOICE_KIND_GALLERY, gv.id),
                label=f"Clone: {gv.name}{suffix}",
            )
        )
    return options
