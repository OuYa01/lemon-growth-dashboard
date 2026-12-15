# Review the research dashboard locally

From the dashboard checkout on feature/research-dashboard-ui, start the local
demo. The bundled demonstration CSV is used by default. Use a fresh shell with
no deployment-specific LEMON_ environment overrides.

~~~powershell
$env:LEMON_MODE = 'demo'
python -B server.py
~~~

Open http://127.0.0.1:5000. The overview shows the latest measurement date and
the last successful browser refresh. The dashboard checks for new data every
minute while visible and keeps custom dates, selected fruits and chart zoom.

Use the date controls to review a period. The growth chart shows the reported
daily median and middle 50% of measured diameters, or the daily fruit count.
Dates without measurements remain gaps. Touch, hover or use the arrow keys on
a focused plot to inspect actual observations. Expand opens the same chart
state in a dialog. PNG exports the chart and its date range. CSV exports all
fruit-day records for the selected range, independent of the table page.

## Run review checks

The browser regression uses Node 22+ and installed Microsoft Edge on Windows.
For another Chromium browser, set DASHBOARD_BROWSER to its executable path.
DASHBOARD_PYTHON can override the Python command. The test starts a local
Flask demo, runs in a fresh browser profile and uses clearly labeled synthetic
fixtures to exercise empty, single-day and large datasets. It does not read
production data.

~~~powershell
python -B -m unittest discover -q
node tests/ui-browser.cjs
~~~

The test saves PNG screenshots under runtime/ui-screenshots. Set
DASHBOARD_SCREENSHOTS to use another output directory. Generated screenshots
are outside Git.
