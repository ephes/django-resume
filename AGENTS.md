# django-resume Agent Notes

A pluggable framework for managing resumes in Django (`uv_build`, src layout).
Detailed contributor docs: `docs/dev/develop.txt`.

## Layout

- `src/django_resume/` - package: `models.py`, `views.py`, `admin.py`,
  `plugins/`, `templates/`, `static/`, `management/commands/`
- `tests/` - pytest suite (`tests.settings`, `*_test.py` files)
- `e2e_tests/` - Playwright browser tests (`e2e_tests.settings`)
- `example/` - example Django project for development; also holds the
  `resume_entrypoint_demo` distribution used by the e2e tests
- `docs/` - Sphinx documentation (https://django-resume.readthedocs.io/)

## Environment

- Use `uv` for Python commands and dependency management.
- Install dev dependencies with `uv sync --dev`. The package supports Python
  >=3.11 at runtime; the dev group needs >=3.11.5 (`.python-version` pins 3.14).
- Frontend tests use vitest/jsdom: `npm ci`, then `npx vitest run`.

## Commands

- `just check` - lint (`ruff check --fix` + `ruff format`), typecheck
  (`uv run mypy src/`), and tests (`uv run coverage run -m pytest` +
  `coverage report`).
- `just test`, `just typecheck`, `just lint` - the individual steps.
- `just serve-example` - migrate the example database and run the example
  project (`cd example && uv run python manage.py migrate`, then `runserver`);
  use `createsuperuser` in `example/` the same way.
- `just docs-serve` - build and serve the Sphinx docs (port 8001).
- `just audit` - audit frozen Python registry dependencies (needs network).
- E2E tests: `uv sync --group e2e`, `uv run playwright install chromium`, then
  `uv run pytest --ds=e2e_tests.settings e2e_tests`.
- Plugin/data management commands (`uv run python manage.py ...`):
  `create_plugin_from_stdin`, `remove_plugin_by_name`,
  `recover_plugin NAME --action status|restore|finish [--database-outcome rolled-back|committed]`
  (inspect or reconcile an interrupted plugin create/remove; its intent blocks
  further mutations), `remove_all_resumes` (preview only; add
  `--delete-all-resumes` to permanently delete every owner's resumes in one
  transaction), `import_json_resume`, `export_json_resume`.
- `uv run llm-content` - generate content via the `llm` package (dev group).

CI (`.github/workflows/ci.yml`) is manual-only (`workflow_dispatch`).

## Validation

- After implementing a feature or any multi-file behavior change, run `just check`.
- Do not stop at `just test` alone when `just check` is available.
- For narrow iterations, targeted tests are fine while developing, but finish with `just check`.

## Git Hooks

- Use `uvx prek install` to install the repo pre-commit hook (`.pre-commit-config.yaml`: Ruff lint and format).
- If hook environments are missing, run `uvx prek install-hooks`.

## Releases

- The release process lives in `docs/dev/develop.txt` (releases from `main`, plain version-number tags).
- Agents preparing a release should stop before `uv publish` or `git push` and report those commands for the maintainer to run.

## Editor and response contracts

- Browser imports must bound actual reads before parsing/signing/creation.
- Snapshot custom image-field inventories per form; preflight all uploads
  before storage and clean only files owned by the failed form.
- Delete a replaced image only if the host enabled it, after the commit, under a
  generated name and if no resume in any database names it any more.
- Store uploads without metadata except orientation and colour profile.
- Execution settings accept actual booleans only; never use truthiness.
- New item forms keep their signed proposed identity on create. Item delete
  controls sign original stored data before adding display fields; compare
  that revision under the existing writer transaction and return 409 on conflict.
  Delete URLs use their own `delete_revision` query parameter (htmx appends
  the enclosing form's `edit_revision` to DELETE query strings).
- Word and PDF files print only frozen snapshot content. Drop tokens, item IDs and
  entries left out in `formats/document/content.py`, before the content is stored.
- Owner artifact and inline responses must explicitly disable shared caching.
- Regression fixtures use synthetic resumes and temporary/in-memory storage.
