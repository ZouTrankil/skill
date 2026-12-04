"""Three-way merge on virtual lines.

A virtual line is a physical line, or a stretch of one physical line that ends
with the two characters ``\\n``. Bundled files such as ``am.mjs`` keep a whole
script inside one string literal, so without this split two edits to different
statements of the same physical line always collide.

Every conflict stays in the candidate between labelled markers, and its exact
byte range is recorded, so a later step can replace it with one side.
"""

ESCAPE = b"\\n"
ESCAPE_NL = ESCAPE + b"\n"
SIDES = ("ours", "base", "theirs")


class Ambiguous(Exception):
    """The merged text contains lines that look like conflict markers."""


class Labels:
    def __init__(self, ours: str, base: str, theirs: str):
        self.ours = ours.encode("utf-8")
        self.base = base.encode("utf-8")
        self.theirs = theirs.encode("utf-8")


def expand(data: bytes) -> bytes:
    return data.replace(ESCAPE, ESCAPE_NL)


def contract(data: bytes) -> bytes:
    out = []
    position = 0
    while True:
        found = data.find(ESCAPE, position)
        if found < 0:
            out.append(data[position:])
            return b"".join(out)
        end = found + len(ESCAPE)
        out.append(data[position:end])
        position = end + 1 if data[end:end + 1] == b"\n" else end


def split_lines(data: bytes) -> list:
    parts = data.split(b"\n")
    lines = [part + b"\n" for part in parts[:-1]]
    return lines if parts[-1] == b"" else lines + [parts[-1]]


def fold(line: bytes) -> bytes:
    return line[:-1] if line.endswith(ESCAPE_NL) else line


def is_binary(data: bytes) -> bool:
    return b"\0" in data


def physical_positions(lines: list) -> list:
    """Per virtual line: the physical line it starts on, and whether that start is mid-line."""
    result = []
    number = 1
    mid = False
    for line in lines:
        result.append((number, mid))
        if line.endswith(ESCAPE_NL):
            mid = True
        else:
            number += 1
            mid = False
    return result


def _positions(lines: list) -> dict:
    index = {}
    for number, line in enumerate(lines):
        index.setdefault(line, []).append(number)
    return index


def _find_run(haystack: list, needle: list, index: dict):
    for start in index.get(needle[0], ()):
        if haystack[start:start + len(needle)] == needle:
            return start
    return None


def parse(merged: list, labels: Labels) -> list:
    """Split git's output into ("line", bytes) and ("conflict", {side: [bytes]})."""
    start = b"<<<<<<< " + labels.ours
    base = b"||||||| " + labels.base
    separator = b"======="
    end = b">>>>>>> " + labels.theirs
    items = []
    number = 0
    while number < len(merged):
        text = merged[number][:-1] if merged[number].endswith(b"\n") else merged[number]
        if text != start:
            items.append(("line", merged[number]))
            number += 1
            continue
        sides = {side: [] for side in SIDES}
        side = "ours"
        number += 1
        while number < len(merged):
            text = merged[number][:-1] if merged[number].endswith(b"\n") else merged[number]
            if text == base and side == "ours":
                side = "base"
            elif text == separator and side == "base":
                side = "theirs"
            elif text == end and side == "theirs":
                break
            else:
                sides[side].append(merged[number])
            number += 1
        else:
            raise Ambiguous("conflict block never closes")
        items.append(("conflict", sides))
        number += 1
    return items


def locate(sides: dict, sources: dict, index: dict) -> dict:
    """Find each side's lines in its own source, or give up when the markers were ambiguous."""
    ranges = {}
    for side in SIDES:
        lines = sides[side]
        if not lines:
            ranges[side] = None
            continue
        start = _find_run(sources[side], lines, index[side])
        if start is None:
            raise Ambiguous(f"{side} side is not a contiguous run of its source")
        ranges[side] = [start, start + len(lines)]
    return ranges


def locate_elsewhere(sides: dict, sources: dict, index: dict, places: dict) -> dict:
    """Where each side's text sits in the other side's file.

    Per side: a dict with the physical lines and the virtual line range where
    the other file has the same run, True when this side is empty, None when
    the other file does not have the run.
    """
    found = {}
    for side, other in (("ours", "theirs"), ("theirs", "ours")):
        lines = sides[side]
        if not lines:
            found[side] = True
            continue
        start = _find_run(sources[other], lines, index[other])
        if start is None:
            found[side] = None
        else:
            found[side] = {"lines": [places[other][start][0], places[other][start + len(lines) - 1][0]],
                           "at": [start, start + len(lines)]}
    return found


def offer(found: dict) -> dict:
    """Offer a side when its change already exists verbatim in the other side's file."""
    if isinstance(found["ours"], dict):
        return {"side": "theirs", "because": "absorbed", "found_in": "theirs", **found["ours"]}
    if isinstance(found["theirs"], dict):
        return {"side": "ours", "because": "already-local", "found_in": "ours", **found["theirs"]}
    return None


def _overlaps(span, first: int, last: int) -> bool:
    return bool(span) and span[0] < last and first < span[1]


def link(blocks: list) -> None:
    """Make suggestions safe where two conflicts hold the two positions of one stretch of text.

    A suggestion drops this conflict's text because the other side's file has
    it too. When that other copy sits inside a second conflict, it survives
    only if the second conflict takes the same side. Such a pair gets one
    suggestion for both, the upstream position when that loses nothing, or no
    suggestion when one side of the pair has text of its own.
    """
    for block in blocks:
        suggestion = block["suggestion"]
        if not suggestion or "at" not in suggestion:
            continue
        side = suggestion["found_in"]
        inside = [other for other in blocks
                  if other is not block and _overlaps((other["lines"] or {}).get(side), *suggestion["at"])]
        if not inside:
            continue
        other = inside[0]
        pair = [block, other] if len(inside) == 1 and "linked" not in other else []
        for side, keeps in (("theirs", "ours"), ("ours", "theirs")):
            if pair and all(item["found"][keeps] is not None for item in pair):
                for item, mate in ((block, other), (other, block)):
                    item["suggestion"] = {"side": side, "because": "moved", "found_in": side, "with": mate["n"]}
                other.pop("linked", None)
                break
        else:
            for item, mate in ((block, other), (other, block)):
                item["suggestion"] = None
                item["linked"] = mate["n"]


def merge(ours: bytes, base: bytes, theirs: bytes, plumbing, labels: Labels) -> dict:
    """Return {content, clean, blocks, binary}. content carries markers when not clean."""
    if any(is_binary(data) for data in (ours, base, theirs)):
        return {"content": ours, "clean": ours == theirs, "blocks": [], "binary": True}
    sources = {side: split_lines(expand(data)) for side, data in (("ours", ours), ("base", base), ("theirs", theirs))}
    merged, conflicts = plumbing.merge_file(expand(ours), expand(base), expand(theirs),
                                            (labels.ours, labels.base, labels.theirs))
    if not conflicts:
        return {"content": contract(merged), "clean": True, "blocks": [], "binary": False}
    index = {side: _positions(lines) for side, lines in sources.items()}
    places = {side: physical_positions(lines) for side, lines in sources.items()}
    whole_file = False
    try:
        items = parse(split_lines(merged), labels)
        located = [locate(payload, sources, index) if kind == "conflict" else None for kind, payload in items]
    except Ambiguous:
        items = [("conflict", {side: list(lines) for side, lines in sources.items()})]
        located = [None]
        whole_file = True
    return {
        "content": None,
        "clean": False,
        "binary": False,
        **assemble(items, located, sources, index, places, labels, whole_file),
    }


def assemble(items, located, sources, index, places, labels: Labels, whole_file: bool) -> dict:
    """Build the marked-up candidate and record where each conflict and each side's text sits.

    A virtual line that ends in an escape is followed by a real newline only
    so the next marker starts at column 0. That newline is the first byte of
    the conflict, so replacing the conflict with one side removes it again.
    """
    out = bytearray()
    blocks = []
    number = 1
    mid = False
    split_at = None
    count = 0
    for position, (kind, payload) in enumerate(items):
        if kind == "line":
            if split_at is None and position + 1 < len(items) and items[position + 1][0] == "conflict" \
                    and payload.endswith(ESCAPE_NL):
                split_at = len(out) + len(payload) - 1
                out += payload
            else:
                out += fold(payload)
            mid = payload.endswith(ESCAPE_NL)
            number += 0 if mid else 1
            continue
        count += 1
        start = split_at if split_at is not None else len(out)
        split_at = None
        out += b"<<<<<<< " + labels.ours + b"\n"
        sections = {}
        markers = (("ours", b"||||||| " + labels.base), ("base", b"======="), ("theirs", b">>>>>>> " + labels.theirs))
        for side, marker in markers:
            body = b"".join(fold(line) for line in payload[side])
            sections[side] = {"offset": len(out), "length": len(body)}
            out += body
            if body and not body.endswith(b"\n"):
                out += b"\n"
            out += marker + b"\n"
        blocks.append({
            "n": count,
            "kind": "file" if whole_file else "content",
            "offset": start,
            "length": len(out) - start,
            "sections": sections,
            "position": {"line": number, "inline": mid},
            "lines": located[position],
            "found": locate_elsewhere(payload, sources, index, places),
        })
        blocks[-1]["suggestion"] = offer(blocks[-1]["found"])
        for line in payload["theirs"]:
            mid = line.endswith(ESCAPE_NL)
            number += 0 if mid else 1
    link(blocks)
    return {"content": bytes(out), "blocks": blocks}
