"""The aggregator's shard-count propagation stays in one bucket generation (#863, #876).

A stream record of a doubling can be handled after its bucket was collapsed or
replaced (ADR-157): the event source batches for seconds, and a failed batch is
redriven later still. Every write the propagation makes is therefore pinned on
the generation shard 0's ``NewImage`` carries, a sibling of another generation
takes no part in the plan of a clone, and a shard 0 that has left that
generation ends the propagation.
"""

from unittest.mock import patch

import pytest

from zae_limiter_aggregator.processor import propagate_shard_count

from .test_processor import (
    MOVE_ENTITY,
    MOVE_NS,
    MOVE_RESOURCE,
    TUE_1400,
    _doubling_record,
    _moto_table,
    _must,
    _put_quota_shard,
    _stored,
)

GEN = TUE_1400 - 3_600_000
"""The generation of the bucket the doubling was made in."""

OTHER = {"newer": GEN + 1, "older": GEN - 1, "unstamped": None}
"""A sibling's generation that is not the record's."""


def _shard_key(shard: int) -> dict:
    return {"PK": f"{MOVE_NS}/BUCKET#{MOVE_ENTITY}#{MOVE_RESOURCE}#{shard}", "SK": "#STATE"}


class TestPathOneStaysInTheRecordsGeneration:
    """Path 1 raises a sibling's count only in the generation of shard 0's image."""

    @pytest.mark.parametrize("sibling", OTHER)
    def test_a_sibling_of_another_generation_is_left_alone(self, mock_dynamodb, sibling) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2, sgen=GEN)
        _put_quota_shard(table, 1, tk=400_000, shard_count=2, sgen=OTHER[sibling])

        propagate_shard_count(table, _doubling_record(table, 2), TUE_1400)

        shard_1 = _must(table, 1)
        assert shard_1["shard_count"] == 2
        assert "b_rpd_gc" not in shard_1, "no grant size frozen onto another bucket's shard"

    def test_a_sibling_of_the_records_generation_is_raised_and_frozen(self, mock_dynamodb) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2, sgen=GEN)
        _put_quota_shard(table, 1, tk=400_000, shard_count=2, sgen=GEN)

        propagate_shard_count(table, _doubling_record(table, 2), TUE_1400)

        shard_1 = _must(table, 1)
        assert shard_1["shard_count"] == 4
        assert shard_1["b_rpd_gc"] == 2

    def test_an_image_with_no_generation_is_generation_0(self, mock_dynamodb) -> None:
        """A bucket written before v0.19.0 carries no ``sgen``: its siblings do
        not either, and a sibling that does carry one is not its own."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2)
        _put_quota_shard(table, 1, tk=400_000, shard_count=2)
        _put_quota_shard(table, 2, tk=0, shard_count=2, sgen=GEN)

        propagate_shard_count(table, _doubling_record(table, 3), TUE_1400)

        assert _must(table, 1)["shard_count"] == 4
        assert _must(table, 2)["shard_count"] == 2

    @pytest.mark.parametrize("sibling", OTHER)
    def test_the_plain_stamp_is_pinned_when_the_sibling_read_failed(
        self, mock_dynamodb, sibling
    ) -> None:
        """Without the read nothing filters the siblings: the write's own pin
        is what keeps the stamp off another generation's shard."""
        from botocore.exceptions import ClientError

        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2, sgen=GEN)
        _put_quota_shard(table, 1, tk=400_000, shard_count=2, sgen=OTHER[sibling])
        _put_quota_shard(table, 2, tk=0, shard_count=2, sgen=GEN)
        record = _doubling_record(table, 3)
        error = ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "no"}},
            "GetItem",
        )

        with patch.object(table, "get_item", side_effect=error):
            assert propagate_shard_count(table, record, TUE_1400) == 1

        assert _must(table, 1)["shard_count"] == 2
        assert _must(table, 2)["shard_count"] == 4


class TestACloneIsPlannedInTheRecordsGeneration:
    """Path 2 funds a clone only from siblings of the generation of shard 0's image."""

    @pytest.mark.parametrize("sibling", OTHER)
    def test_a_sibling_of_another_generation_covers_no_slot_and_donates_nothing(
        self, mock_dynamodb, sibling
    ) -> None:
        """Shard 1's grant at count 2 would cover slot 3 were it this bucket's.
        It is another bucket's shard: slot 3 is nobody's, so its clone is a
        fresh share, and shard 1 keeps every token."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2, sgen=GEN)
        _put_quota_shard(table, 1, tk=500_000, shard_count=2, b_rpd_gc=2, sgen=OTHER[sibling])

        propagate_shard_count(table, _doubling_record(table, 2), TUE_1400)

        shard_1 = _must(table, 1)
        assert (shard_1["b_rpd_tk"], shard_1["shard_count"]) == (500_000, 2)
        clone = _must(table, 3)
        assert (clone["b_rpd_tk"], clone["b_rpd_gc"], clone["sgen"]) == (250_000, 4, GEN)
        # Slot 2 is shard 0's: a move, as before.
        assert _must(table, 2)["b_rpd_tk"] == 250_000
        assert _must(table, 0)["b_rpd_tk"] == 250_000

    def test_a_donor_that_left_the_generation_cancels_the_clone(self, mock_dynamodb) -> None:
        """The donor's debit is pinned on the generation it was read at: one
        replaced between the read and the write is not debited, and the clone
        is left to the client."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=0, shard_count=4, b_rpd_gc=2, sgen=GEN)
        _put_quota_shard(table, 1, tk=500_000, shard_count=2, b_rpd_gc=2, sgen=GEN)
        real = table.meta.client.transact_write_items
        replaced: list[int] = []

        def donor_replaced_first(**kwargs):
            if not replaced:
                replaced.append(1)
                table.update_item(
                    Key=_shard_key(1),
                    UpdateExpression="SET sgen = :g",
                    ExpressionAttributeValues={":g": GEN + 1},
                )
            return real(**kwargs)

        record = _doubling_record(table, 2)
        # Path 1 raises shard 1 before the clones; replace it only at the first clone.
        with patch.object(
            table.meta.client, "transact_write_items", side_effect=donor_replaced_first
        ):
            propagate_shard_count(table, record, TUE_1400)

        assert _stored(table, 3) is None, "the clone its donor was to fund"
        assert _must(table, 1)["b_rpd_tk"] == 500_000


class TestTheRecordsBucketIsGone:
    """A shard 0 read at another generation than its image ends the propagation."""

    @pytest.mark.parametrize("now", ["newer", "unstamped"])
    def test_nothing_is_stamped_or_cloned(self, mock_dynamodb, now) -> None:
        table = _moto_table()
        _put_quota_shard(table, 0, tk=500_000, shard_count=4, b_rpd_gc=2, sgen=GEN)
        _put_quota_shard(table, 1, tk=400_000, shard_count=2, sgen=GEN)
        record = _doubling_record(table, 2)
        # A collapse (or a delete and re-create) since the record was written.
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=1, b_rpd_gc=1, sgen=OTHER[now])

        with patch.object(table, "update_item", wraps=table.update_item) as update:
            assert propagate_shard_count(table, record, TUE_1400) == 0

        assert update.call_count == 0
        assert _must(table, 1)["shard_count"] == 2
        assert _stored(table, 2) is None and _stored(table, 3) is None

    def test_a_created_clone_is_not_repaired_into_another_generation(self, mock_dynamodb) -> None:
        """The repair of a clone a doubling overtook (design §8 R7) reads shard
        0 once more: a shard 0 of another generation by then says nothing
        about the clone, which is left as created."""
        table = _moto_table()
        _put_quota_shard(table, 0, tk=1_000_000, shard_count=4, b_rpd_gc=1, sgen=GEN)
        real = table.meta.client.transact_write_items
        calls: list[int] = []

        def replaced_after_the_last_clone(**kwargs):
            result = real(**kwargs)
            calls.append(1)
            if len(calls) == 2:
                table.update_item(
                    Key=_shard_key(0),
                    UpdateExpression="SET sgen = :g, shard_count = :n",
                    ExpressionAttributeValues={":g": GEN + 1, ":n": 8},
                )
            return result

        record = _doubling_record(table, 2)
        with patch.object(
            table.meta.client, "transact_write_items", side_effect=replaced_after_the_last_clone
        ):
            assert propagate_shard_count(table, record, TUE_1400) == 2

        for shard in (2, 3):
            clone = _must(table, shard)
            assert (clone["shard_count"], clone["sgen"]) == (4, GEN)
