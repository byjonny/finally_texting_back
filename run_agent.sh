#!/bin/bash
cd "$(dirname "$0")"
uv --directory whatsapp-mcp-server run python ../agent.py "$@"
