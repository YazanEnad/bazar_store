# Performance Experiments

## Environment
- Deployment: Docker Compose
- Client: Windows PowerShell
- Database: SQLite
- Frontend: Flask
- Cache: In-memory frontend cache
- Catalog: Two replicas
- Order service: Two replicas

## Experiment 1: Read latency

The cache was warmed before measuring the cache-enabled frontend.
Twenty sequential GET requests for the same book were measured in each configuration.

| Configuration | Average latency |
|---|---:|
| Cache enabled | 19.08 ms |
| Cache disabled | 27.09 ms |

Improvement: 29.57%.

The result indicates that caching repeated book-information requests reduces response latency.

## Experiment 2: Purchase latency

Three purchases were performed through each frontend configuration.
Each purchase used a unique purchase key.

| Configuration | Average latency |
|---|---:|
| Cache enabled | 122.85 ms |
| Cache disabled | 59.82 ms |

Purchases bypass the read cache and still require order processing, catalog updates, replication, and cache invalidation. The small sample is insufficient to establish a reliable performance difference.

## Experiment 3: Cache consistency

1. Read book 1 through the frontend to populate its cache.
2. Update its stock directly through the primary catalog.
3. Verify that both catalog replicas contain the updated stock.
4. Read book 1 through the frontend again.

Observed behavior:
- The first read after the update returned `X-Cache: MISS`.
- The following read returned `X-Cache: HIT`.
- Both catalog replicas reported stock of 11.

This confirms that the frontend cache was invalidated after a catalog update.

## Experiment 4: Purchase idempotency and replication

The same purchase request was submitted twice using:
`test-purchase-001`

Both requests returned success, but stock decreased only once.

The primary and secondary catalog replicas both reported stock of 9 after the purchase.

The primary and secondary order databases each contained the corresponding order record.

## Limitations

- Measurements were collected using sequential requests on a local Docker deployment.
- The sample sizes were small.
- Results may vary with host load, Docker scheduling, and network conditions.
- The cache is in-memory and is not shared across multiple frontend instances.
