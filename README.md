# CNR Care Notification Reminder

## Running locally

Install the packages in `requirements.txt` and `requirements-ocr.txt`, then run:

```powershell
python -m pip install -r requirements.txt -r requirements-ocr.txt
python app.py
```

## Persistent accounts on a hosted deployment

PINs are stored as one-way password hashes. For a hosted deployment, set
`DATABASE_URL` to the PostgreSQL connection URL from Neon; the app creates and
migrates its tables automatically without deleting existing data. Keep the URL
private and set `MEDIALERT_SECRET_KEY` to a stable, private value. When
`DATABASE_URL` is not set, the app continues to use SQLite at
`MEDIALERT_DATABASE` or `instance/medialert.sqlite3` by default.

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
