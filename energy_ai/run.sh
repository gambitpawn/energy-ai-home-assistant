#!/usr/bin/env sh
set -eu

echo "energy-ai startup: run.sh entered"
export PYTHONUNBUFFERED=1
export PYTHONFAULTHANDLER=1

OPENAI_API_KEY="$(python3 -c 'import json; print(json.load(open("/data/options.json")).get("openai_api_key",""))')"
OPENAI_MODEL="$(python3 -c 'import json; print(json.load(open("/data/options.json")).get("openai_model","gpt-5.6-luna"))')"
HA_ACCESS_TOKEN="$(python3 -c 'import json; print(json.load(open("/data/options.json")).get("ha_access_token",""))')"
HA_BASE_URL="$(python3 -c 'import json; print(json.load(open("/data/options.json")).get("ha_base_url","http://homeassistant:8123/api"))')"

export OPENAI_API_KEY
export OPENAI_MODEL
export HA_ACCESS_TOKEN
export HA_BASE_URL
OFFLINE_MAINTENANCE_ENABLED="$(python3 -c 'import json; print("true" if json.load(open("/data/options.json")).get("offline_maintenance_enabled") is True else "false")')"
export OFFLINE_MAINTENANCE_ENABLED
echo "energy-ai startup: configuration loaded; offline maintenance=$OFFLINE_MAINTENANCE_ENABLED"
export ENERGY_AI_DB=/data/energy_ai.db

# Raspberry Pi 5 has four logical CPU cores. Keep native numerical libraries and
# loky/joblib workers to at most two so evaluation/model maintenance can use
# parallel native code without consuming all CPU capacity needed by Home
# Assistant, the planner, actuator and watchdog. These are upper bounds only;
# they do not pin work to specific cores or force algorithms to parallelize.
export LOKY_MAX_CPU_COUNT=2
export OMP_NUM_THREADS=2
export OPENBLAS_NUM_THREADS=2
export MKL_NUM_THREADS=2

echo "energy-ai startup: cold database recovery check"
/opt/energy-ai/venv/bin/python -m app.cold_start_maintenance
echo "energy-ai startup: launching uvicorn on port 8099"

exec /opt/energy-ai/venv/bin/uvicorn app.runtime_operator:app \
  --app-dir /opt/energy-ai \
  --host 0.0.0.0 \
  --port 8099 \
  --proxy-headers
