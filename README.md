# CNR Care Notification Reminder

## Running locally

Install the packages in `requirements.txt` and `requirements-ocr.txt`, then run:

```powershell
python -m pip install -r requirements.txt -r requirements-ocr.txt
python app.py
```

## Persistent accounts on a hosted deployment

PINs are stored as one-way password hashes in SQLite. To preserve accounts and
medicine records across service restarts or redeployments, configure
`MEDIALERT_DATABASE` to a SQLite file on the host's persistent disk and set
`MEDIALERT_SECRET_KEY` to a stable, private value. For example, on a host with a
persistent disk mounted at `/var/data`, use `/var/data/medialert.sqlite3` as
`MEDIALERT_DATABASE`. Do not use a temporary deployment directory for the
database, and do not rotate the session key between restarts.

## Mobile notifications

System notifications can be shown while the app is open where the mobile browser
supports them. Background web push depends on the device, browser, operating
system version, internet access, and configured VAPID keys; it cannot be
guaranteed in every mobile browser. On iPhone or iPad, add CNR to the Home
Screen and open it from its icon to enable background push (iOS/iPadOS 16.4+).
In-app reminders remain available while the page is open.

## Cloud OCR on Render

If EasyOCR is unavailable on the Render free tier, set `OCR_API_KEY` in
**Render > Environment**. The app uses OCR.space only when EasyOCR cannot be
imported; local EasyOCR remains the preferred path when installed. If neither
option is available, the scanner reports the issue and medicines can still be
entered manually.
