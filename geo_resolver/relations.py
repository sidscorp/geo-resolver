from shapely.geometry import mapping
from shapely import from_wkb
from .errors import NoMatch
from .models import FeatureSet


def page(db, con, sql, args, source, limit, offset=0):
    from .db import _fetch

    if not 1 <= limit <= 100 or not 0 <= offset <= 100000:
        raise ValueError("Invalid page")
    if con is None:
        raise FileNotFoundError("Missing data")
    rows = _fetch(con, sql + " LIMIT ? OFFSET ?", [*args, limit + 1, offset])
    features = []
    for id, name, kind, wkb, *distance in rows[:limit]:
        props = dict(
            id=id,
            name=name,
            kind=kind,
            source=source,
            source_ids=[id],
            dataset=db.dataset,
            provenance=dict(op="source", source=source, id=id),
            missing_geometry=wkb is None,
        )
        if distance:
            props["distance_km"] = distance[0]
        features.append(
            dict(
                type="Feature",
                id=id,
                properties=props,
                geometry=mapping(from_wkb(wkb)) if wkb else None,
            )
        )
    return FeatureSet(
        features,
        len(rows) > limit,
        ["Filtered dataset; matches may be incomplete"]
        if source != "division" or db.dataset.get("preset")
        else [],
    )


class Relations:
    def list_children(self, parent_id, subtype=None, limit=50, offset=0):
        if "parent_division_id" not in self.columns:
            raise FileNotFoundError("Hierarchy unavailable")
        return page(
            self,
            self.con,
            """SELECT d.id,coalesce(d.name_en,d.name),d.subtype,min(a.geom_wkb) FROM divisions d LEFT JOIN division_areas a ON d.id=a.division_id WHERE parent_division_id=? AND (? IS NULL OR d.subtype=?) GROUP BY ALL ORDER BY d.id""",
            [parent_id, subtype, subtype],
            "division",
            limit,
            offset,
        )

    def area(self, id):
        from .db import _fetch

        row = _fetch(
            self.con,
            "SELECT geom_wkb FROM division_areas WHERE division_id=? ORDER BY geom_wkb LIMIT 1",
            [id],
            one=True,
        )
        if not row or not row[0]:
            raise NoMatch("Missing division geometry")
        return row[0]

    def bordering(self, source_id, subtype, country=None, limit=50):
        return page(
            self,
            self.con,
            """WITH src AS (SELECT ST_GeomFromWKB(?) g)
        SELECT d.id,coalesce(d.name_en,d.name),d.subtype,min(a.geom_wkb) FROM divisions d JOIN division_areas a ON d.id=a.division_id CROSS JOIN src WHERE d.id<>? AND d.subtype=? AND (? IS NULL OR d.country=?) AND ST_Touches(g,ST_GeomFromWKB(a.geom_wkb)) AND ST_Length(ST_Intersection(g,ST_GeomFromWKB(a.geom_wkb)))>0 GROUP BY ALL ORDER BY d.id""",
            [self.area(source_id), source_id, subtype, country, country],
            "division",
            limit,
        )

    def within(
        self, source_id, category, source="land_use", relation="covers", limit=50
    ):
        tables = {
            "land_use": ("land_use_features", "subtype"),
            "land": ("land_features", "class"),
            "water": ("water_features", "class"),
            "poi": ("places", "category"),
        }
        if source not in tables or relation not in ("covers", "intersects"):
            raise ValueError("Unsupported relation")
        table, column = tables[source]
        if source != "poi" and table not in self.feature_tables:
            raise FileNotFoundError("Missing feature table")
        return page(
            self,
            self.places_con if source == "poi" else self.features_con,
            f"""SELECT id,coalesce(name_en,name),{column},geom_wkb FROM {table} WHERE {column}=? AND ST_{relation}(ST_GeomFromWKB(?),ST_GeomFromWKB(geom_wkb)) ORDER BY id""",
            [category, self.area(source_id)],
            source,
            limit,
        )

    def nearest(self, lat, lon, radius_km, category=None, name=None, limit=5):
        if not (
            -90 <= lat <= 90
            and -180 <= lon <= 180
            and 0 < radius_km <= 20050
            and (category or name)
        ):
            raise ValueError("Invalid nearest query")
        return page(
            self,
            self.places_con,
            """SELECT * FROM (SELECT id,coalesce(name_en,name),category,geom_wkb,ST_Distance_Spheroid(ST_Point(?,?),ST_FlipCoordinates(ST_GeomFromWKB(geom_wkb)))/1000 AS km FROM places WHERE (? IS NULL OR category=?) AND (? IS NULL OR lower(name)=lower(?) OR lower(name_en)=lower(?))) WHERE km<=? ORDER BY km,id""",
            [lat, lon, category, category, name, name, name, radius_km],
            "poi",
            limit,
        )
