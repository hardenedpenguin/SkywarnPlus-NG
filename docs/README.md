# SkywarnPlus-NG documentation

Guides for optional features beyond the install steps in the main [README](../README.md).

## Notifications

| Guide | What it covers |
|-------|----------------|
| [Notifications overview](notifications-overview.md) | What fires on alerts today, where to configure each channel, testing |
| [PushOver](pushover.md) | Mobile push alerts (global, all monitored counties) |
| [Discord webhooks](discord-webhooks.md) | Per-subscriber Discord channels with county and severity filters |
| [Email](email.md) | SMTP setup, Gmail app passwords, subscriber email |
| [SMS](sms.md) | Twilio text alerts for mobile nodes and subscriber phones |
| [Subscribers](subscribers.md) | Filters, rate limits, storage, and delivery methods |
| [Geo hazards](geo-hazards.md) | USGS earthquakes, NIFC wildfires, NHC cyclones, tsunami, space weather, volcano, position setup |

## Other guides

| Guide | What it covers |
|-------|----------------|
| [Remote ASL3 nodes](remote-nodes.md) | `skywarnplus-ng-remote` setup, SSH key authorization, Tailscale, per-host `gpsd`, remote tail/CT/ID sync |
| [Debian install](debian.md) | APT repository, `.deb12` / `.deb13` packages, `skywarnplus-ng-remote` |
| [HTTP API](api.md) | Auth, `base_path`, curl examples, and full route catalog for integrations |
| [County codes](../CountyCodes.md) | NWS county codes for **Configuration → Counties** |
| [Nginx Proxy Manager](../nginx-proxy-manager-guide.md) | HTTPS reverse proxy and WebSocket timeouts |
