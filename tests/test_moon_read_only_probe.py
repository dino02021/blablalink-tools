from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock

from lib.jobs.moon_read_only_probe import check_moon_roster, moon_account


class AccountTest(TestCase):
    def test_selects_single_explicit_moon(self):
        self.assertEqual(moon_account([dict(union_id="other", username="x"),
                                      dict(union_id=3097, username="moon")]), "moon")

    def test_ambiguous_or_absent_never_falls_back(self):
        row = dict(union_id="3097", username="moon")
        for entries in (None, [], [row, row], [dict(union_id=3097, username=" ")],
                        [dict(union_id=9999, username="default")]):
            with self.subTest(entries=entries):
                self.assertIsNone(moon_account(entries))


class RosterTest(IsolatedAsyncioTestCase):
    async def test_31_and_32_are_valid_counts_without_identity_in_output(self):
        for n in (31, 32):
            read_identity = AsyncMock(return_value=("3097", "not-reported", "region"))
            rows = [dict(member_id=f"private-{i}", nickname="not-reported") for i in range(n)]
            read_roster = AsyncMock(return_value=("3097", rows))
            out = await check_moon_roster(None, read_identity=read_identity, read_roster=read_roster)
            self.assertEqual((out["state"], out["members"], out["unique_ids"], out["source_reads"]),
                             ("roster_read", n, n, 2))
            self.assertEqual(set(out), {"state", "members", "unique_ids", "elapsed_ms", "source_reads"})
            read_roster.assert_awaited_once_with(None, guild_id="3097", nikke_area_id="region")

    async def test_wrong_alliance_never_reads_roster(self):
        identity, roster = AsyncMock(return_value=("other", "hidden", "region")), AsyncMock()
        out = await check_moon_roster(None, read_identity=identity, read_roster=roster)
        self.assertEqual(out["state"], "wrong_alliance")
        roster.assert_not_awaited()

    async def test_missing_identity_never_reads_roster(self):
        identity, roster = AsyncMock(return_value=(None, None, None)), AsyncMock()
        out = await check_moon_roster(None, read_identity=identity, read_roster=roster)
        self.assertEqual(out["state"], "identity_unconfirmed")
        roster.assert_not_awaited()

    async def test_ambiguous_partial_or_oversized_roster_is_never_verified(self):
        for rows in ([], [{}], [{"member_id": "a"}, {"member_id": "a"}],
                     [dict(member_id=str(i)) for i in range(33)]):
            out = await check_moon_roster(None, read_identity=AsyncMock(return_value=("3097", "", "r")),
                                           read_roster=AsyncMock(return_value=("3097", rows)))
            self.assertEqual(out["state"], "roster_unconfirmed")

    async def test_mismatched_response_alliance_is_held(self):
        out = await check_moon_roster(None, read_identity=AsyncMock(return_value=("3097", "", "r")),
                                       read_roster=AsyncMock(return_value=("other", [{"member_id": "a"}])))
        self.assertEqual(out["state"], "roster_unconfirmed")

    async def test_exception_is_not_echoed_and_no_retry(self):
        read = AsyncMock(side_effect=RuntimeError("private"))
        out = await check_moon_roster(None, read_identity=read, read_roster=AsyncMock())
        self.assertEqual(out["state"], "read_unconfirmed")
        self.assertNotIn("private", str(out))
        read.assert_awaited_once()
