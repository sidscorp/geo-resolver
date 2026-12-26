from functools import wraps
from .cache import Cache


def cached(fn):
    @wraps(fn)
    def wrapper(self, *args, **kwargs):
        key = (
            self.dataset.get("fingerprint"),
            fn.__name__,
            args,
            tuple(sorted(kwargs.items())),
        )
        hit = self.cache.get(key)
        if hit is not None:
            return hit
        value = fn(self, *args, **kwargs)
        if value:
            self.cache.put(key, value)
        return value

    return wrapper


import logging
import os
import duckdb
from shapely import wkb
from .models import Place, Feature

logger = logging.getLogger(__name__)

_VALID_FEATURE_TABLES = frozenset(
    {"land_features", "water_features", "land_use_features"}
)
_VALID_COLUMNS = frozenset({"class", "subtype", "category"})
_REGION_MATCH = "(upper(region) = $ctx OR ends_with(upper(region), '-' || $ctx))"

# ISO 3166-1 alpha-2 plus Overture's additional codes (last line). A regional
# pack must interpret a qualifier the same way as the global dataset.
_COUNTRY_CODES = frozenset("""
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI BJ
BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CR
CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK FM FO FR
GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM HN HR HT HU
ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP KR KW KY KZ
LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO MP MQ
MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NU NZ OM PA PE PF
PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI
SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF TG TH TJ TK TL TM TN TO TR
TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI VN VU WF WS YE YT ZA ZM ZW
CP XA XB XC XD XE XG XH XI XJ XK XL XM XN XO XP XQ XR XS XT XU XW XX XY XZ
""".split())


def _has_non_ascii(text: str) -> bool:
    """True if *text* contains any codepoint above ASCII."""
    return any(ch > "\x7f" for ch in text)


def _two_letter_context(context):
    return len(context) == 2 and context.isascii() and context.isalpha()


def _fetch(connection, sql, params=None, *, one=False):
    cursor = connection.cursor()
    try:
        cursor.execute(sql, params)
        return cursor.fetchone() if one else cursor.fetchall()
    finally:
        cursor.close()


from .relations import Relations


def _open_database(path):
    # Each file has its own buffer manager, even within one resolver.
    config = {}
    if limit := os.getenv("GEO_DUCKDB_MEMORY_LIMIT"):
        config["memory_limit"] = limit
    if threads := os.getenv("GEO_DUCKDB_THREADS"):
        config["threads"] = int(threads)
    connection = duckdb.connect(path, read_only=True, config=config)
    try:
        connection.execute("INSTALL spatial; LOAD spatial;")
    except Exception:
        connection.close()
        raise
    return connection


class PlaceDB(Relations):
    """Read-only interface to the Overture Maps DuckDB databases.

    Manages connections to three databases: divisions, features, and places.
    """

    def __init__(self, data_dir: str):
        """Open database connections from *data_dir*."""
        from .data.snapshot import active, metadata

        data_dir = active(data_dir)
        self.dataset = metadata(data_dir)
        self.data_dir = str(data_dir)
        self.cache = Cache(64, 300)

        db_path = os.path.join(data_dir, "divisions.duckdb")
        if not os.path.exists(db_path):
            raise FileNotFoundError(
                f"Database not found at {db_path}. "
                "Run: geo-resolve download-data && geo-resolve build-db\n"
                "Or set GEO_RESOLVER_DATA_DIR to the correct data directory."
            )
        self.con = _open_database(db_path)
        self.has_territories = ("country_territories",) in _fetch(self.con, "SHOW TABLES")

        self.columns = {row[0] for row in _fetch(self.con, "DESCRIBE divisions")}
        self.extra = ", ".join(
            "d." + c if c in self.columns else "NULL"
            for c in ("parent_division_id", "wikidata")
        )
        features_path = os.path.join(data_dir, "features.duckdb")
        self.features_con = None
        self.feature_tables = set()
        if os.path.exists(features_path):
            self.features_con = _open_database(features_path)
            self.feature_tables = {row[0] for row in _fetch(self.features_con, "SHOW TABLES")}
            logger.info("Loaded features database")

        places_path = os.path.join(data_dir, "places.duckdb")
        self.places_con = None
        if os.path.exists(places_path):
            self.places_con = _open_database(places_path)
            logger.info("Loaded places database")

        self.normalized = set()
        self.envelopes = set()
        for con in (self.con, self.features_con, self.places_con):
            if con is not None:
                for table, column in _fetch(
                    con,
                    "SELECT table_name,column_name FROM information_schema.columns WHERE column_name IN ('norm','xmin')",
                ):
                    (self.normalized if column == "norm" else self.envelopes).add(table)

    def exact(self, table):
        if table in self.normalized:
            return "(norm=lower(nfc_normalize($exact_name)) OR norm_en=lower(nfc_normalize($exact_name)))"
        return "(lower(nfc_normalize(name))=lower(nfc_normalize($exact_name)) OR lower(nfc_normalize(name_en))=lower(nfc_normalize($exact_name)))"

    def exact_probe(self, table):
        """Indexed raw-equality predicate for legacy tables, or None.

        Legacy tables carry ART indexes on the raw name/name_en columns;
        this is the same predicate main used before the normalized columns
        existed and is the cheapest exact form available on legacy data.
        Returns None for schema-2 tables, whose indexed norm/norm_en columns
        already answer the exact stage.
        """
        if table in self.normalized:
            return None
        return "(name = $exact_name OR name_en = $exact_name)"

    def case_probe(self, table):
        """Case-insensitive builtin probe for legacy tables, or None.

        lower() equality catches the case variants the computed normalized
        form would match, without nfc_normalize's per-row function calls.
        Only run after the raw probe missed.
        """
        if table in self.normalized:
            return None
        return "(lower(name) = lower($exact_name) OR lower(name_en) = lower($exact_name))"

    def _resolve_context(self, context: str) -> tuple[str | None, str | None]:
        if context.upper() in _COUNTRY_CODES:
            return context.upper(), None
        row = _fetch(
            self.con,
            """
            SELECT subtype, country, region
            FROM divisions
            WHERE (lower(name) = lower($ctx) OR lower(name_en) = lower($ctx))
            AND subtype IN ('country', 'region')
            ORDER BY CASE subtype WHEN 'region' THEN 0 ELSE 1 END
            LIMIT 1
        """,
            {"ctx": context},
            one=True,
        )

        if row is None:
            return None, None

        subtype, country, region = row
        if subtype == "country":
            return country, None
        return country, region

    @cached
    def _resolve_context_geom(self, context: str, *, water: bool = False) -> bytes | None:
        """Resolve a context string to a WKB geometry for spatial filtering.

        Looks up the context in the divisions table, retrieves the
        corresponding area geometry, and returns its WKB bytes.
        Results use the configured entity cache.
        """
        predicate = "(lower(d.name) = lower($ctx) OR lower(d.name_en) = lower($ctx))"
        if context.upper() in _COUNTRY_CODES:
            predicate = "d.subtype = 'country' AND d.country = upper($ctx)"

        # Rank IDs first. Joining WKB here can make DuckDB hash the entire
        # global boundary table before filtering by name.
        candidates = _fetch(
            self.con,
            f"""
            SELECT d.id, d.subtype
            FROM divisions d
            WHERE {predicate}
            ORDER BY CASE d.subtype
                WHEN 'locality' THEN 0 WHEN 'localadmin' THEN 1
                WHEN 'county' THEN 2 WHEN 'region' THEN 3
                WHEN 'country' THEN 4 ELSE 5 END,
                d.prominence DESC NULLS LAST, d.id
        """,
            {"ctx": context},
        )
        for division_id, subtype in candidates:
            tables = ["division_areas"]
            if water and self.has_territories and subtype == "country":
                tables.insert(0, "country_territories")
            for table in tables:
                row = _fetch(
                    self.con,
                    f"SELECT geom_wkb FROM {table} WHERE division_id = ? AND geom_wkb IS NOT NULL LIMIT 1",
                    [division_id],
                    one=True,
                )
                if row:
                    return bytes(row[0])
        return None

    def _search_divisions(
        self,
        name: str,
        place_type: str | None,
        context: str | None,
        limit: int,
        use_ilike: bool,
        name_cond: str | None = None,
    ) -> list[tuple]:
        """Run a division search query, either exact-match or ILIKE.

        *name_cond* overrides the exact-match predicate (used to try the
        indexed raw-equality fast path before the computed normalized form).
        """
        if use_ilike:
            name_cond = "(name ILIKE $name_pattern OR name_en ILIKE $name_pattern)"
        elif not name_cond:
            name_cond = self.exact("divisions")

        conditions = [name_cond]
        params: dict[str, object] = {"exact_name": name, "limit": limit}
        if use_ilike:
            params["name_pattern"] = f"%{name}%"

        if place_type:
            conditions.append("subtype = $place_type")
            params["place_type"] = place_type

        if context:
            ctx_country, ctx_region = self._resolve_context(context)
            if ctx_country:
                conditions.append("country = $ctx_country")
                params["ctx_country"] = ctx_country
            if ctx_region:
                conditions.append("region = $ctx_region")
                params["ctx_region"] = ctx_region
            if not ctx_country and not ctx_region and _two_letter_context(context):
                conditions.append(f"(country = $ctx OR {_REGION_MATCH})")
                params["ctx"] = context.upper()
            elif not ctx_country and not ctx_region:
                conditions.append("(country ILIKE $ctx OR region ILIKE $ctx)")
                params["ctx"] = f"%{context}%"

        where = " AND ".join(conditions)

        query = f"""
            SELECT id, COALESCE(name_en, name) as display_name, subtype, country, region,
                   population, prominence, {self.extra}, d.name
            FROM divisions d
            WHERE {where}
            ORDER BY
                CASE WHEN name = $exact_name OR name_en = $exact_name THEN 0
                     WHEN name ILIKE $exact_name OR name_en ILIKE $exact_name THEN 1
                     ELSE 2 END,
                CASE subtype
                    WHEN 'country' THEN 0 WHEN 'region' THEN 1
                    WHEN 'county' THEN 2 WHEN 'localadmin' THEN 3
                    WHEN 'locality' THEN 4 WHEN 'borough' THEN 5
                    WHEN 'neighborhood' THEN 6 ELSE 7 END,
                prominence DESC NULLS LAST,
                population DESC NULLS LAST,
                LENGTH(COALESCE(name_en, name)) ASC,id
            LIMIT $limit
        """
        return _fetch(self.con, query, params, one=False)

    @cached
    def search_places(
        self,
        name: str,
        place_type: str | None = None,
        context: str | None = None,
        limit: int = 5,
    ) -> list[Place]:
        """Search administrative divisions by name, with optional type and context filters."""
        # Legacy tables stage the exact lookup from cheapest to richest: the
        # indexed raw-equality probe (same predicate as before the normalized
        # columns existed), then lower() case folding for case variants, then
        # the computed per-row normalization for non-ASCII queries only (for
        # pure-ASCII queries it cannot match rows the probes missed), with
        # the ILIKE substring scan as the final fallback. Schema-2 tables
        # answer the exact stage from their indexed norm/norm_en columns in
        # one query, as before. Order, IDs and cursors unchanged throughout.
        raw_cond = self.exact_probe("divisions")
        if raw_cond is None:
            rows = self._search_divisions(name, place_type, context, limit, use_ilike=False)
        else:
            rows = self._search_divisions(
                name, place_type, context, limit, use_ilike=False, name_cond=raw_cond
            )
            if not rows:
                rows = self._search_divisions(
                    name, place_type, context, limit, use_ilike=False,
                    name_cond=self.case_probe("divisions"),
                )
            if not rows and _has_non_ascii(name):
                rows = self._search_divisions(name, place_type, context, limit, use_ilike=False)
        if not rows:
            rows = self._search_divisions(
                name, place_type, context, limit, use_ilike=True
            )
        if not rows:
            return []

        matched_ids = [r[0] for r in rows]
        geom_rows = _fetch(
            self.con,
            """
            SELECT division_id, geom_wkb
            FROM division_areas
            WHERE division_id = ANY($ids)
        """,
            {"ids": matched_ids},
            one=False,
        )
        geom_map = {}
        for div_id, geom_wkb_data in geom_rows:
            if geom_wkb_data is not None:
                try:
                    geom_map[div_id] = wkb.loads(bytes(geom_wkb_data))
                except Exception:
                    logger.warning(
                        "Failed to parse WKB for division %s", div_id, exc_info=True
                    )

        results = []
        for row in rows:
            geom = geom_map.get(row[0])
            centroid = None
            if geom is not None:
                c = geom.centroid
                centroid = (round(c.y, 4), round(c.x, 4))
            results.append(
                Place(
                    id=row[0],
                    name=row[1],
                    subtype=row[2],
                    country=row[3],
                    region=row[4],
                    geometry=geom,
                    population=row[5],
                    prominence=row[6],
                    parent_id=row[7],
                    wikidata=row[8],
                    local_name=row[9],
                    centroid=centroid,
                )
            )
        return results

    def _run_feature_query(
        self,
        table: str,
        class_column: str,
        name: str,
        class_value: str | None,
        limit: int,
        use_ilike: bool,
        context_geom_wkb: bytes | None = None,
        name_cond: str | None = None,
    ) -> list[tuple]:
        """Run a feature search query, either exact-match or ILIKE.

        *name_cond* overrides the exact-match predicate (used to try the
        indexed raw-equality fast path before the computed normalized form).
        """
        if use_ilike:
            name_cond = "(name ILIKE $name_pattern OR name_en ILIKE $name_pattern)"
        elif not name_cond:
            name_cond = self.exact(table)

        conditions = [name_cond]
        params: dict[str, object] = {"exact_name": name, "limit": limit}
        if use_ilike:
            params["name_pattern"] = f"%{name}%"

        if class_value:
            conditions.append(f"{class_column} = $class_value")
            params["class_value"] = class_value

        if context_geom_wkb:
            conditions.append(
                "ST_Intersects(ST_GeomFromWKB(geom_wkb), ST_GeomFromWKB($context_geom))"
            )
            params["context_geom"] = context_geom_wkb
            if table in self.envelopes:
                x, y, X, Y = wkb.loads(context_geom_wkb).bounds
                conditions.append(
                    "xmin<=$east AND xmax>=$west AND ymin<=$north AND ymax>=$south"
                )
                params.update(west=x, south=y, east=X, north=Y)

        where = " AND ".join(conditions)

        # Add extra columns based on table
        if table == "land_features":
            extra_cols = ", wikidata, elevation"
        elif table in ("water_features", "land_use_features"):
            extra_cols = ", wikidata"
        else:
            extra_cols = ""

        query = f"""
            SELECT id, COALESCE(name_en, name) as display_name,
                   {class_column}, geom_wkb, geom_type{extra_cols}, name
            FROM {table}
            WHERE {where}
            ORDER BY
                CASE WHEN name = $exact_name OR name_en = $exact_name THEN 0
                     WHEN name ILIKE $exact_name OR name_en ILIKE $exact_name THEN 1
                     ELSE 2 END,
                CASE WHEN wikidata IS NOT NULL THEN 0 ELSE 1 END,
                LENGTH(COALESCE(name_en, name)) ASC,id
            LIMIT $limit
        """
        return _fetch(self.features_con, query, params, one=False)

    def _search_feature_table(
        self,
        table: str,
        source: str,
        name: str,
        class_column: str = "class",
        class_value: str | None = None,
        context: str | None = None,
        limit: int = 5,
    ) -> list[Feature]:
        """Generic search across feature tables (land, water, land_use)."""
        if table not in _VALID_FEATURE_TABLES:
            raise ValueError(f"Invalid feature table: {table!r}")
        if class_column not in _VALID_COLUMNS:
            raise ValueError(f"Invalid column name: {class_column!r}")

        if table not in self.feature_tables:
            return []

        context_geom = None
        if context:
            context_geom = self._resolve_context_geom(
                context, water=self.has_territories and table == "water_features"
            )
            if _two_letter_context(context) and context_geom is None:
                return []

        # Same legacy probe staging as divisions (see search_places).
        raw_cond = self.exact_probe(table)
        if raw_cond is None:
            rows = self._run_feature_query(
                table, class_column, name, class_value, limit,
                use_ilike=False, context_geom_wkb=context_geom,
            )
        else:
            rows = self._run_feature_query(
                table, class_column, name, class_value, limit,
                use_ilike=False, context_geom_wkb=context_geom, name_cond=raw_cond,
            )
            if not rows:
                rows = self._run_feature_query(
                    table, class_column, name, class_value, limit,
                    use_ilike=False, context_geom_wkb=context_geom,
                    name_cond=self.case_probe(table),
                )
            if not rows and _has_non_ascii(name):
                rows = self._run_feature_query(
                    table, class_column, name, class_value, limit,
                    use_ilike=False, context_geom_wkb=context_geom,
                )
        if not rows:
            rows = self._run_feature_query(
                table,
                class_column,
                name,
                class_value,
                limit,
                use_ilike=True,
                context_geom_wkb=context_geom,
            )

        results = []
        for row in rows:
            geom = None
            if row[3] is not None:
                try:
                    geom = wkb.loads(bytes(row[3]))
                except Exception:
                    logger.warning(
                        "Failed to parse WKB for %s %s", source, row[0], exc_info=True
                    )

            centroid = None
            if geom is not None:
                c = geom.centroid
                centroid = (round(c.y, 4), round(c.x, 4))

            # Extract extra columns based on table
            wikidata = None
            elevation = None
            if table == "land_features":
                wikidata = row[5] if len(row) > 5 else None
                elevation = row[6] if len(row) > 6 else None
            elif table in ("water_features", "land_use_features"):
                wikidata = row[5] if len(row) > 5 else None

            results.append(
                Feature(
                    id=row[0],
                    name=row[1],
                    source=source,
                    feature_class=row[2],
                    geometry=geom,
                    geom_type=row[4],
                    wikidata=wikidata,
                    elevation=elevation,
                    local_name=row[-1],
                    centroid=centroid,
                )
            )
        return results

    @cached
    def search_land_features(
        self,
        name: str,
        feature_class: str | None = None,
        context: str | None = None,
        limit: int = 5,
    ) -> list[Feature]:
        """Search natural land features (islands, mountains, peaks, etc.)."""
        return self._search_feature_table(
            "land_features",
            "land",
            name,
            class_column="class",
            class_value=feature_class,
            context=context,
            limit=limit,
        )

    @cached
    def search_water_features(
        self,
        name: str,
        feature_class: str | None = None,
        context: str | None = None,
        limit: int = 5,
    ) -> list[Feature]:
        """Search water features (lakes, rivers, bays, etc.)."""
        return self._search_feature_table(
            "water_features",
            "water",
            name,
            class_column="class",
            class_value=feature_class,
            context=context,
            limit=limit,
        )

    @cached
    def search_land_use(
        self,
        name: str,
        subtype: str | None = None,
        context: str | None = None,
        limit: int = 5,
    ) -> list[Feature]:
        """Search land-use areas (parks, protected areas, cemeteries, etc.)."""
        return self._search_feature_table(
            "land_use_features",
            "land_use",
            name,
            class_column="subtype",
            class_value=subtype,
            context=context,
            limit=limit,
        )

    def _run_pois_query(
        self,
        name: str,
        category: str | None,
        limit: int,
        use_ilike: bool,
        context: str | None = None,
        name_cond: str | None = None,
    ) -> list[tuple]:
        """Run a POI search query, either exact-match or ILIKE.

        *name_cond* overrides the exact-match predicate (used to try the
        indexed raw-equality fast path before the computed normalized form).
        """
        if use_ilike:
            name_cond = "(name ILIKE $name_pattern OR name_en ILIKE $name_pattern)"
        elif not name_cond:
            name_cond = self.exact("places")

        conditions = [name_cond]
        params: dict[str, object] = {"exact_name": name, "limit": limit}
        if use_ilike:
            params["name_pattern"] = f"%{name}%"

        if category:
            conditions.append("category = $category")
            params["category"] = category

        if context and context.upper() in _COUNTRY_CODES:
            conditions.append("country = $ctx")
            params["ctx"] = context.upper()
        elif context and _two_letter_context(context):
            conditions.append(f"(country = $ctx OR {_REGION_MATCH} OR upper(locality) = $ctx)")
            params["ctx"] = context.upper()
        elif context:
            conditions.append(
                "(country ILIKE $ctx OR region ILIKE $ctx OR locality ILIKE $ctx)"
            )
            params["ctx"] = f"%{context}%"

        where = " AND ".join(conditions)

        query = f"""
            SELECT id, COALESCE(name_en, name) as display_name,
                   category, geom_wkb, confidence, country, region, locality, name
            FROM places
            WHERE {where}
            ORDER BY
                CASE WHEN name = $exact_name OR name_en = $exact_name THEN 0
                     WHEN name ILIKE $exact_name OR name_en ILIKE $exact_name THEN 1
                     ELSE 2 END,
                confidence DESC NULLS LAST,
                LENGTH(COALESCE(name_en, name)) ASC,id
            LIMIT $limit
        """
        return _fetch(self.places_con, query, params, one=False)

    @cached
    def search_pois(
        self,
        name: str,
        category: str | None = None,
        limit: int = 5,
        context: str | None = None,
    ) -> list[Feature]:
        """Search POIs. Always returns is_point=True."""
        if self.places_con is None:
            return []

        # Same legacy probe staging as divisions (see search_places).
        raw_cond = self.exact_probe("places")
        if raw_cond is None:
            rows = self._run_pois_query(name, category, limit, use_ilike=False, context=context)
        else:
            rows = self._run_pois_query(
                name, category, limit, use_ilike=False, context=context, name_cond=raw_cond
            )
            if not rows:
                rows = self._run_pois_query(
                    name, category, limit, use_ilike=False, context=context,
                    name_cond=self.case_probe("places"),
                )
            if not rows and _has_non_ascii(name):
                rows = self._run_pois_query(name, category, limit, use_ilike=False, context=context)
        if not rows:
            rows = self._run_pois_query(
                name, category, limit, use_ilike=True, context=context
            )
        results = []
        for row in rows:
            geom = None
            if row[3] is not None:
                try:
                    geom = wkb.loads(bytes(row[3]))
                except Exception:
                    logger.warning(
                        "Failed to parse WKB for place %s", row[0], exc_info=True
                    )

            centroid = None
            if geom is not None:
                c = geom.centroid
                centroid = (round(c.y, 4), round(c.x, 4))

            results.append(
                Feature(
                    id=row[0],
                    name=row[1],
                    source="place",
                    feature_class=row[2] or "unknown",
                    geometry=geom,
                    geom_type="Point",
                    is_point=True,
                    confidence=row[4],
                    country=row[5],
                    region=row[6],
                    locality=row[7],
                    local_name=row[8],
                    centroid=centroid,
                )
            )
        return results

    def reverse_geocode(self, lat: float, lon: float) -> "Place | None":
        """Return the smallest division containing the given point."""
        from shapely.geometry import Point as ShapelyPoint

        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("Invalid latitude or longitude")
        prefilter = ""
        coords = {}
        if "division_areas" in self.envelopes:
            prefilter = (
                "$lon BETWEEN a.xmin AND a.xmax AND $lat BETWEEN a.ymin AND a.ymax AND "
            )
            coords = dict(lon=lon, lat=lat)
        point_wkb = wkb.dumps(ShapelyPoint(lon, lat))
        row = _fetch(
            self.con,
            f"""
            SELECT d.id, COALESCE(d.name_en, d.name), d.subtype, d.country, d.region,
                   d.population, d.prominence,{self.extra}
            FROM division_areas a
            JOIN divisions d ON d.id = a.division_id
            WHERE {prefilter} ST_Covers(ST_GeomFromWKB(a.geom_wkb), ST_GeomFromWKB($pt))
            ORDER BY CASE d.subtype
                WHEN 'neighborhood' THEN 0 WHEN 'borough' THEN 1
                WHEN 'locality' THEN 2 WHEN 'localadmin' THEN 3
                WHEN 'county' THEN 4 WHEN 'region' THEN 5
                WHEN 'country' THEN 6 ELSE 7 END,d.id
            LIMIT 1
        """,
            {"pt": point_wkb, **coords},
            one=True,
        )
        if row is None:
            return None
        return Place(
            id=row[0],
            name=row[1],
            subtype=row[2],
            country=row[3],
            region=row[4],
            geometry=None,
            population=row[5],
            prominence=row[6],
            parent_id=row[7],
            wikidata=row[8],
        )

    def get_subtypes(self) -> list[str]:
        """Return all distinct division subtypes in the database."""
        rows = _fetch(
            self.con,
            "SELECT DISTINCT subtype FROM divisions ORDER BY subtype",
            one=False,
        )
        return [r[0] for r in rows]

    def close(self):
        """Close all database connections."""
        self.con.close()
        if self.features_con:
            self.features_con.close()
        if self.places_con:
            self.places_con.close()
