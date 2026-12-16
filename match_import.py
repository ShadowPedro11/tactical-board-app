"""Import a completed Zerozero match from its public match report.

The HTML parser deliberately uses only Python's standard library so it also
works in the desktop app without the optional scraper dependencies. Zerozero
can change its markup; missing lineups are reported as an error rather than
silently replacing a board with an incomplete team.
"""

from collections import defaultdict
from html.parser import HTMLParser
import logging
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


_MATCH_PATH = re.compile(r"^/jogo/[^/]+/(\d+)/?$")
_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_SPACE = re.compile(r"\s+")
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link",
    "meta", "param", "source", "track", "wbr",
}
_MAX_HTML_BYTES = 2_000_000
_LOGGER = logging.getLogger(__name__)


class MatchImportError(ValueError):
    """The URL or match report cannot provide a complete starting lineup."""


def validate_match_url(url):
    """Return (canonical_url, numeric_match_id) for a Zerozero match URL."""
    if not isinstance(url, str) or len(url) > 2048:
        raise MatchImportError("Enter a valid zerozero.pt match link.")
    try:
        parts = urlsplit(url.strip())
    except ValueError as exc:
        raise MatchImportError("Enter a valid zerozero.pt match link.") from exc
    try:
        allowed_host = (parts.hostname in {"zerozero.pt", "www.zerozero.pt"}
                        and parts.port in {None, 443})
    except ValueError:
        allowed_host = False
    if (parts.scheme != "https" or not allowed_host or
            parts.username or parts.password):
        raise MatchImportError("Only HTTPS zerozero.pt match links are supported.")
    found = _MATCH_PATH.fullmatch(parts.path)
    if not found:
        raise MatchImportError("The link must point to a Zerozero match page.")
    return "https://www.zerozero.pt" + parts.path.rstrip("/"), int(found.group(1))


def fetch_match(url, *, timeout=15):
    """Download and parse a public Zerozero match report on desktop Python."""
    canonical, _ = validate_match_url(url)
    request = Request(canonical, headers={
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "pt-PT,pt;q=0.9,en;q=0.8",
    })
    try:
        with build_opener(_SameMatchRedirects(canonical)).open(request, timeout=timeout) as response:
            final_url, _ = validate_match_url(response.geturl())
            if final_url != canonical:
                raise MatchImportError("The match link redirected to another match.")
            if response.headers.get_content_type() not in {"text/html", "application/xhtml+xml"}:
                raise MatchImportError("The match link did not return an HTML page.")
            raw = response.read(_MAX_HTML_BYTES + 1)
            if len(raw) > _MAX_HTML_BYTES:
                raise MatchImportError("The match page is too large to import.")
            declared = response.headers.get_content_charset()
    except MatchImportError:
        raise
    except HTTPError as exc:
        _LOGGER.warning("Zerozero returned HTTP %s for match %s", exc.code, canonical)
        if exc.code in {403, 429}:
            raise MatchImportError(f"Zerozero refused this server's request (HTTP {exc.code}).") from exc
        raise MatchImportError(f"Zerozero returned HTTP {exc.code} for this match.") from exc
    except (URLError, TimeoutError) as exc:
        _LOGGER.warning("Could not reach Zerozero for match %s: %s", canonical, exc)
        raise MatchImportError("This server could not reach Zerozero. Try again later.") from exc
    except Exception as exc:
        _LOGGER.exception("Could not download Zerozero match %s", canonical)
        raise MatchImportError("Could not download the Zerozero match page.") from exc
    markup = raw.decode(declared or "utf-8", errors="replace")
    return parse_match_html(markup, canonical)


def load_match(url):
    """Load a match by link; convenient for calling from an async UI thread."""
    return fetch_match(url)


class _SameMatchRedirects(HTTPRedirectHandler):
    def __init__(self, canonical):
        self.canonical = canonical

    def redirect_request(self, request, fp, code, message, headers, new_url):
        target, _ = validate_match_url(new_url)
        if target != self.canonical:
            raise MatchImportError("The match link redirected to another match.")
        return super().redirect_request(request, fp, code, message, headers, new_url)


class _Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs=(), parent=None):
        self.tag = tag
        self.attrs = dict(attrs)
        self.children = []
        self.parent = parent

    def has_classes(self, *names):
        classes = set(self.attrs.get("class", "").split())
        return all(name in classes for name in names)

    def descendants(self, predicate):
        for child in self.children:
            if isinstance(child, _Node):
                if predicate(child):
                    yield child
                yield from child.descendants(predicate)

    def first(self, predicate):
        return next(self.descendants(predicate), None)

    def text(self):
        return "".join(
            child.text() if isinstance(child, _Node) else child
            for child in self.children
        )


class _TreeParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("document")
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.stack[-1].children.append(_Node(tag, attrs, self.stack[-1]))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                return

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def _clean_text(text):
    return _SPACE.sub(" ", text.replace("\xa0", " ")).strip()


def _direct_columns(row):
    return [node for node in row.children
            if isinstance(node, _Node) and node.has_classes("zz-tpl-col", "is-6")]


def _parse_player(node):
    number_node = node.first(
        lambda item: item.tag == "div" and item.has_classes("number", "match_player_stats")
    )
    name_node = node.first(
        lambda item: item.tag == "a" and item.attrs.get("href", "").startswith("/jogador/")
    )
    if number_node is None or name_node is None:
        raise MatchImportError("A player entry is missing a number or name.")
    try:
        player_id = int(number_node.attrs["data-player-id"])
        number = int(_clean_text(number_node.text()))
    except (KeyError, ValueError) as exc:
        raise MatchImportError("A player entry has invalid identifiers.") from exc
    name = re.sub(r"\s*\(C\)$", "", _clean_text(name_node.text()))
    if not name or not 0 <= number <= 99:
        raise MatchImportError("A player entry has an invalid name or number.")
    player = {"id": player_id, "number": number, "name": name}
    events = node.first(lambda item: item.tag == "div" and item.has_classes("events"))
    if events is not None:
        event_children = [item for item in events.children if isinstance(item, _Node)]
        for index, icon in enumerate(event_children):
            if (icon.tag != "span" or not icon.has_classes("icn_zerozero", "grey")
                    or (_clean_text(icon.text()) not in {"7", "8"} and
                        icon.attrs.get("title") != "Entrou")):
                continue
            minute_node = next((item for item in event_children[index + 1:]
                                if item.tag == "div"), None)
            minute_text = _clean_text(minute_node.text()) if minute_node else ""
            minute = re.search(r"\d+", minute_text)
            if minute:
                if icon.attrs.get("title") == "Entrou" or _clean_text(icon.text()) == "7":
                    player["_in_minute"] = int(minute.group())
                elif _clean_text(icon.text()) == "8":
                    player["_out_minute"] = int(minute.group())
    return player


def _parse_players(column):
    return [_parse_player(node) for node in column.children
            if isinstance(node, _Node) and node.tag == "div" and
            node.has_classes("player", "fl-r-cen")]


def _shirt_shapes(node):
    """Yield the painted shirt pieces, excluding number text, masks and shading."""
    for child in node.children:
        if not isinstance(child, _Node):
            continue
        if child.tag == "g":
            yield from _shirt_shapes(child)
        elif (child.tag in {"path", "rect", "polygon"}
              and _HEX_COLOR.fullmatch(child.attrs.get("fill") or "")):
            yield child


def _kit_from_shapes(shapes):
    """Zerozero's newer shirts omit the template and color IDs."""
    base = shapes[0].attrs["fill"].lower()
    kit = {"pattern": "solid", "colors": [base]}
    bands = defaultdict(list)
    paths = []
    for shape in shapes[1:]:
        color = shape.attrs["fill"].lower()
        if shape.tag == "path":
            paths.append(color)
        elif shape.tag == "rect" and color != base:
            try:
                width = float(shape.attrs["width"])
                height = float(shape.attrs["height"])
            except (KeyError, TypeError, ValueError):
                continue
            # The central number panel is nearly square, unlike the long bands.
            if 0 < min(width, height) and max(width, height) >= 2 * min(width, height):
                bands[color].append((width, height))

    # Shirts can have thin outlines on both sides of each main stripe.
    # Rank by painted area, since the trim then has *more* rectangles.
    if bands:
        ranked = sorted(bands, key=lambda color: sum(w * h for w, h in bands[color]), reverse=True)
        main = bands[ranked[0]]
        if main[0][0] > main[0][1]:
            kit["pattern"] = "hoops"
        else:
            kit["pattern"] = "stripes" if len(main) >= 3 else "vertical_stripes"
        kit["colors"].append(ranked[0])
        if kit["pattern"] == "stripes" and len(ranked) > 1:
            kit["colors"].append(ranked[1])
    if len(paths) >= 2 and paths[-2] == paths[-1] != base:
        kit["sleeves"] = paths[-1]
    return kit


def _kit_from_svg(player_node):
    shirt = player_node.first(lambda item: item.has_classes("campo_onze_camisola"))
    svg = (shirt or player_node).first(lambda item: item.tag == "svg")
    if svg is None:
        return None
    shapes = list(_shirt_shapes(svg))
    if not shapes:
        return None
    group = svg.first(lambda item: item.tag == "g" and item.attrs.get("id"))
    original_pattern = group.attrs["id"] if group is not None else ""
    if "vertical" in original_pattern and "stripe" in original_pattern:
        pattern = "vertical_stripes"
    elif "horizontal" in original_pattern or "hoop" in original_pattern:
        pattern = "hoops"
    elif "half" in original_pattern:
        pattern = "halves"
    else:
        pattern = "solid"
    colors = []
    for color_id in ("color1", "color2"):
        shape = next((item for item in shapes if item.attrs.get("id") == color_id), None)
        if shape is not None:
            colors.append(shape.attrs["fill"].lower())
    if not colors:
        # Older cards can contain unrelated event icons outside the shirt.
        if shirt is None and svg.attrs.get("viewbox") not in (None, "0 0 200 200"):
            return None
        return _kit_from_shapes(shapes)
    return {"pattern": pattern, "colors": colors}


def _pitch_kits(root, team_players):
    cards = {}
    for node in root.descendants(
            lambda item: item.tag == "div" and item.has_classes("campo_onze_bloco_jogador")):
        try:
            cards[int(node.attrs["data-player-id"])] = node
        except (KeyError, ValueError):
            continue
    gk = cards.get(team_players[0]["id"])
    outfield = None
    for player in team_players[1:]:
        if player["id"] in cards:
            outfield = _kit_from_svg(cards[player["id"]])
            if outfield:
                break
    return outfield, _kit_from_svg(gk) if gk else None


def _pitch_columns(root, side):
    """Return the diagram columns and whether each runs bottom-to-top."""
    pitch = root.first(lambda node: node.has_classes("pitch_eleven_horizontal")
                       and node.first(lambda item: item.has_classes("coluna")) is not None)
    if pitch is not None:
        # Both teams share the diagram. Zerozero uses flex-direction:
        # column-reverse within each line, including on the away side.
        return pitch.descendants(lambda node: node.has_classes("coluna")), True

    # Older reports use a separate table per team, in visual row order.
    tables = list(root.descendants(
        lambda item: item.tag == "table" and item.has_classes("team")))
    if len(tables) != 2:
        return [], False
    table = tables[0 if side == "home" else 1]
    row = table.first(lambda item: item.tag == "tr")
    if row is None:
        return [], False
    return [item for item in row.children
            if isinstance(item, _Node) and item.tag == "td"], False


def _pitch_layout(root, side, starters):
    """Return complete tactical lines, from goalkeeper to attack, top to bottom."""
    columns, bottom_up = _pitch_columns(root, side)
    by_id = {player["id"]: player for player in starters}
    groups = []
    for column in columns:
        group = []
        for card in column.descendants(
                lambda item: item.tag == "div" and
                item.has_classes("campo_onze_bloco_jogador")):
            try:
                player_id = int(card.attrs["data-player-id"])
            except (KeyError, ValueError):
                continue
            if player_id in by_id:
                group.append(by_id[player_id])
        if group:
            groups.append(group[::-1] if bottom_up else group)
    if side == "away":
        groups.reverse()
    if (len(groups) < 4 or len(groups[0]) != 1 or sum(map(len, groups)) != 11
            or {p["id"] for group in groups for p in group} != by_id.keys()):
        return []
    return groups


def _substitutions(starters, bench):
    outgoing = defaultdict(list)
    incoming = defaultdict(list)
    for player in starters:
        if "_out_minute" in player:
            outgoing[player["_out_minute"]].append(player)
    for player in bench:
        if "_in_minute" in player:
            incoming[player["_in_minute"]].append(player)
    changes = []
    for minute, out_players in sorted(outgoing.items()):
        in_players = incoming[minute]
        # The roster marks minutes but does not explicitly link a player who
        # left to one who entered. When several changes share a minute, the
        # displayed roster order is the best available pairing on this page.
        for departing, arriving in zip(out_players, in_players):
            arriving["position"] = departing["position"]
            changes.append({"out_id": departing["id"], "in_id": arriving["id"],
                            "minute": minute})
    return changes


def parse_match_html(markup, source_url):
    """Parse teams, lineups, shirt colors and substitution minutes from HTML."""
    canonical, match_id = validate_match_url(source_url)
    if not isinstance(markup, str) or len(markup) > _MAX_HTML_BYTES:
        raise MatchImportError("The match page is invalid or too large.")
    parser = _TreeParser()
    parser.feed(markup)
    reports = parser.root.descendants(
        lambda item: item.tag == "div" and item.attrs.get("id") == "game_report")
    rows = None
    for report in reports:
        candidate = [item for item in report.children
                     if isinstance(item, _Node) and item.has_classes("zz-tpl-row", "game_report")]
        if len(candidate) >= 2:
            rows = candidate
            break
    if rows is None:
        raise MatchImportError("This match has no published lineups on Zerozero.")
    starters_columns = _direct_columns(rows[0])
    bench_columns = _direct_columns(rows[1])
    if len(starters_columns) != 2 or len(bench_columns) != 2:
        raise MatchImportError("The match lineups could not be read.")
    teams = []
    for index, side in enumerate(("home", "away")):
        name_node = starters_columns[index].first(
            lambda item: item.tag == "div" and item.has_classes("subtitle"))
        name = _clean_text(name_node.text()) if name_node else ""
        players = _parse_players(starters_columns[index])
        bench = _parse_players(bench_columns[index])
        if not name or len(players) != 11:
            raise MatchImportError("This match has no complete starting lineup.")
        if len({p["id"] for p in players + bench}) != len(players + bench):
            raise MatchImportError("The match lineup contains duplicate players.")
        # The pitch graphic groups players into tactical columns. If absent,
        # the roster order still identifies the first player as goalkeeper.
        groups = _pitch_layout(parser.root, side, players)
        formation = None
        if groups:
            formation = "-".join(str(len(group)) for group in groups[1:])
        else:
            groups = [players[:1], players[1:5], players[5:8], players[8:]]
        roles = ["GK", "DF"] + ["MF"] * (len(groups) - 3) + ["FW"]
        for group, role in zip(groups, roles):
            for player in group:
                player["position"] = role
        for player_index, player in enumerate(bench):
            player["position"] = "GK" if player_index == 0 else "MF"
        changes = _substitutions(players, bench)
        # Pair simultaneous changes in report order before arranging the board.
        players = [player for group in groups for player in group]
        for player in players + bench:
            player.pop("_in_minute", None)
            player.pop("_out_minute", None)
        kit, gk_kit = _pitch_kits(parser.root, players)
        teams.append({
            "side": side,
            "name": name,
            "players": players,
            "bench": bench,
            "formation": formation,
            "kit": kit,
            "gk_kit": gk_kit,
            "substitutions": changes,
        })
    return {"source_url": canonical, "match_id": match_id, "teams": teams}
