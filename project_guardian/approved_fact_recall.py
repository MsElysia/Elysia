"""Pure approved fact phrase and project scope rules shared by local retrieval.

Callers supply already validated current-revision associations. This module
does not open storage, import model/provider code, infer synonyms or grant access.
"""
import re


def _approved_phrase_match(question, link):
    """Ordinary chat and document recall keep the first reason per link."""
    return next(_approved_phrase_matches(question, link), (None, None))


def _approved_phrase_matches(question, link):
    """Prefer literal matches. Only rotate a complete, approved alias in chat."""
    query = " ".join(re.findall(r"[a-z0-9]+", question.casefold()))
    phrases = [link["concept"].replace("_", " ")] + link["aliases"]
    for phrase in dict.fromkeys(phrases):
        if f" {phrase} " in f" {query} ":
            yield phrase, None

    alias = _attribute_of_subject(question, link.get("project_id"))
    if alias in link["aliases"]:
        yield alias, "attribute_of_subject"


def _attribute_of_subject(question, project=None):
    """Rotate one complete attribute/subject pair; do not drop qualifiers."""
    # Keep punctuation, qualifiers and project cues from silently disappearing.
    # One 'of' separates two contiguous spans. Preserve order within each.
    text = question.strip().lower().removesuffix("?").strip()
    if not re.fullmatch(r"[a-z0-9 ]+", text):
        return None
    text = " ".join(text.split())
    if project:
        text = text.removesuffix(" for project " + project.replace("_", " "))
    for prefix in ("what is ", "what are ", "tell me ", "which "):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    attribute, sep, subject = text.partition(" of ")
    attribute = attribute.removeprefix("the ")
    subject = subject.removeprefix("the ")
    alias = f"{subject} {attribute}"
    if (sep and attribute and subject
            and not {"of", "or", "and", "not", "no", "for", "project"} & set(alias.split())):
        return alias
    return None


def approved_project_scope(question, known_projects):
    """Return (explicit project, queried projects, unsupported hints)."""
    # A project name scopes recall only after an explicit "project" cue.
    # Task nouns and approved aliases alone are never project selectors.
    # Preserve commas so coordinated names cannot be mistaken for one ID.
    # Span offsets and raw delimiter checks must share this SAME string.
    # Unicode casefold can expand characters before the project reference.
    folded_question = question.casefold()
    query_spans = list(re.finditer(r"[a-z0-9]+|,", folded_question))
    query_words = [match.group() for match in query_spans]
    project_parts = {
        project: tuple(project.split("_")) for project in known_projects
    }
    project_name_boundaries = {
        "for", "on", "at", "to", "in", "with", "about",
        "is", "are", "was", "were", "does", "did", "do",
        "has", "have", "had", "before", "after", "which", "what",
        "where", "when", "please", "the",
    }
    project_connectors = {"and", "or", ","}

    def longest_approved_project(start):
        matches = [
            project for project, parts in project_parts.items()
            if query_words[start:start + len(parts)] == list(parts)
        ]
        return min(
            matches, key=lambda project: (-len(project_parts[project]), project)
        ) if matches else None

    queried_projects = set()
    unsupported_project_hints = set()
    position = 0
    while position < len(query_words):
        if query_words[position] != "project":
            position += 1
            continue
        cursor = position + 1
        # A single explicit cue may govern a bounded series of full approved
        # names: "project A and B", "project A, B", "project A or B".
        while True:
            if cursor >= len(query_words):
                unsupported_project_hints.add("project")
                position = cursor
                break
            named = longest_approved_project(cursor)
            if named is None:
                # An unknown continuation is uncertainty, never permission to
                # narrow confidently to the previous named project.
                unsupported_project_hints.add(
                    query_words[cursor]
                    if query_words[cursor] not in project_connectors else "project"
                )
                position = cursor + 1
                break
            after_name = cursor + len(project_parts[named])
            # Match the raw spelling as well as its lexical words. Otherwise
            # "project moonbeam__court" silently selects moonbeam_court.
            start_char, end_char = query_spans[cursor].start(), query_spans[after_name - 1].end()
            leading = folded_question[query_spans[cursor - 1].end():start_char]
            spelling = folded_question[start_char:end_char]
            suffix = re.match(r"[_-]+", folded_question[end_char:])
            if (("_" in leading or "-" in leading)
                    or not re.fullmatch(
                        r"[a-z0-9]+(?:(?:_|\s*-\s*|\s+)[a-z0-9]+)*", spelling
                    ) or suffix is not None):
                unsupported_project_hints.add(
                    (leading.strip() + spelling + (suffix.group() if suffix else "")).strip()
                )
                position = after_name
                break
            if (after_name < len(query_words)
                    and query_words[after_name] not in
                    project_name_boundaries | project_connectors):
                # An extra name component is not the approved shorter ID.
                unsupported_project_hints.add(
                    "_".join(query_words[cursor:after_name + 1])
                )
                position = after_name + 1
                break
            queried_projects.add(named)
            if (after_name < len(query_words)
                    and query_words[after_name] in project_connectors):
                cursor = after_name + 1
                # Accept the common Oxford-comma continuation ", and B".
                if (query_words[after_name] == ","
                        and cursor < len(query_words)
                        and query_words[cursor] in {"and", "or"}):
                    cursor += 1
                if cursor < len(query_words) and query_words[cursor] == "project":
                    literal = longest_approved_project(cursor)
                    after_cue = longest_approved_project(cursor + 1)
                    if literal and after_cue:
                        # "project B" may itself be a distinct full ID.
                        # Conflicting interpretations must require clarification.
                        unsupported_project_hints.add("project")
                        position = cursor + 1
                        break
                    if after_cue or not literal:
                        cursor += 1
                continue
            position = after_name
            break
    unsupported_project_hints = sorted(unsupported_project_hints)
    explicit_project = (
        next(iter(queried_projects))
        if len(queried_projects) == 1 and not unsupported_project_hints
        else None
    )
    return explicit_project, queried_projects, unsupported_project_hints
