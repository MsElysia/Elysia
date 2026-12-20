"""Small deterministic English query expansion for contained context only.

No stored aliases, inferred project memberships or changes to ordinary search.
"""
import re

# Related terms are useful in combination, not interchangeable assertions.
_GROUPS = (
    "coating coatings finish finishes",
    "choose chose chosen select selected decide decided selection decision",
    "doctor doctors physician physicians",
    "appointment appointments visit visits",
    "begin begins beginning start starts starting",
    "price prices cost costs",
    "freight shipping delivery",
    "vendor vendors supplier suppliers",
    "purchase purchased buy bought",
    "invoice invoices bill bills",
    "due deadline",
    "car cars automobile automobiles",
    "repair repairs fix fixed",
    "meeting meetings conference conferences",
    "location venue place",
    "labor labour",
    "hours hrs",
    "amount sum total",
)
_FAMILY = {word: words.split()[0] for words in _GROUPS for word in words.split()}
_FILLER = frozenset("a an the what which where when who did do does was were is are we i you "
                    "our my me on in of at for to please tell how much".split())


def expansion_terms(question):
    """Require two distinct concepts. Keep names, numbers and qualifiers mandatory."""
    if re.search(r"\b(?:project|projects)\b", question, re.I):
        return None
    words = set(re.findall(r"[^\W_]+", question.casefold())) - _FILLER
    concepts = {_FAMILY[w] for w in words if w in _FAMILY}
    if len(concepts) < 2 or len(words) > 12:
        return None
    return concepts, words - _FAMILY.keys()


def related_match(query, text):
    """Bound the match to one short sentence. Never join terms across records."""
    if not query or len(text) > 1200:
        return ()
    concepts, required = query
    for sentence in re.split(r"[.!?;\n]", text):
        words = re.findall(r"[^\W_]+", sentence.casefold())
        if len(words) > 40 or not required.issubset(words):
            continue
        # A verb such as "decided to finish the report" is not a coating.
        if "coating" in concepts and not {"coating", "coatings"}.intersection(words):
            if not re.search(r"\b(?:surface|deck|wood|floor|wall|paint|exterior|interior|"
                             r"matte|gloss|satin|oil|acrylic|based|cabinet|metal|trim|door) finish(?:es)?\b",
                             sentence, re.I):
                continue
        if concepts <= {_FAMILY.get(w) for w in words}:
            return tuple(sorted(concepts))
    return ()


# These common sentence openers are poor evidence of a distinct named subject.
_OPENERS = frozenset("The This That Our Your Their His Her Its All Any Each Another "
                     "Old New Current Previous Prior Original Existing Revised Proposed "
                     "Final Actual Updated Other Latest Last Next No Not".split())


def competing_subjects(question, statements):
    """Exclude parallel named subjects only for an exact, full subject question.

    This textual distinction never creates a project association. Generic and
    comparative questions, approved links and explicit project cues stay separate.
    """
    match = re.fullmatch(
        r"(?i:what (?:is|was) (?:the )?)([A-Z][a-z]{2,})((?: [a-z]{2,}){2,5})\??",
        question.strip())
    if not match or re.search(r"\bprojects?\b", question, re.I):
        return set()
    name, tail = match.groups()
    pattern = re.compile(r"^([A-Z][a-z]{2,})" + re.escape(tail) + r" (?:is|was)\b")
    subjects = {s: m[1] for s in statements if (m := pattern.match(s))}
    if name in _OPENERS or name not in subjects.values():
        return set()
    return {s for s, other in subjects.items() if other != name and other not in _OPENERS and
            not re.search(r"\b" + name + r"\b", s, re.I)}
