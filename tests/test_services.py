"""The get_speaker action, asked with the context a request's tools carry."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from homeassistant.components.assist_pipeline import PipelineStage
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script
import probatio as vol
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voxprint.const import DOMAIN
from fakes import BEDROOM, KITCHEN, VOICES, FakeApp, FakeSatellite, audio, voiceprint

NOBODY = {"speaker": None, "person": None, "user_id": None, "score": None}


@pytest.fixture
def enrolled(voxprint: MockConfigEntry) -> MockConfigEntry:
    voiceprint(voxprint, "Alice").add(VOICES[1])
    voiceprint(voxprint, "Bob").add(VOICES[2])
    return voxprint


async def say(satellite: FakeSatellite, voice: int, context: Context) -> None:
    """One utterance, returning when STT ends: the score is still on its way."""

    async def stream() -> AsyncIterator[bytes]:
        yield audio(voice)

    await satellite.async_accept_pipeline_from_satellite(
        stream(), start_stage=PipelineStage.STT, end_stage=PipelineStage.STT, context=context
    )


async def ask(hass: HomeAssistant, context: Context, **data: Any) -> dict[str, Any]:
    return await hass.services.async_call(
        DOMAIN, "get_speaker", data, blocking=True, context=context, return_response=True
    )


async def test_it_waits_for_the_score_of_its_own_request(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite], fake_app: FakeApp
) -> None:
    fake_app.delay = 0.1
    kitchen, bedroom = Context(), Context()
    await asyncio.gather(say(satellites[KITCHEN], 1, kitchen), say(satellites[BEDROOM], 2, bedroom))
    replies = await asyncio.gather(ask(hass, kitchen), ask(hass, bedroom))
    assert replies == [
        {"speaker": "Alice", "person": "person.alice", "user_id": "user-alice", "score": 1.0, "error": None},
        {"speaker": "Bob", "person": None, "user_id": None, "score": 1.0, "error": None},
    ]


async def test_a_score_that_is_there_is_answered_at_once(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite]
) -> None:
    context = Context()
    await say(satellites[KITCHEN], 1, context)
    await hass.async_block_till_done(wait_background_tasks=True)
    async with asyncio.timeout(0.1):
        reply = await ask(hass, context, timeout=3)
    assert reply["speaker"] == "Alice"


async def test_a_voice_below_the_threshold_is_nobody_with_a_score(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite]
) -> None:
    context = Context()
    await say(satellites[KITCHEN], 5, context)
    reply = await ask(hass, context)
    assert reply == {**NOBODY, "score": 0.0, "error": None}


async def test_another_request_never_gets_the_last_verdict(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite]
) -> None:
    before = Context()
    reply = await ask(hass, before)
    assert reply == {**NOBODY, "error": "no_utterance"}
    first, second = Context(), Context()
    await say(satellites[KITCHEN], 1, first)
    # Someone typing in the app, an automation, a satellite that isn't configured.
    reply = await ask(hass, Context(user_id="user-alice"))
    assert reply == {**NOBODY, "error": "no_utterance"}
    await say(satellites[KITCHEN], 2, second)
    reply = await ask(hass, first)
    assert reply == {**NOBODY, "error": "no_utterance"}


async def test_a_satellite_that_listens_again_ends_the_wait(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite], fake_app: FakeApp
) -> None:
    fake_app.delay = 0.2
    first, second = Context(), Context()
    await say(satellites[KITCHEN], 1, first)
    waiting = hass.async_create_task(ask(hass, first, timeout=3))
    await asyncio.sleep(0.02)
    await say(satellites[KITCHEN], 2, second)
    async with asyncio.timeout(0.1):
        reply = await waiting
    assert reply == {**NOBODY, "error": "no_utterance"}
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("timeout", [0, 0.02])
async def test_it_gives_up_after_the_timeout(
    hass: HomeAssistant,
    enrolled: MockConfigEntry,
    satellites: dict[str, FakeSatellite],
    fake_app: FakeApp,
    timeout: float,
) -> None:
    fake_app.delay = 0.2
    context = Context()
    await say(satellites[KITCHEN], 1, context)
    reply = await ask(hass, context, timeout=timeout)
    assert reply == {**NOBODY, "error": "listening"}
    await hass.async_block_till_done(wait_background_tasks=True)
    reply = await ask(hass, context, timeout=0)
    assert reply["speaker"] == "Alice"


async def test_it_never_waits_longer_than_the_app_may_take(hass: HomeAssistant, enrolled: MockConfigEntry) -> None:
    with pytest.raises(vol.Invalid):
        await ask(hass, Context(), timeout=3.1)


async def test_a_request_without_audio_is_nobody_at_once(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite]
) -> None:
    earlier, typed = Context(), Context()
    await say(satellites[KITCHEN], 1, earlier)
    hass.states.async_set(KITCHEN, "processing", context=typed)
    reply = await ask(hass, typed)
    assert reply == {**NOBODY, "error": "not_captured"}
    reply = await ask(hass, earlier)
    assert reply == {**NOBODY, "error": "no_utterance"}


async def test_a_script_needs_no_parameter(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite]
) -> None:
    sequence = cv.SCRIPT_SCHEMA(
        [
            {"action": "voxprint.get_speaker", "response_variable": "asker"},
            {"stop": "Identified", "response_variable": "asker"},
        ]
    )
    context = Context()
    await say(satellites[KITCHEN], 1, context)
    run = await Script(hass, sequence, "Who is asking", "script").async_run(context=context)
    assert run.service_response["speaker"] == "Alice"


async def test_it_says_when_voxprint_is_not_loaded(hass: HomeAssistant, voxprint: MockConfigEntry) -> None:
    await hass.config_entries.async_unload(voxprint.entry_id)
    with pytest.raises(ServiceValidationError) as error:
        await ask(hass, Context())
    assert error.value.translation_key == "not_loaded"
