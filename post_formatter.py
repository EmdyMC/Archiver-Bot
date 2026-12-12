"""Render a MongoDB design record as Discord Markdown and Components V2.

format_post returns a continuous Markdown preview. plan_post returns the
starter and reply previews plus Discord API message bodies in posting order.
For a bare post_data dictionary, supply the decimal post_id to include the
website link and use the file browser for nested downloads.
"""

import argparse
import json
import re
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import unquote_plus, urlsplit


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
MEDIA_TRACKING_KEYS = {"si", "feature", "vd_source", "spm_id_from"}
COMPONENTS_V2 = 1 << 15
TEXT_DISPLAY = 10
MEDIA_GALLERY = 12
TEXT_DISPLAY_LIMIT = 4_000
COMPONENT_LIMIT = 40
DISCORD_CDN_HOSTS = {"cdn.discordapp.com", "media.discordapp.net"}
FIGURE_REFERENCE = re.compile(r"\bfigures?\s+[1-9]\d*\b", re.IGNORECASE)
BASE36_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"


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


def _title_case(text, small_words):
    return " ".join(
        word.lower() if index and word.lower() in small_words else word[:1].upper() + word[1:]
        for index, word in enumerate(text.split())
    )


def _contributors(entries):
    contributors = {}
    for entry in entries:
        user_id = entry.get("id")
        label = entry.get("name", "")
        channel_url = _clean_media_url(entry["channel_link"]) if entry.get("channel_link") else ""
        if user_id:
            label = _link(label or f"Discord user {user_id}", f"https://discord.com/users/{user_id}")
            if channel_url:
                label += f" ({_link('Channel', channel_url)})"
        elif channel_url and label:
            label = _link(label, channel_url)

        _, contributions = contributors.setdefault(user_id or label, (label, []))
        contribution = entry.get("contribution", "").strip().rstrip(".")
        if contribution:
            if entry.get("contribution_link"):
                contribution = _link(contribution, _url(entry["contribution_link"]))
            if contribution not in contributions:
                contributions.append(contribution)

    lines = []
    for label, contributions in contributors.values():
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

    return _grouped_bullets(rows)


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
    notes = _text_lines(rates.get("notes", []))
    if any(FIGURE_REFERENCE.search(line) for line in notes):
        return []

    drops = rates.get("drops", [])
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
        + _subsection("Consumes", _rate_lines(rates.get("consumption", [])))
        + _subsection("Notes", notes)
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
            text += " with Lithium"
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


def _file_link(node, fallback):
    note = node.get("note", "").strip().rstrip(":")
    if label := re.fullmatch(r"\[([^\]]+)\]\(<?", note):
        note = label[1]
    return _link(note or fallback, _file_url(node["url"]))


def _file_tree(nodes, depth):
    indent = "  " * depth
    for index, node in enumerate(nodes, start=1):
        if node["type"] == "folder":
            name = node["name"].rstrip(":")
            yield f"{indent}- {name}:"
            yield from _file_tree(node["children"], depth + 1)
        else:
            link = _file_link(node, node.get("name") or f"File {index}")
            yield f"{indent}- {link}"


def _first_image(nodes):
    for node in nodes:
        if node["type"] == "file":
            return _file_url(node["url"])
        if url := _first_image(node["children"]):
            return url
    return None


def _file_group(nodes, singular, plural):
    if not nodes:
        return []
    if len(nodes) == 1 and nodes[0]["type"] == "file":
        node = nodes[0]
        link = _file_link(node, singular)
        return [f"- {singular}: {link}" if node.get("note") else f"- {link}"]
    return [f"- {plural}:", *_file_tree(nodes, depth=1)]


def _files(files, website_url, images_first):
    images = _file_group(files.get("images", []), "Image", "Images")
    has_folder = any(node["type"] == "folder" for nodes in files.values() for node in nodes)
    if website_url and has_folder:
        downloads = [f"- {_link('Open File Browser', website_url + '?modal=file-browser')}"]
    else:
        downloads = _file_group(files.get("schematics", []), "Schematic", "Schematics")
        downloads += _file_group(files.get("world_downloads", []), "World Download", "World Downloads")
    return images + downloads if images_first else downloads + images


def _sections(post, website_url, images_first):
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
        ("Files", _files(post.get("files", {}), website_url, images_first)),
        ("Description", _text_lines(post.get("description", []))),
        ("Positives", _text_lines(post.get("positives", []))),
        ("Negatives", _text_lines(post.get("negatives", []))),
        ("Design Specifications", _text_lines(post.get("design_specifications", []))),
        ("Instructions", [
            *_subsection("Notes", _text_lines(instructions.get("notes", []))),
            *_subsection("Build", _text_lines(instructions.get("build", []))),
            *_subsection("How to use", _text_lines(instructions.get("usage", []), usage=True)),
        ]),
    ]
    return {title: "\n".join([f"## {title}", *lines]) for title, lines in candidates if lines}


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

    number = int(post_id)
    encoded_id = ""
    while number:
        number, remainder = divmod(number, 36)
        encoded_id = BASE36_DIGITS[remainder] + encoded_id
    return f"https://tmcc.dev/designs/{encoded_id}/"


def _post_sections(design, post_id, images_first):
    post = design.get("post_data", design)
    website_url = _website_url(design, post_id)
    first_image = _first_image(post.get("files", {}).get("images", []))
    sections = [
        (title, [(markdown, first_image if title == "Files" else None)])
        for title, markdown in _sections(post, website_url, images_first).items()
    ]

    figures = sorted(post.get("figures", []), key=lambda figure: figure["figure_number"])
    figure_blocks = []
    for index, figure in enumerate(figures):
        url = _file_url(figure["url"])
        label = f"*Figure {figure['figure_number']}.*"
        markdown = f"- {_link(label, url)}"
        if index == 0:
            markdown = "## Figures\n" + markdown
        figure_blocks.append((markdown, url))
    if figure_blocks:
        sections.append(("Figures", figure_blocks))

    if website_url:
        if not sections:
            sections.append(("Website Link", []))
        sections[-1][1].append((f"-# [Website Link]({website_url})", None))
    return sections


def format_post(design, *, post_id=None, images_first=False):
    """Return the continuous Markdown preview in section order."""
    sections = _post_sections(design, post_id, images_first)
    return "\n".join(markdown for _, blocks in sections for markdown, _ in blocks)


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


def _pack_components(groups, max_length):
    components = []
    for group in groups:
        if components and components[-1]["type"] == group[0]["type"] == TEXT_DISPLAY:
            joined = components[-1]["content"] + "\n" + group[0]["content"]
            combined = [*components[:-1], {"type": TEXT_DISPLAY, "content": joined}, *group[1:]]
        else:
            combined = components + group
        text_length = sum(_message_length(c["content"]) for c in combined if c["type"] == TEXT_DISPLAY)
        if text_length > max_length or len(combined) > COMPONENT_LIMIT:
            yield components
            components = group
        else:
            components = combined
    if components:
        yield components


def _section_components(title, blocks, max_length):
    groups = []
    for markdown, media_url in blocks:
        parts = _split_section(title, markdown, max_length)
        groups.extend([{"type": TEXT_DISPLAY, "content": part}] for part in parts)
        if media_url:
            groups[-1].append({"type": MEDIA_GALLERY, "items": [{"media": {"url": media_url}}]})
    # Keep the whole section together when it fits in a single message.
    yield from _pack_components(groups, max_length)


def plan_post(design, *, post_id=None, max_length=TEXT_DISPLAY_LIMIT, images_first=False):
    """Return Markdown previews and Components V2 message bodies in posting order."""
    if not 1 <= max_length <= TEXT_DISPLAY_LIMIT:
        raise ValueError(f"max_length must be between 1 and {TEXT_DISPLAY_LIMIT}.")
    sections = _post_sections(design, post_id, images_first)
    section_groups = (
        group
        for title, blocks in sections
        for group in _section_components(title, blocks, max_length)
    )
    messages = []
    previews = []
    for components in _pack_components(section_groups, max_length):
        messages.append({"flags": COMPONENTS_V2, "allowed_mentions": {"parse": []}, "components": components})
        previews.append("\n".join(c["content"] for c in components if c["type"] == TEXT_DISPLAY))
    if not messages:
        raise ValueError("The record has no Discord post content.")
    return {"starter": previews[0], "replies": previews[1:], "messages": messages, "max_length": max_length}


def _main():
    cli = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    cli.add_argument("input", help="JSON file containing a post, design record, or design export")
    cli.add_argument("--design", help="Decimal post ID, slug, or Discord thread ID for a record in an export")
    cli.add_argument("--post-id", type=int, help="Decimal post ID for a bare post_data object")
    cli.add_argument("--plan", action="store_true", help="Print the Discord Components V2 message plan as JSON")
    cli.add_argument("--images-first", action="store_true", help="Put image links first under Files")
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
            plan = plan_post(design, post_id=args.post_id, images_first=args.images_first)
            print(json.dumps(plan, indent=2, ensure_ascii=False))
        else:
            print(format_post(design, post_id=args.post_id, images_first=args.images_first))
    except (OSError, ValueError, KeyError, TypeError) as error:
        cli.error(str(error))


if __name__ == "__main__":
    _main()
