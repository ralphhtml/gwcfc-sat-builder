# gwcfc-sat-builder

Draws the satellite pictures for the Guta Forecasting Center radar site (https://radar.gwcfc.net/) on GitHub's
machines and uploads them to the site's parsing server: GOES-East and GOES-West (CONUS, the mesoscale boxes and the
full disks), Himawari (full disk, Japan and Target), the global mosaic and Meteosat.

## How it works

- `.github/workflows/sat.yml` runs one job a group of sectors. Each job goes round its sectors for a few hours, and
  the next run is started when they end.
- `sat.py` draws any scan that has come out, uploads the new pictures in signed parts, and checks in with the server.
  The server keeps the lists of frames and the archive; only pictures are sent.
- `pipeline.bin` is the parsing server's own drawing code, encrypted (AES-256). It is not readable from this
  repository: a job unlocks it with a key derived from a repository secret.

## Security

- Two repository secrets are needed: `GWCFC_BASE` (the server's address) and `GWCFC_UPLOAD_KEY` (a private signing
  key). Neither is ever printed or written to a log, and neither belongs in this repository.
- Every upload is signed. The server holds only the matching public key and refuses anything that is not signed
  and recent. Nobody without the private key can upload.
- The workflow never runs on pull requests, so code from a fork never sees the secrets.

## Start it by hand

Actions > Satellite pictures > Run workflow.

## Widget screenshots (no parsing server)

`.github/workflows/widgets.yml` runs `widgets.mjs`: the home-screen widget pictures for radar.gwcfc.net. One job
goes round for about five and a half hours, three pictures at a time, and asks for the next run as it ends. A newer
run always replaces the one going, so new code takes over at once. A schedule every six hours restarts the round if
the chain ever breaks, and every run switches that schedule back on (GitHub turns a public repository's schedules
off after 60 days without a commit). Is it working? https://radar.gwcfc.net/widget.php?status=1 shows when it last
read the list and uploaded a picture.

- The site's `widget.php` keeps the list of widgets people's phones ask for. The job asks for it, opens the public
  site in Chrome for each widget that is due (every 10 minutes, a sounding every 25), takes the screenshot at the
  widget's size and uploads it as WebP.
- It uses the same `GWCFC_UPLOAD_KEY` secret. Asking for the list and every upload are signed; the site refuses
  anything else, so nobody can read the list (it holds people's rounded widget places) or upload a picture.
- `widgets.mjs` holds no secret and none of the app's code: it only drives a browser to the public site.
- Try it without uploading: `npm ci && GWCFC_UPLOAD_KEY=... node widgets.mjs --once --dry` (pictures go to `out/`).
