# Contributing

You need [uv](https://docs.astral.sh/uv/). Before you open a pull request, run what the automatic checks run:

```bash
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -q
```

A new check needs two tests: one file with hidden text that it must find, and one ordinary file that it must leave alone. Text that PoisonCheck wrongly withholds costs people as much as text it misses.

Rules for changes:

- A file that cannot be read is reported as "not checked", never as clean.
- Documents and boards given to PoisonCheck are never changed.
- No network calls and no AI model.
- Example text is invented, with no real companies or people.
