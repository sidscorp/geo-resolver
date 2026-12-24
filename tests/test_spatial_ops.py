import pytest
from shapely.geometry import box, MultiPolygon

from geo_resolver.spatial_ops import (
    union,
    intersection,
    difference,
    buffer_km,
    directional_subset,
)


def test_union(sample_polygon, sample_polygon_b):
    result = union([sample_polygon, sample_polygon_b])
    assert result.area > sample_polygon.area
    assert result.area < sample_polygon.area + sample_polygon_b.area


def test_union_disjoint():
    a = box(0, 0, 1, 1)
    b = box(5, 5, 6, 6)
    result = union([a, b])
    assert isinstance(result, MultiPolygon)
    assert result.area == pytest.approx(2.0)


def test_intersection(sample_polygon, sample_polygon_b):
    result = intersection(sample_polygon, sample_polygon_b)
    assert not result.is_empty
    assert result.area == pytest.approx(0.25)


def test_intersection_disjoint():
    a = box(0, 0, 1, 1)
    b = box(5, 5, 6, 6)
    result = intersection(a, b)
    assert result.is_empty


def test_difference(sample_polygon, sample_polygon_b):
    result = difference(sample_polygon, sample_polygon_b)
    assert not result.is_empty
    assert result.area == pytest.approx(0.75)


def test_buffer_km(sample_polygon):
    result = buffer_km(sample_polygon, 10)
    assert result.contains(sample_polygon)
    assert result.area > sample_polygon.area


def test_directional_subset_north(sample_polygon):
    result = directional_subset(sample_polygon, "north")
    assert not result.is_empty
    minx, miny, maxx, maxy = result.bounds
    assert miny >= 0.49


@pytest.mark.parametrize(
    "direction",
    ["north", "south", "east", "west", "northeast", "northwest", "southeast", "southwest"],
)
def test_directional_subset_all_directions(sample_polygon, direction):
    result = directional_subset(sample_polygon, direction)
    assert not result.is_empty


def test_directional_subset_invalid(sample_polygon):
    with pytest.raises(ValueError, match="Unknown direction"):
        directional_subset(sample_polygon, "up")


def test_primary():
    geom=MultiPolygon([box(0,0,2,2),box(10,10,11,11)])
    assert directional_subset(geom,'northeast','primary').area==2
    assert directional_subset(geom,'northeast').area==1
    tie=MultiPolygon([box(8,8,9,9),box(0,0,1,1)])
    assert directional_subset(tie,'north','primary').area==1.5


@pytest.mark.parametrize('lon,lat',[(180,0),(-180,0),(0,87),(90,45)])
def test_distance(lon,lat):
    from pyproj import Geod
    from shapely.geometry import Point
    geom=buffer_km(Point(lon,lat),20)
    assert geom.is_valid
    for poly in getattr(geom,'geoms',[geom]):
        assert poly.bounds[2]-poly.bounds[0]<180
        for x,y in poly.exterior.coords:
            assert -180<=x<=180
            assert Geod(ellps='WGS84').inv(lon,lat,x,y)[2]==pytest.approx(20000,rel=.001)
    assert buffer_km(box(-8,10,7,11),10).contains(box(-8,10,7,11))
