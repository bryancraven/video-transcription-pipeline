# Contributing

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-test.txt
cp .env.example .env
```

## Checks

```bash
python -m compileall .
pytest -q tests
```

## Expectations

- Keep API keys, mail credentials, downloaded media, and generated artifacts out of version control.
- Update `SECURITY.md` and `README.md` whenever authorization or callback behavior changes.
- Add tests around sender authorization and workflow routing for new mail-processing paths.
