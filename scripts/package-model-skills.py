#!/usr/bin/env python3
"""Snapshot selected local skills; never copy caches, secrets, symlinks or data."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil

NAMES = ('financial-data', 'investment-analyzer', 'portfolio-review')
ROOT = Path(__file__).resolve().parents[1] / 'modules/etf_workspace/model-skills'

def digest(raw):
    return hashlib.sha256(raw).hexdigest()

def package(source):
    records = []
    for name in NAMES:
        origin = source / name
        paths = [origin / 'SKILL.md']
        for directory, suffix in (('references', '.md'), ('scripts', '.py')):
            paths.extend(sorted((origin / directory).rglob('*' + suffix)))
        target = ROOT / name
        if target.exists():
            shutil.rmtree(target)
        files = {}
        for path in paths:
            if path.is_symlink() or any(p.is_symlink() for p in path.parents if p != source.parent):
                raise ValueError('Symlink not allowed: ' + name)
            raw = path.read_bytes()
            if len(raw) > 200_000:
                raise ValueError('Skill resource too large')
            relative = path.relative_to(origin).as_posix()
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(raw)
            files[relative] = digest(raw)
        records.append({'name': name, 'version': 'sha256:' + digest(json.dumps(files, sort_keys=True).encode()), 'files': files})
    manifest = {'schema_version': 1, 'skills': records}
    (ROOT / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n')

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path.home() / '.codex/skills')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    if args.check:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from modules.etf_workspace.model_skills import load_bundle
        bundle = load_bundle('plan')
        print('Verified skills:', ', '.join(x['name'] for x in bundle['audit']['skills']))
    else:
        package(args.source)
        print('Packaged:', ', '.join(NAMES))
