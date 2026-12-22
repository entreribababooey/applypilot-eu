"""Run every script in tests/offline in its own process: no network, no API keys, no user data.

ApplyPilot reads APPLYPILOT_DIR when it is imported, so each script needs a fresh interpreter and
its own data folder. Run one alone with `python tests/offline/<name>.py`.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
SCRIPTS = sorted(p for p in (HERE / "offline").glob("*.py") if not p.name.startswith("_"))
SECRETS = ("GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "LLM_URL", "LLM_MODEL",
           "FRANCE_TRAVAIL_CLIENT_ID", "FRANCE_TRAVAIL_CLIENT_SECRET", "GMAIL_APP_PASSWORD")


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.stem)
def test_offline(script, tmp_path):
    if script.stem == "jobspy_country":
        pytest.importorskip("jobspy")        # installed separately, see the README
    env = {k: v for k, v in os.environ.items() if k not in SECRETS}
    env.update(APPLYPILOT_DIR=str(tmp_path / "data"), HOME=str(tmp_path), PYTHONIOENCODING="utf-8")
    (tmp_path / "data").mkdir()
    p = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=300)
    assert p.returncode == 0, p.stdout[-3000:] + p.stderr[-5000:]
