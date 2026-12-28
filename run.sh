#!/usr/bin/with-contenv bashio

# Get configuration from add-on options
PORT=$(bashio::config 'port')
LOG_LEVEL=$(bashio::config 'log_level')
GIT_VERSIONING_AUTO=$(bashio::config 'git_versioning_auto')
# Missing key comes back as the string "null" (addon upgraded before the
# option is saved). That would ignore a directory literally named null.
if bashio::config.exists 'ignore_dirs'; then
    IGNORE_DIRS=$(bashio::config 'ignore_dirs')
else
    IGNORE_DIRS=""
fi
MAX_BACKUPS=$(bashio::config 'max_backups')
if bashio::config.exists 'allow_sensitive_files'; then
    ALLOW_SENSITIVE_FILES=$(bashio::config 'allow_sensitive_files')
else
    ALLOW_SENSITIVE_FILES=false
fi

ACCESS_CONTROL_MODE=protected
if bashio::config.exists 'access_control_mode'; then
    ACCESS_CONTROL_MODE=$(bashio::config 'access_control_mode')
fi
export ACCESS_CONTROL_MODE

# Get Home Assistant details
HA_TOKEN="${SUPERVISOR_TOKEN}"
HA_URL="http://supervisor/core"

# Export environment variables
export PORT="${PORT}"
export LOG_LEVEL="${LOG_LEVEL}"
export GIT_VERSIONING_AUTO="${GIT_VERSIONING_AUTO}"
export IGNORE_DIRS="${IGNORE_DIRS}"
export MAX_BACKUPS="${MAX_BACKUPS}"
export ALLOW_SENSITIVE_FILES="${ALLOW_SENSITIVE_FILES}"
export HA_TOKEN="${HA_TOKEN}"
export HA_URL="${HA_URL}"
export CONFIG_PATH="/config"

bashio::log.info "Starting HA Vibecode Agent on port ${PORT}..."
bashio::log.info "Log level: ${LOG_LEVEL}"
bashio::log.info "Git versioning auto: ${GIT_VERSIONING_AUTO}"
bashio::log.info "Ignore dirs: ${IGNORE_DIRS}"
bashio::log.info "Allow sensitive files: ${ALLOW_SENSITIVE_FILES}"

# Start FastAPI application
exec python3 -m uvicorn app.main:app --host 0.0.0.0 --port "${PORT}" --log-level "${LOG_LEVEL}"

