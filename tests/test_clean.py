from bridge.clean import clean


def test_strips_terminal_codes_and_control_characters():
    assert clean("\x1b[31mred\x1b[0m\x07 ok\tfine\n", 1000) == "red ok\tfine\n"


def test_redacts_credentials():
    text = clean(
        "AIza" + "A" * 35 + " sk-ant-" + "b" * 30 + " ghp_" + "c" * 36 + " AKIA" + "D" * 16
        + " https://user:hunter22@github.com/x" + " api_" + "key = 'zzzzzzzzzzzz'"
        + "\n-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----", 5000)
    for leaked in ("AIzaA", "sk-ant-b", "ghp_c", "AKIAD", "hunter22", "zzzzzzzzzzzz", "MIIE"):
        assert leaked not in text
    assert "[REDACTED:google-api-key]" in text
    assert "api_key = [REDACTED:assigned-secret]" in text


def test_redacts_personal_emails_but_keeps_example_addresses():
    text = clean("jo.bloggs@mail.test and dev@example.com", 1000)
    assert "jo.bloggs" not in text
    assert "dev@example.com" in text


def test_caps_length_with_a_marker():
    text = clean("x" * 50, 10)
    assert text.startswith("x" * 10)
    assert "[TRUNCATED: 40 more characters]" in text


def test_empty_input():
    assert clean(None, 10) == ""
    assert clean("", 10) == ""
