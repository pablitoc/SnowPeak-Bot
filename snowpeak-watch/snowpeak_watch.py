#!/usr/bin/env python3
"""
snowpeak_watch.py - Watch snowpeak.com (Shopify) for new products and restocks
and post them to a Discord channel via webhook, using your AvantLink affiliate link.

Config (environment variables):
  DISCORD_WEBHOOK_URL   optional  Discord channel webhook URL. If unset, alerts are
                                  only logged ("dry-run").
  AFFILIATE_TEMPLATE    optional  Deep-link template containing {url}, e.g.
                                  https://www.avantlink.com/click.php?tt=cl&mi=XXXXX&pw=YYYYYY&url={url}
                                  {url} is replaced with the URL-encoded product URL.
                                  If unset, plain product URLs are posted.
  STORE_URL             optional  default https://www.snowpeak.com
  STATE_FILE            optional  default ./snowpeak_state.json
  POLL_SECONDS          optional  default 180, minimum 120 (jittered +/-20%)
  POST_ON_FIRST_RUN     optional  "1" to post everything on first run (default: silently seed)
  NOTIFY_NEW            optional  "0" to disable new-product alerts (default 1)
  NOTIFY_RESTOCK        optional  "0" to disable restock alerts (default 1)
  ROLE_PING             optional  e.g. <@&123456789012345678> to ping a role on each alert
  INCLUDE_TYPES         optional  comma list of product_type values; only alert on these
  EXCLUDE_TYPES         optional  comma list of product_type values; never alert on these
  INCLUDE_KEYWORDS      optional  comma list; only alert if the title contains one of them
  EXCLUDE_KEYWORDS      optional  comma list; never alert if the title contains one of them
  CATALOG_SHRINK_GUARD  optional  default 0.5. Skip a pass when the catalog shrinks below
                                  this fraction of the last one (protects against a
                                  partial response turning into a flood of "restocks").
                                  Accepted after 3 consecutive passes agree. "0" disables.
  NOTIFY_PRICE_DROP     optional  "1" to alert when an in-stock variant gets cheaper
                                  (default 0 = off). Compares against the price saved on
                                  the previous pass, so turning it on causes no backlog.
  PRICE_DROP_MIN_PERCENT optional default 5. Ignore drops smaller than this percentage.
  PRICE_DROP_MAX_ALERTS optional  default 10. When a store-wide sale starts, post only the
                                  this-many biggest drops plus one "...and N more" summary.
  NOTIFY_LIFECYCLE      optional  "0" to disable the online/offline status messages posted
                                  when the watcher starts and when it is stopped or
                                  restarted (default 1). Never pings ROLE_PING. Not posted
                                  in --once mode.

Several Discord servers from one poller:
  DESTINATIONS          optional  comma list of names, e.g. campgoodlife,campsabado. Each
                                  destination reads <NAME>_<SETTING> (name upper-cased,
                                  non-alphanumerics -> "_"), e.g. CAMPSABADO_NOTIFY_PRICE_DROP=1.
                                  Per-destination settings: DISCORD_WEBHOOK_URL,
                                  AFFILIATE_TEMPLATE, ROLE_PING, NOTIFY_NEW, NOTIFY_RESTOCK,
                                  NOTIFY_PRICE_DROP, PRICE_DROP_MIN_PERCENT,
                                  PRICE_DROP_MAX_ALERTS, the four filters, NOTIFY_LIFECYCLE.
                                  Unprefixed values are shared defaults, except
                                  DISCORD_WEBHOOK_URL and ROLE_PING, which never fall back.
                                  Unset: one destination from the unprefixed settings.
  The catalog is fetched and diffed once per pass no matter how many destinations.

Filters are case-insensitive. Types match exactly; keywords match substrings of the
title. Excludes always win. Filters only affect alerts: every product is still tracked,
so changing filters never produces bogus "new" alerts.

Usage:
  python snowpeak_watch.py          # run forever
  python snowpeak_watch.py --once   # single pass (for cron / systemd timer)
"""

import json
import os
import random
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass


def _csv_env(name):
    return [s.strip().lower() for s in os.environ.get(name, "").split(",") if s.strip()]


STORE_URL = os.environ.get("STORE_URL", "https://www.snowpeak.com").rstrip("/")
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "")
AFFILIATE_TEMPLATE = os.environ.get("AFFILIATE_TEMPLATE", "")
STATE_FILE = os.environ.get("STATE_FILE", "snowpeak_state.json")
MIN_POLL_SECONDS = 120
POLL_SECONDS = max(MIN_POLL_SECONDS, int(os.environ.get("POLL_SECONDS", "180")))
POST_ON_FIRST_RUN = os.environ.get("POST_ON_FIRST_RUN", "0") == "1"
NOTIFY_NEW = os.environ.get("NOTIFY_NEW", "1") != "0"
NOTIFY_RESTOCK = os.environ.get("NOTIFY_RESTOCK", "1") != "0"
ROLE_PING = os.environ.get("ROLE_PING", "")
INCLUDE_TYPES = _csv_env("INCLUDE_TYPES")
EXCLUDE_TYPES = _csv_env("EXCLUDE_TYPES")
INCLUDE_KEYWORDS = _csv_env("INCLUDE_KEYWORDS")
EXCLUDE_KEYWORDS = _csv_env("EXCLUDE_KEYWORDS")
SHRINK_GUARD = float(os.environ.get("CATALOG_SHRINK_GUARD", "0.5"))
SHRINK_ACCEPT_AFTER = 3
NOTIFY_PRICE_DROP = os.environ.get("NOTIFY_PRICE_DROP", "0") == "1"
PRICE_DROP_MIN_PERCENT = float(os.environ.get("PRICE_DROP_MIN_PERCENT", "5"))
PRICE_DROP_MAX_ALERTS = max(1, int(os.environ.get("PRICE_DROP_MAX_ALERTS", "10")))
NOTIFY_LIFECYCLE = os.environ.get("NOTIFY_LIFECYCLE", "1") != "0"
RUNNING_MARKER = STATE_FILE + ".running"


# --------------------------------------------------------------------------- destinations

@dataclass
class Destination:
    """One Discord channel to post to, with its own alert settings."""
    name: str
    webhook: str
    affiliate_template: str
    role_ping: str
    notify_new: bool
    notify_restock: bool
    notify_price_drop: bool
    price_drop_min_percent: float
    price_drop_max_alerts: int
    include_types: list
    exclude_types: list
    include_keywords: list
    exclude_keywords: list
    notify_lifecycle: bool


def default_destination():
    """The single destination described by the unprefixed settings (no DESTINATIONS)."""
    return Destination("default", WEBHOOK, AFFILIATE_TEMPLATE, ROLE_PING, NOTIFY_NEW,
                       NOTIFY_RESTOCK, NOTIFY_PRICE_DROP, PRICE_DROP_MIN_PERCENT,
                       PRICE_DROP_MAX_ALERTS, INCLUDE_TYPES, EXCLUDE_TYPES, INCLUDE_KEYWORDS,
                       EXCLUDE_KEYWORDS, NOTIFY_LIFECYCLE)


def env_prefix(name):
    return re.sub(r"[^A-Za-z0-9]", "_", name).upper() + "_"


def load_destinations(env=None):
    """DESTINATIONS=a,b -> one Destination per name, configured by A_<SETTING> variables.

    Unprefixed settings are shared defaults, except DISCORD_WEBHOOK_URL and ROLE_PING:
    those belong to one Discord server, so they never fall back (a missing prefixed
    webhook means dry-run for that destination, not posting into someone else's server).
    Without DESTINATIONS, the unprefixed settings describe a single destination.
    """
    env = os.environ if env is None else env
    names = [n.strip() for n in env.get("DESTINATIONS", "").split(",") if n.strip()]
    if not names:
        return [default_destination()]
    base = default_destination()
    dests = []
    for name in names:
        pre = env_prefix(name)

        def get(key, default):
            return env.get(pre + key, default)

        def flag(key, default):
            raw = env.get(pre + key)
            return default if raw is None or raw == "" else raw == "1"

        def csv(key, default):
            raw = env.get(pre + key)
            return default if raw is None else [s.strip().lower() for s in raw.split(",") if s.strip()]

        dests.append(Destination(
            name=name,
            webhook=get("DISCORD_WEBHOOK_URL", ""),
            affiliate_template=get("AFFILIATE_TEMPLATE", base.affiliate_template),
            role_ping=get("ROLE_PING", ""),
            notify_new=flag("NOTIFY_NEW", base.notify_new),
            notify_restock=flag("NOTIFY_RESTOCK", base.notify_restock),
            notify_price_drop=flag("NOTIFY_PRICE_DROP", base.notify_price_drop),
            price_drop_min_percent=float(get("PRICE_DROP_MIN_PERCENT", base.price_drop_min_percent)),
            price_drop_max_alerts=max(1, int(get("PRICE_DROP_MAX_ALERTS", base.price_drop_max_alerts))),
            include_types=csv("INCLUDE_TYPES", base.include_types),
            exclude_types=csv("EXCLUDE_TYPES", base.exclude_types),
            include_keywords=csv("INCLUDE_KEYWORDS", base.include_keywords),
            exclude_keywords=csv("EXCLUDE_KEYWORDS", base.exclude_keywords),
            notify_lifecycle=flag("NOTIFY_LIFECYCLE", base.notify_lifecycle),
        ))
    return dests


def describe(dest):
    on = [k for k, v in (("new", dest.notify_new), ("restock", dest.notify_restock),
                         ("price drops", dest.notify_price_drop)) if v]
    return (f"{dest.name}: {'webhook set' if dest.webhook else 'DRY-RUN, no webhook'}, "
            f"{'affiliate template set' if dest.affiliate_template else 'no affiliate template'}, "
            f"alerts: {', '.join(on) or 'none'}")

UA = "Mozilla/5.0 (compatible; snowpeak-watch/1.0; personal stock alerts)"
COLOR_NEW = 0x2E7D32
COLOR_RESTOCK = 0x1565C0
COLOR_DROP = 0xEF6C00
COLOR_ONLINE = 0x43A047
COLOR_OFFLINE = 0x757575
DISCORD_MAX_EMBEDS = 10
DISCORD_MAX_CHARS = 5800  # Discord's hard limit is 6000 across all embeds in a message


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)


# --------------------------------------------------------------------------- fetch

def http_get_json(url, retries=3):
    for attempt in range(retries):
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 or e.code >= 500:
                wait = 10 * (attempt + 1)
                log(f"GET {url} -> HTTP {e.code}, retrying in {wait}s")
                time.sleep(wait)
                continue
            raise
        except (urllib.error.URLError, TimeoutError) as e:
            wait = 10 * (attempt + 1)
            log(f"GET {url} -> {e}, retrying in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"giving up on {url}")


def fetch_catalog():
    """Return all published products from Shopify's public /products.json."""
    products, page = [], 1
    while True:
        data = http_get_json(f"{STORE_URL}/products.json?limit=250&page={page}")
        batch = data.get("products", [])
        if not batch:
            break
        products.extend(batch)
        page += 1
        time.sleep(1.0)  # be polite between pages
        if page > 40:  # safety stop (10k products)
            break
    return products


def snapshot(products):
    """Reduce the catalog to what we diff on."""
    snap = {}
    for p in products:
        variants = {}
        for v in p.get("variants", []):
            variants[str(v["id"])] = {
                "title": v.get("title", ""),
                "available": bool(v.get("available")),
                "price": v.get("price"),
                "compare_at": v.get("compare_at_price"),
                "sku": v.get("sku"),
            }
        images = p.get("images") or []
        snap[str(p["id"])] = {
            "title": p.get("title", ""),
            "handle": p.get("handle", ""),
            "type": p.get("product_type", ""),
            "image": images[0]["src"] if images else None,
            "variants": variants,
        }
    return snap


# --------------------------------------------------------------------------- logic

def diff(old, new):
    """Return (new_products, restocks). restocks = [(pid, [variant_ids])].

    new product: product id never seen before.
    restock:     a variant that is available now and was unavailable (or did not
                 exist) last time.
    """
    new_products, restocks = [], []
    for pid, p in new.items():
        if pid not in old:
            new_products.append(pid)
            continue
        old_vars = old[pid]["variants"]
        back = [
            vid for vid, v in p["variants"].items()
            if v["available"] and (vid not in old_vars or not old_vars[vid]["available"])
        ]
        if back:
            restocks.append((pid, back))
    return new_products, restocks


def _money(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def price_drops(old, new, min_percent=None):
    """Return [(pid, [(vid, old_price, new_price, percent_off)])], biggest drop first.

    A drop is an in-stock variant whose price fell by at least min_percent since the
    last pass. Products that are new this pass have no previous price and are skipped.
    """
    min_percent = PRICE_DROP_MIN_PERCENT if min_percent is None else min_percent
    out = []
    for pid, p in new.items():
        if pid not in old:
            continue
        old_vars = old[pid]["variants"]
        drops = []
        for vid, v in p["variants"].items():
            if not v["available"] or vid not in old_vars:
                continue
            was, now = _money(old_vars[vid].get("price")), _money(v.get("price"))
            if not was or now is None or now >= was:
                continue
            pct = (was - now) / was * 100
            if pct + 1e-9 >= min_percent:
                drops.append((vid, was, now, pct))
        if drops:
            drops.sort(key=lambda d: -d[3])
            out.append((pid, drops))
    out.sort(key=lambda item: -item[1][0][3])
    return out


def merge_state(old, new):
    """New state = current catalog plus products that disappeared, kept as
    unavailable and flagged gone, so their return counts as a restock, not as new."""
    merged = dict(old)
    merged.update(new)
    for pid in set(old) - set(new):
        gone = dict(old[pid])
        gone["variants"] = {vid: dict(v, available=False) for vid, v in old[pid]["variants"].items()}
        gone["gone"] = True
        merged[pid] = gone
    return merged


def passes_filters(p, include_types=None, exclude_types=None,
                   include_keywords=None, exclude_keywords=None):
    """True if a product should be alerted on. Arguments default to the env config."""
    include_types = INCLUDE_TYPES if include_types is None else include_types
    exclude_types = EXCLUDE_TYPES if exclude_types is None else exclude_types
    include_keywords = INCLUDE_KEYWORDS if include_keywords is None else include_keywords
    exclude_keywords = EXCLUDE_KEYWORDS if exclude_keywords is None else exclude_keywords

    ptype = (p.get("type") or "").strip().lower()
    title = (p.get("title") or "").lower()
    if ptype in exclude_types:
        return False
    if any(k in title for k in exclude_keywords):
        return False
    if include_types and ptype not in include_types:
        return False
    if include_keywords and not any(k in title for k in include_keywords):
        return False
    return True


def product_url(handle):
    return f"{STORE_URL}/products/{handle}"


def affiliate_link(url, template=None):
    template = AFFILIATE_TEMPLATE if template is None else template
    if not template or "{url}" not in template:
        return url
    return template.replace("{url}", urllib.parse.quote(url, safe=""))


# --------------------------------------------------------------------------- discord

def price_range(variants):
    prices = sorted({float(v["price"]) for v in variants.values() if v.get("price")})
    if not prices:
        return "?"
    return f"${prices[0]:,.2f}" if len(prices) == 1 else f"${prices[0]:,.2f} - ${prices[-1]:,.2f}"


def build_embed(kind, p, variant_ids=None, template=None):
    link = affiliate_link(product_url(p["handle"]), template)
    in_stock = [v for v in p["variants"].values() if v["available"]]
    if variant_ids:
        names = [p["variants"][vid]["title"] for vid in variant_ids]
    else:
        names = [v["title"] for v in in_stock]
    names = [n for n in names if n and n != "Default Title"]

    fields = [{"name": "Price", "value": price_range(p["variants"]), "inline": True},
              {"name": "In stock", "value": f"{len(in_stock)}/{len(p['variants'])} variants", "inline": True}]
    if names:
        label = "Back in stock" if kind == "restock" else "Available options"
        text = "\n".join(f"- {n}" for n in names[:15])
        if len(names) > 15:
            text += f"\n...and {len(names) - 15} more"
        fields.append({"name": label, "value": text[:1024], "inline": False})

    embed = {
        "title": (("RESTOCK: " if kind == "restock" else "NEW: ") + p["title"])[:256],
        "url": link,
        "color": COLOR_RESTOCK if kind == "restock" else COLOR_NEW,
        "fields": fields,
        "footer": {"text": "Snow Peak - affiliate link"},
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if p.get("type"):
        embed["description"] = p["type"]
    if p.get("image"):
        embed["thumbnail"] = {"url": p["image"]}
    return embed


def build_drop_embed(p, drops, template=None):
    """drops: [(vid, old_price, new_price, percent_off)], biggest first."""
    best = drops[0]
    lines = []
    for vid, was, now, pct in drops[:15]:
        name = p["variants"][vid]["title"]
        label = f"{name}: " if name and name != "Default Title" else ""
        lines.append(f"- {label}${was:,.2f} -> **${now:,.2f}** (-{pct:.0f}%)")
    if len(drops) > 15:
        lines.append(f"...and {len(drops) - 15} more")

    fields = [{"name": "Now", "value": price_range(p["variants"]), "inline": True},
              {"name": "Biggest cut", "value": f"-{best[3]:.0f}%", "inline": True}]
    compare = _money(p["variants"][best[0]].get("compare_at"))
    if compare and compare > best[2]:
        fields.append({"name": "Regular price", "value": f"${compare:,.2f}", "inline": True})
    fields.append({"name": "Price dropped", "value": "\n".join(lines)[:1024], "inline": False})

    embed = {
        "title": f"PRICE DROP -{best[3]:.0f}%: {p['title']}"[:256],
        "url": affiliate_link(product_url(p["handle"]), template),
        "color": COLOR_DROP,
        "fields": fields,
        "footer": {"text": "Snow Peak - affiliate link"},
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if p.get("type"):
        embed["description"] = p["type"]
    if p.get("image"):
        embed["thumbnail"] = {"url": p["image"]}
    return embed


def build_drop_summary_embed(products, hidden, template=None):
    """One embed standing in for the price drops beyond PRICE_DROP_MAX_ALERTS.
    hidden: [(pid, drops)] that did not get their own alert."""
    sample = ", ".join(f"{products[pid]['title']} (-{d[0][3]:.0f}%)" for pid, d in hidden[:8])
    if len(hidden) > 8:
        sample += ", ..."
    return {
        "title": f"...and {len(hidden)} more price drops on Snow Peak",
        "url": affiliate_link(STORE_URL + "/", template),
        "description": ("Looks like a sale just started. " + sample)[:4000],
        "color": COLOR_DROP,
        "footer": {"text": "Snow Peak - affiliate link"},
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


def embed_chars(e):
    """Characters Discord counts toward its 6000-per-message limit."""
    n = len(e.get("title", "")) + len(e.get("description", ""))
    n += len(e.get("footer", {}).get("text", ""))
    for f in e.get("fields", []):
        n += len(f["name"]) + len(f["value"])
    return n


def batch_embeds(embeds):
    """Split into messages of at most 10 embeds and DISCORD_MAX_CHARS characters."""
    batches, cur, size = [], [], 0
    for e in embeds:
        n = embed_chars(e)
        if cur and (len(cur) >= DISCORD_MAX_EMBEDS or size + n > DISCORD_MAX_CHARS):
            batches.append(cur)
            cur, size = [], 0
        cur.append(e)
        size += n
    if cur:
        batches.append(cur)
    return batches


def _retry_after(err):
    try:
        return float(json.loads(err.read() or b"{}").get("retry_after", 2))
    except (ValueError, AttributeError):
        return float(err.headers.get("Retry-After", 2) or 2)


def post_discord(embeds, dest=None):
    """Post embeds to one destination in batches, honoring Discord rate limits."""
    dest = dest or default_destination()
    if not dest.webhook:
        for e in embeds:
            log(f"[dry-run] ({dest.name}) {e['title']} -> {e['url']}")
        return
    for batch in batch_embeds(embeds):
        payload = {"embeds": batch, "allowed_mentions": {"parse": ["roles"]}}
        if dest.role_ping:
            payload["content"] = dest.role_ping
        body = json.dumps(payload).encode()
        failures = 0
        while True:
            req = urllib.request.Request(dest.webhook, data=body, method="POST",
                                         headers={"Content-Type": "application/json", "User-Agent": UA})
            try:
                urllib.request.urlopen(req, timeout=30).close()
                break
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    retry = _retry_after(e)
                    log(f"Discord rate limited, sleeping {retry}s")
                    time.sleep(retry + 0.5)
                    continue
                if e.code >= 500 and failures < 3:
                    failures += 1
                    time.sleep(5 * failures)
                    continue
                log(f"Discord POST to {dest.name} failed: HTTP {e.code} {e.read()[:300]!r}")
                break
            except (urllib.error.URLError, TimeoutError) as e:
                failures += 1
                if failures > 3:
                    log(f"Discord POST to {dest.name} failed: {e}")
                    break
                time.sleep(5 * failures)
        time.sleep(1.0)


def post_status(title, description, color, webhook=None, name="default"):
    """Post one lifecycle status embed. Best effort and fast: this runs during shutdown,
    when Docker gives us only stop_grace_period before SIGKILL, so no long retries.
    Never pings anyone."""
    webhook = WEBHOOK if webhook is None else webhook
    if not webhook:
        log(f"[dry-run] ({name}) status: {title} - {description}")
        return
    embed = {
        "title": title,
        "description": description,
        "color": color,
        "footer": {"text": "snowpeak-watch status"},
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    body = json.dumps({"embeds": [embed], "allowed_mentions": {"parse": []}}).encode()
    for attempt in range(2):
        req = urllib.request.Request(webhook, data=body, method="POST",
                                     headers={"Content-Type": "application/json", "User-Agent": UA})
        try:
            urllib.request.urlopen(req, timeout=10).close()
            return
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 0:
                time.sleep(min(_retry_after(e), 5) + 0.25)
                continue
            log(f"Discord status POST to {name} failed: HTTP {e.code}")
            return
        except (urllib.error.URLError, TimeoutError) as e:
            log(f"Discord status POST to {name} failed: {e}")
            return


# --------------------------------------------------------------------------- lifecycle

class Shutdown(BaseException):
    """Raised from the signal handler. BaseException so the poll loop's
    `except Exception` does not swallow it."""

    def __init__(self, signame):
        super().__init__(signame)
        self.signame = signame


def _on_signal(signum, _frame):
    raise Shutdown(signal.Signals(signum).name)


def install_signal_handlers():
    """docker stop / restart / compose down send SIGTERM; Ctrl-C sends SIGINT."""
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _on_signal)


def mark_running():
    """Create the running marker. Returns True if one was already there, meaning the
    previous run ended without a clean shutdown (crash, SIGKILL, host power loss)."""
    unclean = os.path.exists(RUNNING_MARKER)
    try:
        with open(RUNNING_MARKER, "w") as f:
            f.write(str(os.getpid()))
    except OSError as e:
        log(f"could not write {RUNNING_MARKER}: {e}")
    return unclean


def clear_running():
    try:
        os.remove(RUNNING_MARKER)
    except FileNotFoundError:
        pass
    except OSError as e:
        log(f"could not remove {RUNNING_MARKER}: {e}")


def announce_online(unclean, dests=None):
    for d in dests or [default_destination()]:
        if not d.notify_lifecycle:
            continue
        watching = "new products, restocks and price drops" if d.notify_price_drop else \
            "new products and restocks"
        desc = f"Watching {STORE_URL} every ~{POLL_SECONDS // 60} min for {watching}."
        if unclean:
            desc += ("\n\nThe previous run did not shut down cleanly (crash, forced kill or "
                     "host reboot), so alerts may have been missed while it was down.")
        post_status("Snow Peak watch is online", desc, COLOR_ONLINE, d.webhook, d.name)


def announce_offline(reason, dests=None):
    for d in dests or [default_destination()]:
        if d.notify_lifecycle:
            post_status("Snow Peak watch is going offline",
                        f"Stopping ({reason}). If this is a restart, an online message will follow.",
                        COLOR_OFFLINE, d.webhook, d.name)


# --------------------------------------------------------------------------- state

def load_state():
    """Return {"products": {...}, "meta": {...}} or None if no state yet."""
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    if "products" not in data:  # flat format from the first version
        data = {"products": data, "meta": {}}
    data.setdefault("meta", {})
    return data


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


# --------------------------------------------------------------------------- main

def alerts_for(dest, products, new_pids, restocks, drops):
    """This destination's embeds for one pass. drops come from price_drops() with no
    threshold; each destination applies its own."""
    def ok(pid):
        return passes_filters(products[pid], dest.include_types, dest.exclude_types,
                              dest.include_keywords, dest.exclude_keywords)

    tpl = dest.affiliate_template
    embeds = []
    if dest.notify_new:
        embeds += [build_embed("new", products[pid], template=tpl) for pid in new_pids if ok(pid)]
    if dest.notify_restock:
        embeds += [build_embed("restock", products[pid], vids, template=tpl)
                   for pid, vids in restocks if ok(pid)]
    if dest.notify_price_drop:
        restocked = {pid for pid, _ in restocks} if dest.notify_restock else set()
        mine = []
        for pid, ds in drops:
            if pid in restocked or not ok(pid):
                continue
            ds = [d for d in ds if d[3] + 1e-9 >= dest.price_drop_min_percent]
            if ds:
                mine.append((pid, ds))
        mine.sort(key=lambda item: -item[1][0][3])
        shown, hidden = mine[:dest.price_drop_max_alerts], mine[dest.price_drop_max_alerts:]
        embeds += [build_drop_embed(products[pid], d, template=tpl) for pid, d in shown]
        if hidden:
            embeds.append(build_drop_summary_embed(products, hidden, template=tpl))
    return embeds


def deliver(dest, embeds):
    """Post to one destination without letting its failure affect the others."""
    try:
        post_discord(embeds, dest)
    except Exception as e:
        log(f"posting to {dest.name} failed: {e!r}")


def run_once(dests=None):
    dests = dests or load_destinations()
    state = load_state()
    new = snapshot(fetch_catalog())
    if not new:
        log("Empty catalog response; skipping (state untouched)")
        return

    if state is None:
        log(f"First run: seeded {len(new)} products")
        if POST_ON_FIRST_RUN:
            for d in dests:
                embeds = alerts_for(d, new, list(new), [], [])
                if embeds:
                    deliver(d, embeds)
        save_state({"products": new, "meta": {}})
        return

    old, meta = state["products"], state["meta"]

    live_before = sum(1 for p in old.values() if not p.get("gone"))
    if SHRINK_GUARD > 0 and live_before >= 20 and len(new) < live_before * SHRINK_GUARD:
        streak = meta.get("shrink_streak", 0) + 1
        if streak < SHRINK_ACCEPT_AFTER:
            log(f"Catalog shrank from {live_before} to {len(new)} products; probably a partial "
                f"response, skipping this pass ({streak}/{SHRINK_ACCEPT_AFTER})")
            meta["shrink_streak"] = streak
            save_state(state)
            return
        log(f"Catalog shrink to {len(new)} seen {streak} times in a row; accepting it")
    meta["shrink_streak"] = 0

    new_pids, restocks = diff(old, new)
    want_drops = any(d.notify_price_drop for d in dests)
    drops = price_drops(old, new, min_percent=0) if want_drops else []

    per_dest = [(d, alerts_for(d, new, new_pids, restocks, drops)) for d in dests]
    log(f"{len(new)} products | {len(new_pids)} new | {len(restocks)} restocked | "
        + (f"{len(drops)} price drops | " if want_drops else "")
        + "alerts: " + ", ".join(f"{d.name} {len(e)}" for d, e in per_dest))
    for d, embeds in per_dest:
        if embeds:
            deliver(d, embeds)

    save_state({"products": merge_state(old, new), "meta": meta})


def main():
    dests = load_destinations()
    if "--once" in sys.argv:
        run_once(dests)
        return
    install_signal_handlers()
    log(f"Watching {STORE_URL} every ~{POLL_SECONDS}s for {len(dests)} destination(s)")
    for d in dests:
        log(f"  {describe(d)}")
    hooks = [d.webhook for d in dests if d.webhook]
    if len(hooks) != len(set(hooks)):
        log("WARNING: two destinations share a webhook; that channel gets every alert twice")
    reason = "unexpected error"
    try:
        unclean = mark_running()
        if unclean:
            log("Previous run did not shut down cleanly")
        announce_online(unclean, dests)
        while True:
            try:
                run_once(dests)
            except Exception as e:  # keep the loop alive
                log(f"error: {e!r}")
            time.sleep(POLL_SECONDS * random.uniform(0.8, 1.2))
    except Shutdown as s:
        reason = f"received {s.signame}"
    finally:
        # Ignore a second signal so it can't interrupt the goodbye; SIGKILL still works.
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_IGN)
        log(f"Shutting down: {reason}")
        announce_offline(reason, dests)
        clear_running()


if __name__ == "__main__":
    main()
