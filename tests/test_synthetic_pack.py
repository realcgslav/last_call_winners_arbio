"""The data-pack adapter (app/arbio_data.py) on the synthetic pack in tests/fixtures/pack, so it is tested on every
clone and in CI, without Arbio's real pack: bookings rows, door codes withheld, other guests redacted from what Mia
reads, contractor names hidden, and the day replay's situations. Offline."""

from __future__ import annotations

from pathlib import Path

import pytest

from app import arbio_data, replay, security

FIXTURE_PACK = Path(__file__).resolve().parent / "fixtures" / "pack"
MARA, TOBIAS, ILSE = "rsv-f1e700000001", "rsv-f1e700000002", "rsv-f1e700000003"


def _clear_caches() -> None:
    for fn in (arbio_data._pack, arbio_data._extra, arbio_data.vendor_aliases, arbio_data._guest_patterns,
               replay.situations_pack):
        fn.cache_clear()


@pytest.fixture(autouse=True)
def synthetic_pack(monkeypatch):
    """Points the adapter at the synthetic pack for one test, and back at the configured pack afterwards."""
    monkeypatch.setattr(arbio_data, "DATA_DIR", FIXTURE_PACK)
    _clear_caches()
    yield
    _clear_caches()


def test_the_synthetic_pack_is_marked_as_such():
    import json
    assert json.loads((FIXTURE_PACK / "_meta.json").read_text())["synthetic"] is True
    assert arbio_data.available()


def test_seed_bookings_flatten_reservation_unit_lock_and_wifi():
    rows = {r["booking_code"]: r for r in arbio_data.seed_bookings()}
    assert set(rows) == {MARA, TOBIAS, ILSE, "UNVERIFIED-CALLER"}
    mara = rows[MARA]
    assert mara["guest_name"] == "Mara Quist" and mara["flat_name"] == "Testhof Loft 1" and mara["city"] == "Berlin"
    assert mara["guest_tier"] == "direct · 2A 1C 0I · lang en"
    assert mara["smart_lock_pin"] == "731904" and mara["smart_lock_status"].startswith("online")
    assert mara["heating_system"] == "gas central heating / Testotherm 24"
    assert "Gas boiler is defective (error E9 since the night)" in mara["notes"]
    assert mara["cleaning_partner"] == "CleanCrew Berlin"
    assert rows[TOBIAS]["smart_lock_status"].startswith("low_battery_warning")   # 9 % battery


def test_every_door_code_in_the_pack_is_withheld_from_text():
    arbio_data._pack()   # registers the pack's codes for redaction
    text = security.redact_codes("your code is 731904, the old one was 905517")
    assert "731904" not in text and "905517" not in text and "[code withheld]" in text


def test_flat_context_redacts_other_guests_and_keeps_the_own():
    ctx = arbio_data.flat_context(MARA, "the heating boiler shows E9")
    assert ctx["ok"] and ctx["flat"] == "Testhof Loft 1"
    assert [e["name"] for e in ctx["equipment"]] == ["Gas boiler"]
    assert ctx["open_jobs"][0]["job"] == "Boiler repair"
    notes = " ".join(k["body"] for k in ctx["knowledge_notes"])
    assert "boilers show E9" in notes
    assert "Tobias Fenn" not in notes and "another guest" in notes        # a neighbour is never named to Mia
    assert all(k["title"] != "Draft note" for k in ctx["knowledge_notes"])   # unpublished notes stay out
    own = arbio_data.redact_other_guests("Mara Quist (mara.quist@example.test) asked about rsv-f1e700000002", MARA)
    assert own == "Mara Quist (mara.quist@example.test) asked about [another booking]"


def test_contractor_company_names_become_the_guest_wording():
    assert arbio_data.without_vendor_names("Rohrblitz Probe GmbH comes at 14:00.") == "Our technician comes at 14:00."
    assert arbio_data.without_vendor_names({"note": "call Rohrblitz Probe"}) == {"note": "call our technician"}


def test_replay_reads_the_situations_of_the_configured_pack():
    assert [s["id"] for s in replay.situations_pack()] == ["T01"]


def test_without_a_pack_tools_fail_with_a_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(arbio_data, "DATA_DIR", tmp_path)
    _clear_caches()
    assert not arbio_data.available() and replay.situations_pack() == []
    with pytest.raises(arbio_data.DataPackMissing, match="data pack is not installed"):
        arbio_data.flat_context(MARA)


def test_a_shared_email_alone_never_joins_two_guests_histories():
    res = {r["resourceId"]: r for r in arbio_data._pack()["reservations"]}
    mara, tobias, ilse = res[MARA], res[TOBIAS], res[ILSE]
    tobias["guest"]["email"] = mara["guest"]["email"]                       # an agency address, say
    ilse["guest"].update(fullName="mara  QUIST", phone=mara["guest"]["phone"].replace(" ", ""), email="other@example.test")
    assert {x["resourceId"] for x in arbio_data._same_guest(mara)} == {MARA, ILSE}   # name + phone: the same person
