"""The tool Assist's LLM agents get, through Home Assistant's own Assist API."""

from __future__ import annotations

import asyncio
from typing import Any

from aiohttp import ClientError
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voxprint.const import DOMAIN, MODEL
from custom_components.voxprint.llm import async_get_tools
from fakes import BEDROOM, KITCHEN, VOICES, FakeApp, FakeSatellite, audio, say, voiceprint

TOOL = "voxprint__get_speaker"


@pytest.fixture
def enrolled(voxprint: MockConfigEntry) -> MockConfigEntry:
    voiceprint(voxprint, "Alice").add(VOICES[1])
    voiceprint(voxprint, "Bob").add(VOICES[2])
    return voxprint


def request(context: Context | None) -> llm.LLMContext:
    return llm.LLMContext(platform="test", context=context, language="en", assistant="conversation", device_id=None)


async def assist_api(hass: HomeAssistant, context: Context | None) -> llm.APIInstance:
    """What a conversation agent gets for a request with this context."""
    return await llm.async_get_api(hass, llm.LLM_API_ASSIST, request(context))


async def ask(api: llm.APIInstance) -> llm.ToolResult:
    return await api.async_call_tool(llm.ToolInput(tool_name=TOOL, tool_args={}))


async def test_an_agent_learns_who_speaks_at_its_own_satellite(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite], fake_app: FakeApp
) -> None:
    fake_app.delay = 0.1
    kitchen, bedroom = Context(), Context()
    await asyncio.gather(say(satellites[KITCHEN], 1, kitchen), say(satellites[BEDROOM], 2, bedroom))
    apis = await asyncio.gather(assist_api(hass, kitchen), assist_api(hass, bedroom))
    results = await asyncio.gather(*map(ask, apis))
    assert results == [llm.ToolResult({"speaker": "Alice"}), llm.ToolResult({"speaker": "Bob"})]


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        (FakeApp.reply_for(audio(5)), "no_match"),
        (FakeApp.reply_for(audio(4)), "no_match"),
        ({"model": MODEL, "too_short": True, "voiced_s": 0.1}, "too_short"),
        (ClientError(), "unavailable"),
    ],
)
async def test_an_agent_can_tell_an_unknown_voice_from_a_failure(
    hass: HomeAssistant,
    enrolled: MockConfigEntry,
    satellites: dict[str, FakeSatellite],
    fake_app: FakeApp,
    reply: dict[str, Any] | Exception,
    reason: str,
) -> None:
    fake_app.replies = [reply]
    context = Context()
    await say(satellites[KITCHEN], 1, context)
    api = await assist_api(hass, context)
    result = await ask(api)
    assert result == llm.ToolResult({"speaker": None, "reason": reason})


async def test_a_conversation_hears_each_of_its_speakers(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite]
) -> None:
    first, second = Context(), Context()
    await say(satellites[KITCHEN], 1, first)
    api = await assist_api(hass, first)
    result = await ask(api)
    assert result == llm.ToolResult({"speaker": "Alice"})
    await say(satellites[KITCHEN], 2, second)
    # What the conversation's chat log does for its next request: the same tools, another context.
    api.llm_context = request(second)
    result = await ask(api)
    assert result == llm.ToolResult({"speaker": "Bob"})


async def test_an_agent_is_answered_after_voxprint_is_unloaded(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite]
) -> None:
    context = Context()
    await say(satellites[KITCHEN], 1, context)
    api = await assist_api(hass, context)
    await hass.config_entries.async_unload(enrolled.entry_id)
    result = await ask(api)
    assert result == llm.ToolResult({"speaker": None, "reason": "unavailable"})


async def test_an_answer_that_outlives_its_request_names_nobody(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite]
) -> None:
    first, second = Context(), Context()
    await say(satellites[KITCHEN], 1, first)
    api = await assist_api(hass, first)
    await say(satellites[KITCHEN], 2, second)
    result = await ask(api)
    assert result == llm.ToolResult({"speaker": None, "reason": "unavailable"})


async def test_only_a_request_spoken_at_a_configured_satellite_has_the_tool(
    hass: HomeAssistant, enrolled: MockConfigEntry, satellites: dict[str, FakeSatellite]
) -> None:
    spoken = Context()
    await say(satellites[KITCHEN], 1, spoken)
    api = await assist_api(hass, spoken)
    assert [tool.name for tool in api.tools if tool.integration == DOMAIN] == [TOOL]
    # Asked directly from here on: Home Assistant would only log an exception.
    assert async_get_tools(hass, request(None), llm.LLM_API_ASSIST) is None
    assert async_get_tools(hass, request(Context(user_id="user-alice")), llm.LLM_API_ASSIST) is None
    assert async_get_tools(hass, request(spoken), llm.LLM_API_HOME_ASSISTANT) is None
    await hass.config_entries.async_unload(enrolled.entry_id)
    assert async_get_tools(hass, request(spoken), llm.LLM_API_ASSIST) is None
