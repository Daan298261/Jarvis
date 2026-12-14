from app.providers.completion_text import answer_from_reasoning, strip_think_blocks
from app.reflex_loop.text_gen import validate_typed_text
from app.tts.speech_safe import name_paths_and_links, speech_safe


def test_common_markdown_speech_and_spacing():
    assert name_paths_and_links("Read [the handbook](https://example.org/help).") == "Read the handbook."
    assert speech_safe("**Hello**  !\n\nWorld") == "Hello! World"


def test_final_marker_and_think_blocks():
    assert strip_think_blocks("Before <think>private notes</think>after") == "Before after"
    assert answer_from_reasoning("Thinking process\n## Final answer: It is ready.") == "It is ready."


def test_coordinate_spacing_keeps_existing_guard():
    assert not validate_typed_text("12 , 34").ok
    assert validate_typed_text("Send 12, 34 units").ok

