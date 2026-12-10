import sqlite3
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lib.jobs.moon_shadow_direct import direct_target
from lib.jobs.moon_shadow_transport import moon_shadow_target_from_actions
from lib.jobs.nikke_pipeline import _run_nikke_pipeline

ENV = dict(BLABLALINK_MOON_D1_ONCE="true", BLABLALINK_MOON_D1_ONCE_ENABLED="1",
           GITHUB_ACTIONS="true", GITHUB_EVENT_NAME="workflow_dispatch",
           GITHUB_REF="refs/heads/main", GITHUB_REPOSITORY="dino02021/blablalink-tools",
           GITHUB_ACTOR="dino02021",
           GITHUB_WORKFLOW_REF="dino02021/blablalink-tools/.github/workflows/nikke_pipeline_run.yml@refs/heads/main",
           BLABLALINK_MOON_D1_ACCOUNT_ID="a"*32,
           BLABLALINK_MOON_D1_DATABASE_ID="01234567-abcd-abcd-abcd-0123456789ab",
           BLABLALINK_MOON_D1_API_TOKEN="test-only-"+"x"*30,
           BLABLALINK_MOON_SHADOW_UNION_ID="101", BLABLALINK_MOON_SHADOW_SHEET_ID="fixture-book",
           GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1")
CFG = dict(scope="single", account=None, member_id=None, member_sheet_id=None,
           require_member_report_receipt=False)

class DirectTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript((Path(__file__).resolve().parents[1]/"docs/healthcheck-shadow-direct.sql").read_text())
        self.calls = []
        self.rows = [{"player": str(1000+i), "synchroLevel": i+1} for i in range(32)]

    def query(self, endpoint, token, sql, params):
        self.assertIn(ENV["BLABLALINK_MOON_D1_DATABASE_ID"], endpoint)
        self.assertEqual(token, ENV["BLABLALINK_MOON_D1_API_TOKEN"])
        step = "write" if sql.startswith("WITH candidate") else "preflight" if sql.startswith("SELECT 1 ") else "readback"
        self.calls.append(step)
        with self.db:
            return [dict(row) for row in self.db.execute(sql, params).fetchall()]

    def pipeline(self, env=ENV, *, good_sheet=True, count=32, guild="101",
                 mapping="fixture-book", source_set="same"):
        target = direct_target(env, query=self.query)
        def download(**kw):
            self.calls.append(("download",kw["account"]))
            ids = [r["player"] for r in self.rows]
            if source_set != "same":
                ids[-1] = "9999"
            return SimpleNamespace(ok=True, stats={"ok_count":count,"total_count":32},
                     outputs={"guild_id":guild,"files":[str(i) for i in range(count)],
                              "_moon_shadow_rows":self.rows[:count],
                              "expected_members":[{"member_id":i} for i in ids]})
        def upload(**kw):
            self.calls.append(("sheet",kw["account"]))
            self.assertEqual(kw["expected_union_id"],"101")
            return SimpleNamespace(ok=good_sheet, stats={"ok_count":32,"total_count":32},
                     outputs={"sheet_id":kw["sheet_id"]})
        mod = "lib.jobs.nikke_pipeline."
        with (patch(mod+"_resolve_member_route",return_value=("101","moon")),
              patch(mod+"_resolve_accounts",side_effect=AssertionError("must not enumerate other accounts")),
              patch(mod+"load_healthcheck_snapshot",return_value=object()),
              patch(mod+"resolve_character_sheet_target",return_value=(mapping,"fixture")),
              patch(mod+"run_nikke_batch_download",side_effect=download),
              patch(mod+"run_nikke_upload",side_effect=upload)):
            return _run_nikke_pipeline("single",None,None,moon_shadow_target=target)

    def test_gate_closed_with_disabled_replay_scheduler_default_and_wrong_shape(self):
        self.assertIsNotNone(moon_shadow_target_from_actions(environ=ENV, **CFG))
        for key, value in [("BLABLALINK_MOON_D1_ONCE","false"),("BLABLALINK_MOON_D1_ONCE_ENABLED","0"),
                           ("GITHUB_RUN_ATTEMPT","2"),("SCHEDULER_JOB_NAME","regular"),
                           ("SCHEDULER_SOURCE","cloudflare"),("VERIFY_PARALLEL_READ","true"),
                           ("GITHUB_REF","refs/heads/test"),("GITHUB_ACTOR","other"),
                           ("GITHUB_WORKFLOW_REF","other")]:
            self.assertIsNone(moon_shadow_target_from_actions(environ={**ENV,key:value}, **CFG), key)
        for changes in [dict(scope="all"),dict(account="star"),dict(member_id="123"),dict(member_sheet_id="other")]:
            self.assertIsNone(moon_shadow_target_from_actions(environ=ENV, **{**CFG,**changes}))

    def test_one_cohort_writes_after_sheet_and_reads_back(self):
        self.assertTrue(self.pipeline().ok)
        self.assertEqual(self.calls, ["preflight",("download","moon"),("sheet","moon"),"write","readback"])
        self.assertEqual(tuple(self.db.execute("SELECT count(*),count(DISTINCT batch_id) FROM healthcheck_shadow_latest").fetchone()),(32,1))
        self.calls.clear()
        self.assertFalse(self.pipeline({**ENV,"GITHUB_RUN_ID":"124"}).ok)
        self.assertEqual(self.calls,["preflight"])

    def test_wrong_union_partial_mismatch_and_failed_legacy_never_write_d1(self):
        for case in [dict(count=31),dict(guild="999"),dict(mapping="other"),dict(source_set="mismatch"),dict(good_sheet=False)]:
            self.calls.clear()
            self.assertFalse(self.pipeline(**case).ok)
            self.assertNotIn("write",self.calls)
            self.assertEqual(("sheet","moon") in self.calls,case=={"good_sheet":False})

    def test_failed_write_has_no_partial_snapshot(self):
        self.db.execute("""CREATE TRIGGER fail_end BEFORE INSERT ON healthcheck_shadow_latest
                         WHEN NEW.row_number=32 BEGIN SELECT RAISE(ABORT,'test'); END""")
        self.assertFalse(self.pipeline().ok)
        self.assertEqual(self.db.execute("SELECT count(*) FROM healthcheck_shadow_latest").fetchone()[0],0)
        self.assertEqual(self.calls,["preflight",("download","moon"),("sheet","moon"),"write"])

    def test_existing_batch_cannot_be_overwritten_by_an_independent_writer(self):
        self.assertTrue(self.pipeline().ok)
        other = direct_target({**ENV,"GITHUB_RUN_ID":"124"}, query=self.query)
        self.assertFalse(other.enqueue({"scope":"moon","unionId":"101","spreadsheetId":"fixture-book",
                                        "batchId":other.batch_id,"members":self.rows}))
        self.assertEqual(tuple(self.db.execute("SELECT count(*),min(run_number),max(run_number) FROM healthcheck_shadow_latest").fetchone()),(32,123,123))


    def test_ambiguous_readback_is_not_green_and_blocks_new_collection(self):
        working_query = self.query
        def wrong_readback(endpoint, token, sql, params):
            result = working_query(endpoint, token, sql, params)
            if sql.startswith("SELECT row_number"):
                result[0]["payload"] = "{}"
            return result
        self.query = wrong_readback
        self.assertFalse(self.pipeline().ok)
        self.assertEqual(self.db.execute("SELECT count(*) FROM healthcheck_shadow_latest").fetchone()[0],32)
        self.calls.clear()
        self.assertFalse(self.pipeline().ok)
        self.assertEqual(self.calls,["preflight"])
