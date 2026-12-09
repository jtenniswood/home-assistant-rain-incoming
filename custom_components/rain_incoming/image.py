from __future__ import annotations

import asyncio
import logging
from math import cos, radians, sin
from datetime import datetime, timezone
from io import BytesIO

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from homeassistant.components.image import ImageEntity

_LOGGER = logging.getLogger(__name__)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_LATITUDE, CONF_LONGITUDE
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_CARTO_API_KEY, CONF_LOCATION_NAME, DOMAIN, RADAR_GIF_FRAME_DURATION_MS, RADAR_RADII_KM
from .coordinator import RainDetectorCoordinator
from .entity_helpers import device_info_from_entry
from .radar.composite import fetch_map_crop, render_animated_composite
from .radar.map_styles import MapStyle, get_style

# Per-render timeout: set below HA image_proxy's ~60s default so a slow render
# falls back gracefully to the placeholder instead of letting image_proxy time out
# and return a broken-image icon.
_RENDER_TIMEOUT_SECONDS = 55.0

# Render locks: one per coordinator (config entry), keyed by entry_id.
# Multiple radii (64/128/256km) for the SAME location serialize behind one
# lock to prevent tile fetch storms. Different locations render in parallel -
# a global lock starved 256km entities when multiple locations were configured
# (#144).
_render_locks: dict[str, asyncio.Lock] = {}


def _get_render_lock(entry_id: str) -> asyncio.Lock:
    """Get or create the render lock for a config entry."""
    if entry_id not in _render_locks:
        _render_locks[entry_id] = asyncio.Lock()
    return _render_locks[entry_id]


def reset_render_lock(entry_id: str | None = None) -> None:
    """Reset render lock(s). Called when a config entry is unloaded.

    If entry_id is provided, removes just that entry's lock.
    If None, removes all locks (backward compat for last-entry-unload).
    """
    if entry_id is not None:
        _render_locks.pop(entry_id, None)
    else:
        _render_locks.clear()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: RainDetectorCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[ImageEntity] = [
        RadarImageEntity(coordinator, entry, radius_km)
        for radius_km in RADAR_RADII_KM
    ]
    entities.append(BasemapImageEntity(coordinator, entry))
    async_add_entities(entities)


class BasemapImageEntity(ImageEntity):
    """A north-up, 25 km radius map for an external overlay."""

    _attr_has_entity_name = True
    _attr_name = "OpenStreetMap Basemap 25 km"
    _attr_content_type = "image/png"

    def __init__(self, coordinator: RainDetectorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator.hass)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_basemap_25km"
        self._attr_image_last_updated = datetime.now(timezone.utc)
        self._cached_image: bytes | None = None
        self._lock = asyncio.Lock()

    @property
    def device_info(self) -> DeviceInfo:
        return device_info_from_entry(self._entry)

    async def async_image(self) -> bytes | None:
        async with self._lock:
            if self._cached_image is not None:
                return self._cached_image
            home = self.hass.states.get("zone.home")
            latitude = home.attributes.get(CONF_LATITUDE, self.hass.config.latitude) if home else self.hass.config.latitude
            longitude = home.attributes.get(CONF_LONGITUDE, self.hass.config.longitude) if home else self.hass.config.longitude
            style = MapStyle.OSM_STANDARD
            try:
                async with asyncio.timeout(25):
                    image = await fetch_map_crop(
                        async_get_clientsession(self.hass), latitude, longitude, 25, 640,
                        map_style=style, exact_extent=True,
                    )
                    credit = get_style(style).attribution
                    self._cached_image = await self.hass.async_add_executor_job(
                        _encode_basemap, image, credit
                    )
            except (TimeoutError, OSError, ValueError):
                _LOGGER.warning("Could not render the 25 km basemap", exc_info=True)
            return self._cached_image


def _encode_basemap(image: Image.Image, credit: str) -> bytes:
    # Match the FlightRadar24 dashboard's OpenStreetMap dark tile filter.
    pixels = np.asarray(image.convert("RGB"), dtype=np.float32) / 255.0
    pixels = np.clip((1.0 - pixels * 0.6 - 0.5) * 3 + 0.5, 0, 1)
    angle = radians(200)
    luminance = np.array([[0.213, 0.715, 0.072]], dtype=np.float32)
    rotation = luminance + cos(angle) * (np.eye(3, dtype=np.float32) - luminance) + sin(angle) * np.array([
        [-0.213, -0.715, 0.928], [0.143, 0.140, -0.283], [-0.787, 0.715, 0.072],
    ], dtype=np.float32)
    pixels = np.clip(pixels @ rotation.T, 0, 1)
    pixels = 0.3 * pixels + 0.7 * (pixels @ luminance.T)
    image = Image.fromarray(np.rint(pixels * 0.7 * 255).astype(np.uint8))
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=14)
    x1, y1, x2, y2 = font.getbbox(credit)
    x, y = image.width - (x2 - x1) - 8, image.height - (y2 - y1) - 8
    draw.rectangle((max(0, x - 4), y - 4, image.width, image.height), fill=(24, 24, 24))
    draw.text((max(4, x) - x1, y - y1), credit, font=font, fill="white")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class RadarImageEntity(CoordinatorEntity[RainDetectorCoordinator], ImageEntity):
    """Image entity showing a radar composite map."""

    _attr_has_entity_name = True
    _attr_content_type = "image/gif"

    def __init__(self, coordinator: RainDetectorCoordinator, entry: ConfigEntry, radius_km: int) -> None:
        super().__init__(coordinator)
        ImageEntity.__init__(self, coordinator.hass)
        self._entry = entry
        self._radius_km = radius_km
        self._attr_name = f"Radar {radius_km}km"
        self._attr_unique_id = f"{entry.entry_id}_radar_{radius_km}km"
        self._cached_image: bytes | None = None
        self._cached_frame_path: str | None = None
        self._render_task: asyncio.Task | None = None
        self._created_at: datetime = datetime.now(timezone.utc)

    @property
    def device_info(self) -> DeviceInfo:
        return device_info_from_entry(self._entry)

    @property
    def image_last_updated(self) -> datetime | None:
        # Must never return None - HA's image proxy won't generate a valid URL
        # without a timestamp, so async_image() would never be called and the
        # frontend would show a broken-image icon instead of the placeholder.
        return self.coordinator.last_update_success_time or self._created_at

    @property
    def available(self) -> bool:
        # Always available - we show cached data or a placeholder
        return True

    @property
    def extra_state_attributes(self) -> dict:
        attrs: dict = {}
        if (
            self._cached_image is not None
            and not self.coordinator.last_update_success
            and self.coordinator.last_update_success_time is not None
        ):
            attrs["stale_since"] = self.coordinator.last_update_success_time.isoformat()
        return attrs

    # ------------------------------------------------------------------
    # Greedy rendering - pre-render on every coordinator update
    # ------------------------------------------------------------------

    @callback
    def _handle_coordinator_update(self) -> None:
        """Called by CoordinatorEntity whenever coordinator data refreshes.

        Calls the parent to update internal HA state, then schedules a
        background render so the cache is warm before the next frontend request.
        """
        super()._handle_coordinator_update()
        self._schedule_render()

    def _schedule_render(self) -> None:
        """Start a background render task if one isn't already running."""
        if self._render_task is not None and not self._render_task.done():
            _LOGGER.debug(
                "Radar %dkm: render already in progress, skipping",
                self._radius_km,
            )
            return
        self._render_task = self.hass.async_create_task(
            self._render_to_cache(),
            name=f"rain_incoming_render_{self._radius_km}km",
        )

    async def _render_to_cache(self) -> None:
        """Render the composite GIF and store in self._cached_image.

        Skips the render if the frame hasn't changed since the last render.
        Wraps the render with a timeout so a slow network call never blocks
        indefinitely and explicitly falls back rather than letting image_proxy
        return a broken-image icon.
        """
        frame_path = self.coordinator.latest_frame_path
        if frame_path is None:
            _LOGGER.info(
                "Radar %dkm: coordinator has no frame data yet, skipping render",
                self._radius_km,
            )
            return

        if frame_path == self._cached_frame_path and self._cached_image is not None:
            return  # already cached this frame

        frame_paths = self.coordinator.frame_paths
        if not frame_paths:
            _LOGGER.warning(
                "Radar %dkm: coordinator has latest_frame_path but no frame_paths list",
                self._radius_km,
            )
            return

        data = self._entry.data
        lat = data.get(CONF_LATITUDE, self.hass.config.latitude)
        lon = data.get(CONF_LONGITUDE, self.hass.config.longitude)

        import zoneinfo
        ha_tz = zoneinfo.ZoneInfo(self.hass.config.time_zone)
        local_timestamps = [
            ts.astimezone(ha_tz) for ts in self.coordinator.frame_timestamps
        ] if self.coordinator.frame_timestamps else None

        session = async_get_clientsession(self.hass)
        conf_maps = self.coordinator.confidence_maps or None
        location_name = data.get(CONF_LOCATION_NAME) or None
        map_style = self.coordinator.map_style

        log_location = location_name or "default location"

        _LOGGER.debug(
            "Radar %dkm: background render starting, %d frames for %s (style=%s)",
            self._radius_km, len(frame_paths), log_location, map_style,
        )

        try:
            async with _get_render_lock(self._entry.entry_id):
                result = await asyncio.wait_for(
                    render_animated_composite(
                        lat=lat,
                        lon=lon,
                        radius_km=self._radius_km,
                        frame_paths=frame_paths,
                        frame_duration_ms=RADAR_GIF_FRAME_DURATION_MS,
                        frame_timestamps=local_timestamps,
                        tz_name=self.hass.config.time_zone,
                        confidence_maps=conf_maps,
                        location_name=location_name,
                        session=session,
                        run_in_executor=self.hass.async_add_executor_job,
                        map_style=map_style,
                        carto_api_key=self._entry.data.get(CONF_CARTO_API_KEY, ""),
                    ),
                    timeout=_RENDER_TIMEOUT_SECONDS,
                )
            self._cached_image = result
            self._cached_frame_path = frame_path
            _LOGGER.debug(
                "Radar %dkm: rendered %d bytes",
                self._radius_km, len(self._cached_image) if self._cached_image else 0,
            )
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "Radar %dkm: render timed out after %.0fs for %s; keeping previous cache or placeholder",
                self._radius_km, _RENDER_TIMEOUT_SECONDS, log_location,
            )
        except Exception:
            _LOGGER.exception(
                "Radar %dkm: render failed for %s",
                self._radius_km, log_location,
            )

    async def async_added_to_hass(self) -> None:
        """Register coordinator listener and kick off a render if data is ready.

        If the integration was reloaded and the coordinator already has frame
        data, render immediately so the cache is warm before the first request.
        """
        await super().async_added_to_hass()
        if self.coordinator.latest_frame_path is not None:
            self._schedule_render()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel any in-flight render task before the entity is removed."""
        if self._render_task is not None and not self._render_task.done():
            self._render_task.cancel()
        await super().async_will_remove_from_hass()

    # ------------------------------------------------------------------
    # Image serving - return from cache only (render happens in background)
    # ------------------------------------------------------------------

    def _make_placeholder(self) -> bytes:
        """Generate a placeholder GIF with 'Waiting for radar data...' text."""
        img = Image.new("RGB", (640, 640), (30, 30, 30))
        draw = ImageDraw.Draw(img)
        try:
            font = ImageFont.load_default(size=18)
        except TypeError:
            font = ImageFont.load_default()
        text = "Waiting for radar data..."
        bbox = font.getbbox(text)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        draw.text(((640 - tw) // 2, (640 - th) // 2), text, fill=(180, 180, 180), font=font)
        buf = BytesIO()
        img.save(buf, format="GIF")
        return buf.getvalue()

    async def async_image(self) -> bytes | None:
        """Return the pre-rendered GIF bytes from cache.

        The cache is populated by _render_to_cache() which runs as a background
        task after every coordinator update (greedy rendering). Always return
        immediately - never await the render task here. HA's image_proxy handler
        has a ~60s timeout, and awaiting a render (which itself can take up to
        55s and shares a lock with two other radius entities) easily exceeds it,
        returning HTTP 500. On cold start the placeholder is returned; the next
        request after the render completes returns the real image.
        """
        if self._cached_image is not None:
            return self._cached_image
        _LOGGER.debug(
            "Radar %dkm: serving placeholder - no cached image available "
            "(coordinator.latest_frame_path=%s, render_task=%s)",
            self._radius_km,
            self.coordinator.latest_frame_path,
            "running" if self._render_task and not self._render_task.done()
            else "done" if self._render_task else "none",
        )
        return self._make_placeholder()
