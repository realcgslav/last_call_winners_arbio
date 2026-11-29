"""One guest problem = one case, even when the call and the back office create it at the same moment."""

import asyncio

from app.ticket_service import OpsEventHub, TicketSystem


def test_parallel_creation_gives_one_case(tmp_path):
    ts = TicketSystem(tmp_path / "t.db", OpsEventHub())

    code = ts.list_bookings()[0]["booking_code"]   # any seeded booking: the data pack's or the built-in samples

    async def run():
        kw = dict(title="Heating", description="x", resolution_path="utilities_maintenance", status="in_progress")
        ids = await asyncio.gather(*[ts.ensure_case(code, **kw) for _ in range(5)])
        return ids

    ids = asyncio.run(run())
    assert len(set(ids)) == 1
    assert len(ts.open_cases(code)) == 1


def test_update_keeps_specific_title_and_appends(tmp_path):
    ts = TicketSystem(tmp_path / "t.db", OpsEventHub())

    async def run():
        t = await ts.create_or_update_ticket(booking_code="rsv-3eeb36b503f1", title="The heating stops on a cold Saturday",
                                             description="Opened by the back office.", resolution_path="utilities_maintenance")
        u = await ts.create_or_update_ticket(booking_code="rsv-3eeb36b503f1", title="Heating Failure", ticket_id=t["id"],
                                             description="Guest asked for a meal refund.", resolution_path="utilities_maintenance")
        return u

    u = asyncio.run(run())
    assert u["title"] == "The heating stops on a cold Saturday"
    assert "back office" in u["description"] and "meal refund" in u["description"]
