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

## Show controls

Each FPP **player** card has controls:

- Pick a playlist and press **▶ Start**
- **⏮ ⏸ ⏭** for previous, pause/resume and next song
- **⏹** to stop, either right away or after the current song
- A volume slider

FPP remotes have no controls, because they follow the player. **✎ → Restart FPP / Reboot**
is there for when a player gets stuck. WLED cards get an on/off button and a brightness
slider, except while the WLED is receiving show data.

Anyone on your network can open the dashboard, so you can set a **Controls PIN** under ⚙.
Each browser asks for it once.

## WLED scenes

**✨ Scenes** on a WLED card opens a picker like the Govee and smart-light apps have. Tap a tile and the lights change.

- **Holidays:** Classic Christmas, Candy Cane, Retro C9, Winter Wonderland, Snowfall, Halloween, Spooky Flicker, Glowing Eyes, Thanksgiving, Fourth of July, Red/White/Blue, New Year's, Valentine's, St. Patrick's, Easter
- **Accents:** warm and cool white, Candlelight, Soft Breathe, Sunset, Ocean, Northern Lights, Rainbow, Fireplace
- **Events:** Birthday, Party, Game Day (black & gold, red & white), Pink & Blue, Wedding, Pride
- **Seasons:** Autumn, Spring, Summer Night, Winter Frost
- **My scenes:** make your own with 3 colors, any effect your WLED has, a palette, speed and intensity. **Preview** tries a scene on the lights before you save it.
- **On device:** presets you've saved in the WLED app

**Apply to** lets you send a scene to several WLEDs at once. The brightness slider and **Off** affect the selected
devices. Scenes look effects up by name on each device and fall back to similar effects, so they work across WLED
versions.

While a WLED is receiving the light show, tick **Cover the light show** to show a scene anyway. The card then offers
**Give back to show**.

## Display testing

Use **🧪** on a player card, or **Test outputs** on a remote, to run FPP's display test from the dashboard:

- **What to test:** the whole display, a single model (FPP's model list), or a channel range
- **Pattern:** R‑G‑B chase, color cycle, or solid color (red, green, blue, white at 50%, orange, purple or any custom color)
- **Speed:** how long each step lasts
- **Also run on remote FPPs:** sends the test to your remotes too, so props they drive light up

While a test runs, the card shows a **🧪 Testing** banner with a **Stop** button. The test overrides the show
until it's stopped. It uses the same "Test Start" / "Test Stop" commands as FPP's own Display Testing page.

## History

Every check is saved, and each card shows a **24-hour or 7-day** history:

- An online/offline strip (green, amber for partly down, red for down)
- When the show was playing
- A temperature line, or latency for devices without a temperature sensor

History is kept for 30 days in `data/history.db`.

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
| Scheduled show didn't start | 5 minutes after the FPP scheduler's start time, the player still isn't playing |
| Daily show report | Each morning at a time you choose: show times, number of songs, most played, any outages and the hottest device |

**Show schedule:**
- **Show hours** limit offline, back-online and hot alerts to the hours you care about.
  A problem that starts outside those hours is reported when the window opens, if it's still there.
- **Show season** (for example Oct 1 – Jan 10) silences everything the rest of the year.

Quiet hours mute everything between two times. **Preview** shows today's report without sending it. *Send test* checks your setup, and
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
