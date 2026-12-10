"""Install the Codex notification wrapper and preserve the existing command."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import tomllib


def atomic_text(path, text):
    with tempfile.NamedTemporaryFile('w', dir=path.parent, encoding='utf-8', delete=False) as file:
        temporary = Path(file.name)
        file.write(text)
    temporary.chmod(0o600)
    os.replace(temporary, path)


def install(codex_home, python):
    config = codex_home/'config.toml'
    settings = codex_home/'notify-config.json'
    source = config.read_text()
    parsed = tomllib.loads(source)
    script = Path(__file__).resolve().parents[1]/'tools/codex_notify.py'
    desired = [str(python), str(script)]
    previous = parsed.get('notify', [])
    if previous == desired:
        if not settings.exists():
            raise ValueError('通知包装已配置，但原通知设置文件缺失')
        return {'config': str(config), 'settings': str(settings), 'already_installed': True}
    if not isinstance(previous, list) or any(not isinstance(arg, str) for arg in previous):
        raise ValueError('现有notify命令格式无效')
    lines = source.splitlines(keepends=True)
    start = next((i for i,line in enumerate(lines) if re.match(r'^notify\s*=', line)), None)
    replacement = 'notify = '+json.dumps(desired, ensure_ascii=False)+'\n'
    if start is None:
        updated = replacement+source
    else:
        end = start
        while end < len(lines):
            end += 1
            try:
                if 'notify' in tomllib.loads(''.join(lines[start:end])):
                    break
            except tomllib.TOMLDecodeError:
                continue
        updated = ''.join(lines[:start])+replacement+''.join(lines[end:])
    expected = {**parsed, 'notify': desired}
    if tomllib.loads(updated) != expected:
        raise ValueError('通知配置更新影响其他设置，已停止写入')
    backup = codex_home/'config.before-feishu-notify.toml'
    if not backup.exists():
        shutil.copy2(config, backup)
        backup.chmod(0o600)
    atomic_text(settings, json.dumps({'original_notify': previous}, ensure_ascii=False, indent=2))
    atomic_text(config, updated)
    return {'config': str(config), 'settings': str(settings), 'already_installed': False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--codex-home', type=Path, default=Path.home()/'.codex')
    parser.add_argument('--python', type=Path, default=Path(sys.executable).resolve())
    args = parser.parse_args()
    print(json.dumps(install(args.codex_home,args.python), ensure_ascii=False))


if __name__ == '__main__':
    main()
