# Contributing

Bug reports and pull requests are welcome.

## Set up

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
playwright install chromium     # or set SSR_CHROMIUM_PATH
python -m pytest
```

Browser tests (`tests/test_analysis_fixtures.py`, `tests/test_ui.py`, parts of `tests/test_web_api.py`) run against the local fixture site in `tests/fixtures/` and need no internet. They are skipped when no Chromium is found.

## Guidelines

- Keep the scoring rules in `src/ssr_checker/comparison.py`: pure functions with unit tests. Change a rule and its test together, and update `docs/how-it-works.md`.
- A new rendering pattern gets a page in `tests/fixtures/site/` and a test of the verdict it should produce.
- Do not add a feature to the UI or README that the code does not implement.
- Every page load goes through the address policy, `check_target` in `src/ssr_checker/targets.py` (via `TargetPolicy`). Tests that load the local fixture site use the local-testing override (`local_policy` / `unsafe_allow_loopback=True` in `tests/conftest.py`) or the resolver seam; never loosen the default policy for a test.
- Commit messages: imperative subject of at most 72 characters, explain why in the body.
- Do not commit scan results, URL lists of real sites, logs or credentials.
