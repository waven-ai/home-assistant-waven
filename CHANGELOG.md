# Changelog — Waven for Home Assistant (custom integration)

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
