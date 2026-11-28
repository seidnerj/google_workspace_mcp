"""Test runs never append to a running server's log file."""

import logging
import os

from tests.conftest import _TEST_LOG_DIR


def test_log_dir_points_at_the_throwaway_test_dir():
    assert os.environ["WORKSPACE_MCP_LOG_DIR"] == _TEST_LOG_DIR
    assert ".google_workspace_mcp" not in _TEST_LOG_DIR


def test_imported_server_logs_only_to_the_test_dir():
    import main  # noqa: F401  (configures file logging at import)

    files = [
        h.baseFilename
        for h in logging.getLogger().handlers
        if isinstance(h, logging.FileHandler)
    ]
    debug_logs = [f for f in files if f.endswith("mcp_server_debug.log")]
    assert debug_logs, "importing main should have configured the debug log"
    assert all(f.startswith(_TEST_LOG_DIR) for f in debug_logs), debug_logs
    assert not [f for f in files if ".google_workspace_mcp" in f], files
