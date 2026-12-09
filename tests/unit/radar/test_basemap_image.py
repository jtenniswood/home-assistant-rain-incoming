from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from custom_components.rain_incoming.image import BasemapImageEntity


@pytest.mark.asyncio
async def test_basemap_uses_home_zone_and_caches_the_provider_image(hass):
    hass.states.async_set("zone.home", "zoning", {"latitude": 51.5, "longitude": 0.1})
    entry = SimpleNamespace(entry_id="test-basemap", data={})
    coordinator = SimpleNamespace(hass=hass)
    entity = BasemapImageEntity(coordinator, entry)
    entity.hass = hass
    tile = Image.new("RGBA", (640, 640), "white")
    tile.putpixel((20, 20), (0, 0, 0, 255))
    fetch = AsyncMock(return_value=tile)

    with patch("custom_components.rain_incoming.image.fetch_map_crop", fetch):
        first = await entity.async_image()
        assert first is not None
        assert await entity.async_image() == first

    assert fetch.await_count == 1
    assert fetch.await_args.args[1:] == (51.5, 0.1, 25, 640)
    assert fetch.await_args.kwargs == {"map_style": "osm_standard", "exact_extent": True}
    with Image.open(BytesIO(first)) as decoded:
        assert decoded.format == "PNG"
        assert decoded.size == (640, 640)
        assert decoded.getpixel((0, 0)) == (36, 36, 36)
        assert decoded.getpixel((20, 20)) == (178, 178, 178)
        assert decoded.getpixel((638, 638)) == (24, 24, 24)



@pytest.mark.asyncio
async def test_exact_extent_keeps_known_coordinates_at_the_expected_pixel():
    from PIL import ImageDraw
    from custom_components.rain_incoming.radar.composite import (
        _ViewportParams, fetch_map_crop, km_per_pixel,
    )

    lat, lon, radius, side = 51.4, 0.1, 25, 640
    viewport = _ViewportParams(lat, lon, radius, side, exact_extent=True)
    # Paint a bright patch halfway to the eastern edge, at 12.5 km.
    marker_x = viewport.centre_px + 12.5 / km_per_pixel(lat, viewport.map_zoom)
    marker_y = viewport.centre_py

    async def draw_tile(_session, _zoom, x, y, _style):
        tile = Image.new("RGBA", (256, 256), "black")
        ix, iy = marker_x - x * 256, marker_y - y * 256
        ImageDraw.Draw(tile).rectangle((ix - 6, iy - 6, ix + 6, iy + 6), fill="white")
        return tile

    with patch("custom_components.rain_incoming.radar.composite._fetch_map_tile", side_effect=draw_tile):
        exact = await fetch_map_crop(None, lat, lon, radius, side, exact_extent=True)
        previous = await fetch_map_crop(None, lat, lon, radius, side)
    assert exact.size == previous.size == (side, side)
    assert exact.getpixel((480, 320)) == (255, 255, 255, 255)
    assert previous.getpixel((480, 320)) == (0, 0, 0, 255)
