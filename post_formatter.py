"""Render a MongoDB design record as Discord Markdown and Components V2.

format_post returns a continuous Markdown preview. plan_post returns the
starter and reply previews plus Discord API message bodies in posting order.
For a bare post_data dictionary, supply the decimal post_id to include the
website link, link to the browsers for more than six schematics or nested
world downloads.
"""

import argparse
import json
import re
import unicodedata
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import unquote, unquote_plus, urlencode, urlsplit

from archive_ids import post_website_url


ARTICLES = {"a", "an", "the"}
VIDEO_SMALL_WORDS = ARTICLES | {
    "and", "as", "at", "by", "for", "in", "of", "on", "or", "to", "with",
}
TOTAL_ITEMS = {"total", "total drops", "total items", "total rates"}
ALTERNATE_INTERVALS = {
    "s", "sec", "second", "seconds", "min", "minute", "minutes", "d", "day", "days",
    "tick", "ticks",
}
VERSION_RANGE = r"\d+(?:\.\d+)+(?:-\d+(?:\.\d+)+|\+)?"
VERSION_GROUP = re.compile(rf"\({VERSION_RANGE}(?:, {VERSION_RANGE})*\)")
MEDIA_TRACKING_KEYS = {"si", "feature", "vd_source", "spm_id_from"}
COMPONENTS_V2 = 1 << 15
ACTION_ROW = 1
BUTTON = 2
TEXT_DISPLAY = 10
MEDIA_GALLERY = 12
SEPARATOR = 14
LINK_BUTTON_STYLE = 5
TEXT_DISPLAY_LIMIT = 4_000
COMPONENT_LIMIT = 40
MEDIA_GALLERY_LIMIT = 10
LINK_BUTTON_URL_LIMIT = 512
INLINE_SCHEMATIC_LIMIT = 6
DISCORD_CDN_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}
FILE_CDN_HOSTS = DISCORD_CDN_HOSTS | {"cdn.tmcc.dev"}
VIEWABLE_SCHEMATICS = (".litematic", ".schem", ".schematic", ".nbt", ".mcstructure")
FIGURE_NUMBER = r"[1-9]\d*"
FIGURE_RANGE = re.compile(rf"({FIGURE_NUMBER})(?:[ \t]*[-–—][ \t]*({FIGURE_NUMBER}))?")
FIGURE_REFERENCE = re.compile(
    rf"\b(?:figure\s+(?P<figure_number>{FIGURE_NUMBER})"
    rf"|(?P<figures_prefix>figures\s+)(?P<figure_list>{FIGURE_NUMBER}"
    rf"(?:[ \t]*(?:[-–—&]|,[ \t]*(?:and\b)?|and\b)[ \t]*{FIGURE_NUMBER})*))\b",
    re.IGNORECASE,
)
INLINE_URL = r'https?://(?:[^\s<>()\[\]"`\\]|\([^\s<>()\[\]"`\\]*\))+'
INLINE_LINK_RE = re.compile(
    r"(?P<ticks>`+)(?!`).*?(?<!`)(?P=ticks)(?!`)"
    rf'|!?\[(?:\\.|[^\\\]\n])*\]\((?:<{INLINE_URL}>|{INLINE_URL})(?: +"[^"\n]*")?\)'
    rf"|\]\([ \t]*(?:<{INLINE_URL}>|{INLINE_URL})(?=[ \t)])"
    rf"|<(?P<autolink>{INLINE_URL})>"
    rf"|(?P<bare>{INLINE_URL})"
    rf"|{FIGURE_REFERENCE.pattern}",
    re.IGNORECASE,
)
# Unicode 17.0 Emoji and Emoji_Presentation properties.
# https://www.unicode.org/Public/17.0.0/ucd/emoji/emoji-data.txt
DEFAULT_EMOJI = (
    r"["
    r"\u231a-\u231b\u23e9-\u23ec\u23f0\u23f3\u25fd-\u25fe\u2614-\u2615\u2648-\u2653\u267f\u2693"
    r"\u26a1\u26aa-\u26ab\u26bd-\u26be\u26c4-\u26c5\u26ce\u26d4\u26ea\u26f2-\u26f3\u26f5\u26fa"
    r"\u26fd\u2705\u270a-\u270b\u2728\u274c\u274e\u2753-\u2755\u2757\u2795-\u2797\u27b0\u27bf"
    r"\u2b1b-\u2b1c\u2b50\u2b55\U0001f004\U0001f0cf\U0001f18e\U0001f191-\U0001f19a"
    r"\U0001f1e6-\U0001f1ff\U0001f201\U0001f21a\U0001f22f\U0001f232-\U0001f236"
    r"\U0001f238-\U0001f23a\U0001f250-\U0001f251\U0001f300-\U0001f320\U0001f32d-\U0001f335"
    r"\U0001f337-\U0001f37c\U0001f37e-\U0001f393\U0001f3a0-\U0001f3ca\U0001f3cf-\U0001f3d3"
    r"\U0001f3e0-\U0001f3f0\U0001f3f4\U0001f3f8-\U0001f43e\U0001f440\U0001f442-\U0001f4fc"
    r"\U0001f4ff-\U0001f53d\U0001f54b-\U0001f54e\U0001f550-\U0001f567\U0001f57a"
    r"\U0001f595-\U0001f596\U0001f5a4\U0001f5fb-\U0001f64f\U0001f680-\U0001f6c5\U0001f6cc"
    r"\U0001f6d0-\U0001f6d2\U0001f6d5-\U0001f6d8\U0001f6dc-\U0001f6df\U0001f6eb-\U0001f6ec"
    r"\U0001f6f4-\U0001f6fc\U0001f7e0-\U0001f7eb\U0001f7f0\U0001f90c-\U0001f93a"
    r"\U0001f93c-\U0001f945\U0001f947-\U0001f9ff\U0001fa70-\U0001fa7c\U0001fa80-\U0001fa8a"
    r"\U0001fa8e-\U0001fac6\U0001fac8\U0001facd-\U0001fadc\U0001fadf-\U0001faea"
    r"\U0001faef-\U0001faf8"
    r"]"
)
TEXT_DEFAULT_EMOJI = (
    r"["
    r"\u00a9\u00ae\u203c\u2049\u2122\u2139\u2194-\u2199\u21a9-\u21aa\u2328\u23cf\u23ed-\u23ef"
    r"\u23f1-\u23f2\u23f8-\u23fa\u24c2\u25aa-\u25ab\u25b6\u25c0\u25fb-\u25fc\u2600-\u2604\u260e"
    r"\u2611\u2618\u261d\u2620\u2622-\u2623\u2626\u262a\u262e-\u262f\u2638-\u263a\u2640\u2642"
    r"\u265f-\u2660\u2663\u2665-\u2666\u2668\u267b\u267e\u2692\u2694-\u2697\u2699\u269b-\u269c"
    r"\u26a0\u26a7\u26b0-\u26b1\u26c8\u26cf\u26d1\u26d3\u26e9\u26f0-\u26f1\u26f4\u26f7-\u26f9"
    r"\u2702\u2708-\u2709\u270c-\u270d\u270f\u2712\u2714\u2716\u271d\u2721\u2733-\u2734\u2744"
    r"\u2747\u2763-\u2764\u27a1\u2934-\u2935\u2b05-\u2b07\u3030\u303d\u3297\u3299"
    r"\U0001f170-\U0001f171\U0001f17e-\U0001f17f\U0001f202\U0001f237\U0001f321"
    r"\U0001f324-\U0001f32c\U0001f336\U0001f37d\U0001f396-\U0001f397\U0001f399-\U0001f39b"
    r"\U0001f39e-\U0001f39f\U0001f3cb-\U0001f3ce\U0001f3d4-\U0001f3df\U0001f3f3\U0001f3f5"
    r"\U0001f3f7\U0001f43f\U0001f441\U0001f4fd\U0001f549-\U0001f54a\U0001f56f-\U0001f570"
    r"\U0001f573-\U0001f579\U0001f587\U0001f58a-\U0001f58d\U0001f590\U0001f5a5\U0001f5a8"
    r"\U0001f5b1-\U0001f5b2\U0001f5bc\U0001f5c2-\U0001f5c4\U0001f5d1-\U0001f5d3"
    r"\U0001f5dc-\U0001f5de\U0001f5e1\U0001f5e3\U0001f5e8\U0001f5ef\U0001f5f3\U0001f5fa"
    r"\U0001f6cb\U0001f6cd-\U0001f6cf\U0001f6e0-\U0001f6e5\U0001f6e9\U0001f6f0\U0001f6f3"
    r"]"
)
EMOJI_MODIFIER = r"[\U0001f3fb-\U0001f3ff]"
EMOJI_UNIT = (
    rf"(?:{DEFAULT_EMOJI}\ufe0f?|{TEXT_DEFAULT_EMOJI}(?:\ufe0f|(?={EMOJI_MODIFIER})))"
    rf"{EMOJI_MODIFIER}?(?:[\U000e0020-\U000e007e]+\U000e007f)?"
)
CONTRIBUTOR_EMOJI = re.compile(
    r"<a?:[A-Za-z0-9_]+:[0-9]+>|[#*0-9]\ufe0f?\u20e3|"
    rf"[\U0001f1e6-\U0001f1ff]{{2}}|{EMOJI_UNIT}(?:\u200d{EMOJI_UNIT})*"
)
INLINE_FORMAT_SPAN = re.compile(
    r"_(?:__|[^_\n])+?_(?a:\b)|\*(?=\S)(?:\*\*|[^*\n])+?(?<=\S)\*"
    r"|(?P<paired>__|\*\*|~~|\|\|).+?(?P=paired)"
    r"|(?P<backticks>`+).*?[^`\n](?P=backticks)"
)
INLINE_FORMAT_MARKER = re.compile(r"[_*`~|]")


def _url(link):
    return link["url"] if isinstance(link, dict) else link


def _clean_media_url(link):
    parts = urlsplit(_url(link))
    host = parts.netloc
    if parts.hostname in {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}:
        host = "www.bilibili.com"
        parts = parts._replace(scheme="https")
    query = []
    for parameter in parts.query.split("&"):
        key = unquote_plus(parameter.split("=", 1)[0]).lower()
        if parameter and key not in MEDIA_TRACKING_KEYS and not key.startswith("utm_"):
            query.append(parameter)
    return parts._replace(netloc=host, query="&".join(query)).geturl()


def _link(label, url):
    label = re.sub(r"([\\\[\]])", r"\\\1", label)
    return f"[{label}](<{url}>)"


def _link_without_formatting(text, url):
    boundaries = [marker.start() for marker in INLINE_FORMAT_MARKER.finditer(text)]
    links = []
    start = 0
    while start < len(text):
        end = len(text)
        if INLINE_FORMAT_SPAN.search(text[start:].strip()):
            # Try the longest prefixes first. Shorter prefixes can change Markdown word boundaries.
            end = next(
                boundary for boundary in reversed(boundaries)
                if boundary > start and not INLINE_FORMAT_SPAN.search(text[start:boundary].strip())
            )
        part = text[start:end]
        if label := part.strip():
            leading, _, trailing = part.partition(label)
            part = leading + _link(label, url) + trailing
        links.append(part)
        start = end
    return "".join(links)


def _link_literal_text(text, url, *, fallback=""):
    parts = re.split(r"([\\\[\]])", text)
    has_link = False
    for index, part in enumerate(parts):
        if index % 2:
            # Discord can display the backslash when these characters are escaped inside links.
            parts[index] = "\\" + part
        elif part.strip():
            parts[index] = _link_without_formatting(part, url)
            has_link = True
    label = "".join(parts)
    return f"{label} ({_link(fallback, url)})" if fallback and not has_link else label


def _contributor_label(name, url=""):
    if url and re.fullmatch(r"[_*`~|\s]+", name) and INLINE_FORMAT_SPAN.search(name):
        # Keep each link too short to contain a complete Markdown span.
        return re.sub(r"[_*`~|]{1,2}", lambda match: _link(match[0], url), name)

    parts = []
    cursor = 0
    for emoji in CONTRIBUTOR_EMOJI.finditer(name):
        start, end = emoji.span()
        # Keep a combining mark and its decorated character in the same link.
        if end < len(name) and unicodedata.category(name[end]).startswith("M"):
            continue
        parts.extend((name[cursor:start], emoji[0]))
        cursor = end
    parts.append(name[cursor:])

    text = "".join(parts[::2]).strip()
    if url and not text:
        return _link(f"`{name.strip()}`", url)

    # Format the text fragments independently to preserve Discord's emoji tokens.
    for index in range(0, len(parts), 2):
        if label := parts[index].strip():
            leading, _, trailing = parts[index].partition(label)
            if url:
                label = _link_literal_text(label, url)
            else:
                label = re.sub(r"([\\\[\]_*`~|<>]|^(?:-#?|\+|#{1,3})(?=\s))", r"\\\1", label)
                label = re.sub(r"^(\d+)([.)])(?=\s)", r"\1\\\2", label)
            parts[index] = leading + label + trailing
    label = "".join(parts)
    if url and not re.sub(r"[\\\[\]]", "", text).strip():
        label += f" ({_link('Link', url)})"
    return label


def _title_case(text, small_words):
    return " ".join(
        word.lower() if index and word.lower() in small_words else word[:1].upper() + word[1:]
        for index, word in enumerate(text.split())
    )


def _contributors(entries):
    contributors = {}
    for entry in entries:
        user_id = entry.get("id")
        name = (entry.get("name") or "").strip()
        channel_url = _clean_media_url(entry["channel_link"]) if entry.get("channel_link") else ""
        if user_id:
            label = _contributor_label(name or f"Discord user {user_id}", f"https://discord.com/users/{user_id}")
        else:
            label = _contributor_label(name or ("Channel" if channel_url else ""), channel_url)

        key = user_id or (name, channel_url)
        _, channels, contributions = contributors.setdefault(key, (label, [], []))
        if user_id and channel_url:
            channel = rf"\[{_link('Channel', channel_url)}\]"
            if channel not in channels:
                channels.append(channel)
        contribution = entry.get("contribution", "").strip().rstrip(".")
        if contribution:
            if entry.get("contribution_link"):
                contribution = _link(contribution, _url(entry["contribution_link"]))
            if contribution not in contributions:
                contributions.append(contribution)

    lines = []
    for label, channels, contributions in contributors.values():
        label = " ".join(filter(None, (label, *channels)))
        if not label:
            continue
        if contributions:
            text = ", ".join(contributions)
            # A linked contribution starts with "[".
            start = 1 if text.startswith("[") else 0
            text = text[:start] + text[start:start + 1].upper() + text[start + 1:]
            label += f": {text}"
        lines.append(f"- {label}")
    return lines


def _version_ranges(text):
    ranges = re.split(r",\s*", text.strip())
    normalized = [re.sub(r"\s*[-–—]\s*", "-", value) for value in ranges]
    if all(re.fullmatch(VERSION_RANGE, value) for value in normalized):
        normalized.sort(key=lambda value: tuple(
            int(part) for part in value.split("-")[0].rstrip("+").split(".")
        ))
        return ", ".join(normalized)
    return text.strip()


def _versions(versions):
    values = []
    if versions.get("base"):
        values.append(_version_ranges(versions["base"]))
    if versions.get("modifications"):
        values.append(f"{_version_ranges(versions['modifications'])} (with modifications)")
    return ["- " + "; ".join(values)] if values else []


def _number(amount, scale=1):
    value = Decimal(str(amount))
    if scale != 1:
        value = (value / scale).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _rate_value(amount, interval):
    if amount >= 1_000_000:
        value = _number(amount, 1_000_000) + "M"
    elif amount >= 1_000:
        value = _number(amount, 1_000) + "k"
    else:
        value = _number(amount)
    return f"{value}/{interval}"


def _grouped_bullets(rows, depth=0):
    """Write consecutive rows under their shared nested headings."""
    lines = []
    previous = []
    for headings, text in rows:
        shared = 0
        limit = min(len(previous), len(headings))
        while shared < limit and previous[shared] == headings[shared]:
            shared += 1
        for index in range(shared, len(headings)):
            lines.append("  " * (depth + index) + "- " + headings[index])
        lines.append("  " * (depth + len(headings)) + "- " + text)
        previous = headings
    return lines


def _rate_lines(rates):
    rows = []
    hourly = None
    for rate in rates:
        headings = [variant.rstrip(":") + ":" for variant in rate.get("variants", [])]
        if version := rate.get("version"):
            headings.append(f"({_version_ranges(version)})")
        separator = "/" if rate["items"]["type"] == "exclusive" else ", "
        names = rate["items"]["names"]
        label = separator.join(_title_case(name, ARTICLES) for name in names)
        if condition := rate.get("conditions"):
            label += f" ({condition.lower()})"

        interval_parts = [part for part in rate["interval"].split("/") if part]
        if not interval_parts:
            raise ValueError(f"A rate for {label} is missing its interval.")
        if interval_parts[-1].lower() in {"h", "hr", "hrs", "hour", "hours"}:
            interval_parts[-1] = "h"
        interval = "/".join(interval_parts)
        value = _rate_value(rate["amount"], interval)
        if note := rate.get("note"):
            value += f" ({note})"

        if interval.lower() in ALTERNATE_INTERVALS and hourly == (headings, label):
            _, hourly_text = rows[-1]
            indent = "  " * (len(headings) + 1)
            rows[-1] = (headings, f"{hourly_text}\n{indent}- {value}")
        else:
            rows.append((headings, f"{label}: {value}"))
            hourly = (headings, label) if interval == "h" or interval.endswith("/h") else None

    # Keep headings in first-seen order and collect later rows under the same path.
    first_seen = {}
    ordered_rows = []
    for index, (headings, text) in enumerate(rows):
        path = tuple(headings)
        order = tuple(
            first_seen.setdefault(path[:depth], index) for depth in range(1, len(path) + 1)
        )
        ordered_rows.append(((*order, index), headings, text))
    ordered_rows.sort(key=lambda row: row[0])
    return _grouped_bullets((headings, text) for _, headings, text in ordered_rows)


def _text_lines(nodes, depth=0, usage=False):
    lines = []
    number = 0
    for node in nodes:
        children = node.get("children", [])
        numbered = node.get("list_type") == "numbered" or (usage and not children)
        number = number + 1 if numbered else 0
        prefix = f"{number}. " if numbered else "- "
        indent = "  " * depth
        lines.append(indent + prefix + node["text"])
        lines.extend(_text_lines(children, depth + 1, usage=usage and not numbered))
    return lines


def _subsection(title, lines):
    return [f"### {title}", *lines] if lines else []


def _rates(rates):
    drops = [rate for rate in rates.get("drops", []) if rate.get("hide_in_discord") is not True]
    consumed = (rate for rate in rates.get("consumption", []) if rate.get("hide_in_discord") is not True)
    total_indexes = {
        index for index, rate in enumerate(drops)
        if not rate.get("version") and not rate.get("variants")
        and len(rate["items"]["names"]) == 1
        and rate["items"]["names"][0].lower() in TOTAL_ITEMS
    }
    ordered = [rate for index, rate in enumerate(drops) if index in total_indexes]
    ordered.extend(rate for index, rate in enumerate(drops) if index not in total_indexes)
    return (
        _rate_lines(ordered)
        + _subsection("Consumes", _rate_lines(consumed))
        + _subsection("Notes", _text_lines(rates.get("notes", [])))
    )


def _lag_info(lag):
    lines = []
    environment = lag.get("environment") or {}
    cpu = environment.get("cpu")
    measurements = lag.get("idle", []) + lag.get("active", [])
    variant = ""
    if cpu and measurements and len(measurements[0]["conditions"]) == 1:
        conditions = measurements[0]["conditions"]
        if all(entry["conditions"] == conditions for entry in measurements):
            variant = conditions[0]

    if cpu:
        text = f"- Test environment: CPU {cpu}"
        if environment.get("has_lithium"):
            text += f" with {_link('Lithium', 'https://modrinth.com/project/gvQqBUqZ')}"
        if version := environment.get("version"):
            text += f" in {_version_ranges(version)}"
        if variant:
            text += f" using {variant}"
        lines.append(text)

    for key, title in (("idle", "Idle"), ("active", "Active")):
        entries = lag.get(key, [])
        if len(entries) == 1 and (not entries[0]["conditions"] or variant):
            lines.append(f"- {title}: {_number(entries[0]['lag'])}mspt")
        elif entries:
            rows = []
            for entry in entries:
                conditions = entry["conditions"]
                value = _number(entry["lag"]) + "mspt"
                headings = [condition.rstrip(":") + ":" for condition in conditions[:-1]]
                text = f"{conditions[-1]}: {value}" if conditions else value
                rows.append((headings, text))
            lines.extend([f"- {title}:", *_grouped_bullets(rows, depth=1)])
    return lines + _subsection("Notes", _text_lines(lag.get("notes", [])))


def _file_url(link):
    url = _url(link)
    parts = urlsplit(url)
    if parts.hostname in DISCORD_CDN_HOSTS:
        return parts._replace(scheme="https", netloc="cdn.tmcc.dev").geturl()
    return url


def _link_figure_numbers(numbers, figure_urls):
    def replace(match):
        first = match[1]
        last = match[2] or first
        if first not in figure_urls or last not in figure_urls:
            return match[0]
        start, end = int(first), int(last)
        if not 0 <= end - start < len(figure_urls):
            return match[0]
        labels = [str(number) for number in range(start, end + 1)]
        if any(label not in figure_urls for label in labels):
            return match[0]
        return ", ".join(_link(label, figure_urls[label]) for label in labels)

    return FIGURE_RANGE.sub(replace, numbers)


def _inline_links(text, figure_urls):
    """Link figure references and bare attachments around existing Markdown links and code."""

    def replace(match):
        if number := match["figure_number"]:
            url = figure_urls.get(number)
            return _link(match[0], url) if url else match[0]
        if numbers := match["figure_list"]:
            return match["figures_prefix"] + _link_figure_numbers(numbers, figure_urls)

        bare = match["bare"]
        url = bare.rstrip(".,;:!?*") if bare else match["autolink"]
        if not url:
            return match[0]
        try:
            parts = urlsplit(url)
        except ValueError:
            return match[0]
        if parts.hostname not in FILE_CDN_HOSTS:
            return match[0]
        name = " ".join(unquote(parts.path.rsplit("/", 1)[-1]).splitlines())
        if not name or ("." not in name and not parts.path.startswith("/attachments/")):
            return match[0]
        punctuation = bare[len(url):] if bare else ""
        return _link_literal_text(name, _file_url(url), fallback="File") + punctuation

    return INLINE_LINK_RE.sub(replace, text)


def _schematic_viewer_url(node):
    url = _file_url(node["url"])
    if urlsplit(url).path.lower().endswith(VIEWABLE_SCHEMATICS):
        return "https://viewer.tmcc.dev/?" + urlencode({"url": url})
    return None


def _file_link(node, fallback, *, include_view=False):
    note = node.get("note", "").strip().rstrip(":")
    if label := re.fullmatch(r"\[([^\]]+)\]\(<?", note):
        note = label[1]
    link = _link(note or fallback, _file_url(node["url"]))
    if include_view and (viewer_url := _schematic_viewer_url(node)):
        link += rf" \[{_link('View', viewer_url)}\]"
    return link


def _file_tree(nodes, depth, *, include_view):
    indent = "  " * depth
    for index, node in enumerate(nodes, start=1):
        if node["type"] == "folder":
            name = node["name"].rstrip(":")
            suffix = "" if VERSION_GROUP.fullmatch(name) else ":"
            yield f"{indent}- {name}{suffix}"
            yield from _file_tree(node["children"], depth + 1, include_view=include_view)
        else:
            link = _file_link(node, node.get("name") or f"File {index}", include_view=include_view)
            yield f"{indent}- {link}"


def _file_nodes(nodes):
    for node in nodes:
        if node["type"] == "folder":
            yield from _file_nodes(node["children"])
        else:
            yield node


def _file_group(nodes, singular, plural, *, include_view=False):
    if not nodes:
        return []
    if len(nodes) == 1 and nodes[0]["type"] == "file":
        node = nodes[0]
        link = _file_link(node, singular, include_view=include_view)
        return [f"- {singular}: {link}" if node.get("note") else f"- {link}"]
    return [f"- {plural}:", *_file_tree(nodes, depth=1, include_view=include_view)]


def _files(files, website_url, *, images):
    schematics = files.get("schematics", [])
    worlds = files.get("world_downloads", [])
    schematic_count = sum(1 for _ in _file_nodes(schematics))
    if website_url and schematic_count > INLINE_SCHEMATIC_LIMIT:
        browser_url = website_url + "?modal=file-browser"
        lines = [f"- {_link('Schematics', browser_url)}"]
    else:
        lines = _file_group(schematics, "Schematic", "Schematics", include_view=True)
    if website_url and any(node["type"] == "folder" for node in worlds):
        world_browser_url = website_url + "?modal=world-browser"
        lines.append(f"- {_link('World Downloads', world_browser_url)}")
    else:
        lines.extend(_file_group(worlds, "World Download", "World Downloads"))
    if len(images) == 1:
        lines.append(f"- {_link('Image', images[0])}")
    elif website_url and images:
        gallery_url = website_url.rstrip("/") + "?tab=gallery"
        lines.append(f"- {_link('Images', gallery_url)}")

    return lines


def _sections(post, file_rows, figure_urls):
    instructions = post.get("instructions") or {}
    candidates = [
        ("Designers", _contributors(post.get("designers", []))),
        ("Credits", _contributors(post.get("credits", []))),
        ("Versions", _versions(post.get("versions", {}))),
        ("Rates", _rates(post.get("rates") or {})),
        ("Lag Info", _lag_info(post.get("lag_info") or {})),
        ("Video Links", [
            "- " + _link(
                _title_case(video["name"], VIDEO_SMALL_WORDS), _clean_media_url(video["url"])
            )
            for video in post.get("video_links", [])
        ]),
        ("Files", file_rows),
        ("Description", _text_lines(post.get("description", []))),
        ("Positives", _text_lines(post.get("positives", []))),
        ("Negatives", _text_lines(post.get("negatives", []))),
        ("Design Specifications", _text_lines(post.get("design_specifications", []))),
        ("Instructions", [
            *_subsection("Notes", _text_lines(instructions.get("notes", []))),
            *_subsection("Build", _text_lines(instructions.get("build", []))),
            *_subsection("Usage", _text_lines(instructions.get("usage", []), usage=True)),
        ]),
    ]
    sections = []
    for title, lines in candidates:
        if lines:
            if title != "Files":
                lines = [_inline_links(line, figure_urls) for line in lines]
            markdown = "\n".join([f"## {title}", *lines])
            sections.append((title, [[_text_display(markdown)]]))
    return sections


def _website_url(design, post_id):
    record_id = design.get("post_id")
    if post_id is None:
        post_id = record_id
    elif record_id is not None and str(post_id) != str(record_id):
        raise ValueError("The requested post ID differs from the record's post ID.")
    if post_id is None:
        return None
    if not re.fullmatch(r"[1-9]\d*", str(post_id)):
        raise ValueError("A website link requires a positive integer post ID.")

    return post_website_url(int(post_id))


def _text_display(markdown):
    return {"type": TEXT_DISPLAY, "content": markdown}


def _media_gallery(urls):
    return {"type": MEDIA_GALLERY, "items": [{"media": {"url": url}} for url in urls]}


def _image_divider():
    return {"type": SEPARATOR, "divider": True, "spacing": 2}


def _link_button(label, url):
    return {"type": BUTTON, "style": LINK_BUTTON_STYLE, "label": label, "url": url}


def _post_sections(design, post_id, top_message_url=None):
    post = design.get("post_data", design)
    website_url = _website_url(design, post_id)
    files = post.get("files", {})
    images = [_file_url(node["url"]) for node in _file_nodes(files.get("images", []))]
    figures = [
        (str(figure["figure_number"]), _file_url(figure["url"]))
        for figure in sorted(post.get("figures", []), key=lambda figure: figure["figure_number"])
    ]
    file_rows = _files(files, website_url, images=images)
    text_sections = _sections(post, file_rows, dict(figures))
    sections = []
    if images:
        first_image_components = [_media_gallery(images[:1])]
        if text_sections:
            first_image_components.append(_image_divider())
        sections.append(("Post image", [first_image_components]))

    sections.extend(text_sections)

    if len(images) > 1:
        galleries = [
            [_media_gallery(images[start:start + MEDIA_GALLERY_LIMIT])]
            for start in range(1, len(images), MEDIA_GALLERY_LIMIT)
        ]
        galleries[0].insert(0, _image_divider())
        sections.append(("Image gallery", galleries))

    figure_groups = []
    for index, (number, url) in enumerate(figures):
        label = f"*Figure {number}.*"
        markdown = f"- {_link(label, url)}"
        if index == 0:
            markdown = "## Figures\n" + markdown
        figure_groups.append([_text_display(markdown), _media_gallery([url])])
    figure_sections = [("Figures", figure_groups)] if figure_groups else []

    buttons = []
    if website_url:
        buttons.append(_link_button("Website Link", website_url))
    schematics = _file_nodes(files.get("schematics", []))
    viewer_urls = (_schematic_viewer_url(node) for node in schematics)
    viewer_url = next((url for url in viewer_urls if url), None)
    if viewer_url and len(viewer_url) <= LINK_BUTTON_URL_LIMIT:
        buttons.append(_link_button("View Schematic", viewer_url))
    if buttons or top_message_url:
        # Reserve space before Discord gives us the first message's URL.
        buttons.append(_link_button("Jump to Top", top_message_url))
        footer_sections = figure_sections or sections
        if not footer_sections:
            footer_sections.append(("Links", []))
        footer_sections[-1][1].append([{"type": ACTION_ROW, "components": buttons}])
    return sections, figure_sections


def _walk_components(components):
    for component in components:
        yield component
        yield from _walk_components(component.get("components", []))


def _component_markdown(components):
    return "\n".join(
        component["content"] for component in _walk_components(components)
        if component["type"] == TEXT_DISPLAY
    )


def format_post(design, *, post_id=None):
    """Return the continuous Markdown preview in section order."""
    sections, figure_sections = _post_sections(design, post_id)
    return _component_markdown(
        component for _, groups in sections + figure_sections for group in groups for component in group
    )


def format_crosslink(original_post, image):
    """Format a crosslink with one image link."""
    images = image if isinstance(image, (list, tuple)) else [image]
    if len(images) != 1:
        raise ValueError("A crosslink needs exactly one image.")
    return f"## Original Post\n- {_url(original_post)}\n## Image\n- {_url(images[0])}"


def _message_length(text):
    return len(text.encode("utf-16-le")) // 2


def _split_section(title, section, max_length):
    """Prefer top-level list breaks, then line breaks in an oversized item."""
    if _message_length(section) <= max_length:
        return [section]
    blocks = []
    headings = []
    for line in section.split("\n"):
        if line.startswith(("## ", "### ")):
            headings.append(line)
        elif headings or not blocks or not line.startswith("  "):
            blocks.append("\n".join([*headings, line]))
            headings = []
        else:
            blocks[-1] += "\n" + line
    if headings:
        blocks.append("\n".join(headings))

    parts = []
    current = None
    for block in blocks:
        if _message_length(block) > max_length:
            if current is not None:
                parts.append(current)
                current = None
            lines = block.split("\n")
        else:
            lines = [block]
        for line in lines:
            if _message_length(line) > max_length:
                raise ValueError(f"A line in {title} exceeds the {max_length}-character limit.")
            combined = current + "\n" + line if current is not None else line
            if _message_length(combined) > max_length:
                parts.append(current)
                current = line
            else:
                current = combined
    if current is not None:
        parts.append(current)
    return parts


def _within_component_limits(components, max_length):
    nested = list(_walk_components(components))
    return len(nested) <= COMPONENT_LIMIT and sum(
        _message_length(c["content"]) for c in nested if c["type"] == TEXT_DISPLAY
    ) <= max_length


def _pack_components(groups, max_length):
    components = []
    for group in groups:
        if components and components[-1]["type"] == group[0]["type"] == TEXT_DISPLAY:
            joined = components[-1]["content"] + "\n" + group[0]["content"]
            combined = [*components[:-1], _text_display(joined), *group[1:]]
        else:
            combined = components + group
        if not _within_component_limits(combined, max_length):
            if not _within_component_limits(group, max_length):
                raise ValueError("A rendered block exceeds Discord's message component or text limits.")
            yield components
            components = group
        else:
            components = combined
    if components:
        yield components


def _section_components(title, groups, max_length):
    parts = []
    for group in groups:
        first = group[0]
        if first["type"] != TEXT_DISPLAY:
            parts.append(group)
            continue
        parts.extend([_text_display(part)] for part in _split_section(title, first["content"], max_length))
        parts[-1].extend(group[1:])
    # Keep the whole section together when it fits in a single message.
    yield from _pack_components(parts, max_length)


def plan_post(design, *, post_id=None, max_length=TEXT_DISPLAY_LIMIT, top_message_url=None):
    """Return Markdown previews and Discord message bodies with an optional jump link."""
    if not 1 <= max_length <= TEXT_DISPLAY_LIMIT:
        raise ValueError(f"max_length must be between 1 and {TEXT_DISPLAY_LIMIT}.")
    sections, figure_sections = _post_sections(design, post_id, top_message_url)
    if not sections:
        if not figure_sections:
            raise ValueError("The record has no Discord post content.")
        sections = [("Starter", [[_text_display("See figures below.")]])]

    messages = []
    previews = []
    # Start figures in a reply so the forum card draws media from the farm galleries.
    for section_batch in (sections, figure_sections):
        section_groups = (
            group
            for title, blocks in section_batch
            for group in _section_components(title, blocks, max_length)
        )
        for components in _pack_components(section_groups, max_length):
            messages.append({"flags": COMPONENTS_V2, "allowed_mentions": {"parse": []}, "components": components})
            previews.append(_component_markdown(components))
    footer = messages[-1]["components"][-1]
    if footer["type"] == ACTION_ROW and not top_message_url:
        footer["components"].pop()
    return {"starter": previews[0], "replies": previews[1:], "messages": messages, "max_length": max_length}


def _main():
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("input", help="JSON file containing a post, design record, or design export")
    cli.add_argument("--design", help="Decimal post ID, slug, or Discord thread ID for a record in an export")
    cli.add_argument("--post-id", type=int, help="Decimal post ID for a bare post_data object")
    cli.add_argument("--plan", action="store_true", help="Print the Discord Components V2 message plan as JSON")
    cli.add_argument("--top-message-url", help="Include a Jump to Top button in the message plan")
    args = cli.parse_args()

    try:
        with open(args.input, encoding="utf-8") as source:
            design = json.load(source)
        if isinstance(design, list):
            if not args.design:
                cli.error("--design is required when the input is a design export")
            matches = [
                record for record in design
                if args.design in (record.get("slug"), str(record.get("thread_id")), str(record.get("post_id")))
            ]
            if len(matches) != 1:
                cli.error(f"--design matched {len(matches)} records. Use the exact thread ID.")
            design = matches[0]
        if not isinstance(design, dict):
            cli.error("expected a JSON object or a design export")
        if args.plan:
            plan = plan_post(design, post_id=args.post_id, top_message_url=args.top_message_url)
            print(json.dumps(plan, indent=2, ensure_ascii=False))
        else:
            print(format_post(design, post_id=args.post_id))
    except (OSError, ValueError, KeyError, TypeError) as error:
        cli.error(str(error))


if __name__ == "__main__":
    _main()
