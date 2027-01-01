#!/bin/sh
# Collects new filings once a day, or again after 30 minutes when the SEC or the database could
# not be reached. A step that fails does not stop the others.
until python -c "from ledgerlens.db import connect; connect().close()" 2>/dev/null; do
    echo "loader: waiting for the database" >&2
    sleep 5 # after a reboot the containers start in any order
done
while true; do
    pause=86400
    python -m ledgerlens discover || pause=1800
    python -m ledgerlens download --retry-failed || pause=1800
    python -m ledgerlens process
    python -m ledgerlens index
    echo "loader: next run in $((pause / 60)) minutes"
    sleep $pause
done
