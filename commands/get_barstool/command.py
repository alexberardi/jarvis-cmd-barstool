"""GetBarstoolCommand — fetch the latest Barstool Sports headlines.

Barstool doesn't publish an RSS feed or a public news API. They do publish a
monthly XML sitemap that's updated within seconds of each new post going live,
so we use that as the source of truth for "what's new on Barstool".

Each sitemap entry is a `<loc>` URL of the form:
    https://www.barstoolsports.com/{kind}/{post_id}/{slug}
where `kind` is `blog`, `video`, etc., and `slug` is the human-readable title
hyphen-separated. The `<lastmod>` element is the publish/update timestamp.

We parse out the freshest N entries, turn the slug back into a title, and
optionally filter by sport (NFL, NBA, MLB, NHL, etc.) using keyword matching
against the slug. No HTML scraping required.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Dict, List

import httpx

try:
    from jarvis_log_client import JarvisLogger
except ImportError:
    import logging

    class JarvisLogger:  # noqa: E303
        def __init__(self, **kw: str) -> None:
            self._log = logging.getLogger(kw.get("service", __name__))
        def info(self, msg: str, **kw: object) -> None: self._log.info(msg)
        def warning(self, msg: str, **kw: object) -> None: self._log.warning(msg)
        def error(self, msg: str, **kw: object) -> None: self._log.error(msg)
        def debug(self, msg: str, **kw: object) -> None: self._log.debug(msg)


from jarvis_command_sdk import (
    CommandExample,
    CommandResponse,
    FastPathPattern,
    IJarvisCommand,
    IJarvisParameter,
    IJarvisSecret,
    JarvisPackage,
    JarvisParameter,
    PreRouteResult,
    RequestInformation,
)

# Board tiles came with SDK 0.25.0; on an older node the command works and offers no tile.
try:
    from jarvis_command_sdk import BoardTile, ListTile, TileRow
except ImportError:  # pragma: no cover - older SDK
    BoardTile = ListTile = TileRow = None

# Spoken word number → int. Only common small counts.
_SPOKEN_NUMBERS: Dict[str, int] = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}


def _compose_barstool_message(articles: List[Dict[str, Any]], category: str) -> str:
    """Spoken summary used on the pre-route fast path."""
    if not articles:
        if category == "all":
            return "I couldn't find any recent Barstool stories."
        return f"No recent Barstool stories tagged {category}."
    cat_phrase = "" if category == "all" else f"{category} "
    titles = [a.get("title", "").strip() for a in articles[:3] if a.get("title")]
    if not titles:
        return f"Here's the latest from Barstool, but no headline text was available."
    if len(titles) == 1:
        return f"Top {cat_phrase}Barstool story: {titles[0]}."
    parts = ". ".join(f"{i + 1}. {t}" for i, t in enumerate(titles))
    return f"Top {len(titles)} {cat_phrase}Barstool stories. {parts}."

logger = JarvisLogger(service="cmd.get_barstool")

SITEMAP_BASE = "https://www.barstoolsports.com/sitemap"
SITEMAP_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}

# Slug keywords used to bucket posts into sport categories. The slug is the
# article title lowercased with non-alphanumeric chars replaced by dashes, so
# substring matching is reliable when we look for whole words wrapped in `-`.
_CATEGORY_KEYWORDS: Dict[str, List[str]] = {
    "nfl": [
        "nfl", "quarterback", "qb", "super-bowl", "patriots", "giants",
        "eagles", "cowboys", "jets", "bills", "ravens", "chiefs", "49ers",
        "packers", "lions", "vikings", "bears", "steelers", "browns",
        "dolphins", "saints", "buccaneers", "rams", "chargers", "raiders",
        "commanders", "broncos", "colts", "jaguars", "titans", "panthers",
        "falcons", "seahawks", "cardinals", "texans", "bengals",
    ],
    "nba": [
        "nba", "knicks", "celtics", "lakers", "warriors", "heat", "nets",
        "76ers", "sixers", "bulls", "cavaliers", "cavs", "pistons", "pacers",
        "bucks", "hawks", "hornets", "magic", "wizards", "clippers", "suns",
        "kings", "nuggets", "timberwolves", "thunder", "blazers", "jazz",
        "mavericks", "mavs", "rockets", "grizzlies", "pelicans", "spurs",
        "jokic", "lebron", "curry", "doncic", "luka",
    ],
    "mlb": [
        "mlb", "yankees", "red-sox", "mets", "dodgers", "astros", "phillies",
        "braves", "orioles", "blue-jays", "rays", "white-sox", "guardians",
        "tigers", "royals", "twins", "angels", "athletics", "mariners",
        "rangers", "marlins", "nationals", "cubs", "reds", "brewers",
        "pirates", "cardinals", "diamondbacks", "rockies", "padres",
        "giants", "grand-slam", "no-hitter", "home-run",
    ],
    "nhl": [
        "nhl", "bruins", "rangers", "islanders", "devils", "flyers",
        "penguins", "capitals", "hurricanes", "panthers", "lightning",
        "maple-leafs", "canadiens", "senators", "sabres", "red-wings",
        "blackhawks", "blues", "predators", "stars", "wild", "jets",
        "avalanche", "ducks", "kings", "sharks", "kraken", "canucks",
        "flames", "oilers", "golden-knights", "blue-jackets",
        "stanley-cup", "mcdavid", "matthews",
    ],
    "college": [
        "college-football", "college-basketball", "ncaa", "march-madness",
        "buckeyes", "wolverines", "crimson-tide", "tigers", "longhorns",
        "sooners", "fighting-illini", "boilermakers", "blue-devils",
        "tar-heels", "jayhawks", "wildcats", "cornhuskers", "badgers",
    ],
    "golf": [
        "golf", "pga", "liv-golf", "masters", "us-open", "british-open",
        "ryder-cup", "tiger-woods", "rory", "scheffler", "the-open",
    ],
    "mma": [
        "ufc", "mma", "octagon", "fight-night", "title-fight",
    ],
    "soccer": [
        "soccer", "premier-league", "champions-league", "world-cup",
        "messi", "ronaldo", "uefa", "epl",
    ],
    "gambling": [
        "parlay", "odds", "spread", "moneyline", "bet", "sportsbook",
        "props", "picks", "gambling",
    ],
    "viral": [
        "viral", "tiktok", "instagram", "twitter",
    ],
}

_CATEGORIES = ["all"] + list(_CATEGORY_KEYWORDS.keys())

# Article-kind URL segments we want to surface as "news". Skip podcast pages,
# layout pages, etc. (the sitemap is mostly blog + video.)
_NEWS_KINDS = {"blog", "video"}

# Words that look like noise in a converted slug. The slug substitutes "$" with
# "dollar" inside dollar amounts ("$10000000" → "dollar10000000"); the original
# article title shows the dollar sign. Keep the conversion simple and leave it
# as-is — the LLM will turn it into spoken language.
_DOLLAR_RE = re.compile(r"\bdollar(\d)")


def _slug_to_title(slug: str) -> str:
    """Best-effort conversion of a Barstool URL slug into a human title."""
    if not slug:
        return ""
    text = slug.replace("-", " ").strip()
    # Re-insert "$" before bare digits that used to be dollar amounts.
    text = _DOLLAR_RE.sub(r"$\1", text)
    # Sentence-case (Barstool titles are mostly sentence-case in the slug).
    if text:
        text = text[0].upper() + text[1:]
    return text


def _categorize(slug: str) -> List[str]:
    """Return all matching category keys for a slug."""
    s = f"-{slug}-"
    matches: List[str] = []
    for cat, words in _CATEGORY_KEYWORDS.items():
        for w in words:
            if f"-{w}-" in s:
                matches.append(cat)
                break
    return matches


def _age(ts: float) -> str:
    """'12m ago', '3h ago', '2d ago' for a Unix time; '' when unknown."""
    if not ts:
        return ""
    mins = max(0, int(datetime.now(timezone.utc).timestamp() - ts) // 60)
    if mins < 60:
        return f"{mins}m ago" if mins else "just now"
    if mins < 24 * 60:
        return f"{mins // 60}h ago"
    return f"{mins // (24 * 60)}d ago"


class GetBarstoolCommand(IJarvisCommand):

    @property
    def command_name(self) -> str:
        return "get_barstool"

    @property
    def description(self) -> str:
        return (
            "Get the latest Barstool Sports headlines. Supports filtering by "
            "sport: nfl, nba, mlb, nhl, college, golf, mma, soccer, gambling, "
            "or viral. Pulls directly from Barstool's article sitemap; no API "
            "key required."
        )

    @property
    def keywords(self) -> List[str]:
        return [
            "barstool", "barstool sports", "stool",
            "pardon my take", "pmt",
            "barstool news", "barstool headlines",
        ]

    @property
    def parameters(self) -> List[IJarvisParameter]:
        return [
            JarvisParameter(
                "category",
                "string",
                required=False,
                description=(
                    "Sport category filter. Use 'all' or omit for everything."
                ),
                enum_values=_CATEGORIES,
            ),
            JarvisParameter(
                "count",
                "int",
                required=False,
                description="Number of headlines to return (default 5, max 25).",
            ),
        ]

    @property
    def required_secrets(self) -> List[IJarvisSecret]:
        return []

    @property
    def required_packages(self) -> List[JarvisPackage]:
        return [JarvisPackage("httpx")]

    def generate_prompt_examples(self) -> List[CommandExample]:
        return [
            CommandExample(
                voice_command="What's on Barstool?",
                expected_parameters={},
                is_primary=True,
            ),
            CommandExample(
                voice_command="Give me the latest Barstool headlines",
                expected_parameters={"count": 5},
            ),
            CommandExample(
                voice_command="Any Barstool NFL news?",
                expected_parameters={"category": "nfl"},
            ),
            CommandExample(
                voice_command="What's Barstool saying about the NBA?",
                expected_parameters={"category": "nba"},
            ),
            CommandExample(
                voice_command="Top 3 Barstool stories",
                expected_parameters={"count": 3},
            ),
        ]

    def generate_adapter_examples(self) -> List[CommandExample]:
        examples: List[CommandExample] = [
            CommandExample(voice_command="What's on Barstool?", expected_parameters={}, is_primary=True),
            CommandExample(voice_command="What's Barstool saying today?", expected_parameters={}),
            CommandExample(voice_command="Give me Barstool headlines", expected_parameters={}),
            CommandExample(voice_command="Latest from Barstool Sports", expected_parameters={}),
            CommandExample(voice_command="Anything new on Barstool?", expected_parameters={}),
            CommandExample(voice_command="Read me Barstool", expected_parameters={}),
            CommandExample(voice_command="Top 3 Barstool stories", expected_parameters={"count": 3}),
            CommandExample(voice_command="Top 10 Barstool headlines", expected_parameters={"count": 10}),
            CommandExample(voice_command="Give me one Barstool headline", expected_parameters={"count": 1}),
        ]
        for cat in ("nfl", "nba", "mlb", "nhl", "college", "golf", "mma", "soccer", "gambling"):
            examples.append(CommandExample(
                voice_command=f"Any Barstool {cat.upper() if len(cat) <= 4 else cat} news?",
                expected_parameters={"category": cat},
            ))
            examples.append(CommandExample(
                voice_command=f"What's Barstool saying about {cat}?",
                expected_parameters={"category": cat},
            ))
        return examples

    # ------------------------------------------------------------------
    # Board tile
    # ------------------------------------------------------------------

    @property
    def board_tiles(self) -> list:
        if BoardTile is None:
            return []
        # The store's sample (SDK 0.26.0); an older SDK's BoardTile has no preview.
        preview = {}
        if "preview" in getattr(BoardTile, "__dataclass_fields__", {}):
            preview["preview"] = ListTile(rows=[
                TileRow("The Bills found a way again and I have stopped asking how", "Blog · 14m ago", "newspaper-variant"),
                TileRow("Ranking every bad beat from last night's NBA slate", "Blog · 51m ago", "newspaper-variant"),
                TileRow("This kid's half-court shot at the minor league game is a top 10 sports moment of the year", "Video · 2h ago", "play-circle-outline"),
                TileRow("Five picks I'd bet my house on this weekend (I would not bet my house)", "Blog · 3h ago", "newspaper-variant"),
                TileRow("The Bruins called up a goalie nobody has heard of and he stopped 41 shots", "Blog · 4h ago", "newspaper-variant"),
            ], more=9)
        return [
            BoardTile(
                id="headlines",
                title="Barstool headlines",
                shape="list",
                description="The latest Barstool Sports posts, optionally for one sport",
                params=[
                    JarvisParameter(
                        "sport", "string", required=False, default="all",
                        description="Sport filter; 'all' for everything", enum_values=_CATEGORIES,
                    ),
                ],
                refresh_seconds=900,
                **preview,
            ),
        ]

    def tile_data(self, tile_id: str, params: Dict[str, Any], request_info: RequestInformation):
        """The "headlines" tile: the newest Barstool posts, filtered by sport."""
        if tile_id != "headlines":
            raise ValueError(f"Unknown tile {tile_id!r}")
        sport = params.get("sport") or "all"
        entries = self._fetch_latest_entries()
        if not entries:
            raise ValueError("No Barstool posts: the sitemap could not be read")
        if sport != "all":
            entries = [e for e in entries if sport in e["categories"]]
        rows = [
            TileRow(
                e["title"],
                " · ".join(x for x in (e["kind"].capitalize(), _age(self._lastmod_to_epoch(e["published"]))) if x),
                "play-circle-outline" if e["kind"] == "video" else "newspaper-variant",
            )
            for e in entries
        ]
        return ListTile(rows=rows, empty=f"No recent Barstool posts tagged {sport}")

    # ------------------------------------------------------------------
    # Fast-path patterns — bypass the LLM for the stereotyped shapes.
    # All patterns require the word "barstool" somewhere in the utterance
    # so this never accidentally claims plain "news" / "headlines" — those
    # belong to get_news.
    # ------------------------------------------------------------------

    @property
    def fast_path_patterns(self) -> List[FastPathPattern]:
        cat_keys = [k for k in _CATEGORIES if k != "all"]
        # Python regex doesn't allow the same named group twice in a single
        # pattern, so each pattern below uses ?P<category> once. We build the
        # alternation here and inline it into each regex string.
        cat_alt = "|".join(cat_keys)
        cat_named = "(?P<category>" + cat_alt + ")"
        spoken_alt = "|".join(_SPOKEN_NUMBERS)
        return [
            FastPathPattern(
                id="get_barstool.top_n",
                description="Bypass LLM for 'top N Barstool stories/headlines'",
                example="top 3 Barstool stories",
                regex=(
                    r"^\s*top\s+(?P<count>\d+|"
                    + spoken_alt
                    + r")\s+barstool\s+(?:stories|headlines?|posts?|articles?)\s*[?.!]*$"
                ),
                handler="_fp_top_n",
            ),
            FastPathPattern(
                id="get_barstool.give_n",
                description="Bypass LLM for 'give me N Barstool headlines'",
                example="give me one Barstool headline",
                regex=(
                    r"^\s*give\s+me\s+(?P<count>\d+|"
                    + spoken_alt
                    + r")\s+barstool\s+(?:stories|headlines?|posts?|articles?)\s*[?.!]*$"
                ),
                handler="_fp_top_n",
            ),
            FastPathPattern(
                id="get_barstool.category_any",
                description="Bypass LLM for 'any Barstool <category> news'",
                example="any Barstool NFL news",
                regex=(
                    r"^\s*any\s+barstool\s+" + cat_named
                    + r"\s+(?:news|headlines?|stories|update)?\s*[?.!]*$"
                ),
                handler="_fp_category",
            ),
            FastPathPattern(
                id="get_barstool.category_saying",
                description="Bypass LLM for 'what's Barstool saying about <category>'",
                example="what's Barstool saying about the NBA",
                regex=(
                    r"^\s*what'?s\s+barstool\s+saying\s+about(?:\s+the)?\s+"
                    + cat_named + r"\s*[?.!]*$"
                ),
                handler="_fp_category",
            ),
            FastPathPattern(
                id="get_barstool.category_bare",
                description="Bypass LLM for 'Barstool <category>' / 'Barstool <category> news'",
                example="Barstool NFL",
                regex=(
                    r"^\s*barstool\s+" + cat_named
                    + r"(?:\s+(?:news|headlines?))?\s*[?.!]*$"
                ),
                handler="_fp_category",
            ),
            FastPathPattern(
                id="get_barstool.bare",
                description="Bypass LLM for bare Barstool requests ('what's on Barstool', 'give me Barstool headlines')",
                example="what's on Barstool",
                regex=(
                    r"^\s*(?:"
                    r"what'?s\s+(?:on|new\s+on|happening\s+on)\s+barstool"
                    r"|what'?s\s+barstool\s+(?:saying|got)(?:\s+today)?"
                    r"|give\s+me\s+(?:the\s+)?(?:latest\s+)?barstool(?:\s+(?:headlines?|news|stories))?"
                    r"|latest\s+(?:from\s+)?barstool(?:\s+sports)?"
                    r"|anything\s+new\s+on\s+barstool"
                    r"|read\s+me\s+barstool"
                    r"|barstool(?:\s+(?:news|headlines?|please|update))?"
                    r")\s*[?.!]*$"
                ),
                handler="_fp_bare",
            ),
        ]

    @staticmethod
    def _parse_count(token: str) -> int | None:
        token = token.lower().strip()
        if token.isdigit():
            return int(token)
        return _SPOKEN_NUMBERS.get(token)

    def _fp_top_n(self, match, voice_command: str) -> PreRouteResult | None:
        count = self._parse_count(match.group("count"))
        if count is None or count <= 0:
            return None
        return PreRouteResult(arguments={"count": count})

    def _fp_category(self, match, voice_command: str) -> PreRouteResult | None:
        return PreRouteResult(arguments={"category": match.group("category").lower()})

    def _fp_bare(self, match, voice_command: str) -> PreRouteResult | None:
        return PreRouteResult(arguments={})

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    def run(
        self,
        request_info: RequestInformation,
        **kwargs: Any,
    ) -> CommandResponse:
        category_raw = kwargs.get("category") or "all"
        category = category_raw.lower().strip()
        if category not in _CATEGORIES:
            category = "all"

        try:
            count = int(kwargs.get("count") or 5)
        except (TypeError, ValueError):
            count = 5
        count = max(1, min(count, 25))

        try:
            entries = self._fetch_latest_entries()
        except Exception as exc:
            logger.error("Barstool sitemap fetch failed", error=str(exc))
            return CommandResponse.error_response(
                error_details=f"Could not reach Barstool: {exc}",
            )

        if not entries:
            return CommandResponse.error_response(
                error_details="Barstool sitemap returned no entries.",
            )

        if category != "all":
            filtered = [e for e in entries if category in e["categories"]]
            if not filtered:
                return CommandResponse.success_response(
                    context_data={
                        "category": category,
                        "count": 0,
                        "message": (
                            f"No recent Barstool stories tagged {category}. "
                            "Try a different sport or omit the category."
                        ),
                        "articles": [],
                    },
                    wait_for_input=False,
                )
            entries = filtered

        articles = entries[:count]

        # Strip internal `categories` list from response — keep the wire data
        # tight and let the LLM compose the spoken summary.
        slim_articles = [
            {
                "title": a["title"],
                "url": a["url"],
                "published": a["published"],
                "kind": a["kind"],
            }
            for a in articles
        ]

        bs_context: Dict[str, Any] = {
            "category": category,
            "count": len(slim_articles),
            "source": "Barstool Sports",
            "articles": slim_articles,
        }
        # Pre-route callers have no LLM downstream — pre-compose a spoken
        # summary so the wrapper sees a `message` and doesn't fall through
        # to the LLM path.
        if request_info.is_pre_routed:
            bs_context["message"] = _compose_barstool_message(slim_articles, category)

        return CommandResponse.success_response(
            context_data=bs_context,
            wait_for_input=False,
        )

    # ------------------------------------------------------------------
    # Sitemap fetching
    # ------------------------------------------------------------------

    def _fetch_latest_entries(self) -> List[Dict[str, Any]]:
        """Return all news-kind entries from the current month's sitemap,
        sorted newest first. Falls back to previous month if the current one
        is empty (e.g., on the 1st of the month before any posts go up).
        """
        now = datetime.now(timezone.utc)

        candidates = [now]
        # Try previous month too — covers month rollover and weekend dry spells.
        if now.month == 1:
            candidates.append(now.replace(year=now.year - 1, month=12))
        else:
            candidates.append(now.replace(month=now.month - 1))

        all_entries: List[Dict[str, Any]] = []
        for ts in candidates:
            url = f"{SITEMAP_BASE}/{ts.year:04d}-{ts.month:02d}.xml"
            try:
                entries = self._parse_sitemap(url)
            except Exception as exc:
                logger.warning("Sitemap parse failed", url=url, error=str(exc))
                continue
            all_entries.extend(entries)
            # Once we have ~30 entries from the current month, that's plenty.
            if len(all_entries) >= 30:
                break

        all_entries.sort(key=lambda e: e["_sort_ts"], reverse=True)
        for e in all_entries:
            e.pop("_sort_ts", None)
        return all_entries

    def _parse_sitemap(self, url: str) -> List[Dict[str, Any]]:
        with httpx.Client(timeout=10.0, follow_redirects=True) as client:
            resp = client.get(url, headers={"User-Agent": "jarvis-cmd-barstool/1.0"})
            resp.raise_for_status()
            body = resp.text

        root = ET.fromstring(body)
        entries: List[Dict[str, Any]] = []
        for url_el in root.findall("sm:url", SITEMAP_NS):
            loc_el = url_el.find("sm:loc", SITEMAP_NS)
            lastmod_el = url_el.find("sm:lastmod", SITEMAP_NS)
            if loc_el is None or not loc_el.text:
                continue

            href = loc_el.text.strip()
            kind, post_id, slug = self._split_barstool_url(href)
            if kind not in _NEWS_KINDS:
                continue

            lastmod = (lastmod_el.text or "").strip() if lastmod_el is not None else ""
            sort_ts = self._lastmod_to_epoch(lastmod)

            entries.append({
                "title": _slug_to_title(slug),
                "url": href,
                "published": lastmod,
                "kind": kind,
                "post_id": post_id,
                "categories": _categorize(slug),
                "_sort_ts": sort_ts,
            })
        return entries

    @staticmethod
    def _split_barstool_url(url: str) -> tuple[str, str, str]:
        """Pull (kind, post_id, slug) out of a Barstool article URL."""
        # Strip protocol + host.
        path = url.split("://", 1)[-1].split("/", 1)[-1] if "://" in url else url
        parts = [p for p in path.split("/") if p]
        # Expect: ['blog', '3570445', 'shoutout-lego-batman...']
        if len(parts) >= 3:
            return parts[0], parts[1], parts[2]
        if len(parts) == 2:
            return parts[0], "", parts[1]
        return ("", "", parts[0] if parts else "")

    @staticmethod
    def _lastmod_to_epoch(value: str) -> float:
        if not value:
            return 0.0
        try:
            # Sitemap timestamps look like "2026-05-28T17:45:00.000Z".
            normalized = value.replace("Z", "+00:00")
            return datetime.fromisoformat(normalized).timestamp()
        except ValueError:
            return 0.0
