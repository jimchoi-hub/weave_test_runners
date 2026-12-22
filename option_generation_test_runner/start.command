#!/bin/bash
cd "$(dirname "$0")" || exit 2
echo "Weave   /   Option generation"
echo "1   Local replay of all stages (no API key)"
echo "2   Live expression tone test (up to 3 API calls)"
echo "3   Live test of all stages (up to 37 API calls)"
echo "4   Replay the original expression tone example (expected failure)"
printf 'Select a run [1] '
read -r choice
case "$choice" in
  1|"") python3 run.py --open ;;
  2) python3 run.py --live --stage expression_tone --ask-key --open ;;
  3) python3 run.py --live --ask-key --open ;;
  4) python3 run.py --baseline --stage expression_tone --open ;;
  *) echo "No run started."; exit 2 ;;
esac
