# snowpeak-watch

Docker names: project `snowpeak-watch`, container `snowpeak-watch`, image `snowpeak-watch`,
volume `snowpeak-watch-state`. Replaces the separate `campgoodlife` and `campsabado` bots:
one poller now serves every Discord server, so snowpeak.com is polled once instead of once
per server.

Polls snowpeak.com's public Shopify catalog (`/products.json`) and posts **new products**
and **restocks** (and optionally **price drops**) to one or more Discord channels, with each link wrapped in your AvantLink affiliate
deep link. Python standard library only.

- **New**: a product id never seen before.
- **Restock**: a variant goes from unavailable to available. This includes a product
  that was unpublished and later comes back in stock, because disappeared products stay
  in the state file as unavailable.
- The first run seeds the state silently, so you don't get 800 alerts.
- It polls every ~180 s with ±20% jitter. Each poll is 4 requests (about 820 products
  at 250 per page) with 1 s between pages.

## Destinations (several Discord servers, one poller)

`DESTINATIONS=campgoodlife,campsabado` lists the servers to post to. Each one is set up with
variables prefixed by its name in upper case, for example `CAMPSABADO_DISCORD_WEBHOOK_URL`
and `CAMPSABADO_NOTIFY_PRICE_DROP`. Each pass fetches and compares the catalog **once**, then
builds alerts for each destination with that destination's own settings.

- **Per destination only:** `DISCORD_WEBHOOK_URL` and `ROLE_PING`. They belong to one server,
  so they never fall back to a shared value. A destination without a webhook runs dry.
- **Shared default, overridable per destination:** `AFFILIATE_TEMPLATE`, `NOTIFY_NEW`,
  `NOTIFY_RESTOCK`, `NOTIFY_PRICE_DROP`, `PRICE_DROP_MIN_PERCENT`, `PRICE_DROP_MAX_ALERTS`,
  the four filters, and `NOTIFY_LIFECYCLE`.
- **Poller-wide:** `POLL_SECONDS`, `POST_ON_FIRST_RUN`, `CATALOG_SHRINK_GUARD`, `STORE_URL`.

To add a server, append its name to `DESTINATIONS`, add `<NAME>_DISCORD_WEBHOOK_URL`, and
restart. Its first pass uses the existing state, so it gets alerts only for changes from
then on, never a backlog. If one server's webhook fails, the others are still posted to.
The startup log lists each destination and its alerts, and warns if two share a webhook.

Without `DESTINATIONS`, the unprefixed settings describe a single destination, exactly like
the old one-server bot.

## Setup (Docker, home lab)

```bash
cp .env.example .env        # then fill in the webhooks and AFFILIATE_TEMPLATE
docker compose up -d --build
docker compose logs -f      # expect "First run: seeded N products", then a line every ~3 min
```

State lives in the `snowpeak-watch-state` named volume at `/data/snowpeak_state.json`.
If you delete the volume, the next run seeds silently again.

To check things without Discord, leave a destination's webhook empty. Its alerts are then
printed as `[dry-run] (<name>) ...` lines.

## Setup (no Docker)

```bash
python3 -m unittest -v                     # tests
DISCORD_WEBHOOK_URL=... AFFILIATE_TEMPLATE='...' python3 snowpeak_watch.py          # loop
# or, from cron every 3 minutes:
# */3 * * * * cd /path/to/discord-affiliate-link/snowpeak-watch && . ./.env && python3 snowpeak_watch.py --once
```

## Discord webhook

Channel → Edit Channel → Integrations → Webhooks → New Webhook → Copy Webhook URL.
Treat the URL as a secret, because anyone who has it can post to your channel.

## Building the AvantLink template

`AFFILIATE_TEMPLATE` is a normal AvantLink custom link with the destination replaced by
`{url}`. The script URL-encodes the product URL and drops it into `{url}`.

1. Log in to AvantLink as an affiliate and confirm you're approved for **Snow Peak**
   (program 21577).
2. Open the custom link / deep link builder (under Links & Tools). Pick Snow Peak and your
   website, and enter any Snow Peak product URL as the destination.
3. Copy the **full** link it generates, not an `alnk.to` short link: short links point
   to one fixed page and have no slot for the product URL. It will look like
   `https://www.avantlink.com/click.php?tool_type=cl&merchant_id=<merchant uuid>&website_id=<your website uuid>&url=https%3A%2F%2Fwww.snowpeak.com%2F...`
   Older links use `tt=`, `mi=` and `pw=` instead. Either form works.
   Don't use the address you land on after clicking (the one with `avad=...&avad_ttl=...`).
   That is a single-click token that expires within hours.
4. Replace everything after `url=` with `{url}`:
   `https://www.avantlink.com/click.php?tool_type=cl&merchant_id=<merchant uuid>&website_id=<your website uuid>&url={url}`
   - Keep any other parameters the builder added, such as a `ctc=` tracking code. You can
     set `ctc=discord` to see Discord clicks separately in AvantLink reports.
   - `{url}` must be the value of `url=` and must not be encoded itself.
5. Put the line in `.env`. Check one link by running once with the webhook empty and
   opening a `[dry-run]` URL from the log in a browser. It should land on the product page,
   and the click should appear in AvantLink's reports.

**Pi-hole note:** common blocklists block `www.avantlink.com`. If you use Pi-hole, alert
links won't open on your own network until you allowlist that domain. Viewers whose ad
blockers block it won't get through either.

Each embed's footer says "affiliate link" as a disclosure. Keep it, or something like it,
to meet FTC and AvantLink disclosure rules.

## Filters

All are optional, comma-separated and case-insensitive. They only control alerts: every
product is still tracked, so changing a filter never causes false "new" alerts.

| Variable | Matches |
|---|---|
| `INCLUDE_TYPES` | only alert when `product_type` is one of these (exact match) |
| `EXCLUDE_TYPES` | never alert for these `product_type` values |
| `INCLUDE_KEYWORDS` | only alert when the title contains one of these |
| `EXCLUDE_KEYWORDS` | never alert when the title contains one of these |

Excludes win. If both include lists are set, a product has to match both. Product types
seen on the live store include: Accessories, Apparel, Camping Set, Chairs, Cookware,
Cots & Sleeping, Cups & Mugs, Cutlery, Fireplace & Grills, Iron Grill Table, Lanterns,
Members Gear, Parts, Stoves, Tables, Tarps, Tent Accessories, Tents.

Example, gear only, no apparel or spare parts:
`EXCLUDE_TYPES=Apparel,Parts` and `EXCLUDE_KEYWORDS=gift card`

## Price-drop alerts (feature flag, off by default)

**On for campsabado only:** `CAMPSABADO_NOTIFY_PRICE_DROP: "1"` is set in `docker-compose.yml`,
which overrides `.env`. Change it there to turn it off.

Set `NOTIFY_PRICE_DROP=1` (or `<NAME>_NOTIFY_PRICE_DROP=1` for one destination) to also post **PRICE DROP** alerts. An alert fires when an in-stock
variant's price falls at least `PRICE_DROP_MIN_PERCENT` (default 5%) below the price saved on
the previous poll. Each alert shows the old and new price, the percentage cut and Snow Peak's
regular (compare-at) price, with your affiliate link.

- It compares poll to poll, so each cut is posted once. Turning the flag on never posts a
  backlog of items that are already on sale.
- When a store-wide sale starts, the `PRICE_DROP_MAX_ALERTS` (default 10) biggest cuts get
  their own alerts and the rest go into one "...and N more price drops" summary.
- Price rises and cuts on sold-out variants are tracked but not posted. An item that comes back
  in stock at a lower price gets just one alert, the RESTOCK one.
- The same filters (`INCLUDE_TYPES`, `EXCLUDE_KEYWORDS`, ...) apply.

## Status messages (online / offline)

The watcher posts a short status embed to every destination:

- **online** when it starts, including after a restart, a redeploy or a host reboot.
- **going offline** when it receives SIGTERM or SIGINT. `docker stop`,
  `docker compose restart`, `docker compose down` and `up --build` all send SIGTERM.
  A restart therefore shows "going offline" followed by "online".

A crash, `docker kill` or a power cut gives the bot no chance to say goodbye. It keeps a
marker file (`/data/snowpeak_state.json.running`) while it runs. If the marker is still there at
the next start, the online message says the previous run didn't shut down cleanly and
that alerts may have been missed.

Status messages never ping `ROLE_PING`, and `--once` (cron) mode doesn't post them. Turn
them off with `NOTIFY_LIFECYCLE=0`. `stop_grace_period: 30s` in `docker-compose.yml` gives
the offline post time to go out before Docker force-kills the container.

## Other settings

See `.env.example`: `POLL_SECONDS` (minimum 120), `ROLE_PING`, `NOTIFY_NEW`,
`NOTIFY_RESTOCK`, `NOTIFY_PRICE_DROP`, `NOTIFY_LIFECYCLE`, `POST_ON_FIRST_RUN`, and `CATALOG_SHRINK_GUARD`. The shrink guard
skips a pass when the catalog suddenly drops below half its size, which usually means a
partial response. Without it, the missing products would come back as hundreds of fake
restocks. If the shrink is real, it is accepted after three passes in a row.
