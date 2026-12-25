"""Config + options flow for the Waven integration.

Config flow (spec §4): paste API key → we validate against ``GET /api/v1/user``
and surface the tier → create the entry. Options flow: category and notification
voices, STT model, daily cap, retention, audit toggle.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    WavenAuthError,
    WavenClient,
    WavenConnectionError,
    WavenConsentError,
    WavenError,
    WavenQuotaError,
    WavenScopeError,
)
from .const import (
    CONSENT_URL,
    CONF_API_KEY,
    CONF_AUDIT_ENABLED,
    CONF_DAILY_CAP_MINUTES,
    CONF_NOTIFICATION_VOICES,
    CONF_REGION,
    CONF_RETAIN_AUDIO,
    CONF_STT_LANGUAGE,
    CONF_STT_MODE,
    CONF_TTS_FORMAT,
    CONF_VOICE_BY_CATEGORY,
    DEFAULT_CATEGORY_VOICES,
    DEFAULT_DAILY_CAP_MINUTES,
    DEFAULT_REGION,
    DEFAULT_STT_LANGUAGE,
    DEFAULT_STT_MODE,
    DEFAULT_TTS_FORMAT,
    DOMAIN,
    KOKORO_VOICES,
    MAX_DAILY_CAP_MINUTES,
    MIN_DAILY_CAP_MINUTES,
    OPTION_NOTIFICATION_TARGET,
    OPTION_VOICE,
    REGION_HOSTS,
    STT_MODE_ACCURATE,
    STT_MODE_FAST,
    STT_MODE_OPTIONS,
    STT_SUPPORTED_LANGUAGES,
    TTS_FORMATS,
)
from .routing import build_voice_options, normalize_notification_target

_LOGGER = logging.getLogger(__name__)
_CONFIGURE_NOTIFICATIONS = "configure_notifications"
_EDIT_ANOTHER = "edit_another"
_CATEGORY_VOICE = "__category__"


async def _validate_key(hass, api_key: str, region: str, retain_audio: bool = True):
    """Validate an API key; return the parsed account or raise.

    ``retain_audio`` is the household's stored preference when one exists
    (reauth), so even this GET carries the opt-out header — the privacy copy
    promises it on *every* request. Initial setup has no stored preference
    yet and keeps the default.
    """
    session = async_get_clientsession(hass)
    host = REGION_HOSTS.get(region, REGION_HOSTS[DEFAULT_REGION])
    client = WavenClient(session, api_key, host)
    return await client.async_validate(retain_audio=retain_audio)


def _account_unique_id(account, api_key: str) -> str:
    """The entry's unique id for an account. Kept in one place so setup and
    reauth can't drift into disagreeing about what "the same account" means."""
    return account.email or api_key[:12]


class WavenConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the initial setup and reauth."""

    VERSION = 1
    # 1.2: a saved "fast" STT mode is migrated to "accurate" (async_migrate_entry).
    # 1.3: a saved Hindi STT language is migrated to DEFAULT_STT_LANGUAGE.
    MINOR_VERSION = 3

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate credentials on the event loop and create a household entry.

        Args:
            user_input (dict[str, Any] | None): API key and optional region; None opens the form.

        Returns:
            ConfigFlowResult: Entry or form; WavenError subclasses become form errors.

        Raises:
            AbortFlow: HA aborts setup if the account is already configured.

        """
        errors: dict[str, str] = {}
        if user_input is not None:
            api_key = user_input[CONF_API_KEY].strip()
            region = user_input.get(CONF_REGION, DEFAULT_REGION)
            try:
                account = await _validate_key(self.hass, api_key, region)
            except WavenAuthError:
                errors["base"] = "invalid_auth"
            except WavenScopeError:
                errors["base"] = "missing_scope"
            except WavenConsentError:
                # HTTP 428 — a real, fixable account state, not a bug. Telling
                # the user "unexpected error" sent them to support instead of
                # to the one dashboard checkbox that fixes it.
                errors["base"] = "consent_required"
            except WavenQuotaError:
                errors["base"] = "quota_exceeded"
            except WavenConnectionError:
                errors["base"] = "cannot_connect"
            except WavenError:
                errors["base"] = "unknown"
            else:
                unique = _account_unique_id(account, api_key)
                await self.async_set_unique_id(unique)
                self._abort_if_unique_id_configured()
                title = f"Waven ({account.email})" if account.email else "Waven"
                return self.async_create_entry(
                    title=title,
                    data={CONF_API_KEY: api_key, CONF_REGION: region},
                )

        return self.async_show_form(
            step_id="user",
            data_schema=self._user_schema(),
            errors=errors,
            # hassfest forbids URLs inside translation strings.
            description_placeholders={"consent_url": CONSENT_URL},
        )

    @callback
    def _user_schema(self) -> vol.Schema:
        schema: dict[Any, Any] = {
            vol.Required(CONF_API_KEY): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            ),
        }
        # Only prompt for a region once more than one edge exists.
        if len(REGION_HOSTS) > 1:
            schema[vol.Optional(CONF_REGION, default=DEFAULT_REGION)] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=r, label=r.upper()) for r in REGION_HOSTS
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        return vol.Schema(schema)

    # --- reauth --------------------------------------------------------------
    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Open the replacement-key form on HA's event loop.

        Args:
            entry_data (Mapping[str, Any]): HA-supplied entry data; intentionally unused.

        Returns:
            ConfigFlowResult: Reauthentication confirmation form.

        """
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate a replacement key on the event loop and reload the same account.

        Args:
            user_input (dict[str, Any] | None): Replacement api_key; None opens the form.

        Returns:
            ConfigFlowResult: Form on WavenError, wrong_account abort on email mismatch,
                or reload-and-abort on success; absent account identity permits rotation.

        """
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            api_key = user_input[CONF_API_KEY].strip()
            region = entry.data.get(CONF_REGION, DEFAULT_REGION)
            try:
                account = await _validate_key(
                    self.hass,
                    api_key,
                    region,
                    retain_audio=bool(entry.options.get(CONF_RETAIN_AUDIO, True)),
                )
            except WavenAuthError:
                errors["base"] = "invalid_auth"
            except WavenScopeError:
                errors["base"] = "missing_scope"
            except WavenConsentError:
                errors["base"] = "consent_required"
            except WavenQuotaError:
                errors["base"] = "quota_exceeded"
            except WavenConnectionError:
                errors["base"] = "cannot_connect"
            except WavenError:
                errors["base"] = "unknown"
            else:
                # Reauth must re-authenticate the SAME account, not just some
                # valid account. Without this check, pasting a second
                # household's (or a colleague's) key silently rebound this
                # entry — with all its options, its device, its entity ids and
                # its usage history — to a different Waven account, and the
                # only visible change was the minute pool moving.
                #
                # Only the EMAIL identifies an account. `_account_unique_id`
                # falls back to the key prefix when the backend returns no
                # email, and that prefix changes when the key is rotated — the
                # exact thing reauth exists to do — so comparing it would abort
                # every legitimate rotation on such an entry. When the identity
                # isn't account-derived we have nothing to check against, so we
                # accept the key (the pre-existing behaviour for those entries).
                if (
                    entry.unique_id
                    and account.email
                    and account.email != entry.unique_id
                ):
                    return self.async_abort(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    entry, data={**entry.data, CONF_API_KEY: api_key}
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
            description_placeholders={"consent_url": CONSENT_URL},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow from HA's synchronous event-loop callback.

        Args:
            config_entry (ConfigEntry): HA-supplied entry; HA attaches it to the flow.

        Returns:
            OptionsFlow: A new WavenOptionsFlow, without network I/O.

        """
        return WavenOptionsFlow()


class WavenOptionsFlow(OptionsFlow):
    """Category/notification voices + STT/cap/privacy settings."""

    def __init__(self) -> None:
        super().__init__()
        self._options: dict[str, Any] = {}
        self._voice_choices: list[SelectOptionDict] = []
        self._notification_target = ""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Edit household settings on HA's event loop, preserving unavailable voices.

        Gallery failures yield an empty list; configured voices remain selectable.
        Submitting saves settings before any optional notification-voice subflow.

        Args:
            user_input (dict[str, Any] | None): Selector-validated settings or None to open.

        Returns:
            ConfigFlowResult: Settings form, saved entry, or notification-target form.

        """
        if user_input is not None:
            settings = dict(user_input)
            configure_notifications = settings.pop(_CONFIGURE_NOTIFICATIONS, False)
            # Preserve options outside this form, including existing mappings
            # when the user only changes their cap or category voices.
            self._options = {**self.config_entry.options, **settings}
            if configure_notifications:
                # Submitting this form saves its settings. Closing a later
                # notification picker must not discard the cap/privacy edit.
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    options=self._options,
                )
                return await self.async_step_notification_target()
            return self.async_create_entry(title="", data=self._options)

        # Fetch the user's cloned voices so the picker lists stock + clones.
        session = async_get_clientsession(self.hass)
        region = self.config_entry.data.get(CONF_REGION, DEFAULT_REGION)
        host = REGION_HOSTS.get(region, REGION_HOSTS[DEFAULT_REGION])
        api_key = self.config_entry.data.get(CONF_API_KEY, "")
        # The options form is being *built*, so the value the user is about to
        # submit isn't known yet — send the currently stored preference, the
        # same one the coordinator's gallery refresh uses. (This GET carries no
        # audio for the flag to act on; it is sent so "every request" is true.)
        gallery = await WavenClient(session, api_key, host).async_list_voices(
            retain_audio=bool(self.config_entry.options.get(CONF_RETAIN_AUDIO, True)),
        )

        def current(key: str, default):
            return self.config_entry.options.get(key, default)

        # The loaded household's cached catalogue when there is one; the
        # bundled fallback otherwise (same rule as the TTS entity).
        coordinator = getattr(self.config_entry, "runtime_data", None)
        stock = getattr(coordinator, "stock_voices", None)
        if not (isinstance(stock, tuple) and stock):
            stock = KOKORO_VOICES
        voice_choices = [
            SelectOptionDict(value=o.value, label=o.label)
            for o in build_voice_options(stock, gallery)
        ]
        # `async_list_voices` returns [] on ANY failure (that is deliberate —
        # a flaky gallery call must not block the options panel). But a cloned
        # voice that is already configured then vanishes from its own dropdown,
        # and vol rejects a default that isn't in the option list: the form
        # became un-submittable, and a user who worked around it by picking
        # another voice silently lost the clone assignment. Re-add any
        # configured value the gallery didn't return, labelled so it's clear
        # the list is degraded rather than the voice deleted.
        known = {c["value"] for c in voice_choices}
        configured_voices = [
            current(key, None) for key in CONF_VOICE_BY_CATEGORY.values()
        ]
        configured_voices.extend(current(CONF_NOTIFICATION_VOICES, {}).values())
        for configured in configured_voices:
            if configured and configured not in known:
                known.add(configured)
                voice_choices.append(
                    SelectOptionDict(
                        value=configured,
                        label=f"{configured} (currently unavailable)",
                    )
                )

        self._voice_choices = voice_choices
        voice_selector = SelectSelector(
            SelectSelectorConfig(
                options=voice_choices, mode=SelectSelectorMode.DROPDOWN
            )
        )

        schema: dict[Any, Any] = {}
        for category, conf_key in CONF_VOICE_BY_CATEGORY.items():
            schema[
                vol.Required(
                    conf_key,
                    default=current(conf_key, DEFAULT_CATEGORY_VOICES[category]),
                )
            ] = voice_selector

        stt_mode = self.config_entry.options.get(
            CONF_STT_MODE, self.config_entry.data.get(CONF_STT_MODE, DEFAULT_STT_MODE)
        )
        if stt_mode == STT_MODE_FAST:
            # The entry migration runs once per version. An older integration
            # can still write "fast" into an already-migrated entry, and a
            # default outside the option list would make the form unsavable.
            stt_mode = STT_MODE_ACCURATE
        schema[vol.Required(CONF_STT_MODE, default=stt_mode)] = SelectSelector(
            SelectSelectorConfig(
                options=[SelectOptionDict(value=m, label=m) for m in STT_MODE_OPTIONS],
                mode=SelectSelectorMode.DROPDOWN,
                translation_key="stt_mode",
            )
        )
        stt_language = current(CONF_STT_LANGUAGE, DEFAULT_STT_LANGUAGE)
        if stt_language not in STT_SUPPORTED_LANGUAGES:
            # Same reason as "fast" above: an older integration can write a
            # language this one no longer offers (Hindi) into a migrated entry.
            stt_language = DEFAULT_STT_LANGUAGE
        schema[vol.Required(CONF_STT_LANGUAGE, default=stt_language)] = SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=lang, label=lang.upper())
                    for lang in STT_SUPPORTED_LANGUAGES
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
        schema[
            vol.Required(
                CONF_TTS_FORMAT, default=current(CONF_TTS_FORMAT, DEFAULT_TTS_FORMAT)
            )
        ] = SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(value=f, label=f.upper()) for f in TTS_FORMATS
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )
        )
        schema[
            vol.Required(
                CONF_DAILY_CAP_MINUTES,
                default=current(CONF_DAILY_CAP_MINUTES, DEFAULT_DAILY_CAP_MINUTES),
            )
        ] = NumberSelector(
            NumberSelectorConfig(
                min=MIN_DAILY_CAP_MINUTES,
                max=MAX_DAILY_CAP_MINUTES,
                step=5,
                mode=NumberSelectorMode.BOX,
                unit_of_measurement="min",
            )
        )
        schema[
            vol.Required(CONF_RETAIN_AUDIO, default=current(CONF_RETAIN_AUDIO, True))
        ] = BooleanSelector()
        schema[
            vol.Required(CONF_AUDIT_ENABLED, default=current(CONF_AUDIT_ENABLED, True))
        ] = BooleanSelector()
        schema[vol.Optional(_CONFIGURE_NOTIFICATIONS, default=False)] = (
            BooleanSelector()
        )

        if len(REGION_HOSTS) > 1:
            schema[vol.Required(CONF_REGION, default=current(CONF_REGION, region))] = (
                SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=r, label=r.upper())
                            for r in REGION_HOSTS
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                )
            )

        return self.async_show_form(step_id="init", data_schema=vol.Schema(schema))

    async def async_step_notification_target(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select an existing notification label or add a new one."""
        errors: dict[str, str] = {}
        if user_input is not None:
            target = normalize_notification_target(
                user_input.get(OPTION_NOTIFICATION_TARGET)
            )
            if target is None:
                errors[OPTION_NOTIFICATION_TARGET] = "invalid_notification_target"
            else:
                self._notification_target = target
                return await self.async_step_notification_voice()

        assignments = self._options.get(CONF_NOTIFICATION_VOICES, {})
        labels = {choice["value"]: choice["label"] for choice in self._voice_choices}
        choices = []
        for target in sorted({"calendar", "security", *assignments}):
            voice = assignments.get(target)
            label = f"{target} — {labels.get(voice, voice)}" if voice else target
            choices.append(SelectOptionDict(value=target, label=label))
        return self.async_show_form(
            step_id="notification_target",
            data_schema=vol.Schema(
                {
                    vol.Required(OPTION_NOTIFICATION_TARGET): SelectSelector(
                        SelectSelectorConfig(
                            options=choices,
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_notification_voice(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Save each submitted override before optionally editing another."""
        assignments = dict(self.config_entry.options.get(CONF_NOTIFICATION_VOICES, {}))
        if user_input is not None:
            voice = user_input[OPTION_VOICE]
            if voice == _CATEGORY_VOICE:
                assignments.pop(self._notification_target, None)
            else:
                assignments[self._notification_target] = voice
            self._options = {
                **self.config_entry.options,
                CONF_NOTIFICATION_VOICES: assignments,
            }
            if user_input.get(_EDIT_ANOTHER, False):
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    options=self._options,
                )
                return await self.async_step_notification_target()
            return self.async_create_entry(title="", data=self._options)

        return self.async_show_form(
            step_id="notification_voice",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        OPTION_VOICE,
                        default=assignments.get(
                            self._notification_target, _CATEGORY_VOICE
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=_CATEGORY_VOICE,
                                    label="Use category voice (no override)",
                                ),
                                *self._voice_choices,
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Optional(_EDIT_ANOTHER, default=False): BooleanSelector(),
                }
            ),
            description_placeholders={"notification_target": self._notification_target},
        )
