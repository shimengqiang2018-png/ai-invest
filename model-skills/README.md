# Server model skill snapshots

These are deployment snapshots of the user's selected local skill packages,
not replacements for the canonical `skills/` or generated `codex-skills/` sources.

Regenerate: `python3 scripts/package-model-skills.py` (local packages required).
Verify: `python3 scripts/package-model-skills.py --check`.
Only SKILL.md, Markdown references and Python scripts are copied. No cached data,
credentials or environment files are included. Original files are preserved;
manifest.json records hashes of every packaged resource.

`tools/model_skills.py` loads the three verified SKILL.md files into both preopen
and per-instrument after-close model requests. Scripts/references are available
on disk but are not automatically executed/read by a plain model API.
The ETF adapter explicitly limits the scope and gives application safety,
commission, weekly direction and JSON output rules priority over skill examples.
A successful API response records actual loaded names, versions, scopes,
resources, unexecuted tools and limitations in the database-backed model metadata.
This is adapted instruction use, not a full agent runtime or proof of compliance.

Upgrade snapshots locally, review changes, run tests and deploy a new release.
A skill/adapter hash change invalidates the cached model after-close review.
