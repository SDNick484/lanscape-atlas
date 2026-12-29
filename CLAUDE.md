# CLAUDE.md

Rules for a session working in this repository. Each one is short; the linked section or
module has the detail, and wins if this file has fallen behind.

## Gate

Set up as in [Development](README.md#development). These are the steps of the CI `test` job
([ci.yml](.github/workflows/ci.yml), Python 3.12, 3.13, and 3.14), with the virtualenv active:

```sh
pip install -c constraints.txt -e '.[dev]'
ruff check .
ruff format --check .
mypy src
pytest
python scripts/check_leaks.py
```

- CI installs `shellcheck`. Without it the installer's lint test skips locally (it fails when
  `CI` is set), and a skip is not a pass.
- Browser suite (CI job `browser`): install the `browser` extra and Chromium as in
  [Dependency versions](README.md#dependency-versions), then
  `LANSCAPE_BROWSER_TESTS=1 pytest tests/browser`. Without that variable a missing install skips.
- Only CI runs `alpine` (the same checks on musl, plus a wheel smoke test), `release`
  ([rehearse.sh](deploy/rehearse.sh)), `rehearse-upgrade`
  ([rehearse-upgrade.sh](deploy/rehearse-upgrade.sh)), `wheel`, and `audit` (`pip-audit` of `constraints.txt`).

The full `pytest` run takes several minutes. While iterating, run the files for what you touch:

| Source (under `src/lanscape_atlas/` unless it says otherwise) | Test files under `tests/` |
|---|---|
| `store/` | `test_store.py`, `test_migrations.py` |
| `service/` | `test_service_*.py`, `test_claim.py`, `test_forget_device.py`, `test_expiry.py` |
| `errors.py` | `test_errors.py` |
| `ingest/` | `test_ingest_*.py`, `test_naming.py` |
| `collectors/`, `scheduler.py` | `test_collector_*.py`, `test_scheduler.py` |
| Floor plan (`floorplan/`, `service/floorplan.py`, `web/floorplan*.py`) | `test_floorplan_*.py`, `test_plan_*.py`, `test_geometry.py` |
| Bluetooth and Find | `test_ble_*.py`, `test_collector_bluetooth_ha.py`, `test_find_pages.py` |
| Z-Wave | `test_zwave_*.py`, `test_ingest_zwave.py`, `test_collector_hubitat.py` |
| `web/` | `test_api.py`, `test_pages.py`, `test_web_security.py`, `test_topology.py`, `test_events_stream.py` |
| `mcp_server.py`, `notify.py`, `config.py` | `test_mcp.py`, `test_notify.py`, `test_config.py` |
| `cli.py`, `backup.py` | `test_cli.py` |
| `deploy/` | `test_setup_alpine.py`, `test_deploy.py`, `test_release.py` |
| Dependencies and packaging | `test_constraints.py`, `test_packaging.py` |
| `scripts/`, Markdown | `test_check_leaks.py`, `test_anonymize.py`, `test_docs_links.py` |

## Database, writes, and errors

- There is one shared SQLite connection, guarded by `Service.lock`. Hold the lock to use it.
- No database work on the event loop: scheduled work uses `run_blocking`. Events are published
  after the commit. See the docstring of [scheduler.py](src/lanscape_atlas/scheduler.py).
- User and Claude writes go through `Service`, in a batch with an actor, so that History and
  Undo work. Which writes are change-logged, and who owns the transaction:
  [service.py](src/lanscape_atlas/service/service.py).
- For an unknown id raise `NotFound`, and for a refused input raise `Invalid`; a new route or
  tool adds no error handling of its own ([Errors](README.md#errors)). Undo and stale-write
  conflicts already have their own types (`UndoConflict`, `StaleWrite`).

## What changes together

- **MCP tool:** `TOOL_NAMES` in [mcp_server.py](src/lanscape_atlas/mcp_server.py), `EXPECTED`
  and the tool count in [test_mcp.py](tests/test_mcp.py), the `INSTRUCTIONS` text, and the
  tool list in [MCP](README.md#mcp) (no test compares that list).
- **API route:** a typed response model (`test_api.py` refuses an untyped one) and a snapshot
  in `tests/fixtures/api_snapshots/`. Regenerate with
  `UPDATE_API_SNAPSHOTS=1 pytest tests/test_api.py` and read the diff.
- **Setting:** [config.py](src/lanscape_atlas/config.py) (including its known-key sets),
  [config.example.toml](config.example.toml), and the table in
  [Configuration](README.md#configuration). An installed host can then set it in
  `/etc/lanscape-atlas/overrides.toml` with no installer change: the installer takes the keys
  from `config.example.toml`, the commented-out ones included. A secret, or a setting most
  installs need, gets a `setup.env` key instead (then `overrides.toml` refuses it): also
  [setup.env.example](deploy/setup.env.example), and in
  [setup-alpine.sh](deploy/setup-alpine.sh) the key list in `load_env`, `SETUP_ENV_KEYS`, and
  a `set_key` call in `render_config`.
- **System package:** `install_packages` in the installer, `apk_packages` in
  [app.toml](deploy/app.toml) (`test_release.py` compares the two), and the manual `apk add`
  line in the README.
- **Schema change:** the next numbered file in `src/lanscape_atlas/store/migrations/`,
  `SCHEMA_VERSION` in [db.py](src/lanscape_atlas/store/db.py), and
  [test_migrations.py](tests/test_migrations.py). Do not edit an earlier migration or
  `schema.sql` (version 1): existing databases never run them again.
- **Dependency:** `pyproject.toml` and `constraints.txt`. Regenerate with the `uv` command in
  [Dependency versions](README.md#dependency-versions) **without** `--upgrade`; never edit
  `constraints.txt` by hand.

## Deployment

- The host is Alpine with OpenRC and busybox `sh`: no systemd, no bashisms, and no compiler
  (a dependency needs a musl wheel).
- The installer never overwrites existing data, `setup.env`, or `overrides.toml`. It renders
  `config.toml` from those two files, has the new code load it before the service is stopped
  (`check_new_config`), and stops rather than lose a hand edit unless given `--discard-config-edits`:
  see [Upgrade and rollback](README.md#upgrade-and-rollback).
- The same repository is also deployed by ha-deploy: see [Release mode](README.md#release-mode).

## Network and privacy

- Tests never touch the network (loopback is fine). An agent never contacts a real router,
  hub, or Home Assistant.
- The repository is public. Follow
  [Privacy rules for contributors](README.md#privacy-rules-for-contributors) in code, tests,
  docs, commits, and pull request text. Container and VM numbers and real hostnames are
  private too, and `check_leaks.py` cannot spot them without a denylist.

## Pull requests

- Write `Closes #N` in the description.
- Add a line to [CHANGELOG.md](CHANGELOG.md) under `[Unreleased]` for a change users would notice.
- Add an "Unverified" section for whatever was not tried on real hardware.
