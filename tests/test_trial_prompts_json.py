"""DeepSeek rejects response_format=json_object (HTTP 400) unless the prompt mentions JSON; every trial prompt must."""
from superline.integrations.trials_v2 import screening


def test_every_json_prompt_mentions_json():
    prompts = {name: value for name, value in vars(screening).items() if name.endswith("_PROMPT") and isinstance(value, str)}
    assert prompts, "no prompts found"
    for name, text in prompts.items():
        assert "json" in text.lower(), name
