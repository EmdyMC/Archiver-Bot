"""In-memory autocomplete for archive post titles and base-36 IDs."""

from bisect import bisect_left

from archive_ids import encode_post_id


CHOICE_LIMIT = 25


class PostTitleSearch:
    def __init__(self, designs=()):
        self.titles = tuple(sorted(
            (" ".join(design["title"].casefold().split()), encode_post_id(design["post_id"]), design["title"])
            for design in designs
        ))
        self.ids: dict[str, tuple[str, str]] = {}
        self.id_prefixes: dict[str, list[tuple[str, str]]] = {}
        # Keep the best matches for each strict prefix in title order.
        for _, post_id, title in self.titles:
            choice = (post_id, title)
            self.ids[post_id] = choice
            for length in range(1, len(post_id)):
                choices = self.id_prefixes.setdefault(post_id[:length], [])
                if len(choices) < CHOICE_LIMIT:
                    choices.append(choice)

    def __len__(self):
        return len(self.titles)

    def search(self, current: str) -> list[tuple[str, str]]:
        terms = current.casefold().split()
        if not terms:
            return []

        query = " ".join(terms)
        matches = list(self.id_prefixes.get(query, ()))
        exact_id = self.ids.get(query)
        if exact_id is not None:
            matches.insert(0, exact_id)
        if len(matches) >= CHOICE_LIMIT:
            return matches[:CHOICE_LIMIT]

        # Exact titles come before substring matches, wherever they sort.
        first_exact = bisect_left(self.titles, (query,))
        for index in range(first_exact, len(self.titles)):
            title_key, post_id, title = self.titles[index]
            if title_key != query:
                break
            if not post_id.startswith(query):
                matches.append((post_id, title))
                if len(matches) == CHOICE_LIMIT:
                    return matches

        # Check the longest term first to skip titles unlikely to match.
        first_term = max(terms, key=len)
        remaining_terms = set(terms) - {first_term}
        for title_key, post_id, title in self.titles:
            if (
                first_term in title_key
                and title_key != query
                and not post_id.startswith(query)
                and (not remaining_terms or all(term in title_key for term in remaining_terms))
            ):
                matches.append((post_id, title))
                if len(matches) == CHOICE_LIMIT:
                    break
        return matches
