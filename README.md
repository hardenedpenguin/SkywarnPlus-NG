# SkywarnPlus-NG

[![Latest release](https://img.shields.io/github/v/release/hardenedpenguin/SkywarnPlus-NG?style=flat-square&label=release)](https://github.com/hardenedpenguin/SkywarnPlus-NG/releases/latest)
[![CI](https://img.shields.io/github/actions/workflow/status/hardenedpenguin/SkywarnPlus-NG/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/hardenedpenguin/SkywarnPlus-NG/actions/workflows/ci.yml)
[![License: GPL v3](https://img.shields.io/github/license/hardenedpenguin/SkywarnPlus-NG?style=flat-square)](LICENSE)
![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue?style=flat-square&logo=python&logoColor=white)
![Debian](https://img.shields.io/badge/Debian-12%20Bookworm%20%7C%2013%20Trixie-A81D33?style=flat-square&logo=debian&logoColor=white)
![Architecture](https://img.shields.io/badge/arch-amd64%20%7C%20arm64-blue?style=flat-square)
[![Downloads](https://img.shields.io/github/downloads/hardenedpenguin/SkywarnPlus-NG/total?style=flat-square)](https://github.com/hardenedpenguin/SkywarnPlus-NG/releases)
[![Code style: Ruff](https://img.shields.io/badge/code%20style-ruff-000000?style=flat-square&logo=ruff&logoColor=white)](https://github.com/astral-sh/ruff)

Weather alerts for Asterisk / app_rpt nodes — voice announcements, DTMF SkyDescribe, and a web dashboard. Run it on a single node, or as **one central server that drives any number of remote ASL3 nodes** (new in 2.0).

<p align="center">
  <a href="SkywarnPlus-ng.png"><img src="SkywarnPlus-ng.png" alt="SkywarnPlus-NG Dashboard" width="300"></a>
  <a href="SkywarnPlus-ng-1.png"><img src="SkywarnPlus-ng-1.png" alt="SkywarnPlus-NG Dashboard" width="300"></a>
  <a href="SkywarnPlus-ng-remote-nodes.png"><img src="SkywarnPlus-ng-remote-nodes.png" alt="SkywarnPlus-NG Dashboard showing remote ASL3 nodes" width="300"></a>
</p>

Modern rewrite of [SkywarnPlus](https://github.com/Mason10198/SkywarnPlus) by Mason Nelson (N5LSN/WRKF394). Release notes: [GitHub Releases](https://github.com/hardenedpenguin/SkywarnPlus-NG/releases).

**Current release:** [v2.0.2](https://github.com/hardenedpenguin/SkywarnPlus-NG/releases/tag/v2.0.2)

> **New in 2.0 — central + remote nodes:** one `skywarnplus-ng` can now announce alerts on **remote AllStarLink 3 hosts** over SSH. Remote hosts only need the small **`skywarnplus-ng-remote`** package (no Piper, ffmpeg, or virtualenv). **Nothing changes for existing single-node installs** — without a `hosts:` section, SkywarnPlus-NG runs exactly as before. See [Central server with remote nodes](#central-server-with-remote-nodes-new-in-20).

> **Install and upgrades:** SkywarnPlus-NG installs as a **Debian `.deb` package**. Use the [hardenedpenguin APT repository](https://hardenedpenguin.github.io/hardenedpenguin-apt/) (`apt install skywarnplus-ng`) or install a `.deb` from [Releases](https://github.com/hardenedpenguin/SkywarnPlus-NG/releases). See **[docs/debian.md](docs/debian.md)**. Sites still running the old release-tarball installer should [migrate to apt](docs/debian.md#migrating-from-a-tarball-install-to-apt).

## Install

**Prerequisites:** 64-bit Linux (**amd64** or **arm64**), **asl3-asterisk** with user **`asterisk`**, **asl3-tts**, outbound Internet for NWS.

### APT repository (recommended)

One-time setup adds the signing key and `sources.list` entry ([hardenedpenguin-apt](https://github.com/hardenedpenguin/hardenedpenguin-apt)). Supports **amd64** and **arm64**.

```bash
cd /tmp
curl -fsSLO https://hardenedpenguin.github.io/hardenedpenguin-apt/pool/main/h/hardenedpenguin-archive-keyring/hardenedpenguin-archive-keyring_1.2_all.deb
sudo apt install ./hardenedpenguin-archive-keyring_1.2_all.deb
sudo apt update
sudo apt install skywarnplus-ng
sudo systemctl enable --now skywarnplus-ng
```

**Or** download a `.deb` from [GitHub Releases](https://github.com/hardenedpenguin/SkywarnPlus-NG/releases) and install locally — see **[docs/debian.md](docs/debian.md)** for details. Use the **`.deb12`** build on Debian 12 Bookworm and **`.deb13`** on Debian 13 Trixie.

```bash
# Bookworm (Debian 12) — e.g. Raspberry Pi on ASL3 Bookworm:
sudo apt install ./skywarnplus-ng_*.deb12_amd64.deb

# Trixie (Debian 13):
sudo apt install ./skywarnplus-ng_*.deb13_amd64.deb
```

Replace `amd64` with `arm64` on ARM nodes. Apache proxy is configured automatically on Apache nodes when present.

**Dashboard:** `http://<host>/skywarnplus-ng/` (default login **`admin`** / **`skywarn123`** — change under **Configuration** immediately).

**Config file:** `/etc/skywarnplus-ng/config.yaml` (UI saves here; restart after manual edits).

## Central server with remote nodes (new in 2.0)

Choose one layout per node:

| Layout | Install | When to use |
|--------|---------|-------------|
| **Single node** (default) | `skywarnplus-ng` on the ASL3 node | One node, or you want each node fully self-contained |
| **Central + remotes** | `skywarnplus-ng` on **one** server, `skywarnplus-ng-remote` on **each remote ASL3 node** | Several nodes (fixed or mobile) that should share one NWS poll, one dashboard, and one config |

In the central layout the **central server** polls NWS, renders the voice audio once, tracks quiet hours/retries, and serves the dashboard. It sends audio, tail messages, courtesy tones, and ID swaps to each remote host over **SSH** (restricted key, no shell access). Each node can use its own static position or live **gpsd**, so a mobile node follows its own forecast zone.

```bash
# On each remote ASL3 node (Debian 12 or 13, amd64 or arm64).
# The node needs the same APT repository as the central server.
sudo apt update
sudo apt install skywarnplus-ng-remote

# On the central server: show the key to authorize, then run the printed command on each remote
sudo -u asterisk /var/lib/skywarnplus-ng/venv/bin/skycontrol hosts pubkey
#   -> paste that printed command on the remote (not a placeholder key)
```

Then add the remote under **Configuration → Remote ASL3 Hosts** (or `hosts:` in `config.yaml`), assign the node to it, and verify:

```yaml
hosts:
  uno:
    address: "10.44.0.2"
    user: "skywarn"
asterisk:
  nodes:
    - number: 546050            # node on the central server (no host)
      counties: ["TXC039"]
    - number: 546054            # node on the remote host "uno"
      host: uno
      counties: ["TXC039"]
```

```bash
sudo -u asterisk /var/lib/skywarnplus-ng/venv/bin/skycontrol hosts test
```

Notes:

- The central package still depends on `asl3-asterisk` (it is not required to be running a node when every node has a `host:`).
- If you already run SkywarnPlus-NG on a node that you now want to control centrally, remove it there (`sudo apt purge skywarnplus-ng`), install `skywarnplus-ng-remote` instead, and take over that node's counties/GPS settings on the central server. The remote package writes its own `skydescribe.conf`, so DTMF 841–849 keeps working on that node (the central server answers, see [docs/remote-nodes.md](docs/remote-nodes.md#remote-skydescribe-dtmf-841849)); if the host has a single node, keep the existing `functions-skydescribe` include in that node's `rpt.conf`. If the host has several nodes, change each node's functions stanza to inherit its own `functions-skydescribe-<node>` template instead (the plain name is only defined for a single node) and reload app_rpt.
- A Tailscale address can be the remote host address. Tailscale SSH must be off on the remote, because it ignores the restricted `skywarn` key. See **[docs/remote-nodes.md](docs/remote-nodes.md#tailscale)**.
- Full guide (SSH setup, per-host GPS, remote tail/CT/ID, troubleshooting): **[docs/remote-nodes.md](docs/remote-nodes.md)**.

## After install

1. Set a new dashboard password.
2. Add your [NWS county codes](CountyCodes.md) under **Configuration → Counties** — default monitoring uses whole counties (`TXC###`). Lake and coastal nodes can also add [marine zones](#marine-zones-lakes-and-coastal-waters) (`LEZ###`, `ANZ###`, etc.).
3. Set **Asterisk node number(s)** and per-node counties if you run multiple nodes. For **forecast-zone** monitoring instead of entire counties, see [Position-based NWS alerts](#position-based-nws-alerts-forecast-zones) below.
4. Pick **asl-tts** (local ASL3 Piper, default) or **gTTS** under **Audio / TTS**.
5. Save — the service reloads config from the UI.

Optional **geo hazards** (position-based voice alerts, separate from NWS county codes) are under **Configuration** — see [Geo hazards](#geo-hazards-dashboard) below. All geo-hazard types default to **off** until you enable them.

The dashboard shows the **running version** so you can confirm what's live.

## Position-based NWS alerts (forecast zones)

By default, NWS weather alerts use **county codes** from **Configuration → Counties** (`TXC###`). Every alert issued for that county is eligible for voice and the dashboard.

For **tighter geographic control**, monitor an NWS **forecast zone** (`TXZ###`) tied to a specific location instead of a whole county:

1. **Geo Hazard Position** — set **Static latitude** and **Static longitude** (required for fixed sites; also used as fallback when gpsd is enabled). Optionally enable **gpsd** for mobile receivers.
2. **Asterisk node** — enable **Position controlled** on the node that should use location-based zones. Enable **Position only** if you do not want the county list on that node to be used as a fallback when no position is available.

SkywarnPlus-NG resolves your coordinates through the NWS `/points` API and polls `alerts/active?zone=TXZ…` for that forecast zone. Zones are usually **smaller than a full county**, so you hear alerts relevant to your site or current GPS fix rather than the entire county.

| Setup | gpsd | Static lat/lon | Node flags | Result |
|-------|------|----------------|------------|--------|
| Fixed site | off | set | Position controlled + Position only | Forecast zone for pinned coordinates; no county list needed |
| Mobile | on | optional fallback | Position controlled | Live GPS zone; falls back to static coordinates if the fix is stale or missing |
| County (default) | — | — | Position controlled off | County codes from **Configuration → Counties** |

**Note:** **Position controlled** and **Position only** apply to **NWS county weather alerts** (tornado, flood, heat advisory, etc.). They share **Geo Hazard Position** with earthquakes, wildfire, NHC, tsunami, and volcano monitoring, but those geo hazards are configured separately under their own **Configuration** sections.

## Marine zones (lakes and coastal waters)

Marine alerts (Small Craft Advisory, Special Marine Warning, Gale Warning, etc.) are issued for NWS **marine zones**, not counties, so a county code alone will not pick them up. Add the marine zone code alongside your counties:

1. Find your zone code in the NWS zone list for your body of water — e.g. [Lake Erie](https://api.weather.gov/zones?type=marine&area=LE) (`area=LM` Lake Michigan, `LH` Lake Huron, `LS` Lake Superior, `LO` Lake Ontario, `AN`/`AM`/`GM`/`PZ` for coastal waters). Each entry lists the `id` (e.g. `LEZ145`) and its name (e.g. *Vermilion to Avon Point OH*).
2. Under **Configuration → Counties**, click **Manually Add County** and enter the zone code and a name. **Search & Add County** only lists land counties.
3. If your nodes monitor specific counties, add the zone code to each node's county list too.

## Geo hazards (dashboard)

NWS **county alerts** (tornado, severe thunderstorm, flood, **fire weather** / Red Flag Warning, etc.) are configured under **Configuration → Counties**. They do not use the sections below.

**Geo hazards** are optional, **position-based** announcements for events near your node. Set **Geo Hazard Position** once (gpsd and/or static lat/lon shared by all enabled types), then enable each hazard under its own section in **Configuration**:

| Dashboard section | What it monitors | Data source |
|-------------------|------------------|-------------|
| **NHC Tropical Cyclones** | Tropical cyclone advisories within range | NOAA NHC GIS RSS (all basins by default: Atlantic + East/Central Pacific) |
| **USGS Earthquakes** | Earthquakes above a magnitude threshold within range | USGS FDSN event API |
| **Wildfire Incidents** | Active wildfire **perimeters** (not Red Flag Warnings) | NIFC WFIGS interagency perimeter feed |
| **Tsunami Alerts** | Tsunami watch/advisory/warning at your position | NWS active alerts (point query) |
| **Space Weather** | Geomagnetic storms, radio blackouts, solar radiation | NOAA SWPC `alerts.json` (global, not position-based) |
| **Volcano Notices** | Latest aviation color-code notice per volcano within range | USGS VONA / HANS API |

**Per-section settings (UI)** include, where applicable:

- **Geo Hazard Position** (shared) — use **gpsd** when available; optional static lat/lon fallback for NHC, earthquakes, wildfires, tsunami, volcano, and **NWS forecast zones** when a node is **Position controlled**
- **Enable monitoring** and **Enable voice** — track on the dashboard without announcing, or both
- **Poll interval**, **max distance** (miles), **max announcements per poll cycle**
- **NHC:** feed (all basins, or Atlantic/East Pacific/Central Pacific), max advisory age for voice, hurricanes-only filter
- **Earthquakes:** minimum magnitude, lookback/age limits, optional ignore-below for automatic events, announce history on first enable
- **Wildfires:** minimum acres, discovery age, exclude prescribed burns, announce history on first enable
- **Tsunami:** minimum level (watch/advisory/warning), announce history on first enable
- **Space weather:** G/R/S scale floors, watch/warning/alert/summary toggles, announce history on first enable
- **Volcano:** minimum color code, observatory filter (e.g. HVO), lookback days, announce history on first enable

When enabled, tracked events appear on the **Dashboard** and in **Health** (`nhc`, `usgs_api`, `wfigs_api`, `tsunami_api`, `swpc_api`, `volcano_api` checks). Voice announcements respect **quiet hours** (same as NWS). If playback reaches only some nodes, the missed nodes are retried with the same backoff as NWS alerts (up to 5 attempts; dropped if quiet hours begin or announcements are turned off). Optional **Pushover / email / webhooks** can broadcast when a geo hazard is announced on the air.

Full YAML reference and tuning notes: **[docs/geo-hazards.md](docs/geo-hazards.md)**.

## Upgrade

**APT repository (recommended):** after the [one-time repo setup](#install) above:

```bash
sudo apt update
sudo apt install skywarnplus-ng
```

**Or** install a newer `.deb` from [GitHub Releases](https://github.com/hardenedpenguin/SkywarnPlus-NG/releases) matching your Debian suite (`.deb12` Bookworm, `.deb13` Trixie):

```bash
sudo apt install ./skywarnplus-ng_*.deb12_amd64.deb   # Bookworm example
sudo systemctl restart skywarnplus-ng
```

Sites still on the old release-tarball installer should [migrate to apt](docs/debian.md#migrating-from-a-tarball-install-to-apt).

## Paths & CLI

| Item | Path |
|------|------|
| Config | `/etc/skywarnplus-ng/config.yaml` |
| Data / state | `/var/lib/skywarnplus-ng/data/` |
| Virtualenv | `/var/lib/skywarnplus-ng/venv/` |
| Log | `/var/log/skywarnplus-ng/skywarnplus-ng.log` |
| DTMF fragment | `/etc/asterisk/custom/rpt/skydescribe.conf` |

```bash
sudo -u asterisk /var/lib/skywarnplus-ng/venv/bin/skywarnplus-ng describe 1
journalctl -u skywarnplus-ng -f
```

## Reverse proxy

The dashboard URL is **`http://<host>/skywarnplus-ng/`** — no port in the path. Default **`base_path`** is **`/skywarnplus-ng`**. On Apache nodes, the **`.deb`** installs **`config/apache/skywarnplus-ng-proxy.conf`** and runs **`a2enconf`**. For **nginx** or Nginx Proxy Manager, see **[nginx-proxy-manager-guide.md](nginx-proxy-manager-guide.md)**. For debugging without a proxy, the app listens on port **8100** locally (`http://127.0.0.1:8100/skywarnplus-ng/`); set **`base_path: ""`** if you expose **8100** directly.

## Documentation

| Topic | Guide |
|-------|--------|
| Debian / APT install, upgrade, migrate from tarball | **[docs/debian.md](docs/debian.md)** |
| Remote ASL3 nodes over SSH (`skywarnplus-ng-remote`) | **[docs/remote-nodes.md](docs/remote-nodes.md)** |
| Push alerts, email, Discord, subscribers | **[docs/](docs/README.md)** |
| Dashboard HTTP API (status, alerts, config, subscribers) | **[docs/api.md](docs/api.md)** |
| Earthquakes, wildfires, NHC by position | **[docs/geo-hazards.md](docs/geo-hazards.md)** |
| NWS county codes | [CountyCodes.md](CountyCodes.md) |
| NWS marine zones (lakes, coastal waters) | [Marine zones](#marine-zones-lakes-and-coastal-waters) |
| nginx / NPM reverse proxy | [nginx-proxy-manager-guide.md](nginx-proxy-manager-guide.md) |

## Features

- NWS alert polling, voice announcements, tail messages, courtesy tones, ID changes
- Failed NWS voice announcements (TTS, audio, or Asterisk errors) are retried with backoff — up to 5 attempts, only on nodes that missed playback, and held during quiet hours
- Announcement outcomes on **Alerts** and **Alert History** (played, partial, skipped with reason, retry status) and per-node playback stats under **Health → Announcement Delivery**
- NWS alerts held during quiet hours (non-Severe/Extreme) are voiced when quiet hours end if still active — toggle with `alerts.quiet_hours.announce_held_on_end`; geo-hazard announcements are not replayed
- Per-node counties, **remote ASL3 nodes over SSH** (`skywarnplus-ng-remote` — see [docs/remote-nodes.md](docs/remote-nodes.md)), SkyDescribe DTMF (**841–849** by alert index), AlertScript
- Web dashboard with live status, health, logs, and configuration (public read-only views; sign in for **Configuration**, **Logs**, **Database**)
- **PushOver** (global) and **Discord webhooks** (per-subscriber filters) on new alerts — see [docs/notifications-overview.md](docs/notifications-overview.md)
- Optional **position-based NWS forecast zones** (gpsd and/or static lat/lon; see [above](#position-based-nws-alerts-forecast-zones)) and quiet hours
- **Geo hazards** (all off by default; enable per type under **Configuration**): [NHC tropical cyclones](#geo-hazards-dashboard), [USGS earthquakes](#geo-hazards-dashboard), [NIFC wildfire perimeters](#geo-hazards-dashboard) — see [docs/geo-hazards.md](docs/geo-hazards.md)

## DTMF

**SkyDescribe:** codes **841–849** describe active alerts 1–9. Enable the menu paths on your node; DTMF only works for **currently active** alerts. On **remote ASL3 nodes** the same codes work too: the central server answers over SSH and plays the description only on the node that asked, using that node's own alerts.

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `asterisk` user missing | Install Asterisk / ASL first |
| Port 8100 in use | Change **`monitoring.http_server.port`** or free the port |
| 404 / broken UI behind nginx | Check **`base_path`** and proxy prefix stripping — [guide](nginx-proxy-manager-guide.md) |
| WebSocket reconnect loop | Long proxy timeouts + correct **`base_path`** |
| pip: no space left on device | Check **`df -h /var/tmp`** or set **`SKYWARN_TMPDIR`** |
| Stylesheet missing on install | Rebuild CSS with `npm install && npm run build:css` (the `.deb` ships prebuilt CSS) |

## Development

```bash
python -m pip install -e ".[dev]"
ruff check src tests && pytest tests/ -v
```

After editing dashboard templates, rebuild CSS: `npm install && npm run build:css`.

## License

GNU General Public License v3.0 or later — see **[LICENSE](LICENSE)**.
