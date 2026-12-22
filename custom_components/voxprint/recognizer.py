"""Score each satellite utterance against the enrolled voiceprints and publish who spoke.

It fails closed. A satellite's result is reset when it starts listening, and only that utterance's
score can name a speaker. STT is never delayed: the tee only copies audio, and scoring runs as a
background task that starts when the audio ends, while the STT engine is still transcribing.

Which satellite an STT stream comes from: a satellite turns `listening` inside its pipeline task,
right before that task calls the STT engine (assist_satellite/entity.py, assist_pipeline). State
changes are dispatched synchronously, so the state listener marks the pipeline's context, and the tee
claims a stream only where it finds that mark: in the same task, or in one the pipeline started from
it, as Home Assistant 2027.1 does for STT. Audio from anywhere else (the companion app, the browser,
a satellite that isn't configured) is never captured.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
import logging
from typing import TYPE_CHECKING, Any
import weakref

from homeassistant.components import stt
from homeassistant.components.assist_satellite.entity import AssistSatelliteState
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.singleton import singleton
from homeassistant.helpers.storage import Store
from homeassistant.util.hass_dict import HassKey

from . import tee
from .client import AppClient, AppError
from .const import (
    AMBIGUITY_MARGIN,
    DOMAIN,
    ENROLL_FLOOR,
    ENROLL_MINUTES,
    MIN_SPEECH_S,
    MODEL,
    STORAGE_KEY,
    STORAGE_VERSION,
)
from .voiceprint import Voiceprint

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

_LOGGER = logging.getLogger(__name__)

DOCS_URL = "https://github.com/ovflowd/voxprint/blob/main/docs/troubleshooting.md"
DATA_STORE: HassKey[Store[dict[str, Any]]] = HassKey(DOMAIN)
# Enrollment saves wait this long, so a burst of utterances is written once.
SAVE_DELAY_S = 10
# The signal key for changes to enrollment or a voiceprint. Results use the satellite's entity ID.
SPEAKERS = "speakers"
# Set where a satellite starts listening, and inherited by the tasks its pipeline creates from there: which
# recognizer heard it, the satellite, and the utterance's number. The reference is weak: a timer set by voice keeps
# this context for as long as it runs, and must not keep an unloaded recognizer's voiceprints with it.
_UTTERANCE: ContextVar[tuple[weakref.ref[Recognizer], str, int] | None] = ContextVar("voxprint_utterance", default=None)


@dataclass(frozen=True, slots=True)
class Result:
    """The outcome of a satellite's last utterance. `speaker` is a speaker's subentry ID."""

    error: str | None
    speaker: str | None = None
    score: float | None = None
    scores: dict[str, float] = field(default_factory=dict)
    speech_s: float | None = None


@singleton(DATA_STORE)
@callback
def voiceprint_store(hass: HomeAssistant) -> Store[dict[str, Any]]:
    """One store for the whole instance, so removing it waits for, or cancels, any write still pending."""
    return Store(hass, STORAGE_VERSION, STORAGE_KEY, private=True, atomic_writes=True)


class Recognizer:
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        client: AppClient,
        satellites: list[str],
        speakers: list[str],
        threshold: float,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.client = client
        self.satellites = list(satellites)
        self.threshold = threshold
        self.voiceprints = {speaker: Voiceprint() for speaker in speakers}
        self.results = {satellite: Result("no_utterance") for satellite in self.satellites}
        self.enrolling: str | None = None
        self._store = voiceprint_store(hass)
        self._seq = dict.fromkeys(self.satellites, 0)
        self._captured = dict.fromkeys(self.satellites, 0)
        self._processed = dict.fromkeys(self.satellites, 0)
        self._teed: weakref.WeakSet[stt.SpeechToTextEntity] = weakref.WeakSet()
        self._unsub_satellites: CALLBACK_TYPE | None = None
        self._cancel_enroll: CALLBACK_TYPE | None = None
        self._enroll_satellite: str | None = None
        self._stopped = False

    async def async_start(self) -> None:
        if not tee.supported(stt.SpeechToTextEntity):
            self._create_issue("unsupported_core", ir.IssueSeverity.ERROR)
        else:
            ir.async_delete_issue(self.hass, DOMAIN, "unsupported_core")
        await self._async_load()
        self._unsub_satellites = async_track_state_change_event(self.hass, self.satellites, self._on_satellite)
        self._ensure_tees()

    @callback
    def async_stop(self) -> None:
        """Stop hearing anything. A score still in flight is dropped, and nothing is saved afterwards."""
        if self._stopped:
            return
        self._stopped = True
        if self._unsub_satellites:
            self._unsub_satellites()
        if self._cancel_enroll:
            self._cancel_enroll()
        for entity in list(self._teed):
            tee.uninstall(entity)
        self._teed.clear()

    def signal(self, key: str) -> str:
        """The dispatcher signal for a satellite's result (its entity ID) or for SPEAKERS."""
        return f"{DOMAIN}_{self.entry.entry_id}_{key}"

    async def _async_load(self) -> None:
        data = await self._store.async_load()
        data = data or {}
        stored: dict[str, list[str]] = data.get("speakers", {})
        if stored and data.get("model") != MODEL:
            # Embeddings from another model can't be compared with this one's.
            _LOGGER.warning("Voiceprints made with %s were cleared; enroll again", data.get("model"))
            self._create_issue("voiceprints_cleared", ir.IssueSeverity.WARNING, {"model": str(data.get("model"))})
            await self._async_save()
            return
        for speaker, samples in stored.items():
            if speaker in self.voiceprints:
                self.voiceprints[speaker] = Voiceprint.from_json(samples)
        if set(stored) - set(self.voiceprints):
            await self._async_save()

    def _data(self) -> dict[str, Any]:
        return {"model": MODEL, "speakers": {speaker: vp.to_json() for speaker, vp in self.voiceprints.items()}}

    async def _async_save(self) -> None:
        if not self._stopped:
            await self._store.async_save(self._data())

    @callback
    def _ensure_tees(self) -> None:
        """Put the tee on every STT entity, including ones added or re-created since the last utterance."""
        for entity_id in self.hass.states.async_entity_ids(stt.DOMAIN):
            entity = stt.async_get_speech_to_text_entity(self.hass, entity_id)
            if entity is None or entity in self._teed:
                continue
            if tee.install(entity, self._on_start, self._on_end):
                self._teed.add(entity)

    @callback
    def _on_satellite(self, event: Event[EventStateChangedData]) -> None:
        satellite = event.data["entity_id"]
        old, new = event.data["old_state"], event.data["new_state"]
        goes_on = False
        if new is not None and new.state == AssistSatelliteState.PROCESSING:
            # The end of the satellite's previous answer sets it idle, also when it already listens again. So this may
            # still be the request that was just heard: the mark tells, once per utterance.
            seq = self._seq[satellite]
            goes_on = seq != self._processed[satellite] and _UTTERANCE.get() == (weakref.ref(self), satellite, seq)
            self._processed[satellite] = seq
        if new is not None and new.state == AssistSatelliteState.LISTENING:
            self._seq[satellite] += 1
            _UTTERANCE.set((weakref.ref(self), satellite, self._seq[satellite]))
            self._ensure_tees()
            self._publish(satellite, Result("listening"))
        elif old is not None and old.state == AssistSatelliteState.LISTENING:
            if self._captured[satellite] != self._seq[satellite]:
                self._publish(satellite, Result("not_captured"))
        elif (
            new is not None
            and new.state == AssistSatelliteState.PROCESSING
            and (old is None or old.state != AssistSatelliteState.PROCESSING)
            and not goes_on
        ):
            # A run that starts past speech-to-text, such as STT on the satellite itself: there is no audio to
            # score, and the previous verdict must not stand for this request.
            self._seq[satellite] += 1
            self._publish(satellite, Result("not_captured"))

    @callback
    def _on_start(self, metadata: stt.SpeechMetadata) -> tee.Capture | None:
        utterance = _UTTERANCE.get()
        if utterance is None or utterance[0]() is not self:
            return None
        _, satellite, seq = utterance
        # One stream per utterance, and only while the satellite listens to it: a later stream from the same pipeline,
        # or from something it left running, isn't the speaker.
        state = self.hass.states.get(satellite)
        if state is None or state.state != AssistSatelliteState.LISTENING:
            return None
        if seq != self._seq[satellite] or seq == self._captured[satellite]:
            return None
        if not _is_16k_mono_pcm(metadata):
            _LOGGER.debug("%s sent audio Voxprint can't read: %s", satellite, metadata)
            return None
        self._captured[satellite] = seq
        return tee.Capture(satellite, seq, self.enrolling)

    @callback
    def _on_end(self, cap: tee.Capture) -> None:
        if self._stopped:
            return
        pcm, cap.buf, cap.capturing = cap.buf, bytearray(), False
        self.entry.async_create_background_task(self.hass, self._async_score(pcm, cap), f"{DOMAIN} score")

    def _current(self, cap: tee.Capture) -> bool:
        return not self._stopped and cap.seq == self._seq[cap.satellite]

    async def _async_score(self, pcm: bytearray, cap: tee.Capture) -> None:
        try:
            reply: dict[str, Any] = await self.client.embed(pcm)
        except AppError as err:
            _LOGGER.debug("Voxprint app: %s", err)
            if self._current(cap):
                self._publish(cap.satellite, Result(err.code))
            return
        finally:
            del pcm
        if not self._current(cap):
            return
        try:
            result = self._decide(reply)
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.warning("Unexpected reply from the Voxprint app: %r", err)
            result = Result("bad_response")
        self._publish(cap.satellite, result)
        # Only the speaker who was enrolling when the utterance was spoken, and still is.
        if (
            cap.enrolling is not None
            and cap.enrolling == self.enrolling
            and result.error in (None, "not_enrolled", "ambiguous")
        ):
            self._enroll(cap.enrolling, cap.satellite, reply["embedding"], result)

    def _decide(self, reply: dict[str, Any]) -> Result:
        speech_s = reply.get("voiced_s")
        result = partial(Result, speech_s=speech_s)
        if reply.get("model") != MODEL:
            self._create_issue("app_incompatible", ir.IssueSeverity.ERROR, {"model": str(reply.get("model"))})
            return result("model_mismatch")
        ir.async_delete_issue(self.hass, DOMAIN, "app_incompatible")
        if "embedding" not in reply or float(speech_s) < MIN_SPEECH_S:
            return result("too_short")
        embedding = reply["embedding"]
        scores = {
            speaker: round(score, 3)
            for speaker, vp in self.voiceprints.items()
            if (score := vp.score(embedding)) is not None
        }
        if not scores:
            return result("not_enrolled")
        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
        best, score = ranked[0]
        if score < self.threshold:
            return result(None, score=score, scores=scores)
        if len(ranked) > 1 and ranked[1][1] >= self.threshold and score - ranked[1][1] < AMBIGUITY_MARGIN:
            return result("ambiguous", score=score, scores=scores)
        return result(None, speaker=best, score=score, scores=scores)

    @callback
    def _publish(self, satellite: str, result: Result) -> None:
        self.results[satellite] = result
        async_dispatcher_send(self.hass, self.signal(satellite))

    @callback
    def _speakers_changed(self) -> None:
        async_dispatcher_send(self.hass, self.signal(SPEAKERS))

    @callback
    def async_set_enrolling(self, speaker: str | None) -> None:
        """Enroll one speaker for ENROLL_MINUTES, or stop. Only one speaker enrolls at a time."""
        if self._cancel_enroll:
            self._cancel_enroll()
            self._cancel_enroll = None
        self.enrolling = speaker
        self._enroll_satellite = None
        if speaker is not None:
            self._cancel_enroll = async_call_later(self.hass, ENROLL_MINUTES * 60, self._enroll_timeout)
        self._speakers_changed()

    @callback
    def _enroll_timeout(self, _now: Any) -> None:
        self._cancel_enroll = None
        self.async_set_enrolling(None)

    @callback
    def _enroll(self, speaker: str, satellite: str, embedding: list[float], result: Result) -> None:
        # One satellite per session, the first that hears the speaker: someone talking to another satellite in
        # another room can't join. A speaker's first utterance is taken as it is, since there is nothing of
        # theirs to compare it with, and someone who sounds like an enrolled speaker must still be able to
        # enroll. Being alone is the guard.
        if self._enroll_satellite not in (None, satellite):
            _LOGGER.info("Not enrolled: this enrollment listens to %s", self._enroll_satellite)
            return
        own = result.scores.get(speaker)
        if own is not None and own < ENROLL_FLOOR:
            _LOGGER.info("Not enrolled: %.3f is too unlike this speaker's voiceprint", own)
            return
        if own is not None and any(
            score >= self.threshold and score > own for other, score in result.scores.items() if other != speaker
        ):
            _LOGGER.info("Not enrolled: the utterance matches another speaker better")
            return
        self._enroll_satellite = satellite
        self.voiceprints[speaker].add(embedding)
        self._speakers_changed()
        self._store.async_delay_save(self._data, SAVE_DELAY_S)

    async def async_reset(self, speaker: str) -> None:
        self.voiceprints[speaker].clear()
        self._speakers_changed()
        await self._async_save()

    @callback
    def _create_issue(
        self, issue_id: str, severity: ir.IssueSeverity, placeholders: dict[str, str] | None = None
    ) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            config_entry_id=self.entry.entry_id,
            is_fixable=False,
            learn_more_url=DOCS_URL,
            severity=severity,
            translation_key=issue_id,
            translation_placeholders=placeholders,
        )


def _is_16k_mono_pcm(metadata: stt.SpeechMetadata) -> bool:
    return (
        metadata.codec == stt.AudioCodecs.PCM
        and metadata.sample_rate == stt.AudioSampleRates.SAMPLERATE_16000
        and metadata.bit_rate == stt.AudioBitRates.BITRATE_16
        and metadata.channel == stt.AudioChannels.CHANNEL_MONO
    )
