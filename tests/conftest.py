"""Keep unit tests independent of the installed bot's configuration and files."""
import os

import pytest

from bot.config import Settings


@pytest.fixture(autouse=True)
def isolated_bot_settings(monkeypatch, tmp_path):
    # Settings reads .env from the working directory. Pause state, journals
    # and other relative paths must also stay away from the running bot.
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.lower() in Settings.model_fields:
            monkeypatch.delenv(key)
