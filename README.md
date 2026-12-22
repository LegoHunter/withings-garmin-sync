# scale-sync

Copies weigh-ins from a Withings scale to Garmin Connect. It is designed to run as a
Kubernetes CronJob. The full design is in [docs/DESIGN.md](docs/DESIGN.md).

The service is under construction; the operator runbook will replace this page when the
build is complete.

## Development

Requires [uv](https://docs.astral.sh/uv/). uv installs Python 3.12 if it is missing.

```sh
uv sync                      # create .venv from uv.lock
uv run scale-sync --version
uv run ruff check
uv run ruff format --check
uv run mypy
uv run pytest
```

## Differences from the design

Places where the real Withings or Garmin APIs differ from `docs/DESIGN.md` are recorded here.

None so far.
