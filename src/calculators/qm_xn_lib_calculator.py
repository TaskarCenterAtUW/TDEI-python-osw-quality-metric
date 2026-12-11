from src.calculators.qm_calculator import QMCalculator, QualityMetricResult
from src.calculators.fairway_mapper import download_seed_network
from src.calculators import osmnx_compat
from src.calculators.fetch_timing import FetchBudget, FetchBudgetExceeded
from src.calculators.cpus import available_cpus
from email.utils import parsedate_to_datetime
from src.calculators.intersection_polygons import (
    DEFAULT_INTERSECTION_DISTANCE, DIAGNOSTIC_PROPERTY_NAMES,
    create_intersection_polygons, average_scores_to_tiles,
)
import argparse
import geopandas as gpd
import warnings
import networkx as nx
import logging
from pathlib import Path
from flagstones import FallbackGrid
from flagstones.clip import repair_reprojected
from flagstones.crs import utm_crs_for
from flagstones.geo import tiles_to_geodataframe
from flagstones.osm import InsufficientResponseError, SEED_CUSTOM_FILTER, tiles_for_polygon
from flagstones.pipeline import TILE_ALGORITHM_VERSION
import dask_geopandas 
from shapely import Point, LineString, MultiLineString, Polygon, MultiPolygon, GeometryCollection
from shapely.geometry.base import BaseGeometry
import itertools
import numpy as np
import pandas as pd
import os
import osmnx as ox
import time
from requests.exceptions import ConnectionError, HTTPError, Timeout

logger = logging.getLogger(__name__)
SCORING_ALGORITHM_VERSION = "intersection-approaches-v2"


def fetch_seed_graph(polygon, *, budget=None):
    """Fetch one OSM snapshot, preserving boundary approaches for polygons.

    Follow OSMnx 2.0.7's graph_from_polygon pipeline with Flagstones' filter,
    simplify=True and retain_all=True. Keep its original 500 m buffer trimming
    BEFORE simplification; only the final hull trim retains outside neighbors.
    A strict final trim can then recover the original tile seed graph exactly.
    Both graphs share one Fairway Mapper download. Private helpers are isolated
    in osmnx_compat; recheck this pipeline against graph_from_polygon on upgrades.
    """
    budget = budget if budget is not None else FetchBudget()
    budget.remaining()
    try:
        if not polygon.is_valid:
            raise ValueError("The geometry of `polygon` is invalid.")
        if not isinstance(polygon, (Polygon, MultiPolygon)):
            raise TypeError("The geometry of `polygon` must be a Polygon or MultiPolygon.")
        projected, crs = ox.projection.project_geometry(polygon)
        buffered, _ = ox.projection.project_geometry(
            projected.buffer(500), crs=crs, to_latlong=True,
        )
        responses = download_seed_network(buffered, SEED_CUSTOM_FILTER, budget=budget)
        graph = osmnx_compat.graph_from_responses(responses)
        graph = ox.truncate.truncate_graph_polygon(graph, buffered, truncate_by_edge=False)
        graph = ox.simplification.simplify_graph(graph)
        boundary_graph = ox.truncate.truncate_graph_polygon(graph, polygon, truncate_by_edge=True)
        counts = ox.stats.count_streets_per_node(graph, nodes=boundary_graph.nodes)
        nx.set_node_attributes(boundary_graph, counts, 'street_count')
        budget.remaining()
        return boundary_graph
    except InsufficientResponseError:
        raise
    except ValueError as err:
        # Preserve Flagstones' empty-network handling without hiding other errors.
        if "Found no graph nodes within the requested polygon" in str(err):
            raise InsufficientResponseError(str(err)) from err
        raise


def seed_graph_for_tiles(graph, polygon):
    """Recover the original strict hull trim without mutating the scoring graph."""
    if graph is None or graph.number_of_nodes() == 0:
        return graph
    return ox.truncate.truncate_graph_polygon(graph, polygon, truncate_by_edge=False)


def retry_after_seconds(response):
    """Read Retry-After seconds or HTTP-date, ignoring malformed values."""
    if response is None:
        return 0.0
    value = response.headers.get('Retry-After')
    if value is None:
        return 0.0
    try:
        delay = float(value)
    except (ValueError, TypeError):
        try:
            delay = parsedate_to_datetime(value).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError):
            return 0.0
    return max(0.0, delay) if np.isfinite(delay) else 0.0


def fetch_seed_graph_with_retry(polygon):
    """Retry within one time budget shared by all requests and graph attempts."""
    budget = FetchBudget()
    attempts = 0
    outcome = 'failed'
    try:
        for attempt in range(budget.policy.max_attempts):
            budget.remaining()
            attempts += 1
            try:
                graph = fetch_seed_graph(polygon, budget=budget)
                budget.remaining()
                outcome = 'success'
                return graph
            except InsufficientResponseError:
                budget.remaining()
                outcome = 'no_roads'
                raise
            except (ConnectionError, Timeout, HTTPError) as exc:
                response = exc.response if isinstance(exc, HTTPError) else None
                status = response.status_code if response is not None else None
                transient = isinstance(exc, (ConnectionError, Timeout)) or status in {
                    429, 500, 502, 503, 504,
                }
                if not transient or attempts == budget.policy.max_attempts:
                    raise
                remaining = budget.remaining()
                delay = max(budget.policy.retry_backoff * 2 ** attempt, retry_after_seconds(response))
                if delay >= remaining:
                    raise FetchBudgetExceeded(
                        'Fairway Mapper retry delay exceeds the remaining fetch time budget'
                    ) from exc
                logger.warning(
                    'Temporary Fairway Mapper failure (%s, HTTP %s); retrying in %.1fs '
                    '(attempt %d/%d, elapsed %.1fs, remaining %.1fs)',
                    type(exc).__name__, status, delay, attempts + 1,
                    budget.policy.max_attempts, budget.elapsed(), remaining,
                )
                time.sleep(delay)
    finally:
        logger.info('Fairway Mapper fetch finished: status=%s attempts=%d elapsed=%.3fs budget=%.1fs',
                    outcome, attempts, budget.elapsed(), budget.policy.budget_seconds)


# The tiling library's per-tile properties (flagstones.geo.tiles_to_geodataframe), kept on
# generated tiles under ext: names. ext:kind tells intersection tiles ("intersection") from the
# fallback grid cells that cover the ground they leave ("fallback"), and ext:tile_id names a tile
# the same way the library does. Supplied tiles have none of them.
TILE_PROPERTY_NAMES = {
    column: f"ext:{column}"
    for column in ["tile_id", "kind", "seed_degree", "seed_node_count", "seed_osmids", "area_m2"]
}


class QMXNLibCalculator(QMCalculator):
    def __init__(
        self, edges_file_path: str, output_file_path: str, polygon_file_path: str = None,
        partition_count: int | None = None, *,
        intersection_distance: float = DEFAULT_INTERSECTION_DISTANCE,
        debug_intersection_polygons: bool = False,
    ):
        """
        Initializes the QMXNLibCalculator class.

        Args:
            edges_file_path (str): Path to the file containing the OSW edge data.
            output_file_path (str): Path to where the output quality metric file will be saved.
            polygon_file_path (str, optional): Existing output tiles. Otherwise,
                tiles are generated over the convex hull of the OSW edges.
            partition_count (int, optional): How many pieces intersection scoring
                is split into. Defaults to available_cpus(): one per CPU.
            intersection_distance (float): Polygon side distance in meters.
            debug_intersection_polygons (bool): Save intermediate polygon scores
                beside the final output. Disabled by default for production.
        """
        self.edges_file_path = edges_file_path
        self.output_file_path = output_file_path
        self.polygon_file_path = polygon_file_path
        warnings.filterwarnings("ignore")
        self.default_projection = None
        self.output_projection = 'epsg:4326'
        self.precision = 1e-5
        self.partition_count = partition_count if partition_count is not None else available_cpus()
        self.intersection_distance = intersection_distance
        self.debug_intersection_polygons = debug_intersection_polygons

    def add_edges_from_linestring(self, graph, linestring, edge_attrs):
        points = list(linestring.coords)
        for start, end in zip(points[:-1], points[1:]):
            graph.add_edge(start, end, **edge_attrs)
    
    def graph_from_gdf(self, gdf):
        G = nx.Graph()
        for index, row in gdf.iterrows():
            geom = row.geometry
            if isinstance(geom, LineString):
                self.add_edges_from_linestring(G, geom, row.to_dict())
            elif isinstance(geom, MultiLineString):
                for linestring in geom.geoms:
                    self.add_edges_from_linestring(G, linestring, row.to_dict())
        return G
    
    def group_G_pts(self, G, poly, side_roles=None):
        P = poly
        node_pts = [Point(x) for x in G.nodes()]
        boundary = list(P.exterior.coords)
        segments = [LineString([boundary[i], boundary[i + 1]]) for i in range(len(boundary) - 1)]
        if side_roles is None:
            # Direct callers with a bare polygon retain all-side scoring.
            roles = ["approach"] * len(segments)
        else:
            if not isinstance(side_roles, str):
                raise ValueError("Polygon side roles must be a comma-separated string")
            roles = side_roles.split(",")
            if (len(roles) != len(segments) or "approach" not in roles
                    or any(role not in {"approach", "cap"} for role in roles)):
                raise ValueError("Polygon side roles do not match its exterior segments")
        segment_point_map = {index: [] for index, role in enumerate(roles) if role == "approach"}
        for point in node_pts:
            # A corner shared with a cap belongs to the actual approach.
            for idx in segment_point_map:
                if segments[idx].distance(point) < self.precision:
                    segment_point_map[idx].append((point.x, point.y))
                    break
        return segment_point_map
    
    def edges_are_connected(self, G, e1_pts, e2_pts):
        for pt1 in e1_pts:
            for pt2 in e2_pts:
                if pt1 != pt2 and nx.has_path(G, pt1, pt2):
                    return True
        return False

    def algorithm_name(self):
        return "QMXNLibCalculator"

    def tile_tra_score(self, G, polygon, side_roles=None):
        # assign each point to a polygon line
        pts_line_map = self.group_G_pts(G, polygon, side_roles)
        # find all pair of edges
        edge_pairs = list(itertools.combinations_with_replacement(pts_line_map.keys(), 2))

        n_total = len(edge_pairs)
        n_connected = 0
        connected_pairs = list()
        for pair in edge_pairs:
            is_connected = self.edges_are_connected(G, pts_line_map[pair[0]], pts_line_map[pair[1]])
            if is_connected:
                n_connected += 1
                connected_pairs.append(pair)
        return n_total, n_connected, connected_pairs

    def get_stats(self, polygon, G, gdf, side_roles=None):
        stats = {}
        try:
            n_total, n_connected, connected_pairs = self.tile_tra_score(G, polygon, side_roles)
            stats['tra_score'] = n_connected / n_total
            stats['total_edges'] = n_total
            stats['connect_edges'] = n_connected
        except Exception as e:
            print(f"Unexpected {e}, {type(e)} with polygon {polygon} when getting number of connected edge pairs")
            #traceback.print_exc()
            stats["tra_score"] = -1
            stats["total_edges"] = -1
            stats["connect_edges"] = -1
        return stats
    
    def get_measures_from_polygon(self, polygon, gdf, side_roles=None):
        """Score connectivity within an intersection polygon.

        The scoring pipeline supplies single Polygons. For compatibility with
        direct callers, a MultiPolygon scores only its largest component.
        Any supplied side_roles must describe that component's exterior ring.
        """
        if isinstance(polygon, MultiPolygon):
            polygon = max(polygon.geoms, key=lambda part: part.area)
        # Clip only the edges the spatial index finds touching the polygon. gpd.clip on
        # the whole frame computes the frame's total bounds on every call, which made
        # each polygon cost O(all edges): 66 ms on NYC's 2.8M edges, against 4.5 ms this
        # way, with identical scores.
        candidates = gdf.iloc[gdf.sindex.query(polygon, predicate="intersects")]
        cropped_gdf = gpd.clip(candidates, polygon)

        G = self.graph_from_gdf(cropped_gdf)
        stats = self.get_stats(polygon, G, cropped_gdf, side_roles)
        return stats
    
    def qm_func(self, feature, gdf):
        poly = feature.geometry
        if (poly.geom_type == 'Polygon' or poly.geom_type == 'MultiPolygon'):
            measures = self.get_measures_from_polygon(poly, gdf, feature.get('side_roles'))
            # The row of a geometry-only frame has the geometry dtype, which
            # cannot hold a score, and pandas 2 no longer upcasts on enlargement.
            feature = feature.astype(object)
            feature.loc['tra_score'] = measures['tra_score']
            feature.loc['total_edges'] = measures.get('total_edges', -1)
            feature.loc['connect_edges'] = measures.get('connect_edges', -1)
            return feature
        else:
            return feature
    
    def work_crs(self, bounding_polygon: BaseGeometry) -> str:
        """The UTM zone of the data's centroid, where tiling and scoring run."""
        centre = bounding_polygon.centroid
        return utm_crs_for(centre.x, centre.y)

    def create_tiles(
        self, bounding_polygon: BaseGeometry, graph: nx.MultiDiGraph | None, crs: str
    ) -> gpd.GeoDataFrame:
        """Tiles covering `bounding_polygon`, in `crs`, with the library's
        properties under the names in TILE_PROPERTY_NAMES.

        `bounding_polygon` is in EPSG:4326. The rows are the intersection
        tiles over `graph`, then fallback grid cells over the ground they
        leave (`ext:kind` "intersection" or "fallback"). `graph` is None when
        the hull holds no road, and fallback cells then cover all of it.
        `ext:seed_osmids` joins the seed nodes' OSM ids with commas, as the
        library's own GeoJSON export does: GeoJSON output has no portable
        list type.
        """
        tile_set = tiles_for_polygon(bounding_polygon, graph, crs=crs, fallback=FallbackGrid())
        tiles = tiles_to_geodataframe(tile_set, to_crs=crs)
        tiles["seed_osmids"] = tiles["seed_osmids"].map(lambda ids: ",".join(str(i) for i in ids))
        return tiles[[*TILE_PROPERTY_NAMES, "geometry"]].rename(columns=TILE_PROPERTY_NAMES)

    def score_intersections(self, intersection_gdf, edges_gdf):
        meta = intersection_gdf.iloc[:0].copy()
        for column in ["tra_score", "total_edges", "connect_edges"]:
            meta[column] = pd.Series(dtype="object")
        if intersection_gdf.empty:
            return meta
        if 'side_roles' not in intersection_gdf or intersection_gdf.side_roles.isna().any():
            raise ValueError("Intersection scoring requires explicit polygon side roles")
        partitions = max(1, min(self.partition_count, len(intersection_gdf)))
        # One process per CPU the container was given (available_cpus), but no more
        # processes than there are partitions to run.
        workers = min(partitions, available_cpus())
        # Scoring reads only the edges' geometry. Every partition is sent its own pickled
        # copy of this frame and graph_from_gdf copies each clipped row's attributes onto
        # the graph, so dropping the other columns saves memory and time per worker.
        edges_gdf = edges_gdf[[edges_gdf.geometry.name]]
        df_dask = dask_geopandas.from_geopandas(intersection_gdf, npartitions=partitions)
        # chunksize=1 sends each partition to its own process. dask's multiprocessing
        # scheduler otherwise hands ready tasks to one worker in batches of up to 6
        # (its "chunksize" default), so with 6 or fewer partitions every partition ran
        # in a single process, one after another, however many workers there were.
        return df_dask.apply(self.qm_func, axis=1, meta=meta, gdf=edges_gdf).compute(
            scheduler='multiprocessing', num_workers=workers, chunksize=1,
        )

    def debug_output_path(self):
        output = Path(self.output_file_path)
        return output.with_name(f"{output.stem}_intersection_scores.geojson")

    def calculate_quality_metric(self):
        try:
            gdf = gpd.read_file(self.edges_file_path)
            edges_lonlat = gdf if gdf.crs is None else gdf.to_crs(self.output_projection)
            # The hull of the edges as given: union_all would node them first.
            bounding_polygon = GeometryCollection(list(edges_lonlat.geometry.dropna())).convex_hull
            self.default_projection = self.work_crs(bounding_polygon)

            try:
                graph = fetch_seed_graph_with_retry(bounding_polygon)
            except InsufficientResponseError:
                graph = None

            if graph is None or graph.number_of_edges() == 0:
                logger.warning(
                    "No qualifying OSM roads are available for %s under the current road/access filter. "
                    "Cannot generate intersection scoring polygons; all %s tiles will have "
                    "tra_score=-1 (unavailable).",
                    self.edges_file_path,
                    "supplied" if self.polygon_file_path else "generated fallback",
                )

            if self.polygon_file_path:
                # Supplied tile properties are not carried forward.
                tile_gdf = gpd.read_file(self.polygon_file_path)[['geometry']]
            else:
                tile_graph = seed_graph_for_tiles(graph, bounding_polygon)
                tile_gdf = self.create_tiles(bounding_polygon, tile_graph, self.default_projection)

            if gdf.crs is None:
                gdf = gdf.set_crs(self.output_projection)
            gdf = gdf.to_crs(self.default_projection)
            tile_gdf = tile_gdf.to_crs(self.default_projection)
            dataset_footprint = repair_reprojected(gpd.GeoSeries(
                [bounding_polygon], crs=self.output_projection,
            ).to_crs(self.default_projection).iloc[0])
            # Scoring keeps outside approaches; tiles use the original strict trim
            # of the same downloaded OSM state.
            intersection_gdf = create_intersection_polygons(
                graph, self.default_projection, self.intersection_distance,
                dataset_footprint=dataset_footprint,
            )
            intersection_scores = self.score_intersections(intersection_gdf, gdf)
            output = average_scores_to_tiles(intersection_scores, tile_gdf)
            if self.debug_intersection_polygons:
                debug_output = intersection_scores.rename(columns=DIAGNOSTIC_PROPERTY_NAMES)
                debug_output['ext:scoring_algorithm_version'] = SCORING_ALGORITHM_VERSION
                debug_output.to_crs(self.output_projection).to_file(
                    self.debug_output_path(), driver='GeoJSON',
                )
            logger.info(
                "Scored %d intersection polygons; %d/%d tiles have assigned intersections",
                len(intersection_scores), int((output['intersection_count'] > 0).sum()), len(output),
            )
            if not self.polygon_file_path:
                output["tile_algorithm_version"] = TILE_ALGORITHM_VERSION
            output = output.rename(columns=DIAGNOSTIC_PROPERTY_NAMES)
            output['ext:scoring_algorithm_version'] = SCORING_ALGORITHM_VERSION
            output = output.to_crs(self.output_projection) # The output should be in WGS84 (epsg:4326)
            if not self.polygon_file_path:
                # A fallback cell can keep a near-pinched vertex that turns
                # self-intersecting once reprojected to WGS84:
                output = output.set_geometry([repair_reprojected(g) for g in output.geometry], crs=output.crs)
            output.to_file(self.output_file_path, driver='GeoJSON')
            return QualityMetricResult(success=True, message='QMXNLibCalculator', output_file=self.output_file_path)

        except Exception as e:
            print(f"Error {e} occurred when calculating quality metric for data {self.edges_file_path}")
            return QualityMetricResult(success=False, message=f'Error: {e}', output_file="")


def main(argv=None):
    """Run the CLI and return a process exit code reflecting calculation success."""
    parser = argparse.ArgumentParser(description='Average intersection polygon quality scores onto tiles.')
    parser.add_argument('edges_file')
    parser.add_argument('output_file')
    parser.add_argument('tile_file', nargs='?', help='Optional precomputed intersection tiles.')
    parser.add_argument('--intersection-distance', type=float, default=DEFAULT_INTERSECTION_DISTANCE)
    parser.add_argument('--debug-intersection-polygons', action='store_true')
    args = parser.parse_args(argv)
    calculator = QMXNLibCalculator(
        args.edges_file, args.output_file, args.tile_file,
        intersection_distance=args.intersection_distance,
        debug_intersection_polygons=args.debug_intersection_polygons,
    )
    result = calculator.calculate_quality_metric()
    print(result)
    return 0 if result.success else 1


if __name__ == '__main__':
    raise SystemExit(main())
