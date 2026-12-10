"""Load notification configuration from environment and private local files."""
import os
from pathlib import Path


def load_environment():
    env = os.environ.copy()
    private = Path(env.get('AI_INVEST_NOTIFICATION_ENV',
                                  str(Path.home()/'.config/ai-invest/notifications.env')))
    for path in (Path(__file__).resolve().parents[1]/'.env', private):
        if not path.is_file():
            continue
        for raw in path.read_text(encoding='utf-8').splitlines():
            line = raw.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, value = line.partition('=')
            env.setdefault(key.strip(), value.strip().strip('\"\''))
    return env
