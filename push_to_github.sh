#!/bin/bash
# Copies the live dashboards from ~/Documents/LiverpoolAnalysis into this repo,
# commits and pushes to GitHub -- GitHub Pages + the simonbrundish.com/data
# Squarespace embeds pick up the new data automatically.
#   ./push_to_github.sh              # all of them
#   ./push_to_github.sh hqc pd       # only these (update_all.sh passes those that passed its checks)
# Names: fi pd hqc up city bg
set -e
cd "$(dirname "$0")"
LA="$HOME/Documents/LiverpoolAnalysis"
export GIT_TERMINAL_PROMPT=0

git pull -q --ff-only origin main
[ $# -gt 0 ] && WANT=" $* " || WANT=" fi pd hqc up city bg "

ADD=()
# Fatigue Index and Performance Desk: the pages are edited here and only their data
# comes from the Mac, so fill the page just pulled -- one built earlier in the run
# could undo a newer edit
PY=/Library/Frameworks/Python.framework/Versions/3.13/bin/python3
if [[ "$WANT" == *" fi "* ]]; then
  if "$PY" "$LA/fatigue/slim_publish.py" >/dev/null; then
    cp "$LA/fatigue/slim/fatigue-index.html" fatigue-index.html
    rm -rf fatigue-data && cp -R "$LA/fatigue/slim/fatigue-data" fatigue-data
    ADD+=(fatigue-index.html fatigue-data)
  else
    echo "WARN: Fatigue Index publish step failed, leaving the live page as it is"
  fi
fi
if [[ "$WANT" == *" pd "* ]]; then
  if "$PY" -W ignore "$LA/fotmob_physical/build_perf_desk.py" >/dev/null; then
    cp "$LA/perf_desk.html" physical-performance-desk.html; ADD+=(physical-performance-desk.html)
  else
    echo "WARN: Performance Desk build failed, leaving the live page as it is"
  fi
fi
if [[ "$WANT" == *" hqc "* ]]; then cp "$LA/dashboard.html" high-quality-chances.html; ADD+=(high-quality-chances.html); fi
# Under Pressure's page is edited here; only its data comes from up_pod
if [[ "$WANT" == *" up "* ]]; then cp "$LA/up_pod/data.json" under-pressure-data.json; ADD+=(under-pressure-data.json); fi
# Big Goals: the page is edited here; only its data comes from big_goals
if [[ "$WANT" == *" bg "* ]]; then cp "$LA/big_goals/big-goals-data.json" big-goals-data.json; ADD+=(big-goals-data.json); fi
if [[ "$WANT" == *" city "* ]]; then cp "$LA/city_counterfactual/city-counterfactual.html" city-counterfactual.html; ADD+=(city-counterfactual.html); fi

if [ ${#ADD[@]} -eq 0 ]; then echo "Nothing to push."; exit 0; fi
git add -A "${ADD[@]}"
if git diff --cached --quiet; then
  echo "No changes to push -- dashboards already up to date on GitHub."
  exit 0
fi

git commit -q -m "Update dashboards ($(date +%Y-%m-%d))"
git push -q origin main
echo "Pushed $(git rev-parse --short HEAD) -- GitHub Pages and the Squarespace embeds will reflect this shortly."
