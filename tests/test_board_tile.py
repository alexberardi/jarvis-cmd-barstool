"""The headlines board tile: its declaration passes the SDK's check, and tile_data builds a list tile."""
from __future__ import annotations

import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from jarvis_command_sdk.board_tiles import tile_data_to_dict

_PATH = Path(__file__).resolve().parents[1] / "commands" / "get_barstool" / "command.py"
_spec = importlib.util.spec_from_file_location("barstool_command", _PATH)
mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mod)


def _sitemap() -> str:
    now = datetime.now(timezone.utc)
    iso = lambda d: (now - d).strftime("%Y-%m-%dT%H:%M:%S.000Z")  # noqa: E731
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://www.barstoolsports.com/blog/1/the-yankees-walk-it-off</loc><lastmod>{iso(timedelta(hours=3))}</lastmod></url>
  <url><loc>https://www.barstoolsports.com/video/2/knicks-win-a-thriller</loc><lastmod>{iso(timedelta(minutes=20))}</lastmod></url>
  <url><loc>https://www.barstoolsports.com/podcast/3/pardon-my-take</loc><lastmod>{iso(timedelta(minutes=5))}</lastmod></url>
</urlset>"""


@pytest.fixture
def cmd():
    return mod.GetBarstoolCommand()


def _client(text: str | None = None, error: Exception | None = None) -> MagicMock:
    client = MagicMock()
    client.__enter__.return_value = client
    if error:
        client.get.side_effect = error
    else:
        # This month's sitemap, then last month's (empty here).
        empty = '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"/>'
        client.get.side_effect = [MagicMock(text=text), MagicMock(text=empty)] * 2
    return client


def test_the_declaration_passes_the_sdk_check(cmd):
    tiles = cmd.get_board_tiles()
    assert list(tiles) == ["headlines"]
    tile = tiles["headlines"]
    assert tile.shape == "list" and tile.refresh_seconds == 900
    assert tile.params[0].name == "sport" and tile.params[0].enum_values == mod._CATEGORIES
    assert tile.check_params({}) == {"sport": "all"}


def test_the_tile_has_a_preview_for_the_store(cmd):
    preview = cmd.get_tile_preview(cmd.get_board_tiles()["headlines"])
    assert len(preview["rows"]) == 5 and preview["more"] == 9


def test_tile_data_lists_the_newest_posts(cmd):
    with patch.object(mod.httpx, "Client", return_value=_client(_sitemap())):
        tile = cmd.tile_data("headlines", {"sport": "all"}, MagicMock())
    d = tile_data_to_dict(cmd.get_board_tiles()["headlines"], tile, cmd.command_name, set())
    assert [r["title"] for r in d["rows"]] == ["Knicks win a thriller", "The yankees walk it off"]
    assert d["rows"][0]["subtitle"] == "Video · 20m ago" and d["rows"][0]["icon"] == "play-circle-outline"
    assert d["rows"][1]["subtitle"] == "Blog · 3h ago"


def test_tile_data_filters_by_sport(cmd):
    with patch.object(mod.httpx, "Client", return_value=_client(_sitemap())):
        mlb = cmd.tile_data("headlines", {"sport": "mlb"}, MagicMock())
        golf = cmd.tile_data("headlines", {"sport": "golf"}, MagicMock())
    assert [r.title for r in mlb.rows] == ["The yankees walk it off"]
    assert golf.rows == [] and golf.empty == "No recent Barstool posts tagged golf"


def test_an_unreachable_sitemap_is_the_tiles_error(cmd):
    with patch.object(mod.httpx, "Client", return_value=_client(error=mod.httpx.ConnectError("offline"))):
        with pytest.raises(ValueError, match="No Barstool posts"):
            cmd.tile_data("headlines", {"sport": "all"}, MagicMock())
