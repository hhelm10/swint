import re

from swint.redact import redact_text, shape


def test_patterns():
    s = "key sk-ant-api03-" + "a" * 40 + " and ghp_" + "b" * 36 + " end"
    r = redact_text(s)
    assert "aaaa" not in r and "bbbb" not in r
    assert r.count("[redacted:") == 2 and r.endswith(" end")


def test_assignment_and_url():
    r = redact_text("VERCEL_TOKEN=abcdefgh12345678 postgres://u:hunter2pass@db/x")
    assert "abcdefgh12345678" not in r and "hunter2pass" not in r
    assert "VERCEL_TOKEN=[redacted:assigned:" in r


def test_same_secret_same_fingerprint():
    a, b = redact_text("sk-ant-" + "x" * 30), redact_text("again sk-ant-" + "x" * 30)
    assert a.split(":")[-1] == b.split(":")[-1]


def test_plain_text_untouched():
    s = "git push origin HEAD:main and a sha 286dbbd4a94265f4249251a26db51ca55749c31a"
    assert redact_text(s) == s


def test_capture_levels():
    assert shape("hello", "metadata") == {"chars": 5}
    r = shape({"cmd": "TOKEN=supersecretvalue1"}, "redacted")
    assert "supersecretvalue1" not in r["cmd"] and r["cmd"].startswith("TOKEN=[redacted:assigned:")
    assert len(shape("x" * 10000, "redacted")) < 4100


def test_secrets_in_named_fields():
    from swint.redact import redact, shape

    v = {
        "password": "hunter2-example",
        "apiKey": ["plain-looking-value"],
        "credentials": {"user": "someone-long"},
        "input_tokens": 12345678,
        "command": "ls -la /some/path",
    }
    out = redact(v)
    assert not any(s in str(out) for s in ("hunter2-example", "plain-looking-value", "someone-long"))
    assert out["input_tokens"] == 12345678 and out["command"] == "ls -la /some/path"
    assert "hunter2-example" not in str(shape(v, "redacted"))


def test_every_kind_of_swint_key_and_no_ordinary_words():
    for prefix in ("0123abcd", "r0123abcd", "m0123456789abcdef", "s0123456789abcdef"):
        assert "s" * 43 not in redact_text(f"swint_{prefix}_{'s' * 43}")
    for text in (
        "task-fix-the-login-page-today",
        "/w/disk-usage-of-every-machine",
        "swint_server_migrations_and_tests",
    ):
        assert redact_text(text) == text
    assert "k" * 30 not in redact_text("OPENAI sk-" + "k" * 30)


def test_a_url_keeps_its_host_and_path():
    assert redact_text("postgres://u:hunter2pass@db/x") == "postgres://[redacted:url-password:b29d5ed0]@db/x"


def test_several_secrets_in_one_line_exactly():
    line = (
        'export API_KEY=abcdefgh1234 PGPASSWORD=s3cretpass && curl -H "Authorization: Bearer '
        + "t" * 40
        + '" https://bob:pw12345678@example.com/a?b=1 sk-ant-'
        + "a" * 30
    )
    assert redact_text(line) == (
        "export API_KEY=[redacted:assigned:3c186ff3] PGPASSWORD=[redacted:assigned:f9e86556] && curl -H "
        '"Authorization: Bearer [redacted:bearer:6a87499e]" https://[redacted:url-password:2b3af263]@example.com/a?b=1 '
        "[redacted:anthropic:8769eb95]"
    )


def test_no_mark_inside_a_mark_and_twice_is_once():
    for s in (
        "postgres://u:hunter2pass@db/x",
        "x PASSWORD=abcdefgh123 https://a:bcdefgh12@h/p",
        "see [redacted:url-password:00000000]sk-ant-" + "a" * 30,
    ):
        once = redact_text(s)
        assert redact_text(once) == once
        # each mark whole, none in another
        assert once.count("[redacted:") == len(re.findall(r"\[redacted:[a-z-]+:[0-9a-f]{8}\]", once))
    assert (
        redact_text("see [redacted:url-password:00000000]sk-ant-" + "a" * 30)
        == "see [redacted:url-password:00000000][redacted:anthropic:8769eb95]"
    )


def test_a_private_key_right_after_a_token():
    text = "Bearer " + "t" * 30 + "-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----"
    assert redact_text(text) == "Bearer [redacted:bearer:60712412][redacted:private-key:86693076]"
    assert redact_text("KEY_AQ." + "q" * 32) == "KEY_[redacted:google:56cdb46d]"


def test_nothing_leaks_whatever_stands_around_it():
    import random

    secrets = [
        "sk-ant-" + "A1b2" * 6,
        "sk-or-v1-" + "Zx9" * 8,
        "sk-proj-" + "q" * 24,
        "ghp_" + "G" * 36,
        "github_pat_" + "P" * 45,
        "AKIA" + "ABCDEFGHIJKLMNOP",
        "xoxb-1234567890ab",
        "AIza" + "B" * 35,
        "eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4",
        "Bearer " + "T" * 30,
        "swint_m0123456789abcdef_" + "S" * 43,
        "-----BEGIN RSA PRIVATE KEY-----\nMIIBOgIBAAJBAKj34\n-----END RSA PRIVATE KEY-----",
    ]
    around = [
        "",
        " ",
        "PASSWORD=",
        "x://u:p4ssw0rd99@",
        "[redacted:url-password:00000000]",
        "API_KEY: ",
        "'",
        '"',
        "(",
        "=",
        ":",
        "\n",
        'TOKEN="',
        "@",
        "-",
        "_",
        "/",
    ]
    rnd = random.Random(7)
    for _ in range(3000):
        parts, used = [], ["p4ssw0rd99"]
        for _ in range(rnd.randint(1, 4)):
            s = rnd.choice(secrets)
            used.append(s.replace("Bearer ", "").replace("-----BEGIN RSA PRIVATE KEY-----\n", ""))
            parts += [rnd.choice(around), s, rnd.choice(around)]
        out = redact_text("".join(parts))
        assert not any(u in out for u in used), "".join(parts)
        assert redact_text(out) == out


def test_capture_modes_on_recognized_patterns():
    """Built at run time, so that no secret-shaped text sits in the repository."""
    value, kind = "example_only", "PRIVATE KEY"
    samples = [
        ("password" + "=" + value, value),
        ("https://example.invalid/?" + "token" + "=" + value, value),
        (f"-----BEGIN {kind}-----\n{value}\n-----END {kind}-----", value),
        ("sk-ant-" + "x" * 30, "x" * 30),
    ]
    for text, secret in samples:
        masked = shape(text, "redacted")
        assert "[redacted:" in masked and secret not in masked
        assert shape(text, "metadata") == {"chars": len(text)}
        assert shape(text, "full") == text
