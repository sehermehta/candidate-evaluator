"""Scoring contract for Lucio's LinkedIn visual designer screen."""

import re


ROLE_KEY = "lucio_visual_designer"
ROLE_LABEL = "Lucio AI - Visual Designer & Video Editor"
SCORES = {
    "C1": (0, 5, 10, 15),
    "C2": (0, 5, 10, 15),
    "C3": (0, 2, 5, 7),
    "C4": (0, 3, 5),
    "C5": (0, 1, 3),
    "C6": (0, 1, 2),
}
MAX_TOTAL = sum(max(scores) for scores in SCORES.values())
TOTAL_COLUMN = f"Total (/{MAX_TOTAL})"


def rubric_issue(text: str) -> str:
    sections = re.findall(
        r"(?im)^#\s+(c\d+)\. [^\n]+[—-]\s*maximum\s+(\d+)\s*\n+"
        r"allowed scores:\s*([\d, ]+)",
        text,
    )
    if [key.upper() for key, _, _ in sections] != list(SCORES):
        return "The Lucio Visual Designer rubric must define C1 through C6 in order."
    for key, maximum, allowed in sections:
        scores = SCORES[key.upper()]
        try:
            tiers = sorted(int(value) for value in allowed.split(","))
        except ValueError:
            tiers = []
        if int(maximum) != max(scores) or tiers != list(scores):
            return f"{key.upper()} must retain its configured maximum and scores {scores}."
    totals = re.findall(r"(?im)^maximum total:\s*(\d+)\b", text)
    if not totals or any(int(total) != MAX_TOTAL for total in totals):
        return f"The Lucio Visual Designer rubric maximum total must be {MAX_TOTAL}."
    return ""
