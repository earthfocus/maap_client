"""Search areas: a bounding box or a circle around a point, sent to the MAAP STAC API.

MAAP filters server-side (STAC ``bbox`` and ``intersects``). Items that MAAP
indexes without a footprint never match an area.
"""

import math
from itertools import pairwise
from dataclasses import dataclass
from typing import Optional

from maap_client.exceptions import InvalidRequestError

# 64 vertices make a GET URL too long for MAAP (HTTP 502); 32 leave a wide margin.
CIRCLE_VERTICES = 32
EARTH_RADIUS_KM = 6371.0088
KM_PER_DEGREE = 111.195


def _check_lon_lat(lon: float, lat: float, option: str) -> None:
    if not -180 <= lon <= 180:
        raise InvalidRequestError(f"{option}: longitude {lon:g} must be between -180 and 180")
    if not -90 <= lat <= 90:
        raise InvalidRequestError(f"{option}: latitude {lat:g} must be between -90 and 90")


def _destination(lon: float, lat: float, bearing_deg: float, dist_km: float) -> list[float]:
    """Point reached from (lon, lat) along a great circle (spherical Earth)."""
    la1, lo1 = math.radians(lat), math.radians(lon)
    br, d = math.radians(bearing_deg), dist_km / EARTH_RADIUS_KM
    la2 = math.asin(math.sin(la1) * math.cos(d) + math.cos(la1) * math.sin(d) * math.cos(br))
    lo2 = lo1 + math.atan2(
        math.sin(br) * math.sin(d) * math.cos(la1), math.cos(d) - math.sin(la1) * math.sin(la2)
    )
    return [(math.degrees(lo2) + 540) % 360 - 180, math.degrees(la2)]


@dataclass(frozen=True)
class SpatialFilter:
    """A search area: exactly one of a bbox (W, S, E, N) or a GeoJSON Polygon.

    Build it with from_bbox() or from_point(), which validate their values.
    center and radius_km only describe a circle in log lines.
    """

    bbox: Optional[tuple[float, float, float, float]] = None
    geometry: Optional[dict] = None
    center: Optional[tuple[float, float]] = None
    radius_km: Optional[float] = None

    def __post_init__(self) -> None:
        if (self.bbox is None) == (self.geometry is None):
            raise InvalidRequestError("A search area needs exactly one of a bbox or a geometry")

    @classmethod
    def from_bbox(cls, w: float, s: float, e: float, n: float) -> "SpatialFilter":
        """A lon/lat box in degrees; W > E crosses the antimeridian."""
        _check_lon_lat(w, s, "--bbox")
        _check_lon_lat(e, n, "--bbox")
        if s >= n:
            raise InvalidRequestError(f"--bbox: south {s:g} must be below north {n:g}")
        if w == e:
            raise InvalidRequestError(f"--bbox: west and east are both {w:g}")
        return cls(bbox=(float(w), float(s), float(e), float(n)))

    @classmethod
    def from_point(cls, lon: float, lat: float, radius_km: float) -> "SpatialFilter":
        """
        A geodesic circle of radius_km around (lon, lat), as a polygon of
        CIRCLE_VERTICES drawn around the circle (circumscribed), so a track
        within radius_km is never missed.

        Raises:
            InvalidRequestError: invalid values, or a circle that reaches a pole
                or crosses the antimeridian (not verified against MAAP)
        """
        _check_lon_lat(lon, lat, "--point")
        if not (math.isfinite(radius_km) and radius_km > 0):
            raise InvalidRequestError(
                f"--radius: {radius_km:g} km must be a finite number greater than 0"
            )
        vertex_km = radius_km / math.cos(math.pi / CIRCLE_VERTICES)
        if abs(lat) + vertex_km / KM_PER_DEGREE >= 90:
            raise InvalidRequestError(
                "--point/--radius: the circle reaches a pole; use --bbox instead"
            )
        ring = [
            _destination(lon, lat, 360 - 360 * k / CIRCLE_VERTICES, vertex_km)
            for k in range(CIRCLE_VERTICES)
        ]
        ring.append(ring[0])
        if any(abs(b[0] - a[0]) > 180 for a, b in pairwise(ring)):
            raise InvalidRequestError(
                "--point/--radius: the circle crosses the antimeridian; use --bbox instead"
            )
        return cls(
            geometry={"type": "Polygon", "coordinates": [ring]},
            center=(float(lon), float(lat)),
            radius_km=float(radius_km),
        )

    def stac_kwargs(self) -> dict:
        """Keyword arguments for pystac_client's Client.search."""
        if self.bbox is not None:
            return {"bbox": list(self.bbox)}
        return {"intersects": self.geometry}

    def describe(self) -> str:
        """Short text for log lines."""
        if self.bbox is not None:
            return "bbox " + ",".join(f"{v:g}" for v in self.bbox)
        if self.center is not None and self.radius_km is not None:
            return f"{self.radius_km:g} km around {self.center[0]:g},{self.center[1]:g}"
        return "polygon"
