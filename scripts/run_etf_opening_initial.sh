#!/usr/bin/env bash
set -euo pipefail
exec /usr/local/bin/node /root/projects/etf-rotation-blog/scripts/etf_index_opening_predictions_cron.mjs initial
