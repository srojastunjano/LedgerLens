#!/bin/sh
# Collects new filings once a day. A step that fails does not stop the others: what is missing is
# tried again the next day.
while true; do
    for step in discover "download --retry-failed" process index; do
        python -m ledgerlens $step || echo "loader: '$step' had problems" >&2
    done
    sleep 86400
done
