"""Offline, isolated test run, whatever the local .env says.

- No model, MCP server or ClickHouse is ever reached: the Gemini key is a dummy, MCP and ClickHouse are off.
- Every test session gets its own SQLite file, so a test can never touch a developer's live database.
- Tests marked `pack` need Arbio's data pack in data/ (git-ignored, not redistributable). Without it they are
  skipped with that reason; everything else runs on the built-in sample bookings or on the synthetic pack in
  tests/fixtures/pack.
"""

import os
import tempfile
from pathlib import Path

# Before any app module is imported (app.config reads the environment at import; load_dotenv never overrides).
os.environ["GEMINI_API_KEY"] = "test-dummy-key"
os.environ["TAVILY_MCP"] = "0"
os.environ["TAVILY_API_KEY"] = ""
os.environ["CLICKHOUSE_HOST"] = ""
os.environ["ARBIO_DB_PATH"] = str(Path(tempfile.mkdtemp(prefix="arbio-tests-")) / "tests.db")

import pytest  # noqa: E402

from app import arbio_data  # noqa: E402

PACK_MISSING = "needs Arbio's data pack in data/ (git-ignored, not redistributable; see README 'Data pack')"


def pytest_collection_modifyitems(config, items):
    if arbio_data.available():
        return
    skip = pytest.mark.skip(reason=PACK_MISSING)
    for item in items:
        if "pack" in item.keywords:
            item.add_marker(skip)
