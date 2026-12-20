"""Secrets hidden from what the robot reads, sends to an AI provider and keeps in its history."""

from mas.redact import MARKER, hide


def test_known_secrets_are_hidden():
    for text, secret in (
        ("define('DB_PASSWORD', 'S3cr3tP@ss');", "S3cr3tP@ss"),
        ("DATABASE_URL=postgres://app:hunter22@db:5432/x", "hunter22"),
        ("STRIPE_KEY=sk_live_abcdefghijk123", "sk_live_abcdefghijk123"),
        ('api_key: "abcd1234efgh"', "abcd1234efgh"),
        ("SECRET_KEY = 'django-insecure-zzzzzz'", "django-insecure-zzzzzz"),
        ("token ghp_" + "a" * 36, "ghp_" + "a" * 36),
        ('"apiKey": "AIza' + "S" * 35 + '"', "AIza" + "S" * 35),
        ("-----BEGIN RSA PRIVATE KEY-----\nMIIEow\n-----END RSA PRIVATE KEY-----", "MIIEow"),
        ("x eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXNpZ25l", "eyJhbGciOiJIUzI1NiJ9"),
    ):
        out = hide(text)
        assert secret not in out and MARKER in out, text


def test_ordinary_text_is_left_alone():
    for text in ("password = os.environ['X']", "const token = process.env.TOKEN", "<p>Reset your password here</p>",
                 '"forgotPassword": "Forgot your password?"', "color: red; font-size: 12px", "DB_PASSWORD=${DB_PASSWORD}"):
        assert hide(text) == text, text


def test_every_ai_request_has_its_secrets_hidden():
    from mas.ai import hide_secrets
    msgs = [{"role": "user", "content": "log: postgres://app:hunter22@db/x"},
            {"role": "assistant", "content": [{"type": "text", "text": "ok"}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "1", "content": "STRIPE=sk_live_abcdefghijk1"},
                                         {"type": "text", "text": "AKIAABCDEFGHIJKLMNOP"}]}]
    out = repr(hide_secrets(msgs))
    assert "hunter22" not in out and "sk_live_abcdefghijk1" not in out and "AKIAABCDEFGHIJKLMNOP" not in out
    assert msgs[0]["content"].endswith("hunter22@db/x")  # the caller's list is not changed


def test_short_password_names_and_connection_strings():
    from mas.redact import MARKER, hide
    assert "hunter22" not in hide("DB_PASS=hunter22") and MARKER in hide("DB_PASS=hunter22")
    assert "hunter22" not in hide("'pass' => 'hunter22',")
    assert "hunter22" not in hide("Server=db;User Id=sa;Password=hunter22;Database=app")
    assert hide("passport_number = 'not a secret here'").endswith("here'")  # "passport" is no password


def test_bearer_tokens_hidden_and_a_marker_never_cut():
    from mas.redact import MARKER, hide, hide_log
    assert hide('curl -H "Authorization: Bearer abcdef0123456789abcdef"') == f'curl -H "Authorization: Bearer {MARKER}"'
    for text in ("API_KEY=sk_live_zzzzzzzzzzzzzzzz1234 node cron.js", "Server=x;Password=sk_live_zzzzzzzzzzzzzzzz1234;"):
        for fn in (hide, hide_log):
            out = fn(text)
            assert "zzzz" not in out and out.count(MARKER) == 1 and "] hidden" not in out, out
    assert hide("Token expired for this user") == "Token expired for this user"
