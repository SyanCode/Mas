# Contributing to Mas

Thanks for helping. Bug reports, ideas, translations, documentation and code are all welcome, and you can write in
English or French. Taking part means following the [code of conduct](CODE_OF_CONDUCT.md).

## Report a bug or suggest something

- **A security problem**: never in a public issue. Follow the [security policy](SECURITY.md).
- **A bug**: open an issue with the bug form. `mas --version`, your distribution and the output of `mas doctor` help most.
  Remove domains, IP addresses, tokens and passwords from what you paste.
- **An idea**: look at the [roadmap](README.md#roadmap) first, then open an issue with the feature form.
- **An accessibility barrier**: see [ACCESSIBILITY.md](ACCESSIBILITY.md).

For anything larger than a small fix, open an issue before writing the code, so nobody works for nothing.

## Set up

You need Python 3.11 or later and Node.js 20 or later. No real server is needed.

```console
$ python -m venv .venv && .venv/bin/pip install -e ".[dev]"
$ cd web && npm ci && npm run build
```

To run Mas against a fake Debian server, see [Development](README.md#development) in the README.
Do not try unfinished changes on a server you care about: Mas runs as root there.

## Where things are

| Folder | What it holds |
|---|---|
| `mas/` | The Python code: FastAPI API and the `mas` command |
| `web/` | The dashboard (Next.js, static export) |
| `tests/` | The tests (pytest); `tests/e2e` needs Docker and root, and runs in CI |
| `deploy/` | The installer and the service units |

## Before you open a pull request

1. The tests pass: `python -m pytest tests -q --ignore=tests/e2e`. A bug fix comes with a test that fails without it.
2. If you changed `web/`: `cd web && npx tsc --noEmit` is clean.
3. Every new text of the dashboard goes through `t("…")`, is written in English, and is translated in
   `web/locales/fr.json`, `es.json` and `de.json` (`tests/test_i18n.py` checks it).
4. A new API route that returns or changes secrets, accounts or server settings is added to `API_TOKEN_FORBIDDEN` in
   `mas/auth.py`, with a test. A changing route that API tokens may call is added to `TOKEN_WRITABLE` in
   `tests/test_api_tokens.py`.
5. The README, and `SECURITY.md` when it matters, describe what users need to know.

Code, comments and commit messages are in English. Keep a pull request to one subject, with a clear one-line commit
message. Pull requests go to `main`; the CI must be green.

## What Mas will not do

- Change or delete something it only detected on a server without the user asking for it.
- Put a secret in a log, an error message or an API answer.

## License

Mas is under the [MIT license](LICENSE). By contributing, you agree that your work is published under it.
