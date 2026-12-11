# TDEI-python-osw-quality-metric
Quality metric calculator for OSW record.

# Introduction:
This service calculates the specific quality metric of a given OSW dataset. There are two algorithms that it supports:
- fixed calculation (assumes a random score )
- xn calculation. Scores local intersection polygons, then averages their scores onto either supplied tiles or generated intersection tiles. Generated tiles come from [flagstones](https://pypi.org/project/flagstones/): Voronoi tiles seeded on consolidated road junctions in the UTM zone of the data, with fallback grid cells over any ground the junction tiles leave. Polygon generation and tiling share one OSM download, with separate graph trims.

## Requirements
python 3.10

## How to run the project with Python3.10
#### Create virtual env

`python3.10 -m venv .venv`

`source .venv/bin/activate`

#### Install requirements

`pip install -r requirements.txt`

#### Set up env file, create a .env file at project root level 

```shell
QUALITY_REQ_TOPIC
QUALITY_REQ_SUB
QUALITY_RES_TOPIC
PROVIDER=Azure
QUEUECONNECTION=Endpoint=sb://xxxxxxxxxxxxx
STORAGECONNECTION=DefaultEndpointsProtocol=https;xxxxxxxxxxxxx
MAX_CONCURRENT_MESSAGES=xxx # Optional if not provided defaults to 1
PARTITION_COUNT=xx # Optional number of partitions to use for dask library. defaults to 2
INTERSECTION_DISTANCE=50 # Optional polygon side distance in meters
DEBUG_INTERSECTION_POLYGONS=false # Optional intermediate per-polygon score GeoJSON
FAIRWAY_MAPPER_API_KEY=your_key_here # Required for intersection scoring
FAIRWAY_CONNECT_TIMEOUT_SECONDS=10 # Optional connection timeout per request
FAIRWAY_READ_TIMEOUT_SECONDS=180 # Optional read-inactivity timeout and server query timeout
FAIRWAY_FETCH_BUDGET_SECONDS=600 # Optional shared elapsed-time budget for a graph fetch
FAIRWAY_MAX_ATTEMPTS=3 # Optional maximum graph-fetch attempts, including the first
FAIRWAY_RETRY_BACKOFF_SECONDS=10 # Optional initial retry delay; doubles after each failure
```
Note: Replace the endpoints with the actual endpoints of the environment you want to run the service in

`MAX_CONCURRENT_MESSAGES` is the maximum number of concurrent messages that the service can handle. If not provided, defaults to 1

### Run the Server 

`uvicorn src.main:app --reload`

remove `--reload` for non-debug mode


### Run the Server

`uvicorn src.main:app --reload`

### Run Unit tests

####  Run Coverage
`python -m coverage run --source=src -m unittest discover -s tests/unit_tests`

To run a single test use

`python -m unittest tests.unit_tests.service.test_osw_confidence_metric_calculator.TestOSWConfidenceMetric.test_calculate_score`

####  Run Coverage Report
`coverage report`

####  Run Coverage HTML report
`coverage html`


# Incoming message

```json
{
    "messageType": "mettric-calculation",
    "messageId": "message-id-from-msg",
    "data": {
      "jobId": "0b41ebc5-350c-42d3-90af-3af4ad3628fb",
      "data_file": "https://tdeisamplestorage.blob.core.windows.net/osw/test/wenatchee.zip",
      "algorithm": "fixed",
      "sub_regions_file":""
    }
  }

```

# Outgoing message
```json
{
    "status":"",
    "message":"",
    "success":true/false,
    "dataset_url":"",
    "qm_dataset_url":""
}

```

## Queue result delivery

A request is complete only after its success or failure response is published.
Response serialization/publishing exceptions propagate to the queue worker so it
can abandon/redeliver the request. A successfully reported calculation failure
completes normally; it does not trigger a calculation retry. Delivery failures
are logged as `status=response_delivery_failed`, and a failed success notification
is never converted into a calculation-failure notification within that attempt.

Redelivery reruns the job. Each attempt uses a separate local directory and uploads
to `qm-<jobId>-<attemptId>-output.zip`, preventing concurrent deliveries from sharing
files or overwriting an earlier uploaded result. Consumers must use the returned
`qm_dataset_url` rather than reconstructing its filename. The response keeps the
original `messageId`; consumers should deduplicate by that ID. This is at-least-once
delivery, not an exactly-once transaction: uncertain sends can produce duplicate
responses, and retries can leave additional remote artifacts. Queue retry limits
and dead-letter handling still apply. The verified Azure worker is
`python_ms_core` 0.0.26; check the deployed worker's failure/settlement behavior.

Each attempt removes its local input files and output ZIP when the handler exits,
including download, calculation, upload, and response-delivery failures. Calculator
extraction/output directories also close explicitly on success and exceptions.
Cleanup touches only the directory created by that attempt, so overlapping
redeliveries cannot remove one another's files. A job-directory cleanup error is
logged without replacing a delivery exception or retrying an already delivered
response. Process termination can bypass cleanup; this does not sweep files left
by older runs, the shared OSM cache, or remote artifacts.

# Run the metrics locally
- Use [test.py](./test.py) to run the metrics on any dataset locally.

The intersection calculator has one scoring workflow: create local polygons,
score OSW connectivity inside each polygon, and average those scores onto tiles.
Polygon sides are perpendicular to cleaned street approaches, 50 meters from the
intersection center by default. Road-connected intersection nodes are clustered
with a maximum pairwise diameter of 20 meters. Groups merge nearest first, with
node IDs breaking distance ties; a chain of short links cannot exceed that limit.
For a custom polygon distance below 20 meters, the diameter limit uses that smaller
distance. Every emitted polygon is checked to cover all its member junctions.
Directions within 10 degrees are merged, and gaps above
135 degrees receive closing sides to prevent spikes. Road deduplication preserves
distinct geometries between the same endpoint nodes while merging reversed
copies of the same geometry, both before junction detection and within clusters.
Scoring includes all input OSW edges and requires two distinct boundary points
for same-side connectivity. Closing sides remain part of the clipping boundary
but are excluded from both the connected-pair count and the possible-pair count.
Every actual street approach remains in the possible-pair count, even when it
has no pedestrian boundary contacts. For `n` actual approaches, there are
`n * (n + 1) / 2` possible pairs, including same-approach pairs. A fully connected
T-junction with two connected contacts on each approach scores `6 / 6 = 1`;
one connected contact per approach scores `3 / 6 = 0.5`.

The OSM fetch retains roads connected to nodes inside the dataset's convex hull,
including roads whose other endpoint lies outside it. This preserves approaches
at boundary junctions while keeping the existing Flagstones road/access filter.
Only junction nodes covered by the hull may seed scoring clusters; outside
nodes still provide approach geometry. Tile generation uses the original graph
trim, removing outside nodes, and retains the original tile geometries for the
same OSM data. The initial 500-meter buffer trim and road simplification also
retain their original behavior. Only scoring polygons use the retained boundary
approaches. Tile scores and intersection counts can change as new polygons
contribute. Scoring polygons remain whole, so pedestrian data ending at the dataset
boundary can leave some approaches without contacts and lower the score.

Road data comes from [Fairway Mapper's authenticated Overpass mirror](https://www.fairwaymapper.com/api/overpass)
at `https://api.fairwaymapper.com/api/interpreter`. Set `FAIRWAY_MAPPER_API_KEY`
in the service's `.env`, or export it in the environment before calling the
library or CLI. The key is sent only in the Authorization header. The road/access
filter, query subdivision, and graph processing remain the same. Cached queries
are scoped to this provider; old public Overpass cache entries are not reused.
Transient connection failures and HTTP 429/500/502/503/504 receive up to three
attempts by default. Authentication failures, malformed responses, and partial query results
fail the calculation instead of being treated as an empty road network.
Supplied tiles still require OSM roads to generate the scoring polygons. If no
qualifying roads are available under the road/access filter, the calculator logs
a warning identifying the input dataset and whether the output tiles were supplied
or generated. This is a valid no-data result: tiles retain `tra_score=-1` and
`ext:intersection_count=0`, rather than receiving a connectivity score of zero.
There is no fallback to the public Overpass service. Tile geometries are preserved
for identical OSM input; a different mirror's data freshness can change results.

OSMnx remains pinned to `2.0.7`. Application calls to its private query, cache,
and graph-construction helpers are isolated in `src/calculators/osmnx_compat.py`.
Before upgrading OSMnx, review that adapter and the buffer/simplification/trimming
sequence, then run `python -m unittest tests.calculators.test_osmnx_compat -v` and
the full suite (`python -m unittest discover -s tests -v`). The compatibility tests
use a saved synthetic response to check queries, road direction and geometry,
tile geometries, and boundary approaches without network access. Review any
differences before updating the saved baseline; see `tests/fixtures/osmnx_compat/README.md`.

Fetch timing is configured through the `FAIRWAY_*` variables above for both
library and service use. Each graph fetch shares one monotonic time budget
(600 seconds by default) across query subdivisions, graph processing, and retries.
Requests use connection/read timeouts capped by the remaining budget. Retry delays
default to 10 and 20 seconds; a valid `Retry-After` header can increase them. If a
delay cannot fit in the remaining budget, the calculation fails without sleeping
or retrying early. Invalid timing settings also fail the calculation.

The fetch budget is cooperative: it is checked before and after blocking operations,
not enforced by killing a running request. Requests' read timeout measures inactivity,
not total response duration; DNS, streaming responses, or graph processing can overrun
the budget before the next check. It is not a whole-job deadline: scoring, storage,
and message publishing take additional time. Completed over-budget fetches are rejected.

Retry warnings report the next attempt, delay, elapsed time, and remaining budget.
Fetch summaries and total message-processing durations use the INFO log level;
enable INFO for `src.calculators.qm_xn_lib_calculator` to see fetch summaries.
Listener startup logs
the installed queue library version, `MAX_CONCURRENT_MESSAGES`, `PARTITION_COUNT`,
and the lock-renewal limit reported by the queue client (or `unreported`). The
locally verified `python_ms_core` 0.0.26 registers messages with `AutoLockRenewer`
for up to 86,400 seconds; this change does not alter lock renewal. Verify the
deployed queue version, renewal-failure logs, and total job durations before
increasing concurrency. Increasing concurrency also increases simultaneous API
requests and scoring workers; keep it within provider quotas and available memory.

For release changes, consumer migration rules, and an importable example, see
[the intersection scoring migration guide](docs/intersection-scoring-migration.md).

The final GeoJSON keeps one feature per tile in EPSG:4326. `tra_score` is the
arithmetic mean of valid assigned polygon scores, and `ext:intersection_count` is
the number of assigned polygons (including any whose scoring failed). Assignment
uses polygon representative points, with polygon overlap as a fallback for tiles
without assignments. Missing or failed scores are `-1` and are excluded from
averages; a tile with no valid score remains `-1`. Fallback grid cells take part in
neither pass, so they always have `tra_score` `-1` and `ext:intersection_count` 0.
A junction can still be scored on fallback ground: scoring uses the whole downloaded
graph and tiling the graph trimmed to the hull, so a 3-way junction near the edge
whose leg leaves the hull seeds no tile. Its polygon reaches an intersection tile
only by overlap, or no tile. Generated tiles retain
`tile_algorithm_version`, and the tiling library's own properties under `ext:` names:
`ext:kind` (`intersection` for a junction tile, `fallback` for a grid cell),
`ext:tile_id`, `ext:seed_degree`, `ext:seed_node_count`, `ext:seed_osmids`
(comma-separated OSM node ids) and `ext:area_m2` (measured in the tiling CRS).
Use `ext:kind` to tell fallback cells apart: an intersection tile can also have
no intersections assigned, so `tra_score` and `ext:intersection_count` don't say how
a tile was made.
Both final and debug outputs also include `ext:scoring_algorithm_version`, set to
`intersection-approaches-v2` for this scoring rule. Version 2 bounds cluster
diameter; version 1 already excluded closing sides but allowed unbounded chains
of nearby junctions. Splitting those chains can change polygon counts, approaches,
and tile scores. Polygon overlap handling is unchanged. The tiling version
continues to describe only tile generation.

```shell
python -m src.calculators.qm_xn_lib_calculator edges.geojson ixn_qm.geojson \
    --debug-intersection-polygons
```

The CLI prints the calculation result and exits with code `0` on success or `1`
on calculation failure. Invalid command-line arguments use argparse's exit code
`2`. Library callers still receive `QualityMetricResult`. A valid no-road result
with unavailable (`-1`) scores is a successful calculation and exits with `0`.

An optional third positional argument supplies precomputed tiles. With debug
enabled, `ixn_qm_intersection_scores.geojson` is saved alongside the final output,
with `tra_score` plus diagnostic properties `ext:intersection_id`, `ext:degree`,
`ext:side_count`, `ext:cap_side_count`, `ext:polygon_distance_m`, `ext:total_edges`,
`ext:connect_edges`, `ext:side_roles`, `ext:extends_beyond_dataset`,
`ext:cluster_diameter_m`, `ext:cluster_member_count`, and `ext:cluster_members_covered`.
Service runs include it in the output ZIP.
Cluster diameter is the maximum projected distance between member junctions
(zero for a singleton); member count is the number of OSM junction nodes.
`ext:cluster_members_covered` is true for every emitted polygon. A failed
containment check fails the calculation instead of publishing a misleading score.
`ext:extends_beyond_dataset` is true when any part of the scoring polygon lies
outside the input edges' convex hull. It flags potentially incomplete pedestrian
coverage for interpretation; it does not modify the scoring formula.
`ext:degree` counts actual approaches; `ext:side_count` counts all polygon sides,
including the `ext:cap_side_count` closing sides. `ext:side_roles` is a
comma-separated sequence of `approach` and `cap` labels in exterior-ring segment
order: label `i` describes the segment from coordinate `i` to coordinate `i + 1`.
Reordering the ring requires reordering these labels as well.
`ext:total_edges` and `ext:connect_edges` refer to actual-approach pairs, including
same-approach pairs, and exclude caps. New informational/debug properties use the
`ext:` namespace;
the existing `tra_score` and `tile_algorithm_version` names are preserved.
Debug output is disabled by default and can be controlled in the library:

```python
calculator = QMXNLibCalculator(
    edges_file_path="edges.geojson",
    output_file_path="ixn_qm.geojson",
    debug_intersection_polygons=False,
    intersection_distance=50.0,
)
result = calculator.calculate_quality_metric()
```
