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

### Invalidation cost and first cache miss

We changed the price of book 1 on the same Docker Compose setup. We ran three
warm-up updates, then measured 20 updates. Before each update, we checked that
the book was cached. After each update, we timed the first `/info/1` request.
It returned `MISS` with the new price. The next read returned `HIT`, and the
second catalog replica reported the same price.

| Measurement | Average (ms) | Min (ms) | Max (ms) |
|---|---:|---:|---:|
| Both `begin` calls combined | 8.21 | 6.87 | 10.12 |
| `end` call | 3.74 | 3.13 | 4.95 |
| Total cache invalidation | 11.95 | 10.23 | 13.80 |
| First `MISS` after the update | 9.84 | 8.87 | 11.29 |

The total invalidation time is the sum of the two `begin` calls and the `end`
call from the catalog to the frontend for each update. It covers the cache
notifications. The `MISS` time covers the first HTTP read through the frontend
after the update finished.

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
