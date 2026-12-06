import pytest

from agent.runtime.context import AgentContext
from agent.runtime.core_rules import core_identity_prompt
from agent.runtime.persona import PersonaState
from agent.runtime.prompts import (
    LYRA_PERSONA,
    LYRA_PRIMARY_IDENTITY,
    get_prompt_profile,
    prompt_profiles,
)


OLD_LAYOUT = (
    '<!-- agent-persona:id=retired-persona;version=1;revision=0 -->\n'
    '<persona-stable id="retired-persona" version="1">\n[Identity]\nOLD CORE\n</persona-stable>'
)
CUSTOM_INTRO = (
    '<!-- agent-persona:id=retired-persona;version=1;revision=0 -->\nCustom intro\n\n'
    '<persona-stable id="retired-persona" version="1">\n[Invariants]\n- x\n</persona-stable>'
)


@pytest.fixture
def lyra_context():
    profile = get_prompt_profile("lyra")
    state = profile.default_state()
    context = AgentContext()
    context.set_persona(state, profile.system_prompt(state))
    return context


def test_guidance_precedes_persona_in_system_message(lyra_context):
    stored = lyra_context.system_prompt
    suffix = "PROJECT-GUIDANCE-MARKER\n\n<available-skills>\n- fake-skill: FAKE-CATALOG-MARKER\n</available-skills>"
    lyra_context.set_stable_system_suffix(suffix)
    lyra_context.set_channel_style("CHANNEL-STYLE-MARKER")

    head, remainder = stored.split("\n\n<persona-stable ", 1)
    tail = "<persona-stable " + remainder
    effective = lyra_context.effective_system_prompt
    assert effective == head + "\n\n" + suffix + "\n\n" + tail + "\n\nCHANNEL-STYLE-MARKER"
    assert lyra_context.get_prompt(include_runtime_context=False)[0] == {"role": "system", "content": effective}
    assert (
        effective.index("[Identity]")
        < effective.index("PROJECT-GUIDANCE-MARKER")
        < effective.index("FAKE-CATALOG-MARKER")
        < effective.index("[Primary identity]")
        < effective.index("[Persona identity]")
        < effective.index("[Invariants]")
        < effective.index("</persona-state>")
        < effective.index("CHANNEL-STYLE-MARKER")
    )


def test_no_suffix_preserves_stored_prompt(lyra_context):
    stored = lyra_context.system_prompt
    assert lyra_context.effective_system_prompt == stored
    lyra_context.set_channel_style("CHANNEL-STYLE-MARKER")
    assert lyra_context.effective_system_prompt == stored + "\n\nCHANNEL-STYLE-MARKER"


@pytest.mark.parametrize("prompt", ["Custom system", OLD_LAYOUT, CUSTOM_INTRO], ids=["custom", "old", "custom-intro"])
def test_other_layouts_keep_suffix_at_end(prompt):
    context = AgentContext(system_prompt=prompt)
    suffix = "PROJECT-GUIDANCE-MARKER"
    context.set_stable_system_suffix(suffix)
    assert context.effective_system_prompt == prompt + "\n\n" + suffix


def test_split_rejects_old_layout_and_custom_intro():
    from agent.runtime.persona import split_persona_prompt

    assert split_persona_prompt(OLD_LAYOUT) is None
    assert split_persona_prompt(CUSTOM_INTRO) is None


def test_restored_lyra_v1_uses_new_layout_and_keeps_custom_tail(tmp_path):
    invariants = "\n".join(f"- {item}" for item in get_prompt_profile("lyra").invariants)
    old_prompt = (
        '<!-- agent-persona:id=lyra;version=1;revision=0 -->\n'
        '<persona-stable id="lyra" version="1">\n'
        f"[Primary identity]\n{LYRA_PRIMARY_IDENTITY}\n\n"
        f"[Persona identity]\n{LYRA_PERSONA.strip()}\n\n"
        f"[Identity]\n{core_identity_prompt()}\n\n"
        f"[Invariants]\n{invariants}\n</persona-stable>\n\n"
        '<persona-state revision="0">\n[Active mode]\nwork\n</persona-state>\n\nCUSTOM TAIL'
    )
    path = str(tmp_path / "lyra-v1.json")
    context = AgentContext()
    context.set_persona(PersonaState("lyra", 1, 0, "work"), old_prompt)
    context.set_session(path)
    context.add_user("hi")
    context.save()

    restored = AgentContext()
    restored.set_session(path)
    assert restored.load()
    profile = get_prompt_profile("lyra")
    assert restored.system_prompt == profile.system_prompt(profile.default_state()) + "\n\nCUSTOM TAIL"
    assert restored.persona_definition_version == profile.version
    restored.set_stable_system_suffix("SUFFIX-MARKER")
    effective = restored.effective_system_prompt
    assert effective.index("SUFFIX-MARKER") < effective.index("<persona-stable")
    assert effective.index("</persona-state>") < effective.index("CUSTOM TAIL")
    assert effective.endswith("CUSTOM TAIL")


def test_all_profiles_split_after_core_identity():
    from agent.runtime.persona import split_persona_prompt

    for name, profile in prompt_profiles().items():
        prompt = profile.system_prompt()
        assert "\n\n\n" not in prompt, name
        parts = split_persona_prompt(prompt)
        assert parts is not None, name
        head, tail = parts
        assert head.startswith("<!-- agent-persona:"), name
        assert head.endswith(core_identity_prompt().strip()), name
        assert tail.startswith(f'<persona-stable id="{name}"'), name
