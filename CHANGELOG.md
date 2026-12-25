# Changelog — Waven for Home Assistant (custom integration)

## 0.7.0

- Long replies start sooner. Waven now speaks the first sentence while the rest
  is still being generated, instead of preparing the whole reply first. Needs
  Home Assistant 2025.7 or later; older versions work as before.
- With a conversation agent that streams its answer, speech starts as soon as
  the first sentence is written.

## 0.6.0

- New **Speech speed** control on the Waven device, from 0.5 (slower) to 2
  (faster) in steps of 0.05. It applies at once to every Waven voice, stock and
  cloned. The default of 1 sounds the same as before.
- `waven.speak` and `tts.speak` options accept `speed` for a single message. It
  takes priority over the household setting.
- New voice choice: Chatterbox's built-in voice, wherever a Waven voice is
  picked. It sounds more natural but is slower than the Kokoro stock voices.
  Your clones already use Chatterbox. In automations it is `chatterbox:default`.

## 0.5.1

- The bundled Waven logos meet Home Assistant’s size requirements for
  standard and high-density displays.
- Waven now declares that setup runs through Devices & services. Existing
  entries and voice settings stay unchanged.

## 0.5.0

- Home Assistant 2026.3 and later display the Waven icon and logo bundled
  with the integration.
- Waven's multilingual speech-to-text model is now Cohere Transcribe. Assist
  is offered its 14 languages: en, de, es, fr, it, nl, pt, ar, el, ja, ko, pl,
  vi, zh. Arabic, Greek, Japanese, Korean, Polish, Vietnamese and Chinese are
  new.
- Hindi is no longer a speech-to-text language. A household whose saved
  speech-to-text language was Hindi is switched to English when the
  integration loads, the default it uses when none is saved. Hindi
  text-to-speech, including cloned voices, is unchanged.
- `waven.transcribe` accepts `model: cohere`. `model: voxtral` keeps working
  in existing automations and means the same model. `language: hi` is now
  refused as an invalid value.

## 0.4.0

- Correct the dashboard API key path to Account → API keys.
- Offer Auto, Multilingual and Accurate for STT. An existing `fast` setting
  is switched to Accurate when the integration loads. Both already ran on
  Parakeet, so transcription does not change.
- Advertise all eight Voxtral STT languages: en, fr, de, es, it, pt, nl, hi.
- Configure voices for notification sources or named targets such as
  `calendar`, `security` and `notify.family`. Add, edit and remove assignments
  in the integration's Configure panel, then pass `notification_target` to
  `waven.speak` or in `tts.speak` options. Explicit voice overrides take
  priority; unconfigured targets keep the category voice.
- Voice assignments apply immediately per household, including when the same
  text was previously cached with a different voice.
- Closing the notification voice picker keeps settings you already submitted,
  including the daily cap, audio retention preference and any voice assignments
  saved before choosing to edit another target.
- **Voice remaining today** now accounts for the estimated duration of
  text-to-speech requests in progress. Home Assistant records the server-reported
  duration after it successfully fetches the clip. A longer response can take
  usage over the cap.

## 0.3.0 — required update

**Install this release.** The Waven server retired OmniVoice, the engine
earlier releases used for cloned voices, and now refuses it with HTTP 400
`model_retired`. On 0.2.0 and older, every response routed to a cloned
(`gallery:`) voice fails and nothing is spoken; stock Kokoro voices and
speech-to-text are unaffected.

- Cloned voices now synthesise with **Chatterbox** (`model=chatterbox`). Your
  gallery voices, per-category voice slots and `gallery:<id>` overrides keep
  working unchanged — no reconfiguration needed.
- The language sent for a cloned voice is limited to the 23 languages
  Chatterbox Multilingual supports (ar, da, de, el, en, es, fi, fr, he, hi,
  it, ja, ko, ms, nl, no, pl, pt, ru, sv, sw, tr, zh; Norwegian `nb`/`nn` map to
  `no`); anything else is sent as `Auto` instead of a code the server
  would reject.
- A `model_retired` refusal now raises a persistent notification telling you
  to update the integration, instead of failing silently in the log.

## 0.2.0

- Server-side household cap sensor and diagnostics capability probe (D11).

## 0.1.1

- First public release (2026-09-01).
