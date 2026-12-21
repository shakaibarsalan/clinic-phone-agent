"""Compare a name heard over the phone with the one on file.

Speech recognition mangles names ("Okafor" becomes "Oka for"), so an exact match
would lock out real patients. The date of birth must match exactly; the name
only has to be close, and only one patient may qualify.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from difflib import SequenceMatcher

from .base import Patient

CLOSE = 0.72
SHORT_FORMS = {"bob": "robert", "rob": "robert", "bobby": "robert", "jim": "james", "jimmy": "james", "dan": "daniel",
               "danny": "daniel", "johnny": "john", "jon": "john", "liz": "elizabeth", "beth": "elizabeth", "mike": "michael",
               "bill": "william", "will": "william", "kate": "katherine", "tom": "thomas", "tony": "anthony"}


def _plain(name: str) -> str:
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"[^a-z]", "", text)
    return SHORT_FORMS.get(text, text)


def similarity(heard: str, on_file: str) -> float:
    return SequenceMatcher(None, _plain(heard), _plain(on_file)).ratio()


def pick_patient(first: str, last: str, same_birth_date: Iterable[Patient]) -> Patient | None:
    """The single patient whose first and last names are both close, or None."""
    close = [p for p in same_birth_date
             if similarity(first, p.first_name) >= CLOSE and similarity(last, p.last_name) >= CLOSE]
    return close[0] if len(close) == 1 else None
