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
# Sentence cutting (optional step applied to unit_structure.json only)
#
# raw_extraction.json keeps the original lines. This step joins wrapped lines and
# re-cuts the text at full stops / question marks, with these rules:
#   1. Labelled items: "Example|Activity|Exercise|Definition 4.6" (keyword is the
#      token right before the number and sits at token position 0 or 1) are cut
#      before the keyword and right after the number. The label is its own fragment.
#   2. Questions: a 1-2 digit number such as "26." is a label; its full stop is
#      never a cut. The question ends at its "?".
#   3. Subtopics: a dotted number such as "5.6" (no keyword before it) is never cut
#      inside. If 3-6 spaces follow the heading text, the heading is cut there.
#   4. Everything else: cut at ". ? !" unless it is a decimal, a known
#      abbreviation, or the next word starts in lower case.
# Unit headings, page numbers and code lines are hard boundaries and are kept as is.
# ---------------------------------------------------------------------------

LABEL_KEYWORDS = (
    "example", "examples", "activity", "activities",
    "exercise", "exercises", "definition", "definitions",
)
HEADING_GAP_MIN = 3
HEADING_GAP_MAX = 6
JOIN_WRAP_RATIO = 0.7      # a line this close to the page's longest line is treated as wrapped

KEYWORD_LABEL_RE = re.compile(
    r"\b(?:" + "|".join(LABEL_KEYWORDS) + r")\b[\s:\-\u2013]*(\d{1,3}(?:\.\d{1,3}){0,3})",
    re.IGNORECASE,
)
SUBTOPIC_RE = re.compile(r"\d{1,2}(?:\.\d{1,2}){1,3}\.?(?=\s|$)")
LABEL_SO_FAR_RE = re.compile(r"\d{1,2}(?:\.\d{1,2}){0,3}")
SENTENCE_END_RE = re.compile(r"[.?!][\"')\]\u201d\u2019]*(?=\s+\S|\s*$)")
HEADING_GAP_RE = re.compile(r"(?<=\S) {%d,%d}(?=\S)" % (HEADING_GAP_MIN, HEADING_GAP_MAX))
LABEL_ONLY_LINE_RE = re.compile(r"\d{1,2}[.)]|\d{1,2}(?:\.\d{1,2}){1,3}\.?")
LABEL_START_RE = re.compile(r"\d{1,2}(?:\.\d{1,2}){0,3}[.)]?(?:\s|$)")
QUESTION_FRAGMENT_RE = re.compile(r"^\d{1,2}[.)]\s+.*\?$")

CROSS_REFERENCE_WORDS = {
    "see", "in", "from", "refer", "of", "the", "to", "for", "as", "and", "with", "at",
    "by", "on", "this", "that", "per", "using", "use", "given", "above", "below", "also",
}
ALWAYS_ABBREVIATIONS = {"e.g", "i.e", "vs", "dr", "mr", "mrs", "ms", "prof", "approx", "cf", "al"}
NUMBERED_ABBREVIATIONS = {"fig", "figs", "no", "eq", "eqs", "sec", "ref", "tab"}

CODE_LINE_PATTERNS = [
    re.compile(r"^#include\b"),
    re.compile(r"^import\s+[\w.*]+;?$"),
    re.compile(r"^from\s+[\w.]+\s+import\b"),
    re.compile(r"^def\s+\w+\s*\("),
    re.compile(r"^class\s+\w+\s*(\(|\{|:|extends\b|implements\b)"),
    re.compile(r"^(public|private|protected|static)\s"),
    re.compile(r"^(void|int|float|double|char|long|boolean)\s+\w+\s*[(=;\[]"),
    re.compile(r"^(for|while|if|switch)\s*\(.*\)\s*\{?$"),
    re.compile(r"^(printf|print|println|cout|cin|System\.out)\b.*[;(<]"),
    re.compile(r"^</?\w+[^>]*>$"),
]


def looks_like_code(text):
    if text.endswith((";", "{", "}")):
        return True
    return any(pattern.match(text) for pattern in CODE_LINE_PATTERNS)


def next_visible_char(text, position):
    while position < len(text) and text[position].isspace():
        position += 1
    return text[position] if position < len(text) else ""


def keyword_label_end(text, match):
    end = match.end()
    if end < len(text) and text[end] in ".:" and (end + 1 == len(text) or text[end + 1].isspace()):
        end += 1
    return end


def general_sentence_end(text, start):
    """End index of the sentence starting at `start`, using normal full-stop rules."""
    for match in SENTENCE_END_RE.finditer(text, start):
        punct_position = match.start()
        following = next_visible_char(text, match.end())
        if following and following.islower():
            continue
        so_far = text[start:punct_position].strip()
        if text[punct_position] == ".":
            if LABEL_SO_FAR_RE.fullmatch(so_far):       # "26." or "5.6." label dot
                continue
            word_match = re.search(r"([A-Za-z][A-Za-z.]*)$", so_far)
            if word_match:
                word = word_match.group(1).lower().rstrip(".")
                if word in ALWAYS_ABBREVIATIONS:
                    continue
                if word in NUMBERED_ABBREVIATIONS and following.isdigit():
                    continue
        return match.end()
    return len(text)


def next_sentence_end(text, start, stats):
    length = len(text)

    # Rule 1: labelled item (keyword within the first two tokens).
    window_end = min(length, start + 120)
    match = KEYWORD_LABEL_RE.search(text, start, window_end)
    if match:
        before_tokens = text[start:match.start()].split()
        if not before_tokens:
            stats["labelled_items"] += 1
            return keyword_label_end(text, match)
        # One stray token before the keyword: cut before it, unless it is a
        # cross-reference word ("see Example 5.6 ...", "in Definition 4.6 ...").
        if len(before_tokens) == 1 and before_tokens[0].lower().strip(".,:;()") not in CROSS_REFERENCE_WORDS:
            return match.start()

    general_end = general_sentence_end(text, start)

    # Rule 3: dotted subtopic number; cut at a 3-6 space gap after the heading text.
    subtopic = SUBTOPIC_RE.match(text, start)
    if subtopic:
        stats["subtopics"] += 1
        position = subtopic.end()
        while position < length and text[position] == " ":
            position += 1
        gap = HEADING_GAP_RE.search(text, position, general_end)
        if gap:
            stats["gap_headings"] += 1
            return gap.start()

    return general_end


def should_join_lines(previous, following, longest):
    if LABEL_ONLY_LINE_RE.fullmatch(previous):           # "26." / "5.6" alone on a line
        return True
    if re.search(r"[.?!:][\"')\]\u201d\u2019]*$", previous):
        return False
    first = following[:1]
    if first.islower():
        return True
    if LABEL_START_RE.match(following):                   # next line starts a numbered item
        return False
    return longest > 0 and len(previous) >= JOIN_WRAP_RATIO * longest


def build_blocks(lines, hard_flags):
    lengths = sorted(len(line.strip()) for line, hard in zip(lines, hard_flags) if not hard and line.strip())
    longest = lengths[min(len(lengths) - 1, int(0.9 * (len(lengths) - 1) + 0.999))] if lengths else 0

    blocks = []
    buffer = None
    previous_line = None

    def flush():
        nonlocal buffer
        if buffer is not None:
            blocks.append((buffer, False))
            buffer = None

    for line, hard in zip(lines, hard_flags):
        text = line.strip()
        if not text:
            continue
        if hard:
            flush()
            blocks.append((text, True))
            previous_line = None
            continue
        if buffer is None:
            buffer = text
        elif should_join_lines(previous_line, text, longest):
            buffer += " " + text
        else:
            flush()
            buffer = text
        previous_line = text
    flush()
    return blocks


def recut_page(lines, hard_flags, stats):
    fragments = []
    for text, hard in build_blocks(lines, hard_flags):
        if hard:
            fragments.append(text)
            continue
        start = 0
        length = len(text)
        while start < length:
            while start < length and text[start].isspace():
                start += 1
            if start >= length:
                break
            end = next_sentence_end(text, start, stats)
            if end <= start:
                end = length
            piece = " ".join(text[start:end].split())
            if piece:
                fragments.append(piece)
            start = end
    return fragments


def hard_line_flags(page, unit_label, page_label, stats):
    flags = []
    for line in page["Content"]:
        text = line.strip()
        hard = False
        if not text:
            hard = False
        elif match_unit_heading(text) is not None:
            hard = True
        elif page_label is not None and text == page_label:
            hard = True
        elif unit_label is not None and (text == unit_label or unit_label.endswith(": " + text)):
            hard = True
        elif looks_like_code(text):
            hard = True
            stats["code_lines"] += 1
        flags.append(hard)
    return flags


def recut_all_pages(raw, unit_labels, page_labels):
    stats = {
        "pages": 0, "lines_before": 0, "fragments_after": 0, "labelled_items": 0,
        "questions": 0, "subtopics": 0, "gap_headings": 0, "code_lines": 0,
    }
    contents = []
    for position, page in enumerate(raw["Pages"]):
        flags = hard_line_flags(page, unit_labels[position], page_labels[position], stats)
        fragments = recut_page(page["Content"], flags, stats)
        stats["pages"] += 1
        stats["lines_before"] += len(page["Content"])
        stats["fragments_after"] += len(fragments)
        stats["questions"] += sum(1 for fragment in fragments if QUESTION_FRAGMENT_RE.match(fragment))
        contents.append(fragments)
    return contents, stats


# ---------------------------------------------------------------------------
# Footer-based printed page numbers
#
# 1. The repeated footer text ("Grade 10 English Textbook") is offered as a
#    numbered choice; you pick it (or type it).
# 2. On every page the footer is located in the first/last lines, and every
#    number around it is collected as a candidate:
#       - inside the footer line, before or after the footer text
#       - alone on the line above / below the footer
#       - glued to the edge of a neighbouring body line ("...number8", "10   Ethiopian ...")
#       - glued to the footer text ("Textbook66", "225Grade 10 English Textbook")
#    A number never counts if punctuation touches it ("2.5", "(5)", "5-6").
#    Numbers that share a line with other text are only accepted when they
#    equal the EXPECTED page number, so real numbers in sentences are safe.
# 3. One anchor per numbering series ("PDF page 10 = printed 1") is enough. From
#    each anchor the code walks forward and backward: the expected number keeps
#    counting (+1 / -1), so a page with no readable number does not break the chain.
# 4. The footer text and its number are cut out of the body and stored as
#    "Footer": ["267", "footing"] or ["footing", "267"] in on-page order.
# 5. Pages that stay unresolved can be inferred, entered by hand, or given the
#    PDF page number ("pdf-12"). The whole system can be cancelled.
# ---------------------------------------------------------------------------

FOOTER_PLACEHOLDER = "footing"
PDF_LABEL_PREFIX = "pdf-"
FOOTER_ZONE_LINES = 4          # footer text is only searched in the first/last N lines
FOOTER_NEIGHBOR_LINES = 2      # numbers are searched this many lines above/below the footer
FOOTER_MIN_SHARE = 0.15        # a footer phrase must appear on this share of pages ...
FOOTER_MIN_COUNT = 4           # ... and on at least this many pages
MAX_FOOTER_PHRASES_SHOWN = 8
MIN_ANCHOR_VOTES = 3
EDGE_FALLBACK_LINES = 2        # pages without footer text: lone numbers in the first/last N lines
MAX_UNRESOLVED_SHOWN = 30

NUMBER_TOKEN = r"\d{1,4}|[ivxlcdm]{1,8}|[IVXLCDM]{1,8}"
WHOLE_SIDE_RE = re.compile(
    r"[\s|\u2022\u00b7\u2013\u2014\-:/]*(" + NUMBER_TOKEN + r")[\s|\u2022\u00b7\u2013\u2014\-:/]*"
)
STRICT_WHERE = ("before", "after", "above", "below")


def page_token_value(token):
    """Return (kind, value) for an arabic or roman page token, else None."""
    if token.isdigit():
        if len(token) > 1 and token[0] == "0":
            return None
        return "arabic", int(token)
    if token.isalpha() and (token.islower() or token.isupper()):
        value = roman_to_int(token)
        if value:
            return "roman", value
    return None


def clean_neighbor(char):
    """A number may touch whitespace, a letter or the edge of the text, never punctuation."""
    return char == "" or char.isspace() or char.isalpha()


def whole_side_number(side):
    """The side is only [separators] number [separators] -> (kind, value, token)."""
    match = WHOLE_SIDE_RE.fullmatch(side)
    if not match:
        return None
    parsed = page_token_value(match.group(1))
    if not parsed:
        return None
    return parsed[0], parsed[1], match.group(1)


def edge_numbers(text, offset, mode):
    """Arabic numbers touching the start and/or end of a text that holds other words too."""
    found = []
    if mode in ("leading", "both"):
        match = re.match(r"\s*(\d{1,4})(?!\d)", text)
        if match and clean_neighbor(text[match.end(1):match.end(1) + 1]):
            parsed = page_token_value(match.group(1))
            if parsed:
                found.append((parsed[1], match.group(1), offset + match.start(1), offset + match.end(1)))
    if mode in ("trailing", "both"):
        match = re.search(r"(?<!\d)(\d{1,4})\s*$", text)
        if match:
            before = text[match.start(1) - 1] if match.start(1) > 0 else ""
            parsed = page_token_value(match.group(1))
            if parsed and clean_neighbor(before):
                found.append((parsed[1], match.group(1), offset + match.start(1), offset + match.end(1)))
    return list(dict.fromkeys(found))


def footer_key(text):
    """A line with its page number removed from either end (used only to count repeats)."""
    value = " ".join(text.split())
    value = re.sub(r"^\d{1,4}(?=\D)\s*", "", value)
    value = re.sub(r"(?<=\D)\s*\d{1,4}$", "", value)
    parts = value.split(" ")
    if len(parts) > 1 and roman_to_int(parts[0]) and (parts[0].islower() or parts[0].isupper()):
        parts = parts[1:]
    if len(parts) > 1 and roman_to_int(parts[-1]) and (parts[-1].islower() or parts[-1].isupper()):
        parts = parts[:-1]
    return " ".join(parts).strip(" |\u2022\u00b7\u2013\u2014-:/")


def find_footer_phrases(raw):
    counts = {}
    examples = {}
    for page in raw["Pages"]:
        lines = page["Content"]
        total = len(lines)
        keys = set()
        for index, line in enumerate(lines):
            if index >= FOOTER_ZONE_LINES and index < total - FOOTER_ZONE_LINES:
                continue
            key = footer_key(line)
            if key and len(key) <= 80 and len(re.findall(r"[A-Za-z]", key)) >= 3:
                keys.add(key)
                shown = examples.setdefault(key, [])
                if len(shown) < 2 and line not in shown:
                    shown.append(line)
        for key in keys:
            counts[key] = counts.get(key, 0) + 1
    need = max(FOOTER_MIN_COUNT, int(FOOTER_MIN_SHARE * len(raw["Pages"])))
    ranked = sorted(((key, count) for key, count in counts.items() if count >= need), key=lambda item: -item[1])
    return ranked[:MAX_FOOTER_PHRASES_SHOWN], examples


def choose_footer_phrases(raw):
    ranked, examples = find_footer_phrases(raw)
    page_count = len(raw["Pages"])
    print("\nRepeated text on the first/last lines of pages (page numbers at the line ends ignored):")
    if not ranked:
        print("  (nothing repeated often enough was found)")
    for number, (key, count) in enumerate(ranked, start=1):
        print(f"  [{number}] {key!r}   on {count} of {page_count} pages")
        for line in examples.get(key, []):
            print(f"        e.g. {line!r}")
    while True:
        answer = input(
            "Choose the FOOTER number(s) (e.g. 1 or 1,2), M to type it, C to cancel the footer system: "
        ).strip().lower()
        if answer == "c":
            return None
        if answer == "m":
            typed = input("Type the footer text as printed, without the page number: ").strip()
            if typed:
                return [typed]
            continue
        parts = [item.strip() for item in answer.split(",")]
        if parts and all(item.isdigit() and 1 <= int(item) <= len(ranked) for item in parts):
            return [ranked[int(item) - 1][0] for item in dict.fromkeys(parts)]
        print("Invalid selection.")


def footer_regex(phrase):
    tokens = phrase.split()
    return re.compile(r"\s*".join(re.escape(token) for token in tokens), re.IGNORECASE)


def locate_footer(lines, regexes):
    """First footer-text match in the first/last lines, searching from the bottom up."""
    total = len(lines)
    zone = [i for i in range(total) if i < FOOTER_ZONE_LINES or i >= total - FOOTER_ZONE_LINES]
    for index in sorted(zone, reverse=True):
        for regex in regexes:
            match = regex.search(lines[index])
            if match:
                return {"line": index, "start": match.start(), "end": match.end()}
    return None


def collect_candidates(lines, footer):
    """Every number that could be this page's printed number, with where it sits."""
    cands = []

    def add(kind, value, token, line, start, end, strict, where, distance):
        cands.append({
            "kind": kind, "value": value, "token": token, "line": line,
            "start": start, "end": end, "strict": strict, "where": where,
            "rank": (0 if strict else 1, distance),
        })

    total = len(lines)
    if footer is None:
        zone = list(range(min(EDGE_FALLBACK_LINES, total))) + list(range(max(0, total - EDGE_FALLBACK_LINES), total))
        for index in dict.fromkeys(zone):
            whole = whole_side_number(lines[index])
            if whole:
                add(whole[0], whole[1], whole[2], index, 0, len(lines[index]), True, "edge", 0)
        return cands

    index = footer["line"]
    text = lines[index]
    for where, side, offset in (("before", text[:footer["start"]], 0), ("after", text[footer["end"]:], footer["end"])):
        whole = whole_side_number(side)
        if whole:
            add(whole[0], whole[1], whole[2], index, offset, offset + len(side), True, where, 0)
        else:
            mode = "trailing" if where == "before" else "leading"
            for value, token, start, end in edge_numbers(side, offset, mode):
                add("arabic", value, token, index, start, end, False, where, 0)

    for distance in range(1, FOOTER_NEIGHBOR_LINES + 1):
        for neighbor, where in ((index - distance, "above"), (index + distance, "below")):
            if not 0 <= neighbor < total:
                continue
            line = lines[neighbor]
            whole = whole_side_number(line)
            if whole:
                add(whole[0], whole[1], whole[2], neighbor, 0, len(line), True, where, distance)
            else:
                for value, token, start, end in edge_numbers(line, 0, "both"):
                    add("arabic", value, token, neighbor, start, end, False, where, distance)
    return cands


def find_match(cands, kind, value):
    best = None
    for cand in cands:
        if cand["kind"] == kind and cand["value"] == value and (best is None or cand["rank"] < best["rank"]):
            best = cand
    return best


def format_label(kind, value, like=None):
    if kind == "roman":
        token = int_to_roman(value)
        if token is None:
            return None
        return token.lower() if (like is None or like.islower()) else token
    return str(value)


def propose_anchors(cands_by_page):
    """Vote on (value - PDF position) using only clear numbers beside a found footer."""
    votes = {}
    for position, cands in enumerate(cands_by_page):
        seen = set()
        for cand in cands:
            if not cand["strict"] or cand["where"] not in STRICT_WHERE:
                continue
            key = (cand["kind"], cand["value"] - position)
            if key in seen:
                continue
            seen.add(key)
            entry = votes.setdefault(key, {"count": 0, "pos": position, "cand": cand, "last": position})
            entry["count"] += 1
            entry["last"] = position
    proposals = []
    for kind, limit in (("arabic", 2), ("roman", 1)):
        items = sorted(
            ((key, entry) for key, entry in votes.items() if key[0] == kind and entry["count"] >= MIN_ANCHOR_VOTES),
            key=lambda item: -item[1]["count"],
        )
        for key, entry in items[:limit]:
            proposals.append({
                "pos": entry["pos"], "kind": kind, "value": entry["cand"]["value"],
                "token": entry["cand"]["token"], "count": entry["count"],
                "first": entry["pos"], "last": entry["last"],
            })
    return proposals


def anchor_text(anchor):
    extra = ""
    if anchor.get("count"):
        extra = f"   ({anchor['kind']}, {anchor['count']} pages agree, PDF pages {anchor['first'] + 1}-{anchor['last'] + 1})"
    return f"PDF page {anchor['pos'] + 1} = printed {anchor['token']!r}{extra}"


def prompt_manual_anchors(page_count):
    anchors = {}
    print("Enter anchors as PDFpage=printed, for example 10=1 or 5=iv (blank line to finish).")
    while True:
        line = input("  ").strip()
        if not line:
            break
        match = re.fullmatch(r"(\d+)\s*=\s*(\S+)", line)
        parsed = page_token_value(match.group(2)) if match else None
        if not match or not parsed or not 1 <= int(match.group(1)) <= page_count:
            print(f"  Use PDFpage=printed with a page between 1 and {page_count}, e.g. 10=1 or 5=iv.")
            continue
        position = int(match.group(1)) - 1
        anchors[position] = {
            "pos": position, "kind": parsed[0], "value": parsed[1],
            "token": match.group(2), "count": 0, "first": position, "last": position,
        }
    return list(anchors.values())


def choose_anchors(cands_by_page, page_count):
    proposals = propose_anchors(cands_by_page)
    print("\nPage-number anchors (one per numbering series is enough; the rest is walked forward and backward):")
    if not proposals:
        print("  (no consistent footer numbers were found)")
    for number, anchor in enumerate(proposals, start=1):
        print(f"  [{number}] {anchor_text(anchor)}")
    while True:
        answer = input(
            "Choose proposal number(s) (e.g. 1 or 1,2), M to enter an anchor yourself, "
            "P to use PDF page numbers, C to cancel the footer system: "
        ).strip().lower()
        if answer == "c":
            return "cancel", None
        if answer == "p":
            return "pdf", None
        if answer == "m":
            anchors = prompt_manual_anchors(page_count)
            if anchors:
                return "anchors", anchors
            continue
        parts = [item.strip() for item in answer.split(",")]
        if proposals and parts and all(item.isdigit() and 1 <= int(item) <= len(proposals) for item in parts):
            return "anchors", [proposals[int(item) - 1] for item in dict.fromkeys(parts)]
        print("Invalid selection.")


def walk_pages(cands_by_page, anchors, page_count):
    """Walk forward and backward from every anchor, counting +1 / -1 and matching numbers near the footer."""
    resolved = [None] * page_count
    ordered = sorted(anchors, key=lambda item: item["pos"])
    for anchor in ordered:
        resolved[anchor["pos"]] = {
            "status": "anchor", "kind": anchor["kind"], "value": anchor["value"], "label": anchor["token"],
            "cand": find_match(cands_by_page[anchor["pos"]], anchor["kind"], anchor["value"]),
        }
    for number, anchor in enumerate(ordered):
        upper = ordered[number + 1]["pos"] if number + 1 < len(ordered) else page_count
        lower = ordered[number - 1]["pos"] if number > 0 else -1
        for step, stop in ((1, upper), (-1, lower)):
            for position in range(anchor["pos"] + step, stop, step):
                expected = anchor["value"] + (position - anchor["pos"])   # keeps counting over missing pages
                if expected < 1:
                    break
                if resolved[position] is not None:
                    continue
                cand = find_match(cands_by_page[position], anchor["kind"], expected)
                if cand:
                    resolved[position] = {
                        "status": "found", "kind": anchor["kind"], "value": expected,
                        "label": cand["token"], "cand": cand,
                    }
    return resolved


def infer_unresolved(resolved):
    known = [(position, entry) for position, entry in enumerate(resolved) if entry]
    count = 0
    if not known:
        return count
    for position in range(len(resolved)):
        if resolved[position] is not None:
            continue
        nearest, entry = min(known, key=lambda item: abs(item[0] - position))
        value = entry["value"] + (position - nearest)
        if value < 1:
            continue
        label = format_label(entry["kind"], value, entry["label"])
        if label is None:
            continue
        resolved[position] = {"status": "inferred", "kind": entry["kind"], "value": value, "label": label, "cand": None}
        count += 1
    return count


def describe_unresolved(position, cands, footers):
    seen = sorted({c["token"] for c in cands if c["strict"]})
    footer_note = "footer found" if footers[position] else "no footer text"
    seen_note = ("numbers seen near it: " + ", ".join(repr(t) for t in seen)) if seen else "no clear number"
    return f"PDF page {position + 1}: {footer_note}, {seen_note}"


def resolve_page_numbers(cands, footers, anchors):
    page_count = len(cands)
    resolved = walk_pages(cands, anchors, page_count)
    while True:
        unresolved = [position for position, entry in enumerate(resolved) if entry is None]
        statuses = {}
        for entry in resolved:
            if entry:
                statuses[entry["status"]] = statuses.get(entry["status"], 0) + 1
        summary = ", ".join(f"{name} {count}" for name, count in sorted(statuses.items())) or "none"
        print(f"\nPage numbers resolved: {summary}; unresolved {len(unresolved)} of {page_count}")
        if not unresolved:
            return resolved, anchors
        for position in unresolved[:MAX_UNRESOLVED_SHOWN]:
            print("  " + describe_unresolved(position, cands[position], footers))
        if len(unresolved) > MAX_UNRESOLVED_SHOWN:
            print(f"  ... and {len(unresolved) - MAX_UNRESOLVED_SHOWN} more")
        choice = prompt_choice(
            "Unresolved pages: (i) infer from neighbours, (a) add another anchor, (e) enter by hand, "
            "(p) use PDF page numbers for them, (l) leave empty, (c) cancel the footer system: ",
            {"i", "a", "e", "p", "l", "c"},
        )
        if choice == "c":
            return None
        if choice == "l":
            return resolved, anchors
        if choice == "i":
            print(f"  Inferred {infer_unresolved(resolved)} page(s) from the nearest resolved page.")
        elif choice == "p":
            for position in unresolved:
                resolved[position] = {
                    "status": "pdf", "kind": None, "value": None,
                    "label": f"{PDF_LABEL_PREFIX}{position + 1}", "cand": None,
                }
        elif choice == "a":
            merged = {anchor["pos"]: anchor for anchor in anchors}
            for anchor in prompt_manual_anchors(page_count):
                merged[anchor["pos"]] = anchor
            anchors = list(merged.values())
            resolved = walk_pages(cands, anchors, page_count)
        elif choice == "e":
            for position in unresolved:
                label = input(f"  Printed number for PDF page {position + 1} (blank to skip, Q to stop): ").strip()
                if label.lower() == "q":
                    break
                if not label:
                    continue
                parsed = page_token_value(label)
                cand = find_match(cands[position], parsed[0], parsed[1]) if parsed else None
                resolved[position] = {
                    "status": "manual", "kind": parsed[0] if parsed else None,
                    "value": parsed[1] if parsed else None, "label": label, "cand": cand,
                }


def strip_footers(raw, footers, resolved):
    """Cut the footer text and its number out of the body; keep what was cut for the audit."""
    pages = []
    for position, page in enumerate(raw["Pages"]):
        lines = list(page["Content"])
        footer = footers[position]
        entry = resolved[position]
        cand = entry["cand"] if entry else None
        spans = []
        marks = []
        if footer:
            spans.append((footer["line"], footer["start"], footer["end"]))
            marks.append((footer["line"], footer["start"], FOOTER_PLACEHOLDER))
        if cand:
            spans.append((cand["line"], cand["start"], cand["end"]))
            if footer:
                marks.append((cand["line"], cand["start"], cand["token"]))
        removed = []
        for line_index, start, end in sorted(spans, key=lambda item: (item[0], -item[1])):
            text = lines[line_index]
            removed.append(text[start:end])
            left = text[:start].rstrip()
            right = text[end:].lstrip()
            lines[line_index] = left + (" " if left and right else "") + right
        marks.sort(key=lambda item: (item[0], item[1]))
        pages.append({
            "PDFPageIndex": page["PDFPageIndex"],
            "Page": entry["label"] if entry else None,
            "Footer": [mark[2] for mark in marks],
            "Content": [line for line in lines if line.strip()],
            "Assets": page["Assets"],
            "Removed": removed,
        })
    return {"Document": raw["Document"], "Pages": pages}


def save_footer_report(document_folder, phrases, anchors, footers, cands, resolved, working):
    lines = ["FOOTER PAGE-NUMBER REPORT", "=========================", ""]
    lines.append("Footer text: " + ", ".join(repr(p) for p in phrases))
    lines.append("Anchors: " + ("; ".join(anchor_text(a) for a in anchors) if anchors else "none"))
    lines.append(f"Pages with footer text: {sum(1 for f in footers if f)} of {len(footers)}")
    statuses = {}
    for entry in resolved:
        key = entry["status"] if entry else "none"
        statuses[key] = statuses.get(key, 0) + 1
    lines.append("Page labels: " + ", ".join(f"{name} {count}" for name, count in sorted(statuses.items())))
    lines.append("")
    no_footer = [str(p + 1) for p, f in enumerate(footers) if not f]
    lines.append("Pages without footer text (PDF pages): " + (", ".join(no_footer) if no_footer else "none"))
    no_label = [str(p + 1) for p, e in enumerate(resolved) if e is None]
    lines.append("Pages without a printed number (PDF pages): " + (", ".join(no_label) if no_label else "none"))
    inferred = [str(p + 1) for p, e in enumerate(resolved) if e and e["status"] in ("inferred", "manual", "pdf")]
    lines.append("Pages inferred, typed by hand or given PDF numbers: " + (", ".join(inferred) if inferred else "none"))
    risky = []
    for position, entry in enumerate(resolved):
        cand = entry["cand"] if entry else None
        if cand and not cand["strict"]:
            risky.append(f"  PDF page {position + 1}: cut {cand['token']!r} from {cand['where']} text (matched the expected number)")
    lines.append("")
    lines.append("Numbers cut out of lines that also held other text (worth a glance):" + ("" if risky else " none"))
    lines.extend(risky)
    path = document_folder / "footer_report.txt"
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path


def footer_page_flow(raw, document_folder):
    """Return (working_raw, page_labels, notes), or None to fall back to the other page methods."""
    pages = raw["Pages"]
    phrases = choose_footer_phrases(raw)
    if phrases is None:
        print("Footer system cancelled.")
        return None

    regexes = [footer_regex(phrase) for phrase in phrases]
    footers = [locate_footer(page["Content"], regexes) for page in pages]
    cands = [collect_candidates(page["Content"], footer) for page, footer in zip(pages, footers)]
    print(f"\nFooter text found on {sum(1 for f in footers if f)} of {len(pages)} pages.")

    mode, anchors = choose_anchors(cands, len(pages))
    if mode == "cancel":
        print("Footer system cancelled.")
        return None
    if mode == "pdf":
        labels = [f"{PDF_LABEL_PREFIX}{position + 1}" for position in range(len(pages))]
        return raw, labels, ["Page method: PDF page numbers (pdf-N), footer text left in place"]

    outcome = resolve_page_numbers(cands, footers, anchors)
    if outcome is None:
        print("Footer system cancelled.")
        return None
    resolved, anchors = outcome

    working = strip_footers(raw, footers, resolved)
    labels = [entry["label"] if entry else None for entry in resolved]
    report_path = save_footer_report(document_folder, phrases, anchors, footers, cands, resolved, working)
    print(f"Footer report saved: {report_path}")
    notes = [
        "Page method: footer text + surrounding numbers, anchored walk",
        "  Footer text: " + ", ".join(repr(p) for p in phrases),
        "  Anchors: " + "; ".join(anchor_text(a) for a in anchors),
        f"  Footer text found on {sum(1 for f in footers if f)} of {len(pages)} pages; "
        f"{sum(1 for e in resolved if e is None)} page(s) without a printed number",
    ]
    return working, labels, notes


# ---------------------------------------------------------------------------
# Integrity audit: every non-space character of the raw extraction must be in
# the output, or be a footer/number that was cut on purpose.
# ---------------------------------------------------------------------------

def char_count(lines):
    return sum(len(re.sub(r"\s+", "", line)) for line in lines)


def audit_integrity(raw, working, included):
    problems = []
    for position, page in enumerate(raw["Pages"]):
        raw_chars = char_count(page["Content"])
        removed = char_count(working["Pages"][position].get("Removed", []))
        if position not in included:
            problems.append(f"  PDF page {position + 1}: DROPPED from the output ({raw_chars - removed} characters)")
            continue
        difference = raw_chars - removed - included[position]
        if difference:
            word = "missing" if difference > 0 else "extra"
            problems.append(f"  PDF page {position + 1}: {abs(difference)} character(s) {word} compared with the raw extraction")
    if problems:
        return [f"Integrity audit: {len(problems)} page(s) differ from the raw extraction"] + problems
    return [f"Integrity audit: all {len(raw['Pages'])} pages match the raw extraction (cut footers excepted)"]


# ---------------------------------------------------------------------------
# Grouping, report and workflow
# ---------------------------------------------------------------------------

def build_grouped_output(raw, unit_labels, page_labels, unassigned_group, contents=None):
    grouped = []
    warnings = []
    included = {}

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
                warnings.append(f"PDF page {page['PDFPageIndex'] + 1}: no unit assigned (page left out of unit_structure.json)")
                continue

        body = list(contents[position]) if contents is not None else list(page["Content"])
        entry = {"Page": page_labels[position]}
        if "Footer" in page:
            entry["Footer"] = list(page["Footer"])
        entry["Content"] = body
        entry["Assets"] = list(page["Assets"])
        ensure_group(label)["Pages"].append(entry)
        included[position] = char_count(body)

    return grouped, warnings, included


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
    working = raw          # becomes the footer-stripped copy when the footer system is used

    use_footer = prompt_choice(
        "\nFind the printed page numbers from the footer (repeated footer text + the number around it)? (y/n): ",
        {"y", "n"},
    )
    if use_footer == "y":
        footer_result = footer_page_flow(raw, document_folder)
        if footer_result is not None:
            working, page_labels, footer_notes = footer_result
            notes.extend(footer_notes)

    if mode == "a":
        boundaries = auto_unit_flow(working)
        if boundaries:
            unit_labels = labels_from_boundaries(working, boundaries)
            notes.append("Unit method: automatic heading detection")
            for boundary in boundaries:
                notes.append(f"  Unit boundary: PDF page {boundary['page'] + 1} -> {boundary['label']}")

        if page_labels is None:
            page_result = auto_page_flow(working)
            if page_result is not None:
                page_labels, _inferred, page_notes = page_result
                notes.extend(page_notes)

    if unit_labels is None:
        print("\nManual unit selection.")
        unit_index = get_manual_index(working, "the UNIT marker", require_values=True)
        if unit_index is None:
            print("Unit grouping cancelled. Raw extraction remains available.")
            return False
        preview_unit_transitions(working, unit_index)
        inherit_missing = propose_missing_unit_behavior(working, unit_index)
        unit_labels = manual_unit_labels(working, unit_index, inherit_missing)
        notes.append(f"Unit method: manual Content index {unit_index}")

    if page_labels is None:
        print("\nManual page-number selection.")
        page_index = get_manual_index(working, "the PRINTED PAGE NUMBER", require_values=False)
        if page_index is None:
            print("Unit grouping cancelled. Raw extraction remains available.")
            return False
        page_labels = [value_at_index(page, page_index) for page in working["Pages"]]
        notes.append(f"Page method: manual Content index {page_index}")

    unassigned = [position + 1 for position, label in enumerate(unit_labels) if label is None]
    unassigned_group = False
    if unassigned:
        shown = ", ".join(map(str, unassigned[:40])) + (" ..." if len(unassigned) > 40 else "")
        print(f"{len(unassigned)} page(s) without a unit (front matter or missing markers): " + shown)
        unassigned_group = prompt_choice(
            "Place these pages in a clearly named 'Unassigned' group? Answering n DROPS them from unit_structure.json (y/n): ",
            {"y", "n"},
        ) == "y"

    contents = None
    recut = prompt_choice(
        "\nRe-cut the text into sentences using the full-stop rules (questions, subtopics, labelled items)? (y/n): ",
        {"y", "n"},
    )
    if recut == "y":
        contents, stats = recut_all_pages(working, unit_labels, page_labels)
        summary = (
            f"Sentence cutting: {stats['lines_before']} lines -> {stats['fragments_after']} fragments; "
            f"questions {stats['questions']}, labelled items {stats['labelled_items']}, "
            f"subtopics {stats['subtopics']} ({stats['gap_headings']} cut at a space gap), "
            f"code lines kept {stats['code_lines']}"
        )
        print(summary)
        notes.append(summary)
    else:
        notes.append("Sentence cutting: not applied (original lines kept)")

    grouped, warnings, included = build_grouped_output(working, unit_labels, page_labels, unassigned_group, contents)

    audit_lines = audit_integrity(raw, working, included)
    print("\n" + "\n".join(audit_lines))
    notes.extend(audit_lines)

    final_confirmation = prompt_choice("Confirm and save the proposed unit grouping? (y/n): ", {"y", "n"})
    if final_confirmation != "y":
        print("Unit grouping cancelled. Raw extraction remains available.")
        return False

    grouped_path = document_folder / "unit_structure.json"
    grouped_path.write_text(json.dumps(grouped, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    report_path = save_unit_detection_report(document_folder, working, grouped, warnings, notes, unit_labels, page_labels)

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
