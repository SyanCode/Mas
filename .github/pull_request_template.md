## What changes, and why

<!-- The issue it closes, if there is one: Closes #123 -->

## How it was checked

<!-- Tests, a real server, a browser… Say what you could not check. Add a screenshot if the dashboard changes. -->

## Checklist

- [ ] `python -m pytest tests -q --ignore=tests/e2e` passes, and a bug fix has a test that fails without it
- [ ] If `web/` changed: `npx tsc --noEmit` is clean and new texts are in `web/locales/` (fr, es, de)
- [ ] If an API route was added: its access by API tokens was decided and tested (see [CONTRIBUTING](https://github.com/SyanCode/Mas/blob/main/CONTRIBUTING.md))
- [ ] README and `SECURITY.md` are up to date, if users need to know
- [ ] No secret, private domain or IP address in the code, tests or screenshots
