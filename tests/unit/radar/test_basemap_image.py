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
    assert fetch.await_args.kwargs["map_style"] == "osm_standard"
    with Image.open(BytesIO(first)) as decoded:
        assert decoded.format == "PNG"
        assert decoded.size == (640, 640)
        assert decoded.getpixel((0, 0)) == (36, 36, 36)
        assert decoded.getpixel((20, 20)) == (178, 178, 178)
        assert decoded.getpixel((638, 638)) == (24, 24, 24)
