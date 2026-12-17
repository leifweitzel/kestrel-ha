#!/usr/bin/with-contenv bashio
export STREAM_URL="$(bashio::config 'stream_url')"
export START_TIME="$(bashio::config 'start_time')"
export DURATION_MIN="$(bashio::config 'duration_minutes')"
export KEEP_HOURS="$(bashio::config 'keep_hours')"
export TZ_NAME="$(bashio::config 'timezone')"
export DELAY_SECONDS="$(bashio::config 'delay_seconds')"
export PART1_TO="$(bashio::config 'part1_to')"
export PART2_TO="$(bashio::config 'part2_to')"
if bashio::config.has_value 'part3_from'; then
  export PART3_FROM="$(bashio::config 'part3_from')"
fi
for pair in "CUTS:cuts" "WEEKEND_START_TIME:weekend_start_time" "WEEKEND_DURATION_MIN:weekend_duration_minutes" "WEEKEND_PART1_TO:weekend_part1_to" "WEEKEND_PART2_TO:weekend_part2_to" "WEEKEND_PART3_FROM:weekend_part3_from" "WEEKEND_CUTS:weekend_cuts"; do
  var="${pair%%:*}"; key="${pair##*:}"
  if bashio::config.has_value "${key}"; then
    export "${var}=$(bashio::config "${key}")"
  fi
done
export PART2_SWITCH="$(bashio::config 'part2_switch')"
export MORNING_FEED="$(bashio::config 'morning_feed')"
export MORNING_FILTER="$(bashio::config 'morning_filter')"
export MORNING_TODO="$(bashio::config 'morning_todo')"
export MORNING_TTS_ENGINE="$(bashio::config 'morning_tts_engine')"
export MORNING_PUBLIC_DIR="$(bashio::config 'morning_public_dir')"
export MORNING_FROM="$(bashio::config 'morning_from')"
export MORNING_OUT="/media/kestrel/morgen.mp3"
export REC_DIR="/media/kestrel"
if [ -z "${STREAM_URL}" ]; then
  bashio::log.warning "stream_url is empty - set it in the configuration."
  sleep infinity
fi
exec python3 -u /recorder.py
