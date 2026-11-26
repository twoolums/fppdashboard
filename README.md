# Show Monitor

A self-hosted dashboard for a Christmas / Halloween light show. It watches your
**FPP** players, **Falcon** controllers and **WLED** devices, and can send
**push notifications** when the show starts or stops, or when something goes offline.

## What it shows

| Device | Details |
|---|---|
| **FPP** | Player / Remote, playing or idle, song with progress bar, playlist, next scheduled show, FPP version, hardware (Pi / BeagleBone), CPU %, memory %, CPU temperature, uptime, FPP warnings |
| **Falcon** (F16V2 / F16V3 / F48) | Firmware, board and processor temperatures, power-bank voltages |
| **WLED** | On/off, brightness, *Live* when receiving E1.31/DDP (and from where), LEDs, FPS, estimated power, Wi-Fi signal |
| **Other** | Online/offline by ping |

Every device gets latency and packet loss. The page has a configurable show name,
banner photo and logo, and you can drag the cards into any order.

## Push notifications

Click 🔔 on the dashboard. Supported services:

- **ntfy** (free, recommended). Install the ntfy app on your phone and subscribe to a topic name
  that's hard to guess, for example `shawnee-lights-7f3k9`. Enter the same topic in the dashboard.
  The default server is the public `https://ntfy.sh`; you can point it at your own ntfy server instead.
- **Pushover**: your user key plus an application token.
- **Discord**: a channel webhook URL.

Events you can turn on or off:

| Event | When it fires |
|---|---|
| Show started | A player-mode FPP starts playing (remotes are ignored, so you get one alert) |
| Show stopped | That player has been idle for 2 checks in a row, so song changes don't trigger it |
| Device offline | A device fails a set number of checks in a row (adjustable) |
| Device back online | It recovers, with how long it was down |
| Running hot | A temperature goes above your "hot" setting. It won't repeat until the device cools below "warm". |

Quiet hours mute everything between two times. *Send test* checks your setup, and
*Recent* shows the last 30 notifications along with whether each one was sent.

## Deploying from GitHub

Every push to `main` triggers GitHub Actions to build the Docker image and publish it to
`ghcr.io/<your-username>/show-monitor`. It builds for both amd64 and arm64.

**First time on the Docker server:**

```bash
mkdir show-monitor && cd show-monitor
curl -O https://raw.githubusercontent.com/<you>/show-monitor/main/docker-compose.yml
# edit docker-compose.yml: put your GitHub username (lowercase) in the image line
docker compose up -d
```

New GitHub packages start out **private**. Either make the package public (GitHub →
your profile → Packages → show-monitor → Package settings → Change visibility), or log in
on the server once:

```bash
echo <a GitHub token with read:packages> | docker login ghcr.io -u <you> --password-stdin
```

**Updating after a change:**

```bash
docker compose pull && docker compose up -d
```

If you want updates to happen on their own, run
[Watchtower](https://containrrr.dev/watchtower/) on the server.

**Moving from the old `fpp-dashboard` folder:** copy its `data` folder into the new
`show-monitor` folder before the first `up`, and your devices and settings carry over.
Then stop the old container with `docker compose down` in the old folder.

## Settings

Most settings are on the page:

- **⚙**: show name, check interval, temperature unit and thresholds, banner photo and logo
- **🔔**: notifications

The environment variables in `docker-compose.yml` only apply on the very first start.
Everything is stored in `./data`.

> There is no login. Keep this on your home network, or put it behind a VPN or reverse proxy
> with authentication if you want to reach it from outside.

## Troubleshooting

Click ✎ on a card, then **raw data**, to see exactly what a device returned.
