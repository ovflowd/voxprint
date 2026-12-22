"""The `get_speaker` action: who spoke the request that is being handled right now."""

from __future__ import annotations

import asyncio

from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
import probatio as vol

from .const import CONF_PERSON, DOMAIN
from .recognizer import Recognizer, Result

SERVICE_GET_SPEAKER = "get_speaker"
ATTR_TIMEOUT = "timeout"
DEFAULT_TIMEOUT_S = 1.0
# The app's own limit: after it, no score comes.
MAX_TIMEOUT_S = 3.0

GET_SPEAKER_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_TIMEOUT, default=DEFAULT_TIMEOUT_S): vol.All(
            vol.Coerce(float), vol.Range(min=0, max=MAX_TIMEOUT_S)
        )
    }
)


async def _async_result_for(recognizer: Recognizer, context_id: str, timeout: float) -> Result:
    """The result of the utterance that started the request with this context, once it is scored.

    Only the last request of each satellite can be asked about: any other gives `no_utterance`, also when the
    satellite moves on while this waits. `listening` means the wait ran out.
    """
    satellite = recognizer.satellite_for(context_id)
    if satellite is None:
        return Result("no_utterance")
    settled = asyncio.Event()

    @callback
    def check() -> None:
        if recognizer.satellite_for(context_id) is None or recognizer.results[satellite].error != "listening":
            settled.set()

    unsub = async_dispatcher_connect(recognizer.hass, recognizer.signal(satellite), check)
    try:
        check()
        async with asyncio.timeout(timeout):
            await settled.wait()
    except TimeoutError:
        pass
    finally:
        unsub()
    return recognizer.results[satellite] if recognizer.satellite_for(context_id) else Result("no_utterance")


async def _async_get_speaker(call: ServiceCall) -> ServiceResponse:
    entries = call.hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")
    entry = entries[0]
    result = await _async_result_for(entry.runtime_data, call.context.id, call.data[ATTR_TIMEOUT])
    speaker = entry.subentries.get(result.speaker) if result.speaker else None
    person = speaker.data.get(CONF_PERSON) if speaker else None
    person_state = call.hass.states.get(person) if person else None
    return {
        "speaker": speaker.title if speaker else None,
        "person": person,
        "user_id": person_state.attributes.get("user_id") if person_state else None,
        "score": result.score,
        "error": result.error,
    }


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_SPEAKER,
        _async_get_speaker,
        schema=GET_SPEAKER_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
