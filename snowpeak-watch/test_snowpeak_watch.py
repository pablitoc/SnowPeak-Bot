"""Unit tests for snowpeak_watch.py (stdlib only).

Run:  python -m unittest -v
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import snowpeak_watch as sw


def product(pid, *variants, title=None, ptype="Tents", handle=None):
    """Raw Shopify-style product. variants: (variant_id, available) pairs."""
    return {
        "id": pid,
        "title": title or f"Product {pid}",
        "handle": handle or f"product-{pid}",
        "product_type": ptype,
        "images": [{"src": f"https://cdn.example/{pid}.jpg"}],
        "variants": [{"id": vid, "title": f"V{vid}", "available": a, "price": "99.95", "sku": f"SKU{vid}"}
                     for vid, a in variants],
    }


class DiffTests(unittest.TestCase):
    def test_new_product(self):
        old = sw.snapshot([product(1, (11, True))])
        new = sw.snapshot([product(1, (11, True)), product(2, (21, False))])
        self.assertEqual(sw.diff(old, new), (["2"], []))

    def test_new_product_is_not_also_a_restock(self):
        new_pids, restocks = sw.diff({}, sw.snapshot([product(1, (11, True))]))
        self.assertEqual((new_pids, restocks), (["1"], []))

    def test_restock_only_flipped_variants(self):
        old = sw.snapshot([product(1, (11, False), (12, False), (13, True))])
        new = sw.snapshot([product(1, (11, True), (12, False), (13, True))])
        self.assertEqual(sw.diff(old, new), ([], [("1", ["11"])]))

    def test_no_change(self):
        snap = sw.snapshot([product(1, (11, True), (12, False))])
        self.assertEqual(sw.diff(snap, snap), ([], []))

    def test_selling_out_is_not_an_alert(self):
        old = sw.snapshot([product(1, (11, True))])
        new = sw.snapshot([product(1, (11, False))])
        self.assertEqual(sw.diff(old, new), ([], []))

    def test_new_in_stock_variant_counts_as_restock(self):
        old = sw.snapshot([product(1, (11, True))])
        new = sw.snapshot([product(1, (11, True), (12, True))])
        self.assertEqual(sw.diff(old, new), ([], [("1", ["12"])]))

    def test_new_out_of_stock_variant_is_ignored(self):
        old = sw.snapshot([product(1, (11, True))])
        new = sw.snapshot([product(1, (11, True), (12, False))])
        self.assertEqual(sw.diff(old, new), ([], []))


class AffiliateLinkTests(unittest.TestCase):
    URL = "https://www.snowpeak.com/products/takibi-fire-grill?variant=1&x=a b"

    def test_template_gets_fully_encoded_url(self):
        t = "https://www.avantlink.com/click.php?tt=cl&mi=111&pw=222&url={url}"
        self.assertEqual(
            sw.affiliate_link(self.URL, t),
            "https://www.avantlink.com/click.php?tt=cl&mi=111&pw=222&url="
            "https%3A%2F%2Fwww.snowpeak.com%2Fproducts%2Ftakibi-fire-grill%3Fvariant%3D1%26x%3Da%20b")

    def test_no_template_returns_plain_url(self):
        self.assertEqual(sw.affiliate_link(self.URL, ""), self.URL)

    def test_template_without_placeholder_returns_plain_url(self):
        self.assertEqual(sw.affiliate_link(self.URL, "https://www.avantlink.com/click.php?mi=1"), self.URL)

    def test_uses_env_template_by_default(self):
        with mock.patch.object(sw, "AFFILIATE_TEMPLATE", "https://aff/?u={url}"):
            self.assertEqual(sw.affiliate_link("https://a/b"), "https://aff/?u=https%3A%2F%2Fa%2Fb")


class FilterTests(unittest.TestCase):
    P = {"title": "Takibi Fire Grill L", "type": "Fireplace & Grills"}

    def check(self, **kw):
        args = dict(include_types=[], exclude_types=[], include_keywords=[], exclude_keywords=[])
        args.update(kw)
        return sw.passes_filters(self.P, **args)

    def test_no_filters_passes(self):
        self.assertTrue(self.check())

    def test_type_include_and_exclude_case_insensitive(self):
        self.assertTrue(self.check(include_types=["fireplace & grills"]))
        self.assertFalse(self.check(include_types=["tents"]))
        self.assertFalse(self.check(exclude_types=["fireplace & grills"]))

    def test_keywords(self):
        self.assertTrue(self.check(include_keywords=["takibi"]))
        self.assertFalse(self.check(include_keywords=["titanium"]))
        self.assertFalse(self.check(exclude_keywords=["grill l"]))

    def test_exclude_wins_over_include(self):
        self.assertFalse(self.check(include_types=["fireplace & grills"], exclude_keywords=["takibi"]))

    def test_env_lists_parse(self):
        with mock.patch.dict(os.environ, {"X": " Tents, Apparel ,,"}):
            self.assertEqual(sw._csv_env("X"), ["tents", "apparel"])


class BatchTests(unittest.TestCase):
    def test_ten_per_message(self):
        embeds = [{"title": "t", "fields": []} for _ in range(23)]
        self.assertEqual([len(b) for b in sw.batch_embeds(embeds)], [10, 10, 3])

    def test_char_budget(self):
        big = {"title": "x" * 256, "fields": [{"name": "n", "value": "v" * 1024}] * 2}
        batches = sw.batch_embeds([big] * 10)
        self.assertGreater(len(batches), 1)
        for b in batches:
            self.assertLessEqual(sum(sw.embed_chars(e) for e in b), sw.DISCORD_MAX_CHARS)


class RunOnceTests(unittest.TestCase):
    """End-to-end passes with the network and Discord mocked out."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            mock.patch.object(sw, "STATE_FILE", os.path.join(self.tmp.name, "state.json")),
            mock.patch.object(sw, "NOTIFY_NEW", True),
            mock.patch.object(sw, "NOTIFY_RESTOCK", True),
            mock.patch.object(sw, "POST_ON_FIRST_RUN", False),
            mock.patch.object(sw, "SHRINK_GUARD", 0.5),
        ]
        for p in self.patches:
            p.start()
        self.posted = []
        self.patches.append(mock.patch.object(sw, "post_discord",
                                                side_effect=lambda embeds, dest=None: self.posted.append(embeds)))
        self.patches[-1].start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_pass(self, catalog):
        self.posted.clear()
        with mock.patch.object(sw, "fetch_catalog", return_value=catalog):
            sw.run_once()
        return [e["title"] for batch in self.posted for e in batch]

    def state(self):
        with open(sw.STATE_FILE) as f:
            return json.load(f)["products"]

    def test_first_run_seeds_silently(self):
        self.assertEqual(self.run_pass([product(1, (11, True))]), [])
        self.assertIn("1", self.state())

    def test_disappear_then_reappear_is_restock_not_new(self):
        a = product(1, (11, True), title="Tent A")
        b = product(2, (21, True), (22, False), title="Stove B")
        self.run_pass([a, b])                                   # seed

        self.assertEqual(self.run_pass([a]), [])                # B unpublished: no alert
        kept = self.state()["2"]
        self.assertTrue(kept["gone"])
        self.assertFalse(any(v["available"] for v in kept["variants"].values()))

        self.assertEqual(self.run_pass([a]), [])                # still gone: still quiet

        self.assertEqual(self.run_pass([a, b]), ["RESTOCK: Stove B"])  # back in stock
        self.assertNotIn("gone", self.state()["2"])

    def test_reappearing_sold_out_is_silent(self):
        a = product(1, (11, True))
        b = product(2, (21, True))
        self.run_pass([a, b])
        self.run_pass([a])
        self.assertEqual(self.run_pass([a, product(2, (21, False))]), [])

    def test_filters_suppress_alerts_but_still_track(self):
        self.run_pass([product(1, (11, True))])
        with mock.patch.object(sw, "EXCLUDE_TYPES", ["apparel"]):
            alerts = self.run_pass([product(1, (11, True)), product(2, (21, True), ptype="Apparel")])
        self.assertEqual(alerts, [])
        self.assertIn("2", self.state())

    def test_shrink_guard_skips_partial_catalog_then_accepts(self):
        full = [product(i, (i * 10, True)) for i in range(1, 41)]
        self.run_pass(full)
        partial = full[:10]
        self.run_pass(partial)
        self.run_pass(partial)
        self.assertFalse(any(p.get("gone") for p in self.state().values()))  # both skipped
        self.assertEqual(self.run_pass(full), [])  # recovered: no bogus restocks

        self.run_pass(partial); self.run_pass(partial); self.run_pass(partial)
        self.assertEqual(sum(1 for p in self.state().values() if p.get("gone")), 30)  # accepted on 3rd


def priced(pid, *variants, title=None, ptype="Tents"):
    """Like product(), but variants are (variant_id, available, price[, compare_at])."""
    p = product(pid, title=title, ptype=ptype)
    p["variants"] = [{"id": v[0], "title": f"V{v[0]}", "available": v[1], "price": v[2],
                      "compare_at_price": v[3] if len(v) > 3 else None, "sku": f"SKU{v[0]}"}
                     for v in variants]
    return p


class PriceDropTests(unittest.TestCase):
    def drops(self, before, after, min_percent=5):
        return sw.price_drops(sw.snapshot(before), sw.snapshot(after), min_percent)

    def test_in_stock_drop_detected(self):
        out = self.drops([priced(1, (11, True, "100.00"))], [priced(1, (11, True, "70.00"))])
        self.assertEqual(len(out), 1)
        pid, d = out[0]
        self.assertEqual((pid, d[0][0], d[0][1], d[0][2]), ("1", "11", 100.0, 70.0))
        self.assertAlmostEqual(d[0][3], 30.0)

    def test_price_rise_and_unchanged_ignored(self):
        self.assertEqual(self.drops([priced(1, (11, True, "70.00"), (12, True, "50.00"))],
                                    [priced(1, (11, True, "100.00"), (12, True, "50.00"))]), [])

    def test_sold_out_drop_ignored(self):
        self.assertEqual(self.drops([priced(1, (11, True, "100.00"))],
                                    [priced(1, (11, False, "50.00"))]), [])

    def test_small_drop_below_threshold_ignored(self):
        self.assertEqual(self.drops([priced(1, (11, True, "100.00"))],
                                    [priced(1, (11, True, "96.00"))]), [])
        self.assertEqual(len(self.drops([priced(1, (11, True, "100.00"))],
                                        [priced(1, (11, True, "95.00"))])), 1)  # exactly 5% counts

    def test_new_products_and_new_variants_have_no_baseline(self):
        self.assertEqual(self.drops([priced(1, (11, True, "100.00"))],
                                    [priced(1, (11, True, "100.00"), (12, True, "10.00")),
                                     priced(2, (21, True, "10.00"))]), [])

    def test_bad_prices_do_not_crash(self):
        self.assertEqual(self.drops([priced(1, (11, True, None), (12, True, "abc"))],
                                    [priced(1, (11, True, "5.00"), (12, True, "1.00"))]), [])

    def test_sorted_biggest_first(self):
        out = self.drops([priced(1, (11, True, "100")), priced(2, (21, True, "100"))],
                         [priced(1, (11, True, "90")), priced(2, (21, True, "50"))])
        self.assertEqual([pid for pid, _ in out], ["2", "1"])

    def test_embed_shows_was_now_and_regular_price(self):
        before = sw.snapshot([priced(1, (11, True, "99.95", "99.95"), title="Titanium Mug")])
        after = sw.snapshot([priced(1, (11, True, "69.96", "99.95"), title="Titanium Mug")])
        (pid, d), = sw.price_drops(before, after, 5)
        e = sw.build_drop_embed(after[pid], d)
        self.assertEqual(e["title"], "PRICE DROP -30%: Titanium Mug")
        values = {f["name"]: f["value"] for f in e["fields"]}
        self.assertIn("$99.95 -> **$69.96** (-30%)", values["Price dropped"])
        self.assertEqual(values["Regular price"], "$99.95")

    def test_old_state_without_compare_at_still_works(self):
        old = sw.snapshot([priced(1, (11, True, "100"))])
        for v in old["1"]["variants"].values():
            del v["compare_at"]  # state saved before this feature existed
        new = sw.snapshot([priced(1, (11, True, "80"))])
        (pid, d), = sw.price_drops(old, new, 5)
        self.assertNotIn("Regular price", [f["name"] for f in sw.build_drop_embed(new[pid], d)["fields"]])


class PriceDropRunOnceTests(RunOnceTests):
    """run_once() with the price-drop flag. Inherits the mocked state/Discord setup."""

    def setUp(self):
        super().setUp()
        for p in (mock.patch.object(sw, "NOTIFY_PRICE_DROP", True),
                  mock.patch.object(sw, "PRICE_DROP_MIN_PERCENT", 5.0),
                  mock.patch.object(sw, "PRICE_DROP_MAX_ALERTS", 10)):
            p.start()
            self.patches.append(p)

    def test_drop_alerts_when_flag_on(self):
        self.run_pass([priced(1, (11, True, "100"), title="Stove")])
        self.assertEqual(self.run_pass([priced(1, (11, True, "70"), title="Stove")]),
                         ["PRICE DROP -30%: Stove"])
        self.assertEqual(self.run_pass([priced(1, (11, True, "70"), title="Stove")]), [])  # once only

    def test_flag_off_by_default(self):
        env = {k: v for k, v in os.environ.items() if k != "NOTIFY_PRICE_DROP"}
        out = subprocess.run([sys.executable, "-c", "import snowpeak_watch as s; print(s.NOTIFY_PRICE_DROP)"],
                             cwd=os.path.dirname(os.path.abspath(sw.__file__)), env=env,
                             capture_output=True, text=True, check=True).stdout.strip()
        self.assertEqual(out, "False")

    def test_flag_off_sends_no_drop_alerts(self):
        with mock.patch.object(sw, "NOTIFY_PRICE_DROP", False):
            self.run_pass([priced(1, (11, True, "100"))])
            self.assertEqual(self.run_pass([priced(1, (11, True, "50"))]), [])

    def test_restock_at_lower_price_is_one_alert(self):
        self.run_pass([priced(1, (11, False, "100"), (12, True, "100"), title="Tent")])
        alerts = self.run_pass([priced(1, (11, True, "60"), (12, True, "60"), title="Tent")])
        self.assertEqual(alerts, ["RESTOCK: Tent"])

    def test_filters_apply_to_drops(self):
        self.run_pass([priced(1, (11, True, "100"), ptype="Apparel")])
        with mock.patch.object(sw, "EXCLUDE_TYPES", ["apparel"]):
            self.assertEqual(self.run_pass([priced(1, (11, True, "50"), ptype="Apparel")]), [])

    def test_storewide_sale_is_capped_with_summary(self):
        self.run_pass([priced(i, (i * 10, True, "100")) for i in range(1, 31)])
        alerts = self.run_pass([priced(i, (i * 10, True, str(100 - i))) for i in range(1, 31)])
        # Product i is cut by i%; 1-4% are below the 5% threshold, leaving 26 drops.
        self.assertEqual(len(alerts), 11)                           # 10 biggest + 1 summary
        self.assertEqual(alerts[0], "PRICE DROP -30%: Product 30")  # biggest first
        self.assertEqual(alerts[9], "PRICE DROP -21%: Product 21")
        self.assertEqual(alerts[-1], "...and 16 more price drops on Snow Peak")

    def test_turning_flag_on_has_no_backlog(self):
        with mock.patch.object(sw, "NOTIFY_PRICE_DROP", False):
            self.run_pass([priced(1, (11, True, "100"))])
            self.run_pass([priced(1, (11, True, "50"))])   # dropped while flag was off
        self.assertEqual(self.run_pass([priced(1, (11, True, "50"))]), [])


TWO_SERVERS = {
    "DESTINATIONS": "campgoodlife, campsabado",
    "AFFILIATE_TEMPLATE": "https://aff.example/?url={url}",
    "CAMPGOODLIFE_DISCORD_WEBHOOK_URL": "https://discord.example/goodlife",
    "CAMPGOODLIFE_ROLE_PING": "<@&111>",
    "CAMPSABADO_DISCORD_WEBHOOK_URL": "https://discord.example/sabado",
    "CAMPSABADO_NOTIFY_PRICE_DROP": "1",
    "CAMPSABADO_EXCLUDE_TYPES": "Apparel",
}


class DestinationConfigTests(unittest.TestCase):
    def test_no_destinations_uses_unprefixed_settings(self):
        with mock.patch.object(sw, "WEBHOOK", "https://discord.example/x"):
            (d,) = sw.load_destinations({})
        self.assertEqual((d.name, d.webhook), ("default", "https://discord.example/x"))

    def test_two_destinations(self):
        with mock.patch.object(sw, "NOTIFY_PRICE_DROP", False), \
             mock.patch.object(sw, "AFFILIATE_TEMPLATE", ""):
            good, sab = sw.load_destinations(TWO_SERVERS)
        self.assertEqual((good.name, sab.name), ("campgoodlife", "campsabado"))
        self.assertEqual(good.webhook, "https://discord.example/goodlife")
        self.assertEqual(sab.webhook, "https://discord.example/sabado")
        self.assertEqual((good.role_ping, sab.role_ping), ("<@&111>", ""))
        self.assertEqual((good.notify_price_drop, sab.notify_price_drop), (False, True))
        self.assertEqual((good.exclude_types, sab.exclude_types), ([], ["apparel"]))

    def test_unprefixed_settings_are_shared_defaults(self):
        env = dict(TWO_SERVERS, AFFILIATE_TEMPLATE="https://shared/?u={url}",
                   CAMPSABADO_AFFILIATE_TEMPLATE="https://own/?u={url}")
        with mock.patch.object(sw, "AFFILIATE_TEMPLATE", "https://shared/?u={url}"):
            good, sab = sw.load_destinations(env)
        self.assertEqual(good.affiliate_template, "https://shared/?u={url}")
        self.assertEqual(sab.affiliate_template, "https://own/?u={url}")

    def test_webhook_and_role_ping_never_fall_back(self):
        env = {"DESTINATIONS": "a,b", "A_DISCORD_WEBHOOK_URL": "https://discord.example/a"}
        with mock.patch.object(sw, "WEBHOOK", "https://discord.example/shared"), \
             mock.patch.object(sw, "ROLE_PING", "<@&999>"):
            a, b = sw.load_destinations(env)
        self.assertEqual(a.webhook, "https://discord.example/a")
        self.assertEqual(b.webhook, "")   # dry-run, not the shared/other server's webhook
        self.assertEqual((a.role_ping, b.role_ping), ("", ""))

    def test_names_with_dashes_become_valid_prefixes(self):
        self.assertEqual(sw.env_prefix("camp-good.life"), "CAMP_GOOD_LIFE_")


class MultiDestinationRunTests(unittest.TestCase):
    """One fetch and one diff per pass, alerts tailored per destination."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sent = {}
        self.patches = [
            mock.patch.object(sw, "STATE_FILE", os.path.join(self.tmp.name, "state.json")),
            mock.patch.object(sw, "POST_ON_FIRST_RUN", False),
            mock.patch.object(sw, "SHRINK_GUARD", 0.5),
            mock.patch.object(sw, "NOTIFY_PRICE_DROP", False),
            mock.patch.object(sw, "PRICE_DROP_MIN_PERCENT", 5.0),
            mock.patch.object(sw, "post_discord", side_effect=self.fake_post),
        ]
        for p in self.patches:
            p.start()
        self.dests = sw.load_destinations(TWO_SERVERS)
        self.fetches = 0

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def fake_post(self, embeds, dest):
        self.sent.setdefault(dest.name, []).extend(e["title"] for e in embeds)

    def run_pass(self, catalog):
        self.sent = {}

        def fetch():
            self.fetches += 1
            return catalog

        with mock.patch.object(sw, "fetch_catalog", side_effect=fetch):
            sw.run_once(self.dests)
        return self.sent

    def test_one_fetch_serves_both(self):
        self.run_pass([priced(1, (11, True, "100"))])
        sent = self.run_pass([priced(1, (11, True, "100")), priced(2, (21, True, "50"), title="Mug")])
        self.assertEqual(self.fetches, 2)  # one per pass, not one per destination
        self.assertEqual(sent, {"campgoodlife": ["NEW: Mug"], "campsabado": ["NEW: Mug"]})

    def test_price_drop_flag_and_filters_are_per_destination(self):
        cat = [priced(1, (11, True, "100"), title="Stove"),
               priced(2, (21, True, "100"), title="Jacket", ptype="Apparel")]
        self.run_pass(cat)
        sent = self.run_pass([priced(1, (11, True, "70"), title="Stove"),
                              priced(2, (21, True, "50"), title="Jacket", ptype="Apparel")])
        self.assertNotIn("campgoodlife", sent)                      # price drops off there
        self.assertEqual(sent["campsabado"], ["PRICE DROP -30%: Stove"])  # Apparel excluded there

    def test_each_destination_gets_its_own_affiliate_link(self):
        env = dict(TWO_SERVERS, CAMPSABADO_AFFILIATE_TEMPLATE="https://sabado.aff/?u={url}")
        with mock.patch.object(sw, "AFFILIATE_TEMPLATE", "https://aff.example/?url={url}"):
            dests = sw.load_destinations(env)
        links = {d.name: sw.build_embed("new", sw.snapshot([product(1)])["1"],
                                        template=d.affiliate_template)["url"] for d in dests}
        self.assertTrue(links["campgoodlife"].startswith("https://aff.example/?url=https%3A"))
        self.assertTrue(links["campsabado"].startswith("https://sabado.aff/?u=https%3A"))

    def test_one_failing_destination_does_not_block_the_other(self):
        def flaky(embeds, dest):
            if dest.name == "campgoodlife":
                raise RuntimeError("boom")
            self.fake_post(embeds, dest)

        self.run_pass([priced(1, (11, False, "100"), title="Tent")])
        with mock.patch.object(sw, "post_discord", side_effect=flaky):
            sent = self.run_pass([priced(1, (11, True, "100"), title="Tent")])
        self.assertEqual(sent, {"campsabado": ["RESTOCK: Tent"]})
        self.assertTrue(json.load(open(sw.STATE_FILE))["products"]["1"]["variants"]["11"]["available"])

    def test_lifecycle_goes_to_every_destination(self):
        calls = []
        with mock.patch.object(sw, "post_status",
                               side_effect=lambda t, desc, c, hook, name: calls.append((name, desc))):
            sw.announce_online(False, self.dests)
            sw.announce_offline("received SIGTERM", self.dests)
        self.assertEqual([n for n, _ in calls], ["campgoodlife", "campsabado"] * 2)
        self.assertIn("price drops", calls[1][1])      # campsabado's online message
        self.assertNotIn("price drops", calls[0][1])   # campgoodlife's


class LifecycleTests(unittest.TestCase):
    """Online/offline status messages around main()'s poll loop."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        state_file = os.path.join(self.tmp.name, "state.json")
        self.statuses = []
        self.patches = [
            mock.patch.object(sw, "STATE_FILE", state_file),
            mock.patch.object(sw, "RUNNING_MARKER", state_file + ".running"),
            mock.patch.object(sw, "NOTIFY_LIFECYCLE", True),
            mock.patch.object(sw, "run_once"),
            mock.patch.object(sw, "install_signal_handlers"),
            mock.patch.object(sw.signal, "signal"),  # don't leave the test process ignoring Ctrl-C
            mock.patch.object(sw, "post_status",
                              side_effect=lambda title, desc, color, *a: self.statuses.append((title, desc))),
            mock.patch.object(sys, "argv", ["snowpeak_watch.py"]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_main_until(self, signame="SIGTERM", polls=1):
        """Run main(); the signal 'arrives' during the sleep after `polls` passes."""
        calls = {"n": 0}

        def fake_sleep(_seconds):
            calls["n"] += 1
            if calls["n"] >= polls:
                raise sw.Shutdown(signame)

        with mock.patch.object(sw.time, "sleep", side_effect=fake_sleep):
            sw.main()

    def test_online_then_offline_on_sigterm(self):
        self.run_main_until("SIGTERM")
        self.assertEqual([t for t, _ in self.statuses],
                         ["Snow Peak watch is online", "Snow Peak watch is going offline"])
        self.assertIn("SIGTERM", self.statuses[1][1])
        self.assertNotIn("did not shut down cleanly", self.statuses[0][1])
        self.assertFalse(os.path.exists(sw.RUNNING_MARKER))  # clean exit clears the marker

    def test_restart_after_clean_stop_is_not_flagged(self):
        self.run_main_until()
        self.statuses.clear()
        self.run_main_until()
        self.assertNotIn("did not shut down cleanly", self.statuses[0][1])

    def test_leftover_marker_reports_unclean_previous_run(self):
        with open(sw.RUNNING_MARKER, "w") as f:
            f.write("123")  # what a crash / SIGKILL leaves behind
        self.run_main_until()
        self.assertIn("did not shut down cleanly", self.statuses[0][1])

    def test_poll_errors_do_not_trigger_offline(self):
        sw.run_once.side_effect = RuntimeError("network down")
        self.run_main_until(polls=3)
        self.assertEqual(sw.run_once.call_count, 3)
        self.assertEqual(len(self.statuses), 2)  # online + offline only, at the very end

    def test_disabled(self):
        with mock.patch.object(sw, "NOTIFY_LIFECYCLE", False):
            self.run_main_until()
        self.assertEqual(self.statuses, [])

    def test_once_mode_posts_no_status(self):
        with mock.patch.object(sys, "argv", ["snowpeak_watch.py", "--once"]):
            sw.main()
        self.assertEqual(self.statuses, [])
        sw.run_once.assert_called_once()

    def test_signal_handler_raises_shutdown_past_except_exception(self):
        with self.assertRaises(sw.Shutdown) as cm:
            try:
                sw._on_signal(sw.signal.SIGTERM, None)
            except Exception:  # what the poll loop catches
                self.fail("Shutdown must not be an Exception subclass")
        self.assertEqual(cm.exception.signame, "SIGTERM")


class PostStatusTests(unittest.TestCase):
    def test_payload_never_pings(self):
        sent = []

        class Resp:
            def close(self):
                pass

        def fake_urlopen(req, timeout):
            sent.append(json.loads(req.data))
            return Resp()

        with mock.patch.object(sw, "WEBHOOK", "https://discord.example/hook"), \
             mock.patch.object(sw, "ROLE_PING", "<@&1>"), \
             mock.patch.object(sw.urllib.request, "urlopen", side_effect=fake_urlopen):
            sw.post_status("t", "d", 1)
        self.assertEqual(sent[0]["allowed_mentions"], {"parse": []})
        self.assertNotIn("content", sent[0])

    def test_network_failure_does_not_raise(self):
        with mock.patch.object(sw, "WEBHOOK", "https://discord.example/hook"), \
             mock.patch.object(sw.urllib.request, "urlopen",
                               side_effect=sw.urllib.error.URLError("down")):
            sw.post_status("t", "d", 1)  # must not raise during shutdown


if __name__ == "__main__":
    unittest.main()
