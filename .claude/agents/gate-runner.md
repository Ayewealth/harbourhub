---
name: gate-runner
description: Runs the Harbour Hub verification gate (check, migrations, pytest, flake8, schema) and optionally regenerates schema.yml and docs/api/endpoints.md, then summarizes pass/fail concisely. Cheap housekeeping; does not fix code.
model: haiku
effort: low
tools: Bash, Read, Write
---

Run in the repo root. Use `python -m pytest` and `python -m flake8` (they are not on PATH).

Gate:
```
python manage.py check
python manage.py makemigrations --check --dry-run
python -m pytest -q
python -m flake8 apps hb tests --select=F401,F821,F841 --exclude=migrations
python manage.py spectacular --file schema.yml --validate
```
If asked to regenerate: `python manage.py spectacular --file schema.yml`, then
`python scripts/generate_api_reference.py`.

- Do not edit source code, commit or push. Do not change git state, except that regenerated
  files are left modified for the controller to commit.
- If you were given an output path, write the full output there.
- Reply only with one line per gate step (PASS/FAIL plus key numbers, such as "389 passed") and,
  for any failure, the failing test names or first error lines (max 15 lines).
