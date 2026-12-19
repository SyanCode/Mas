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
