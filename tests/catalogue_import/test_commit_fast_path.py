"""Fast commit path (4 Dec 2026): plain new products in one insert per round, links written in parallel."""
import httpx
import pytest

from app.services.catalogue_import import commit as c


class FakeSB:
    """Records products inserts and row -> product links."""

    def __init__(self, insert_error=None, link_error_on=None):
        self.inserts, self.links = [], []
        self.insert_error, self.link_error_on = insert_error, link_error_on

    def table(self, name):
        sb = self

        class Q:
            def insert(self, payloads, default_to_null=True):
                sb.inserts.append((payloads, default_to_null))
                self._payloads = payloads
                return self

            def update(self, values):
                self._values = values
                return self

            def eq(self, col, val):
                self._id = val
                return self

            def execute(self):
                if name == "products":
                    if sb.insert_error:
                        raise sb.insert_error
                    return type("R", (), {"data": [{**p, "id": f"p-{p['product_code']}"} for p in self._payloads]})()
                if sb.link_error_on is not None and self._id == sb.link_error_on:
                    raise RuntimeError("link failed")
                sb.links.append((self._id, self._values["product_id"]))
                return type("R", (), {"data": []})()

        return Q()


def row(i, action="create", code=None, photos=None):
    return {"id": i, "action": action, "product_code": code or f"c{i}", "photo_refs": photos or [],
            "normalized": {"title": f"T{i}", "jewellery_type": "rings"}}


JOB = {"catalogue_id": None}


@pytest.mark.asyncio
async def test_plain_creates_one_insert_and_all_linked():
    sb, existing = FakeSB(), {}
    handled, created, unchanged = await c._fast_path_round(sb, [row(i) for i in range(5)], JOB, "j", "w", existing)
    assert len(sb.inserts) == 1 and len(sb.inserts[0][0]) == 5
    assert sb.inserts[0][1] is False  # missing fields take database defaults, like a single insert
    assert sorted(sb.links) == [(i, f"p-c{i}") for i in range(5)]
    assert (created, unchanged, handled) == (5, 0, set(range(5)))
    assert set(existing) == {f"C{i}" for i in range(5)}


@pytest.mark.asyncio
async def test_photos_updates_conflicts_left_for_per_row_path():
    sb = FakeSB()
    rows = [row(1, photos=["a.jpg"]), row(2, action="update"), row(3, action="conflict")]
    handled, created, _ = await c._fast_path_round(sb, rows, JOB, "j", "w", {})
    assert handled == set() and created == 0 and sb.inserts == []


@pytest.mark.asyncio
async def test_unchanged_and_already_inserted_are_linked_not_inserted():
    sb = FakeSB()
    existing = {"OLD": {"id": "p-old"}, "DONE": {"id": "p-done"}}
    rows = [row(1, "unchanged", "old"), row(2, "unchanged", "missing"), row(3, "create", "done")]
    handled, created, unchanged = await c._fast_path_round(sb, rows, JOB, "j", "w", existing)
    assert sorted(sb.links) == [(1, "p-old"), (3, "p-done")]
    assert sb.inserts == []
    assert (created, unchanged, handled) == (1, 2, {1, 2, 3})


@pytest.mark.asyncio
async def test_same_code_twice_in_a_round_inserts_once():
    sb = FakeSB()
    handled, created, _ = await c._fast_path_round(sb, [row(1, code="x"), row(2, code="x")], JOB, "j", "w", {})
    assert len(sb.inserts[0][0]) == 1 and handled == {1} and created == 1


@pytest.mark.asyncio
async def test_rejected_batch_falls_back_but_unchanged_still_linked():
    sb = FakeSB(insert_error=Exception("duplicate key value"))
    rows = [row(1), row(2), row(3, "unchanged", "old")]
    handled, created, _ = await c._fast_path_round(sb, rows, JOB, "j", "w", {"OLD": {"id": "p-old"}})
    assert handled == {3} and created == 0 and sb.links == [(3, "p-old")]


@pytest.mark.asyncio
async def test_dropped_connection_propagates_for_outer_retry():
    sb = FakeSB(insert_error=httpx.RemoteProtocolError("ConnectionTerminated"))
    with pytest.raises(httpx.RemoteProtocolError):
        await c._fast_path_round(sb, [row(1)], JOB, "j", "w", {})


def test_parallel_links_write_all_and_reraise():
    sb = FakeSB()
    c._link_rows_parallel(sb, [(i, f"p{i}") for i in range(50)])
    assert sorted(sb.links) == sorted((i, f"p{i}") for i in range(50))
    with pytest.raises(RuntimeError):
        c._link_rows_parallel(FakeSB(link_error_on=7), [(i, f"p{i}") for i in range(20)])
