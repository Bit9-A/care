#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

bash "${SCRIPT_DIR}/wait_for_db.sh"
bash "${SCRIPT_DIR}/wait_for_redis.sh"

RAW_TARGET_HOUR="${INDICATORS_CRON_HOUR:-2}"
RAW_SLEEP_SECONDS="${INDICATORS_CRON_SLEEP_SECONDS:-300}"
RUN_ON_STARTUP="${INDICATORS_RUN_ON_STARTUP:-false}"
INDICATORS_TZ="${INDICATORS_TIMEZONE:-America/Caracas}"

if [[ ! "${RAW_TARGET_HOUR}" =~ ^[0-9]{1,2}$ ]]; then
  echo "[indicators-cron] Invalid INDICATORS_CRON_HOUR='${RAW_TARGET_HOUR}'; expected 0..23." >&2
  exit 1
fi
TARGET_HOUR="$((10#${RAW_TARGET_HOUR}))"
if (( TARGET_HOUR < 0 || TARGET_HOUR > 23 )); then
  echo "[indicators-cron] Invalid INDICATORS_CRON_HOUR='${RAW_TARGET_HOUR}'; expected 0..23." >&2
  exit 1
fi

if [[ ! "${RAW_SLEEP_SECONDS}" =~ ^[0-9]+$ ]]; then
  echo "[indicators-cron] Invalid INDICATORS_CRON_SLEEP_SECONDS='${RAW_SLEEP_SECONDS}'; expected 1..1800." >&2
  exit 1
fi
SLEEP_SECONDS="$((10#${RAW_SLEEP_SECONDS}))"
if (( SLEEP_SECONDS < 1 || SLEEP_SECONDS > 1800 )); then
  echo "[indicators-cron] Invalid INDICATORS_CRON_SLEEP_SECONDS='${RAW_SLEEP_SECONDS}'; expected 1..1800." >&2
  exit 1
fi

STOP_REQUESTED=0
handle_signal() {
  echo "[indicators-cron] Received shutdown signal; exiting cleanly."
  STOP_REQUESTED=1
}
trap handle_signal SIGTERM SIGINT

HISTORICAL_CLOSE_KEYS="occupancy_daily,los_median,encounters_day,encounters_top_dx,token_noshow_rate"
LAST_RUN_DATE=""

previous_day() {
  local iso_date="$1"
  python3 -c "from datetime import date, timedelta; print((date.fromisoformat('${iso_date}') - timedelta(days=1)).isoformat())"
}

run_indicators() {
  local run_date="$1"
  local prev_date
  prev_date="$(previous_day "${run_date}")"

  echo "[indicators-cron] Closing historical daily metrics for ${prev_date}..."
  if ! python manage.py compute_indicators --date "${prev_date}" --keys "${HISTORICAL_CLOSE_KEYS}"; then
    echo "[indicators-cron] Historical close failed for ${prev_date}; will retry on next poll." >&2
    return 1
  fi

  echo "[indicators-cron] Running full compute_indicators for ${run_date}..."
  if python manage.py compute_indicators --date "${run_date}"; then
    LAST_RUN_DATE="${run_date}"
    echo "[indicators-cron] Completed nightly pass (closed ${prev_date}, refreshed ${run_date})."
    return 0
  else
    echo "[indicators-cron] compute_indicators failed for ${run_date}; will retry on next poll." >&2
    return 1
  fi
}

if [[ "${RUN_ON_STARTUP}" == "true" ]]; then
  startup_date="$(TZ="${INDICATORS_TZ}" date '+%Y-%m-%d')"
  run_indicators "${startup_date}" || echo "[indicators-cron] Startup run failed; continuing scheduler loop." >&2
fi

echo "[indicators-cron] Scheduler loop started (tz=${INDICATORS_TZ}, target_hour=${TARGET_HOUR}, poll=${SLEEP_SECONDS}s)."
while (( STOP_REQUESTED == 0 )); do
  read -r current_date current_hour_raw <<< "$(TZ="${INDICATORS_TZ}" date '+%Y-%m-%d %H')"
  current_hour="$((10#${current_hour_raw}))"
  if (( current_hour == TARGET_HOUR )) && [[ "${LAST_RUN_DATE}" != "${current_date}" ]]; then
    run_indicators "${current_date}" || true
  fi
  sleep "${SLEEP_SECONDS}" &
  wait $! || true
done
