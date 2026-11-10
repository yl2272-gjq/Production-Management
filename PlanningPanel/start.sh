#!/bin/bash
set -e
cd "$(dirname "$0")"
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
source venv/bin/activate
exec python -s -B launch.py "$@"
