import html
import json
import os
import subprocess
import unittest
from unittest.mock import MagicMock, patch

import httpx
import yaml

from src import main, pusher
from src.config import AppConfig, GlobalSettings
from src.models import Item


def config(**kwargs):
    return AppConfig([], GlobalSettings(max_content_length=200, max_push_per_run=35),
                     "test-only-token", ["UID_test"], **kwargs)


def response(code=1000, recipients=None):
    return httpx.Response(
        200, request=httpx.Request("POST", pusher.API_URL),
        json={"code": code, "data": recipients if recipients is not None else [
            {"uid": "UID_test", "code": 1000}
        ]},
    )


def large_items(char="汉"):
    return [Item("s", f"Headline {i}", f"https://example.com/{i}",
                 f"<p>{char * 16_000}</p>", "tech") for i in range(3)]


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.post = self.enterContext(patch.object(pusher.httpx, "post"))
        self.post.return_value = response()
        self.enterContext(patch.object(pusher.time, "sleep"))

    def test_utf8_budget_and_character_budget(self):
        for char, count in [("汉", 3), ("a", 2)]:
            with self.subTest(char=char):
                self.post.reset_mock()
                items = large_items(char)
                self.assertEqual(pusher.push(config(), items), items)
                self.assertEqual(self.post.call_count, count)
                bodies = [call.kwargs["json"]["content"] for call in self.post.call_args_list]
                for body in bodies:
                    self.assertLessEqual(len(body.encode("utf-8")), pusher.BODY_MAX_BYTES)
                    self.assertLessEqual(len(body), pusher.BODY_MAX_CHARS)
                    self.assertEqual(body.count("<p>"), body.count("</p>"))
                for item in items:
                    self.assertEqual(sum(f'href="{item.url}"' in b for b in bodies), 1)

    def test_single_oversized_summary_preserves_title_and_link(self):
        item = Item("源", "标题 <&>", "https://example.com/?a=1&b=2",
                    "<p>" + "汉" * 30_000 + "</p>")
        self.assertEqual(pusher.push(config(), [item]), [item])
        body = self.post.call_args.kwargs["json"]["content"]
        self.assertIn(html.escape(item.title), body)
        self.assertIn(html.escape(item.url), body)
        self.assertNotIn("<p>", body)
        self.assertTrue(pusher._fits(body))

    def test_unshippable_url_does_not_block_other_cards(self):
        huge = Item("s", "long URL", "https://example.com/" + "a" * 40_000)
        valid = Item("s", "regular", "https://example.com/normal")
        self.assertEqual(pusher.push(config(), [huge, valid]), [valid])
        self.post.assert_called_once()

    def test_rejected_or_missing_uid_is_not_accepted(self):
        cfg = config()
        cfg.wxpusher_uids.append("UID_missing")
        for recipients in [
            [{"uid": "UID_test", "code": 1000}, {"uid": "UID_missing", "code": 1001}],
            [{"uid": "UID_test", "code": 1000}],
            [],
        ]:
            with self.subTest(recipients=recipients):
                self.post.return_value = response(recipients=recipients)
                self.assertEqual(pusher.push(cfg, large_items()[:1]), [])
        self.post.return_value = response(recipients=[
            {"uid": "UID_test", "code": 1000}, {"uid": "UID_missing", "code": 1000}
        ])
        self.assertEqual(len(pusher.push(cfg, large_items()[:1])), 1)

    def run_main(self, items, cfg, expected_status):
        store = MagicMock()
        store.filter_new.return_value = items
        with (
            patch.object(main, "load_config", return_value=cfg),
            patch.object(main, "collect_all", return_value=items),
            patch.object(main, "summarize_all"),
            patch.object(main, "SeenStore", return_value=store),
            patch.object(main.dashboard, "update") as dashboard,
        ):
            self.assertEqual(main.main(), expected_status)
        dashboard.assert_called_once_with(items)
        return store

    def test_main_preserves_only_accepted_batches_when_one_fails(self):
        items = large_items()
        self.post.side_effect = [response(), response(1001), response()]
        store = self.run_main(items, config(), main.DELIVERY_FAILED)
        store.mark_seen.assert_called_once_with([items[0], items[2]])
        store.save.assert_called_once()

    def test_main_total_rejection_leaves_ledger_unchanged(self):
        self.post.return_value = response(1001)
        store = self.run_main(large_items()[:1], config(), main.DELIVERY_FAILED)
        store.mark_seen.assert_not_called()
        store.save.assert_not_called()

    def test_main_full_acceptance(self):
        items = large_items()
        store = self.run_main(items, config(), 0)
        store.mark_seen.assert_called_once_with(items)
        store.save.assert_called_once()

    def test_main_dry_run_does_not_send_or_write_ledger(self):
        store = self.run_main(large_items(), config(dry_run=True), 0)
        self.post.assert_not_called()
        store.mark_seen.assert_not_called()
        store.save.assert_not_called()

    @unittest.skipUnless(os.environ.get("INFOBOT_REPLAY_DEC2"), "requires original Git archive")
    def test_original_dec2_replay(self):
        sha = "d28e8c8277d4b45f1dd395044d1361933001a02b"

        def pinned(path):
            return subprocess.check_output(["git", "show", f"{sha}:{path}"], text=True, encoding="utf-8")

        sources = yaml.safe_load(pinned("sources.yaml"))["sources"]
        rank = {source["name"]: i for i, source in enumerate(sources)}
        rows = [r for r in json.loads(pinned("docs/items.json"))["items"]
                if r["fetched_at"].startswith("2026-12-02")]
        rows.sort(key=lambda r: (rank[r["source"]], r["fetched_at"]))
        items = [Item(**{k: r[k] for k in ("source", "title", "url", "summary", "category")})
                 for r in rows]
        self.assertEqual(len(items), 29)
        old_html = pusher._truncate(pusher._render_html(pusher._group_by_category(items), 200), 30_000)
        self.assertEqual(len(old_html.encode("utf-8")), 66_534)
        self.assertEqual(pusher.push(config(), items), items)
        bodies = [call.kwargs["json"]["content"] for call in self.post.call_args_list]
        self.assertEqual(len(bodies), 2)
        for body in bodies:
            self.assertTrue(pusher._fits(body))
        for item in items:
            self.assertEqual(sum(f'href="{html.escape(item.url)}"' in b for b in bodies), 1)
        print("Dec 2 replay:", [(len(b), len(b.encode("utf-8"))) for b in bodies])
