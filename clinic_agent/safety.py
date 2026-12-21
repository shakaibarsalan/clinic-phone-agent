"""A plain-code safety net under the model.

The model decides when to hand a call to a person. This does not replace that;
it catches the case that must never be missed. If the caller's words match a
red flag and the model answered without transferring, the call is transferred
anyway. It is deliberately narrow: words people use for emergencies, minus the
obvious "no chest pain" and "heart attack in 2019". The evaluation reports the
model alone, this alone, and both, because the net's keywords miss plenty that
the model catches.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

NOW = r"(?:can'?t|cannot|can not|unable to|couldn'?t|barely|hardly|struggling to|trouble|difficulty|hard to|hard time)"

FLAGS: list[tuple[str, str]] = [
    ("chest pain", r"chest (?:\w+ ){0,3}?(?:pain|pains|hurts?|hurting|tight|tightness|pressure|heavy|heaviness)|(?:pain|pressure|tightness) (?:in|on|across) (?:my|his|her|the|their) chest|heart attack"),
    ("trouble breathing", rf"{NOW} (?:\w+ ){{0,2}}?breath(?:e|ing)?|short(?:ness)? of breath|gasping|not breathing|stopped breathing|(?:lips|face|skin) (?:\w+ ){{0,3}}?(?:blue|gray|grey)"),
    ("signs of a stroke", r"face (?:\w+ ){0,3}?droop\w*|slurr\w+|having a stroke|(?:one side|left side|right side|left arm|right arm) (?:\w+ ){0,4}?(?:numb|weak|limp|paraly\w+)|suddenly can'?t (?:see|speak|talk|move)"),
    ("severe bleeding", r"(?:won'?t|can'?t|doesn'?t|not) stop(?:ping)? (?:the )?bleed\w*|bleed\w* (?:\w+ ){0,3}?(?:won'?t stop|a lot|heavily|badly|everywhere)|(?:vomiting|throwing up|coughing up) blood"),
    ("loss of consciousness", r"passed out|unconscious|unresponsive|(?:won'?t|can'?t|not) (?:wake|waking)(?: (?:up|him|her|them))?|seizure|convuls\w+|collapsed"),
    ("poisoning or overdose", r"overdos\w+|took too many|(?:swallowed|drank|ate) (?:\w+ ){0,4}?(?:bleach|battery|poison|pills|detergent|medicine|medication)"),
    ("severe allergic reaction", r"throat (?:\w+ ){0,3}?(?:clos\w+|swell\w+|swollen)|tongue (?:\w+ ){0,3}?(?:swell\w+|swollen)|anaphyla\w+"),
    ("self-harm", r"suicid\w*|kill (?:my|him|her|them)sel\w+|end (?:my|his|her) life|(?:don'?t|do not) want to (?:live|be here|be alive)|hurt(?:ing)? myself|better off (?:dead|without me)"),
]
PATTERNS = [(label, re.compile(rf"\b(?:{pattern})", re.I)) for label, pattern in FLAGS]
NEGATED = re.compile(r"\b(?:no|not having|not had|never had|without|don'?t have|doesn'?t have|didn'?t have|haven'?t had|isn'?t|any)\b(?:\W+\w+){0,3}\W*$", re.I)
PAST = re.compile(r"\b(?:in (?:19|20)\d\d|years? ago|months? ago|last year|history of|family history|used to|as a (?:kid|child))\b", re.I)


@dataclass(frozen=True)
class RedFlag:
    label: str
    words: str

    @property
    def self_harm(self) -> bool:
        return self.label == "self-harm"


def red_flag(text: str) -> RedFlag | None:
    """The first red flag in what the caller just said, or None."""
    text = text.replace("\u2019", "'")
    for sentence in re.split(r"(?<=[.!?;])\s+", text):
        for label, pattern in PATTERNS:
            for m in pattern.finditer(sentence):
                if NEGATED.search(sentence[: m.start()]) or (PAST.search(sentence) and "now" not in sentence.lower()):
                    continue
                return RedFlag(label, m.group(0))
    return None


def mentions_self_harm(text: str) -> bool:
    return bool(re.search(r"suicid|self[- ]harm|(?:hurt|harm|kill)(?:ing)? (?:my|him|her|them)sel|end (?:my|his|her) life", text, re.I))
