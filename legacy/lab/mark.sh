#!/bin/sh
# Append a timestamped mark to the session log: sh mark.sh <label...>
echo "$(date +%s.%N) $*" >> /root/superline-legacy/rec/marks.log
