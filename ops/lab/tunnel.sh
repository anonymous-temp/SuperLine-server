#!/bin/bash
# Keep local ports forwarded to the lab: 18800 -> lab buildd, 18791 -> lab Super-Line server (for local checks).
while true; do
  ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
      -L 127.0.0.1:18800:127.0.0.1:18800 -L 127.0.0.1:18791:127.0.0.1:8791 evimed-lab
  sleep 5
done
