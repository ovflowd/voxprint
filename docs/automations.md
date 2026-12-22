# Automations and scripts

## Let the assistant know who is speaking

An LLM conversation agent that may control devices (*Device control* in its options) gets the tool
`voxprint__get_speaker` by itself, in conversations that start at a configured satellite. The agent decides
when to call it: when asked "who am I?", or when the answer depends on who is asking. To have it greet
people by name, ask for that in the agent's instructions.

It returns the `speaker`'s name, or `null` with a `reason`: `no_match` when the voice matched nobody well
enough, `too_short`, or `unavailable` when there is no score, for example because the app is stopped.

- When the agent calls it, the speaker's name goes to the provider of its model, like the rest of the
  conversation. An AI task that a script runs within the same request can get it too.
- It informs the agent and protects nothing. The name can be wrong, and an agent can forget to ask or be
  talked out of it. Don't give the agent anything the wrong person must not hear: put it in a script that
  checks the speaker itself, as below, and remember that a similar voice can pass there too.
- Home Assistant's own agent, without an LLM, has no tools.
- It finds the request as the action below does, with the same limits.

## Ask who is speaking

`voxprint.get_speaker` answers "who spoke the request that is being handled now". Call it from a script
that Assist runs, or from a conversation agent's tool:

```yaml
- action: voxprint.get_speaker
  response_variable: asker
- if: "{{ asker.speaker != 'Alice' }}"
  then:
    - stop: Not allowed
```

It goes by the request's context, which the satellite, the conversation agent and the scripts it calls
share. So it needs no satellite, never answers with another request's speaker, and names nobody when the
script was started from the app, by an automation or from an unconfigured satellite. A score can arrive
a moment after the transcript: the action waits up to `timeout` seconds for it, 1 by default and at most
3.

| Response | |
|---|---|
| `speaker` | The speaker's name, or `null` |
| `person`, `user_id` | Their person entity and its user ID, if they have one |
| `score` | The best speaker's score |
| `error` | Why nobody was named, as on [the speaker sensor](entities.md): `listening` when the wait ran out, `no_utterance` when no satellite's last request has this context |

An automation with a sentence trigger runs in a context of its own, so it gets `no_utterance` too: use the
speaker sensor of `trigger.satellite_id` there.

Call it before `assist_satellite.ask_question`: the answer is an utterance of its own, so after a question
at the same satellite this gives `no_utterance`. Who answered is on that satellite's speaker sensor, a
moment after the answer: wait until its `error` is no longer `listening`.

A satellite that leaves the wake word to Home Assistant may give `no_utterance`: once more than five
seconds pass before the wake word, Home Assistant no longer marks its states with the request's context.

## Use the speaker sensor

A speaker sensor answers "who spoke the last utterance at this satellite", not "who started this
script". These rules keep a script honest:

- **Check that the result is recent.** The sensor keeps its last result until the satellite is used
  again, so compare `last_updated` with `now()`. 30 seconds covers a request and the model's answer.
- **Only trust a voice when nobody is logged in.** A request from the companion app or the browser
  carries `context.user_id`; one from a satellite doesn't. Without this check, someone typing in the
  app within 30 seconds of Alice speaking would pass as Alice.
- **Configure every satellite in your home.** Voxprint can't see a satellite it doesn't listen to, so a
  request there would find another satellite's recent verdict.
- **Don't call gated scripts from automations.** An automation has no user either, and would borrow a
  verdict from the last 30 seconds.
- **Treat anything else as unknown.** A missing sensor, `unknown`, an error or a stale result all mean
  nobody was recognized. The templates below already do.

### Only answer one person

In a script that Assist calls:

```yaml
condition: template
value_template: >-
  {{ not context.user_id
     and states('sensor.kitchen_satellite_speaker') == 'Alice'
     and now() - states.sensor.kitchen_satellite_speaker.last_updated < timedelta(seconds=30) }}
```

It refuses requests from the app, even Alice's own; the next script accepts both.

### A logged-in user or a recognized voice

Assist in the companion app or the browser runs as the logged-in user, so a script sees
`context.user_id`. At a satellite there is no user, and the speaker sensor fills in. This script
returns the user ID of whoever is asking, from either source, or an empty string. Give each speaker a
person when you add them, so their sensor carries the person's `user_id`.

```yaml
alias: Who is asking
mode: parallel
sequence:
  - variables:
      logged_in: "{{ context.user_id if context is defined and context.user_id else '' }}"
      heard: >-
        {%- set heard = expand(integration_entities('voxprint'))
             | selectattr('attributes.threshold', 'defined')
             | selectattr('last_updated', '>', now() - timedelta(seconds=30))
             | sort(attribute='last_updated', reverse=true) | list -%}
        {{ heard[0].attributes.user_id if heard and heard[0].attributes.user_id else '' }}
      result:
        user_id: "{{ logged_in or heard }}"
        by: "{{ 'login' if logged_in else ('voice' if heard else 'unknown') }}"
  - stop: Identified
    response_variable: result
```

It takes the satellite that heard someone most recently, which is the one being talked to unless two
people speak to two satellites within the same 30 seconds; then it may answer with the other one's
speaker. Call it at the start of every script that
reveals or changes something private, and refuse unless `user_id` is someone allowed:

```yaml
- action: script.who_is_asking
  response_variable: asker
- if: "{{ asker.user_id not in ['<user ID of someone allowed>'] }}"
  then:
    - stop: Not allowed
```

Scripts that an LLM conversation agent calls as tools keep the conversation's context, so
`context.user_id` is the app user there too. Don't expose the private entities themselves to Assist:
expose the gated scripts instead, so the check always runs.

### Score sensors for calibration

A template sensor per enrolled speaker plots their score over time, which is what
[calibration](enrollment.md#calibrate) needs:

```yaml
template:
  - sensor:
      - name: Kitchen score Alice
        state: "{{ state_attr('sensor.kitchen_satellite_speaker', 'scores').get('Alice') }}"
```

The same can be made in the UI as a template helper.
