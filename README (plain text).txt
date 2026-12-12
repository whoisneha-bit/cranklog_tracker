CRANKLOG
A small app for cycling expenses and expeditions, with photos and Excel export.

STARTING IT
1. Keep this whole CrankLog folder somewhere permanent (for example, Documents).
2. The very first time only: right-click "CrankLog.command", choose Open, then
   click Open again in the warning box. (macOS asks this once for any downloaded file.)
3. A Terminal window appears and sets things up (under a minute).
   Your browser then opens CrankLog by itself.
4. Next time: just double-click "CrankLog.command".

STOPPING IT
Click "Quit CrankLog" at the bottom-left of the app. Closing the Terminal window works too.

WHERE YOUR THINGS ARE
Everything is inside the "data" folder (created on first start):
  data/cranklog.db   all expenses, expeditions, bikes
  data/photos/       your photos, in folders named by date and title
  data/exports/      a copy of every Excel file you export
To back up: copy the "data" folder somewhere safe (an external drive or iCloud Drive).
To move to a new Mac: copy the whole CrankLog folder, including "data".

EXCEL EXPORT
Click "Export to Excel" in the app. You get one file with a Summary sheet (totals by
category, bike and month), an Expenses sheet and an Expeditions sheet. Each row with
photos has an "Open folder" link that opens that photo folder in Finder.

IF SOMETHING GOES WRONG
- "Can't be opened because Apple cannot check it": right-click the file, choose Open.
- Nothing happens on double-click: open Terminal, type  bash  then a space, drag
  CrankLog.command into the window, press Enter.
- The page won't load: make sure the Terminal window is still open, then go to
  http://127.0.0.1:5757

ON WINDOWS
Double-click "CrankLog.bat" instead. Python 3 must be installed first (python.org,
tick "Add python.exe to PATH" in the installer). If Windows SmartScreen warns, click
More info, then Run anyway. Note: iPhone HEIC photos are not auto-converted on Windows,
so choose JPEG photos there.

UPDATING TO A NEWER VERSION (keeps all your data)
Unzip the new CrankLog.zip over your existing CrankLog folder and choose "Replace" when asked.
Your "data" folder is not in the zip, so nothing you entered is touched. Then start it as usual.

IMPORTING FROM STRAVA
On Strava's website: Settings, My Account, Download or Delete Your Account, Request Your Archive.
When the email arrives, download the .zip. In CrankLog open Expeditions, click "Import from Strava",
choose the zip, review what it found, then click "Import ticked items". It brings in the real
date, distance, climbing, time, your ride notes and photos. Importing twice is safe.

BACKUP AND HANDOVER
"Bikes & settings" has two buttons near the bottom:
  Back up my data            a zip of your data on the Desktop. Do this now and then.
  Prepare package for a Mac  the app plus all your data in one zip, ready to set up on another Mac
                             (see "START HERE (Mac).txt" inside).
