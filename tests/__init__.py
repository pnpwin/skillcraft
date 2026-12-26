"""Repository test paths and disposable Learning fixtures."""
from contextlib import contextmanager
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
SKILL = REPO / 'plugins/skillcraft/skills/skillcraft'
FIXTURES = REPO / 'tests/fixtures'
sys.path.insert(0, str(SKILL))


@contextmanager
def isolated_home():
    """Keep Learning state and inherited client profiles inside this test."""
    with TemporaryDirectory() as directory:
        home = Path(directory).resolve()
        with patch.dict(os.environ, HOME=str(home)) as env:
            for key in ('CODEX_HOME', 'HERMES_HOME', 'SKILLCRAFT_CODEX_HOME', 'SKILLCRAFT_HERMES_HOME',
                        'SKILLCRAFT_TEMP', 'SKILLCRAFT_LEARNING_INTERNAL',
                        'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_STATE_HOME'):
                env.pop(key, None)
            yield home
