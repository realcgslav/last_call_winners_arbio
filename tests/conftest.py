"""Offline test run: no MCP server connections and no ClickHouse, whatever the local .env says."""

import os

os.environ["TAVILY_MCP"] = "0"
os.environ["CLICKHOUSE_HOST"] = ""
