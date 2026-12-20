# Hole Lotta Profit

Signal-only dashboard for Polymarket US "Bitcoin Up or Down" markets (5-minute and 15-minute), plus 15-minute gold.
It **never places orders**: it says what to buy, when to enter and when to exit, and logs every window.

## Updates
The running bot checks this repo every 15 seconds (free "has it changed?" requests, so GitHub's hourly limit is not
used up). When `version.txt` names a newer version, it downloads `btc5_signal.py`, checks that the file is complete
and valid Python, and the dashboard's Update button changes to "Update to vNN". Clicking it installs right away
(keeping the old file as `btc5_signal_previous.py`) and restarts in about 2 seconds.

To publish an update: change `btc5_signal.py` (its `VERSION = "vNN"` line), then set `version.txt` to the same
`vNN`. Update both in the same commit.

## Files
- `btc5_signal.py` - the bot and its web dashboard (Python standard library only)
- `version.txt` - the version the running bots should be on
- `hlp_app.py`, `Build app.py`, `hlp_bot.ico` - the Windows desktop app (pywebview) and its build script

## HLP Orders panel

Click **Orders** in the top bar to show your HLP Orders app (port 8790) down the right side of the dashboard, so you can watch trades on your computer without your phone. HLP Orders must be running (`Start HLP Orders`). Enter your PIN in the panel the first time. Hole Lotta Profit itself still never places orders.
