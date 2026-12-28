"""
Who may see what.

Declared once, here. Screens ask the policy object, never the role name, so
changing what a Researcher sees is one reviewable edit rather than a hunt
through the layout for `if role == ...`. Small-cell suppression lives here for
the same reason: if each screen implemented it, they would drift apart, and one
screen leaking a count of 2 undoes the suppression on all the others.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass

import pandas as pd

from dictionary import MIN_CELL_SIZE


@dataclass(frozen=True)
class Policy:
    suppress_small_cells: bool
    record_level: bool
    pseudonymise_ids: bool

    def must_suppress(self, n: int) -> bool:
        # Zero is shown: "none at this site" singles nobody out, whereas 1-4 can.
        return self.suppress_small_cells and 0 < n < MIN_CELL_SIZE

    def show_count(self, n: int) -> str:
        return f"<{MIN_CELL_SIZE}" if self.must_suppress(n) else f"{n:,}"

    def suppress(self, df: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
        """Count columns rendered as display strings for this role."""
        return df.assign(**{c: df[c].map(self.show_count) for c in cols})

    def display_id(self, patient_id: str, session_key: bytes) -> str:
        # Keyed hash, not a lookup table: nothing stored can map a pseudonym back,
        # and a new session gets a new key, so two sessions' outputs cannot be
        # linked on ID. Within a session it is stable, so screens agree. In
        # production this happens server-side so the source ID never reaches the
        # browser; here the app and the database share a laptop.
        if not self.pseudonymise_ids:
            return patient_id
        digest = hmac.new(session_key, patient_id.encode(), hashlib.sha256).hexdigest()
        return "S-" + digest[:8]


ROLE_POLICY = {
    "Researcher":   Policy(suppress_small_cells=True,  record_level=False,
                           pseudonymise_ids=True),
    "Data manager": Policy(suppress_small_cells=False, record_level=True,
                           pseudonymise_ids=False),
}
