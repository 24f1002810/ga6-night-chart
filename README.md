# GA6 night chart agent

Scheduled GitHub Actions agent for the TDS GA6 question "The chart without a CSV".

- .github/workflows/watch.yml runs every 5 minutes; each run polls the GA6 status endpoint every 30 seconds for about 9 minutes, so runs overlap and the question window is covered without any laptop being on.
- watch.py opens the chart in headless Chromium when it is open, reads the exact revenue values (chart-library data, SVG/DOM data, hover tooltips, JSON responses; Claude as a fallback reader), and writes report.json.
- It commits report.json, README.md and extract.txt together, then submits the commit permalink to the grader.
- extract.txt holds the reproducible method and the full script.

Credentials are Actions secrets only. No sign-in links, tokens or student emails are stored in this repository.
