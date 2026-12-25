import pytest

from stackhelx import guardrails


def test_validate_identifier_valid():
    assert guardrails.validate_identifier("proj123") == "proj123"
    assert guardrails.validate_identifier("my-cool_project") == "my-cool_project"
    assert guardrails.validate_identifier("a" * 64) == "a" * 64


@pytest.mark.parametrize("malo", ["../evil", "proj/sub", "", "CON", "nul", "a" * 65])
def test_validate_identifier_invalid(malo):
    with pytest.raises(guardrails.GuardrailError):
        guardrails.validate_identifier(malo)
