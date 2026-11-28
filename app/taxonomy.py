"""Arbio's own guest issue taxonomy, taken from the guest reservation page mockup ("Report an issue").

Used in three places: the guest page category picker, Gemini Decision 1 classification of every call,
and case titles on the board, so the voice agent files cases exactly like the existing reporting flow.
"""

from __future__ import annotations

CATEGORIES: list[dict] = [
    {"name": "Cleaning", "path": "cleanliness_housekeeping",
     "issues": ["Apartment was not clean on arrival", "Bed linen or towels are dirty", "Bins were not emptied", "Other"]},
    {"name": "Maintenance", "path": "utilities_maintenance",
     "issues": ["Heating or hot water does not work", "Something is broken", "Leak or water damage", "Electrical problem", "Other"]},
    {"name": "Access", "path": "access_lockout",
     "issues": ["Code does not work", "Keybox is empty", "Cannot find the building", "Other"]},
    {"name": "Noise & Environment", "path": "noise_neighbor_dispute",
     "issues": ["Noise from neighbours", "Construction noise", "Bad smell", "Other"]},
    {"name": "Payment", "path": "billing_refund_relocation",
     "issues": ["I was charged twice", "Deposit was not released", "Other"]},
    {"name": "Safety & Security", "path": "utilities_maintenance",
     "issues": ["Door or window does not lock", "Smoke alarm is beeping", "Other"]},
    {"name": "Miscellaneous Requests", "path": "general_inquiry",
     "issues": ["Request for extra items", "Question about my stay", "Other"]},
    {"name": "Amenities", "path": "utilities_maintenance",
     "issues": ["Wifi credentials not provided or incorrect", "Poor or unreliable Wifi connection",
                "Curtains no darkening / not hanging correctly", "TV not working or remote missing",
                "No access to promised streaming services or cable", "Kitchen equipment missing",
                "Toiletries missing or not replenished", "Other"]},
]

NO_ISSUE = "No issue described yet"


def issue_key(category: str, issue: str) -> str:
    return f"{category} > {issue}"


def decision_question() -> dict:
    criteria = {issue_key(c["name"], i): "" for c in CATEGORIES for i in c["issues"]}
    criteria[issue_key("Miscellaneous Requests", "Booking change (extension, late check-out, early check-in, move)")] = (
        "Guest wants to stay longer, leave later, arrive earlier, change dates or move flats."
    )
    criteria[issue_key("Noise & Environment", "Pests (bed bugs, insects, mice)")] = "Bites, bugs, insects or mice in the flat."
    criteria[issue_key("Maintenance", "Mould or damp")] = "Mould, damp walls, musty smell."
    criteria[NO_ISSUE] = "Greeting, small talk or unclear; the guest has not said what is wrong yet."
    return {
        "type": "choice",
        "instructions": "Using Arbio's guest issue categories, which one best describes the guest's main problem or request in this call?",
        "criteria": criteria,
    }


def path_for(key: str) -> str | None:
    cat = key.split(" > ")[0]
    return next((c["path"] for c in CATEGORIES if c["name"] == cat), None)
