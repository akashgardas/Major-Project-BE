import re


def classify_query(question: str) -> str:

    question = question.lower().strip()

    metadata_patterns = [
        r"\b(title|authors?)\b",
        r"\bproject (members|partners|team)\b",
        r"\b(student|students) (names|list)\b",
        r"\bwho (wrote|authored|submitted)\b"
    ]

    overview_patterns = [
        r"\bsummarize (this|the|entire)\b",
        r"\bsummary of (this|the)\b",
        r"\bwhat is (this|the) (paper|document|project) (about|on)\b",
        r"\boverview of (this|the)\b",
        r"\bmain (topic|purpose|objective)\b"
    ]

    if any(re.search(p, question) for p in metadata_patterns):
        return "metadata"

    if any(re.search(p, question) for p in overview_patterns):
        return "overview"

    return "hybrid"