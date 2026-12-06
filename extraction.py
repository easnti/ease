#!/usr/bin/env python3
"""Standalone selectable-text and embedded-image PDF extraction pipeline."""

import hashlib
import importlib
import json
import os
import re
import sys
from pathlib import Path

try:
    pymupdf = importlib.import_module("pymupdf")
except Exception as exc:
    PYMUPDF_IMPORT_ERROR = exc
    pymupdf = None

    if os.name == "nt":
        global_site_packages = Path(sys.base_prefix) / "Lib" / "site-packages"
        if global_site_packages.is_dir():
            global_site_text = str(global_site_packages)
            if global_site_text not in sys.path:
                sys.path.append(global_site_text)
            importlib.invalidate_caches()
            try:
                pymupdf = importlib.import_module("pymupdf")
                PYMUPDF_IMPORT_ERROR = None
            except Exception as global_exc:
                PYMUPDF_IMPORT_ERROR = global_exc
else:
    PYMUPDF_IMPORT_ERROR = None


DEFAULT_INPUT_PATH = "./books"
DEFAULT_OUTPUT_PATH = "./output"


def prompt_path(label, default):
    value = input(f"{label} [{default}]: ").strip()
    if not value:
        value = str(default)
    return Path(value).expanduser().resolve()


def prompt_choice(prompt, choices):
    while True:
        value = input(prompt).strip().lower()
        if value in choices:
            return value


def safe_name(value):
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip())
    return name.strip("._") or "document"


def discover_pdfs(input_path):
    if input_path.is_file():
        if input_path.suffix.lower() != ".pdf":
            raise ValueError(f"Input file is not a PDF: {input_path}")
        return [input_path]
    if input_path.is_dir():
        return sorted(
            (path for path in input_path.rglob("*") if path.is_file() and path.suffix.lower() == ".pdf"),
            key=lambda path: str(path).lower(),
        )
    raise ValueError(f"Input path does not exist: {input_path}")


def choose_pdfs(pdf_paths):
    if not pdf_paths:
        raise ValueError("No PDF files were found.")
    if len(pdf_paths) == 1:
        return pdf_paths

    print("\nDiscovered PDF files:")
    for number, path in enumerate(pdf_paths, start=1):
        print(f"  [{number}] {path}")
    print(f"  [A] All {len(pdf_paths)} PDFs")

    while True:
        choice = input("Choose a PDF number or A for all: ").strip().lower()
        if choice == "a":
            return pdf_paths
        if choice.isdigit():
            number = int(choice)
            if 1 <= number <= len(pdf_paths):
                return [pdf_paths[number - 1]]
        print("Invalid selection. Enter a PDF number or A.")


def document_output_folder(output_root, pdf_path):
    base_name = safe_name(pdf_path.stem)
    folder = output_root / base_name
    if not folder.exists():
        return folder

    try:
        marker = folder / "source.json"
        if marker.exists():
            saved_source = json.loads(marker.read_text(encoding="utf-8")).get("source")
            if saved_source and Path(saved_source).resolve() == pdf_path.resolve():
                return folder
    except (OSError, json.JSONDecodeError):
        pass

    digest = hashlib.sha1(str(pdf_path.resolve()).encode("utf-8")).hexdigest()[:8]
    folder = output_root / f"{base_name}_{digest}"
    return folder


def extract_text_fragments(page):
    text = page.get_text("text", sort=True)
    fragments = []
    for line in text.splitlines():
        fragment = line.strip()
        if fragment:
            fragments.append(fragment)
    return fragments


def extract_page_images(page, pdf_page_index, assets_dir):
    assets_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    seen_xrefs = set()

    try:
        image_xrefs = page.get_images(full=True)
    except Exception as exc:
        print(f"  Warning: could not inspect images on PDF page {pdf_page_index + 1}: {exc}")
        return entries

    fallback_number = 1
    page_text = page.get_text("text", sort=True)
    figure_matches = re.findall(r"(?i)\b(Figure|Fig\.?)\s*([0-9]+(?:\.[0-9]+)*)", page_text)

    for image_record in image_xrefs:
        xref = image_record[0]
        if xref <= 0 or xref in seen_xrefs:
            continue
        seen_xrefs.add(xref)

        asset_id = f"img_p{pdf_page_index:03d}_{fallback_number:03d}"
        filename = f"image_p{pdf_page_index:03d}_{fallback_number:03d}.png"

        if len(figure_matches) == 1:
            figure_number = figure_matches[0][1].replace(".", "_")
            filename = f"figure_{figure_number}.png"

        destination = assets_dir / filename
        if destination.exists():
            destination = assets_dir / f"image_p{pdf_page_index:03d}_{fallback_number:03d}.png"

        try:
            extracted = page.parent.extract_image(xref)
            image_bytes = extracted.get("image")
            image_ext = (extracted.get("ext") or "png").lower()
            if not image_bytes:
                raise ValueError("no embedded image bytes")
            if image_ext not in {"png", "jpg", "jpeg", "tiff", "tif", "webp", "jp2", "jpx", "jb2"}:
                image_ext = "png"
            destination = destination.with_suffix("." + ("jpg" if image_ext in {"jpg", "jpeg"} else image_ext))
            if destination.exists():
                suffix = destination.suffix.lstrip(".")
                destination = assets_dir / f"image_p{pdf_page_index:03d}_{fallback_number:03d}.{suffix}"
            destination.write_bytes(image_bytes)
        except Exception:
            try:
                rects = page.get_image_rects(xref)
                if not rects:
                    raise ValueError("image has no visible page rectangle")
                clip = rects[0]
                for rect in rects[1:]:
                    clip |= rect
                pixmap = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), clip=clip, alpha=True)
                destination = assets_dir / f"image_p{pdf_page_index:03d}_{fallback_number:03d}.png"
                pixmap.save(str(destination))
            except Exception as exc:
                print(f"  Warning: could not extract image {asset_id} on PDF page {pdf_page_index + 1}: unsupported colorspace or image encoding ({exc})")
                fallback_number += 1
                continue

        entries.append({
            "id": asset_id,
            "name": destination.stem,
            "path": f"assets/{destination.name}",
        })
        fallback_number += 1

    return entries


def extract_pdf(pdf_path, document_folder):
    if pymupdf is None:
        raise RuntimeError("PyMuPDF is not available in the active Python environment.")

    document_folder.mkdir(parents=True, exist_ok=True)
    assets_dir = document_folder / "assets"
    raw = {"Document": safe_name(pdf_path.stem), "Pages": []}

    print(f"\nExtracting: {pdf_path}")
    document = pymupdf.open(str(pdf_path))
    try:
        for pdf_page_index in range(document.page_count):
            page = document.load_page(pdf_page_index)
            fragments = extract_text_fragments(page)
            assets = extract_page_images(page, pdf_page_index, assets_dir)
            raw["Pages"].append({
                "PDFPageIndex": pdf_page_index,
                "Page": None,
                "Content": fragments,
                "Assets": assets,
            })
            if (pdf_page_index + 1) % 25 == 0 or pdf_page_index + 1 == document.page_count:
                print(f"  Extracted page {pdf_page_index + 1}/{document.page_count}")
    finally:
        document.close()

    source_marker = {
        "source": str(pdf_path.resolve()),
        "document_count": len(raw["Pages"]),
    }
    (document_folder / "source.json").write_text(
        json.dumps(source_marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    raw_path = document_folder / "raw_extraction.json"
    raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    empty_pages = [page["PDFPageIndex"] + 1 for page in raw["Pages"] if not page["Content"]]
    if empty_pages:
        print("  Warning: pages with no selectable text: " + ", ".join(map(str, empty_pages)))

    print(f"  Raw extraction saved: {raw_path}")
    return raw


def build_repetition_report(raw):
    pages = raw["Pages"]
    max_index = max((len(page["Content"]) for page in pages), default=-1)

    lines = []
    lines.append("REPETITION AND CONTENT INDEX REPORT")
    lines.append("===================================")
    lines.append(f"Document: {raw['Document']}")
    lines.append(f"Pages: {len(pages)}")
    lines.append("")

    for index in range(max_index + 1):
        values = []
        present_page_numbers = []
        missing = []
        for page in pages:
            content = page["Content"]
            if index < len(content):
                value = content[index].strip()
                values.append(value)
                present_page_numbers.append(page["PDFPageIndex"] + 1)
            else:
                missing.append(page["PDFPageIndex"] + 1)

        lines.append(f"Candidate repeated index: {index}")
        lines.append(f"Appears on: {len(present_page_numbers)} / {len(pages)} pages")
        unique_values = list(dict.fromkeys(values))
        examples = unique_values[:8]
        if len(examples) <= 5:
            lines.append("Examples: " + (", ".join(repr(value) for value in examples) if examples else "(no values)"))
        else:
            lines.append("Examples:")
            for value in examples:
                lines.append(f"  {value!r}")
        if missing:
            lines.append("Missing on PDF pages: " + ", ".join(map(str, missing[:30])))
            if len(missing) > 30:
                lines.append(f"  ... and {len(missing) - 30} more")

        differing = []
        if values:
            from collections import Counter
            counts = Counter(values)
            differing = [item for item, count in counts.items() if count > 1]
        if differing:
            lines.append("Repeated values at this index:")
            for value in differing[:8]:
                lines.append(f"  {value!r}")
        lines.append("")

    lines.append("COMPLETE PAGE PREVIEWS")
    lines.append("======================")
    preview_indexes = list(range(0, min(len(pages), 8)))
    if len(pages) > 8:
        preview_indexes = preview_indexes[:4] + list(range(len(pages) - 4, len(pages)))
    for preview_index in preview_indexes:
        page = pages[preview_index]
        lines.append(f"PDF page {page['PDFPageIndex'] + 1} (PDFPageIndex {page['PDFPageIndex']})")
        if not page["Content"]:
            lines.append("  (no selectable text)")
        for index, fragment in enumerate(page["Content"]):
            lines.append(f"  [{index}] {fragment!r}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def save_repetition_report(document_folder, raw):
    report = build_repetition_report(raw)
    report_path = document_folder / "repetition_report.txt"
    report_path.write_text(report, encoding="utf-8")
    print("\n" + report)
    print(f"Repetition report saved: {report_path}")
    return report_path

def value_at_index(page, index):
    content = page.get("Content", [])
    if 0 <= index < len(content):
        value = content[index].strip()
        return value or None
    return None


def collect_index_values(raw, index):
    return [value_at_index(page, index) for page in raw["Pages"]]


# ---------------------------------------------------------------------------
# Automatic unit detection
#
# A unit heading is a short line that STARTS with a keyword (Unit, Chapter, ...)
# followed by a number written as a digit, a word (one..twenty) or a roman
# numeral. Candidates are then filtered by sequence (1, 2, 3 ...), so stray
# cross-references such as "Unit 7 explains ..." inside another unit are ignored.
# ---------------------------------------------------------------------------

UNIT_KEYWORDS = ("unit", "chapter", "topic", "module", "lesson")
NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
}
MAX_UNIT_NUMBER = 30
MAX_UNIT_GAP = 2          # unit numbers may skip at most this many between boundaries
MAX_HEADING_WORDS = 14
UNIT_HEADING_RE = re.compile(
    r"^\W*(" + "|".join(UNIT_KEYWORDS) + r")(?![A-Za-z])\W*(?:(?:no|number)\b\.?\W*)?([A-Za-z]+|\d+)",
    re.IGNORECASE,
)

ROMAN_RE = re.compile(r"^M{0,3}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$")
ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


def roman_to_int(token):
    upper = token.upper()
    if not upper or not ROMAN_RE.match(upper):
        return None
    total = 0
    for position, char in enumerate(upper):
        value = ROMAN_VALUES[char]
        if position + 1 < len(upper) and ROMAN_VALUES[upper[position + 1]] > value:
            total -= value
        else:
            total += value
    return total


def int_to_roman(number):
    if not 0 < number < 4000:
        return None
    parts = []
    for value, symbol in (
        (1000, "M"), (900, "CM"), (500, "D"), (400, "CD"), (100, "C"), (90, "XC"),
        (50, "L"), (40, "XL"), (10, "X"), (9, "IX"), (5, "V"), (4, "IV"), (1, "I"),
    ):
        while number >= value:
            parts.append(symbol)
            number -= value
    return "".join(parts)


def parse_unit_number(token, rest):
    if token.isdigit():
        if re.match(r"\.\d", rest):      # "3.2" is a section number, not a unit
            return None
        value = int(token)
        return value if 1 <= value <= MAX_UNIT_NUMBER else None

    lowered = token.lower()
    if lowered in NUMBER_WORDS:
        return NUMBER_WORDS[lowered]

    if token.isupper() and re.fullmatch(r"[IVX]+", token):
        value = roman_to_int(token)
        if value and value <= 20:
            # A lone "I" is usually the English word ("Unit I think ...").
            if token == "I" and rest.strip() and rest.lstrip()[0] not in ":.-–—|":
                return None
            return value
    return None


def match_unit_heading(fragment):
    """Return the unit number if the line looks like a unit heading, else None."""
    text = " ".join(fragment.split())
    if not text:
        return None
    words = text.split()
    if len(words) > MAX_HEADING_WORDS:
        return None
    if re.search(r"(\.\s*){3,}", text):      # table-of-contents dot leaders
        return None
    if text[-1] in ".?!" and len(words) > 4:  # sentence, not a heading
        return None
    match = UNIT_HEADING_RE.match(text)
    if not match:
        return None
    return parse_unit_number(match.group(2), text[match.end(2):])


def collect_unit_events(raw):
    events = []
    toc_pages = []
    for position, page in enumerate(raw["Pages"]):
        matches = []
        for index, fragment in enumerate(page["Content"]):
            number = match_unit_heading(fragment)
            if number is not None:
                matches.append((index, number))
        # Several different unit numbers on one page means a contents page.
        if len({number for _, number in matches}) >= 3:
            toc_pages.append(position + 1)
            continue
        for index, number in matches[:3]:
            events.append({"page": position, "index": index, "number": number})
    return events, toc_pages


def select_unit_chain(events):
    """Pick the best ascending run of unit numbers (repeats allowed for running headers)."""
    count = len(events)
    if not count:
        return []
    score = [1000] * count
    previous = [-1] * count
    for i in range(count):
        for j in range(i):
            gap = events[i]["number"] - events[j]["number"]
            if gap < 0 or gap > MAX_UNIT_GAP:
                continue
            gain = 1000 if gap > 0 else 1
            if score[j] + gain > score[i]:
                score[i] = score[j] + gain
                previous[i] = j
    best = max(range(count), key=lambda item: score[item])
    chain = []
    while best != -1:
        chain.append(events[best])
        best = previous[best]
    chain.reverse()
    return chain


def build_unit_boundaries(raw, chain):
    boundaries = []
    pages = raw["Pages"]
    for event in chain:
        if boundaries and boundaries[-1]["number"] == event["number"]:
            if event["page"] != boundaries[-1]["last_page"]:
                boundaries[-1]["repeats"] += 1
                boundaries[-1]["last_page"] = event["page"]
            continue

        content = pages[event["page"]]["Content"]
        heading = " ".join(content[event["index"]].split())
        label = heading
        # "UNIT ONE" on one line and the title on the next line.
        if len(heading.split()) <= 3 and event["index"] + 1 < len(content):
            following = " ".join(content[event["index"] + 1].split())
            if (
                following
                and len(following.split()) <= 8
                and following[-1] not in ".?!"
                and match_unit_heading(following) is None
                and not re.fullmatch(r"\d{1,4}", following)
            ):
                label = f"{heading.rstrip(':- ')}: {following}"
        boundaries.append({
            "number": event["number"],
            "page": event["page"],
            "label": label,
            "repeats": 1,
            "last_page": event["page"],
        })
    return boundaries


def labels_from_boundaries(raw, boundaries):
    ordered = sorted(boundaries, key=lambda item: item["page"])
    labels = []
    current = None
    cursor = 0
    for position in range(len(raw["Pages"])):
        while cursor < len(ordered) and ordered[cursor]["page"] <= position:
            current = ordered[cursor]["label"]
            cursor += 1
        labels.append(current)
    return labels


def print_unit_boundaries(boundaries):
    print("\nDetected unit boundaries:")
    for number, boundary in enumerate(boundaries, start=1):
        extra = f"   (heading repeats on {boundary['repeats']} pages)" if boundary.get("repeats", 1) > 1 else ""
        print(f"  [{number}] PDF page {boundary['page'] + 1}: {boundary['label']!r}{extra}")


def auto_unit_flow(raw):
    """Return a confirmed list of unit boundaries, or None to use the manual index method."""
    events, toc_pages = collect_unit_events(raw)
    chain = select_unit_chain(events)
    boundaries = build_unit_boundaries(raw, chain)

    if not boundaries:
        print("\nNo unit headings were detected automatically.")
        return None

    ignored = len(events) - len(chain)
    if toc_pages:
        print("Ignored contents-style pages (several unit headings on one page): " + ", ".join(map(str, toc_pages[:20])))
    if ignored > 0:
        print(f"Ignored {ignored} heading-like line(s) that were out of sequence.")

    page_count = len(raw["Pages"])
    while True:
        print_unit_boundaries(boundaries)
        choice = prompt_choice("Accept these boundaries (y), edit (e), or use the manual index method (m): ", {"y", "e", "m"})
        if choice == "y":
            return boundaries
        if choice == "m":
            return None

        removal = input("Entry numbers to remove (comma separated, blank for none): ").strip()
        if removal:
            remove = {int(item) for item in re.split(r"\s*,\s*", removal) if item.isdigit()}
            boundaries = [item for number, item in enumerate(boundaries, start=1) if number not in remove]

        print("Add boundaries as PDFpage:Label, for example 120:Unit 4 Networks (blank line to finish).")
        while True:
            line = input("  ").strip()
            if not line:
                break
            match = re.match(r"^(\d+)\s*:\s*(.+)$", line)
            if not match or not 1 <= int(match.group(1)) <= page_count:
                print(f"  Use PDFpage:Label with a page between 1 and {page_count}.")
                continue
            boundaries.append({
                "number": None,
                "page": int(match.group(1)) - 1,
                "label": match.group(2).strip(),
                "repeats": 1,
                "last_page": int(match.group(1)) - 1,
            })
        boundaries.sort(key=lambda item: item["page"])
        if not boundaries:
            print("No boundaries left; switching to the manual index method.")
            return None


# ---------------------------------------------------------------------------
# Automatic printed-page-number detection
#
# Numbers are looked for in the first and last three lines of each page. Lines
# are turned into templates ("Page {n}", "{n}", ...). A real page series keeps a
# constant offset (printed number minus PDF page index), which random numbers
# do not, so series are shown as "first ... last" with how many pages matched.
# ---------------------------------------------------------------------------

MIN_SERIES_PAGES = 5
MIN_SERIES_COVERAGE = 0.3
MAX_SERIES_SHOWN = 8
PAGE_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(\d{1,4}|[ivxlcdm]{1,8}|[IVXLCDM]{1,8})(?![A-Za-z0-9])")
LOOSE_TEMPLATES = {"{n} …", "… {n}"}


def normalize_template(text):
    return " ".join(text.lower().split())


def parse_page_token(token):
    if token.isdigit():
        return "arabic", int(token)
    value = roman_to_int(token)
    if value:
        return "roman", value
    return None


def page_candidates(fragment):
    """Yield (template, kind, value, start, end) for page-number-like text in a line."""
    text = fragment.strip()
    if not text or len(text) > 60:
        return []

    found = []
    tokens = list(PAGE_TOKEN_RE.finditer(text))
    if len(tokens) == 1:
        match = tokens[0]
        wrapper = text[:match.start()] + text[match.end():]
        if len(re.sub(r"[\W_]+", "", wrapper)) <= 10:
            parsed = parse_page_token(match.group(1))
            if parsed:
                kind, value = parsed
                template = normalize_template(text[:match.start()] + "{n}" + text[match.end():])
                found.append((template, kind, value, match.start(), match.end()))

    if not found:
        match = re.match(r"^(\D{0,10}?)(\d{1,4})\s*(?:of|/)\s*\d{1,4}$", text, re.IGNORECASE)
        if match:
            template = normalize_template(match.group(1) + "{n} of {total}")
            found.append((template, "arabic", int(match.group(2)), match.start(2), match.end(2)))

    if not found:
        match = re.match(r"^(\d{1,4})\s+\S", text)
        if match:
            found.append(("{n} …", "arabic", int(match.group(1)), match.start(1), match.end(1)))
        match = re.search(r"\S\s+(\d{1,4})$", text)
        if match:
            found.append(("… {n}", "arabic", int(match.group(1)), match.start(1), match.end(1)))
    return found


def detect_page_series(raw):
    groups = {}
    for position, page in enumerate(raw["Pages"]):
        content = page["Content"]
        total = len(content)
        for index, fragment in enumerate(content):
            zones = []
            if index < 3:
                zones.append("top")
            if index >= total - 3:
                zones.append("bottom")
            if not zones:
                continue
            text = fragment.strip()
            for template, kind, value, start, end in page_candidates(fragment):
                for zone in zones:
                    items = groups.setdefault((template, zone, kind), {})
                    if position not in items:
                        items[position] = (value, text, start, end)

    series = []
    seen = set()
    for (template, zone, kind), items in groups.items():
        by_offset = {}
        for position, (value, _text, _start, _end) in items.items():
            by_offset.setdefault(value - position, []).append(position)
        for offset, pages in by_offset.items():
            if len(pages) < MIN_SERIES_PAGES:
                continue
            pages.sort()
            first_page, last_page = pages[0], pages[-1]
            coverage = len(pages) / (last_page - first_page + 1)
            if coverage < MIN_SERIES_COVERAGE:
                continue
            signature = (template, kind, offset, tuple(pages))
            if signature in seen:
                continue
            seen.add(signature)
            sample_text, sample_start, sample_end = items[first_page][1:4]
            series.append({
                "template": template,
                "zone": zone,
                "kind": kind,
                "offset": offset,
                "pages": pages,
                "items": {position: items[position][1] for position in pages},
                "start": first_page,
                "end": last_page,
                "coverage": coverage,
                "loose": template in LOOSE_TEMPLATES,
                "sample": (sample_text, sample_start, sample_end),
            })

    series.sort(key=lambda item: (-len(item["pages"]), -item["coverage"]))
    return series[:MAX_SERIES_SHOWN]


def print_page_series(series_list):
    print("\nPage-number series found:")
    for number, series in enumerate(series_list, start=1):
        first_text = series["items"][series["start"]]
        last_text = series["items"][series["end"]]
        span = series["end"] - series["start"] + 1
        matched = len(series["pages"])
        print(
            f"  [{number}] {first_text!r} ... {last_text!r}   "
            f"PDF pages {series['start'] + 1}-{series['end'] + 1}   "
            f"{matched} of {span} pages ({series['coverage'] * 100:.0f}%)   "
            f"{series['zone']}   template {series['template']!r}"
        )
        gaps = [position + 1 for position in range(series["start"], series["end"] + 1) if position not in series["items"]]
        if gaps:
            shown = ", ".join(map(str, gaps[:6])) + (" ..." if len(gaps) > 6 else "")
            print(f"      gaps (will be filled from the sequence): PDF pages {shown}")


def format_inferred_label(series, position):
    value = position + series["offset"]
    if value < 0:
        return None
    if series["loose"]:
        return str(value)
    sample_text, start, end = series["sample"]
    if series["kind"] == "roman":
        token = int_to_roman(value)
        if token is None:
            return None
        if sample_text[start:end].islower():
            token = token.lower()
    else:
        token = str(value)
    return sample_text[:start] + token + sample_text[end:]


def page_labels_from_series(raw, chosen):
    labels = [None] * len(raw["Pages"])
    inferred = []
    for series in chosen:
        for position in range(series["start"], series["end"] + 1):
            if position >= len(labels) or labels[position] is not None:
                continue
            if position in series["items"]:
                labels[position] = series["items"][position]
            else:
                label = format_inferred_label(series, position)
                if label is not None:
                    labels[position] = label
                    inferred.append(position + 1)
    return labels, sorted(inferred)


def auto_page_flow(raw):
    """Return (labels, inferred_pages, notes), or None to use the manual index method."""
    series_list = detect_page_series(raw)
    if not series_list:
        print("\nNo page-number series were detected automatically.")
        return None

    print_page_series(series_list)
    while True:
        answer = input("Choose series numbers (e.g. 1 or 1,2), N for none, or M for the manual index method: ").strip().lower()
        if answer == "m":
            return None
        if answer == "n":
            return [None] * len(raw["Pages"]), [], ["Page numbers: none selected"]
        numbers = [item.strip() for item in answer.split(",")]
        if numbers and all(item.isdigit() and 1 <= int(item) <= len(series_list) for item in numbers):
            chosen = [series_list[int(item) - 1] for item in dict.fromkeys(numbers)]
            labels, inferred = page_labels_from_series(raw, chosen)
            notes = ["Page method: automatic series detection"]
            for series in chosen:
                notes.append(
                    f"  Series: {series['items'][series['start']]!r} ... {series['items'][series['end']]!r} "
                    f"(PDF pages {series['start'] + 1}-{series['end'] + 1}, template {series['template']!r})"
                )
            if inferred:
                notes.append("  Page numbers inferred from the sequence on PDF pages: " + ", ".join(map(str, inferred)))
            return labels, inferred, notes
        print("Invalid selection.")


# ---------------------------------------------------------------------------
# Manual index method (fallback)
# ---------------------------------------------------------------------------

def get_manual_index(raw, description, require_values):
    pages = raw["Pages"]
    max_possible = max((len(page["Content"]) for page in pages), default=0)

    while True:
        answer = input(f"Enter the Content index containing {description} (C to cancel): ").strip()
        if answer.lower() == "c":
            return None
        if not answer.isdigit():
            print("The value must be a non-negative integer.")
            continue
        index = int(answer)
        if index >= max_possible:
            print(f"An index must be below the maximum possible Content index of {max_possible - 1}.")
            continue

        values = [value for value in collect_index_values(raw, index) if value]
        missing = [page["PDFPageIndex"] + 1 for page in pages if value_at_index(page, index) is None]
        print(f"\nIndex [{index}] present on {len(values)} / {len(pages)} pages")
        for page in pages[:8]:
            print(f"  PDF page {page['PDFPageIndex'] + 1}: {value_at_index(page, index)!r}")
        if missing:
            print("Missing on PDF pages: " + ", ".join(map(str, missing[:30])))
        if require_values and not values:
            print("The selected index has no usable values. Choose another index.")
            continue

        if prompt_choice("Confirm this index? (y/n): ", {"y", "n"}) == "y":
            return index


def propose_missing_unit_behavior(raw, unit_index):
    missing_count = sum(1 for page in raw["Pages"] if value_at_index(page, unit_index) is None)
    if missing_count == 0:
        return True

    print(f"The unit marker is missing on {missing_count} page(s).")
    answer = prompt_choice("Inherit the previous confirmed unit on missing-marker pages? (y/n): ", {"y", "n"})
    return answer == "y"


def preview_unit_transitions(raw, unit_index):
    transitions = []
    active_unit = None
    previous_marker = None
    unusual = []

    for page in raw["Pages"]:
        marker = value_at_index(page, unit_index)
        if marker:
            if active_unit is None:
                active_unit = marker
                previous_marker = marker
            elif marker != active_unit:
                transitions.append((page["PDFPageIndex"], previous_marker, marker))
                previous_marker = marker
                active_unit = marker

    print("\nProposed unit boundaries:")
    if not transitions:
        print("  No transitions found; all pages with a marker remain under the first marker.")
    for pdf_index, old_marker, new_marker in transitions:
        print(f"  PDF page {pdf_index + 1}: {old_marker!r} -> {new_marker!r}")

    marker_values = [value for value in collect_index_values(raw, unit_index) if value]
    unique_markers = list(dict.fromkeys(marker_values))
    for marker in unique_markers:
        if re.search(r"unit|chapter|topic", marker, re.IGNORECASE) is None:
            unusual.append(marker)
    if unusual:
        print("Warning: marker values without obvious Unit/Chapter/Topic wording:")
        for marker in unusual:
            print(f"  {marker!r}")


def manual_unit_labels(raw, unit_index, inherit_missing):
    labels = []
    active_unit = None
    for page in raw["Pages"]:
        marker = value_at_index(page, unit_index)
        if marker:
            active_unit = marker
            labels.append(marker)
        elif inherit_missing and active_unit is not None:
            labels.append(active_unit)
        else:
            labels.append(None)
    return labels


# ---------------------------------------------------------------------------
# Grouping, report and workflow
# ---------------------------------------------------------------------------

def build_grouped_output(raw, unit_labels, page_labels, unassigned_group):
    grouped = []
    warnings = []

    def ensure_group(name):
        for group in grouped:
            if group["Unit"] == name:
                return group
        group = {"Unit": name, "Pages": []}
        grouped.append(group)
        return group

    for position, page in enumerate(raw["Pages"]):
        label = unit_labels[position]
        if label is None:
            if unassigned_group:
                label = "Unassigned"
            else:
                warnings.append(f"PDF page {page['PDFPageIndex'] + 1}: no unit assigned")
                continue

        group = ensure_group(label)
        group["Pages"].append({
            "Page": page_labels[position],
            "Content": list(page["Content"]),
            "Assets": list(page["Assets"]),
        })

    return grouped, warnings


def save_unit_detection_report(document_folder, raw, grouped, warnings, notes, unit_labels, page_labels):
    lines = [
        "UNIT DETECTION REPORT",
        "=====================",
        f"Physical pages: {len(raw['Pages'])}",
        f"Grouped units: {len(grouped)}",
        "",
    ]
    lines.extend(notes)
    lines.append("")

    missing_unit = [position + 1 for position, label in enumerate(unit_labels) if label is None]
    missing_page = [position + 1 for position, label in enumerate(page_labels) if label is None]
    lines.append("Pages without a unit: " + (", ".join(map(str, missing_unit)) if missing_unit else "none"))
    lines.append("Pages without a printed page number: " + (", ".join(map(str, missing_page)) if missing_page else "none"))
    lines.append("")

    for group in grouped:
        page_numbers = [str(page["Page"]) if page["Page"] is not None else "unknown" for page in group["Pages"]]
        lines.append(f"Unit: {group['Unit']}")
        lines.append("  Pages: " + ", ".join(page_numbers))

    if warnings:
        lines.append("")
        lines.append("Warnings:")
        lines.extend(f"  {warning}" for warning in warnings)

    report_path = document_folder / "unit_detection_report.txt"
    report_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return report_path


def run_unit_grouping(raw, document_folder):
    mode = prompt_choice(
        "\nDetect unit boundaries and page numbers automatically? (a) automatic, (m) manual index method, (c) cancel: ",
        {"a", "m", "c"},
    )
    if mode == "c":
        print("Unit grouping cancelled. Raw extraction remains available.")
        return False

    notes = []
    unit_labels = None
    page_labels = None

    if mode == "a":
        boundaries = auto_unit_flow(raw)
        if boundaries:
            unit_labels = labels_from_boundaries(raw, boundaries)
            notes.append("Unit method: automatic heading detection")
            for boundary in boundaries:
                notes.append(f"  Unit boundary: PDF page {boundary['page'] + 1} -> {boundary['label']}")

        page_result = auto_page_flow(raw)
        if page_result is not None:
            page_labels, _inferred, page_notes = page_result
            notes.extend(page_notes)

    if unit_labels is None:
        print("\nManual unit selection.")
        unit_index = get_manual_index(raw, "the UNIT marker", require_values=True)
        if unit_index is None:
            print("Unit grouping cancelled. Raw extraction remains available.")
            return False
        preview_unit_transitions(raw, unit_index)
        inherit_missing = propose_missing_unit_behavior(raw, unit_index)
        unit_labels = manual_unit_labels(raw, unit_index, inherit_missing)
        notes.append(f"Unit method: manual Content index {unit_index}")

    if page_labels is None:
        print("\nManual page-number selection.")
        page_index = get_manual_index(raw, "the PRINTED PAGE NUMBER", require_values=False)
        if page_index is None:
            print("Unit grouping cancelled. Raw extraction remains available.")
            return False
        page_labels = [value_at_index(page, page_index) for page in raw["Pages"]]
        notes.append(f"Page method: manual Content index {page_index}")

    unassigned = [position + 1 for position, label in enumerate(unit_labels) if label is None]
    unassigned_group = False
    if unassigned:
        shown = ", ".join(map(str, unassigned[:40])) + (" ..." if len(unassigned) > 40 else "")
        print("Pages without a unit (front matter or missing markers): " + shown)
        unassigned_group = prompt_choice("Place these pages in a clearly named 'Unassigned' group? (y/n): ", {"y", "n"}) == "y"

    final_confirmation = prompt_choice("Confirm and save the proposed unit grouping? (y/n): ", {"y", "n"})
    if final_confirmation != "y":
        print("Unit grouping cancelled. Raw extraction remains available.")
        return False

    grouped, warnings = build_grouped_output(raw, unit_labels, page_labels, unassigned_group)
    grouped_path = document_folder / "unit_structure.json"
    grouped_path.write_text(json.dumps(grouped, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    report_path = save_unit_detection_report(document_folder, raw, grouped, warnings, notes, unit_labels, page_labels)

    print(f"\nUnit-grouped JSON saved: {grouped_path}")
    print(f"Unit detection report saved: {report_path}")
    for group in grouped:
        print(f"  {group['Unit']}: {len(group['Pages'])} page(s)")
    for warning in warnings:
        print(f"  Warning: {warning}")
    return True


def review_existing_grouping(document_folder):
    grouped_path = document_folder / "unit_structure.json"
    if not grouped_path.exists():
        print("No existing unit_structure.json was found.")
        return
    grouped = json.loads(grouped_path.read_text(encoding="utf-8"))
    print(f"\nExisting grouped output: {grouped_path}")
    for group in grouped:
        print(f"  {group['Unit']}: {len(group['Pages'])} page(s)")


def load_existing_raw(document_folder):
    raw_path = document_folder / "raw_extraction.json"
    if not raw_path.exists():
        return None
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    print(f"Reusing raw extraction: {raw_path}")
    return raw


def process_pdf(pdf_path, output_root):
    document_folder = document_output_folder(output_root, pdf_path)
    document_folder.mkdir(parents=True, exist_ok=True)

    raw_path = document_folder / "raw_extraction.json"
    grouped_path = document_folder / "unit_structure.json"

    raw = None
    if raw_path.exists():
        print(f"\nExisting intermediate files found: {document_folder}")
        print("  [1] Re-extract the PDF")
        print("  [2] Reuse raw extraction and redo unit detection")
        print("  [3] Review existing unit grouping")
        print("  [4] Exit")
        choice = prompt_choice("Choose: ", {"1", "2", "3", "4"})
        if choice == "4":
            return
        if choice == "3":
            review_existing_grouping(document_folder)
            return
        if choice == "2":
            raw = load_existing_raw(document_folder)
        else:
            raw = extract_pdf(pdf_path, document_folder)
    else:
        raw = extract_pdf(pdf_path, document_folder)

    if raw is None:
        print("Could not load raw extraction.")
        return

    save_repetition_report(document_folder, raw)

    if grouped_path.exists():
        overwrite = prompt_choice("An existing unit_structure.json exists. Replace it after confirmation? (y/n): ", {"y", "n"})
        if overwrite != "y":
            print("Keeping existing unit grouping. Raw extraction and report remain available.")
            return

    run_unit_grouping(raw, document_folder)


def main():
    print("Extraction Pipeline")
    print("===================")

    if pymupdf is None:
        print("ERROR: PyMuPDF is not available in the active Python environment.", file=sys.stderr)
        print(f"Active Python: {sys.executable}", file=sys.stderr)
        if PYMUPDF_IMPORT_ERROR is not None:
            print(f"Import error: {type(PYMUPDF_IMPORT_ERROR).__name__}: {PYMUPDF_IMPORT_ERROR}", file=sys.stderr)
        print("Run: C:/Users/Venusx/AppData/Local/Programs/Python/Python313/python.exe extraction.py", file=sys.stderr)
        print("No packages were installed automatically.", file=sys.stderr)
        return 1

    try:
        input_path = prompt_path("Input PDF or directory", DEFAULT_INPUT_PATH)
        output_root = prompt_path("Output directory", DEFAULT_OUTPUT_PATH)

        print(f"Resolved input path: {input_path}")
        print(f"Resolved output path: {output_root}")

        pdf_paths = discover_pdfs(input_path)
        print("Discovered PDFs:")
        for pdf_path in pdf_paths:
            print(f"  {pdf_path}")

        selected = choose_pdfs(pdf_paths)
        output_root.mkdir(parents=True, exist_ok=True)

        for pdf_path in selected:
            try:
                process_pdf(pdf_path, output_root)
            except Exception as exc:
                print(f"ERROR processing {pdf_path}: {exc}", file=sys.stderr)

        print("\nWorkflow complete.")
        print(f"Final output directory: {output_root}")
        return 0
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
