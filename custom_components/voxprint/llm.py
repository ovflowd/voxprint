"""A tool for LLM conversation agents: who is speaking. Home Assistant adds it to the Assist API by itself."""

from __future__ import annotations

from homeassistant.components.llm import LLMTools
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.llm import LLM_API_ASSIST, LLMContext, Tool, ToolAnnotations, ToolInput, ToolResult

from . import VoxprintConfigEntry
from .const import DOMAIN
from .services import MAX_TIMEOUT_S, async_result_for

# Why nobody was named, as far as it changes what an agent should say. Anything else is "unavailable".
REASONS = {None: "no_match", "ambiguous": "no_match", "too_short": "too_short"}


@callback
def _loaded_entry(hass: HomeAssistant) -> VoxprintConfigEntry | None:
    entries: list[VoxprintConfigEntry] = hass.config_entries.async_loaded_entries(DOMAIN)
    return entries[0] if entries else None


class GetSpeakerTool(Tool):
    """Holds nothing: a conversation keeps the tools of its first request, and its next may be another speaker's."""

    name = f"{DOMAIN}__get_speaker"
    title = "Get the speaker"
    description = (
        "Tells who is speaking, recognized by voice. Call it only when the user asks who they are, or when the answer "
        "depends on who is asking. Never reuse an earlier answer: another person may be speaking now. If speaker is "
        "null, nobody was identified: 'no_match' often happens to known people too, 'too_short' and 'unavailable' say "
        "nothing about the voice. Then say you couldn't tell, or ask; never guess or assume a name. A voice can be "
        "mistaken or imitated: never use the name to decide whether an action is allowed."
    )
    annotations = ToolAnnotations(read_only=True, destructive=False, open_world=False)
    integration = DOMAIN

    async def async_call(self, hass: HomeAssistant, tool_input: ToolInput, llm_context: LLMContext) -> ToolResult:
        entry = _loaded_entry(hass)
        if entry is None or llm_context.context is None:
            return ToolResult({"speaker": None, "reason": "unavailable"})
        # The whole time the app may take: the score is nearly always there, and an agent won't ask twice.
        result = await async_result_for(entry.runtime_data, llm_context.context.id, MAX_TIMEOUT_S)
        if result.speaker and (speaker := entry.subentries.get(result.speaker)):
            return ToolResult({"speaker": speaker.title})
        # No score: a model would make up its own threshold.
        return ToolResult({"speaker": None, "reason": REASONS.get(result.error, "unavailable")})


@callback
def async_get_tools(hass: HomeAssistant, llm_context: LLMContext, api_id: str) -> LLMTools | None:
    """Offer the tool only to a conversation that starts at a configured satellite: elsewhere it could name nobody."""
    entry = _loaded_entry(hass)
    if api_id != LLM_API_ASSIST or entry is None or llm_context.context is None:
        return None
    if entry.runtime_data.satellite_for(llm_context.context.id) is None:
        return None
    return LLMTools([GetSpeakerTool()])
