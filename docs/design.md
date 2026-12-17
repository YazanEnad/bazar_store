# Bazar.com — Distributed Online Bookstore

## 1. Introduction

Bazar.com is a distributed online bookstore developed as a course project. It allows clients to search for books by topic, retrieve book information, and purchase books.

The system uses a microservice architecture. Its services communicate through REST APIs and exchange JSON data. SQLite provides persistent storage.

The project was implemented in two stages. The first stage introduced the three core services. The second stage added service replicas, load balancing, caching, cache invalidation, and purchase reliability.

## 2. System Architecture

The system consists of three logical services:

### 2.1 Frontend Service

The frontend is the entry point for client requests. It exposes the bookstore API and forwards requests to the appropriate backend service.

Its main operations are:

- `GET /search/<topic>` — searches for books by topic.
- `GET /info/<item_id>` — retrieves a book's price, quantity, and title.
- `POST /order` — submits a purchase request.

The frontend also performs round-robin load balancing across catalog and order replicas. It maintains an in-memory cache for book-information reads.

### 2.2 Catalog Service

The catalog service stores book information, including identifiers, titles, topics, prices, and available quantities.

Its main operations include:

- Searching for books by topic.
- Retrieving individual book information.
- Updating prices and stock.
- Decreasing stock when a purchase is completed.

SQLite provides persistent catalog storage.

### 2.3 Order Service

The order service processes purchase requests. It communicates with the catalog service to verify availability and reserve the requested quantity.

Order records are persisted in SQLite. The service also uses purchase keys to make repeated requests idempotent, preventing the same purchase from decrementing stock more than once.

## 3. Replication and Load Balancing

The second stage introduces two catalog replicas and two order replicas. The frontend remains a single service.

The frontend distributes incoming catalog reads and order requests using round-robin selection.

Catalog writes are synchronized between the primary and secondary catalog instances. Order records are similarly replicated between the two order instances.

Replication requests use authentication tokens to prevent unauthorized internal updates.

Each replica maintains its own SQLite database and persistent Docker volume.

The Docker Compose deployment contains:

- One frontend container.
- Two catalog containers.
- Two order containers.

This arrangement provides replicated backend services while keeping the client-facing API unchanged.

## 4. Caching and Consistency

The frontend maintains an in-memory cache of recently requested book information.

Only read operations use the cache. Search requests and purchase requests are forwarded to backend services.

When caching is enabled:

1. The frontend checks whether the requested book is cached.
2. If a valid entry exists, it returns the cached information.
3. Otherwise, it retrieves the information from a catalog replica and stores the result.

### Server-push cache invalidation

A catalog update can make cached information outdated. To address this, the system uses server-push invalidation.

Before committing a catalog write, the catalog service sends an invalidation request to the frontend.

The frontend removes the affected entry and temporarily blocks reads for that book while the update is in progress.

After the write and replication process completes, the catalog service sends an invalidation-completion notification. The frontend then allows reads again.

If a read overlaps with an update, the frontend checks whether the cache state changed before storing the result. This prevents an old response from repopulating the cache after an update has started.

The invalidation requests are authenticated using a shared token.

## 5. Purchase Reliability

The order service records purchase attempts before completing the operation. A stable purchase key identifies each logical purchase.

The catalog service also records processed purchase keys. If the same key is received again, the catalog does not decrement stock a second time.

This provides idempotent purchase processing and makes retries safer when a client does not receive the original response.

Pending purchase attempts and replication work are persisted so that the order service can retry incomplete operations after temporary failures.

## 6. Deployment and Persistence

Docker Compose is used to build and run all five service containers.

Each service communicates with other containers through Docker's internal network using service names and ports.

SQLite databases are stored in Docker named volumes, so database contents persist when containers are recreated.

The client accesses the frontend through the host machine. Backend services expose their ports for testing and direct administration.

## 7. Experiments and Evaluation

Performance experiments compared the frontend with caching enabled and disabled.

Twenty sequential reads were measured for each configuration after warming the cache in the enabled configuration.

| Configuration | Average read latency |
|---|---:|
| Cache enabled | 19.08 ms |
| Cache disabled | 27.09 ms |

The measured read latency improved by approximately 29.57% with caching enabled.

Three purchases were also measured for each configuration:

| Configuration | Average purchase latency |
|---|---:|
| Cache enabled | 122.85 ms |
| Cache disabled | 59.82 ms |

Purchases bypass the read cache. The observed difference should not be interpreted as a cache performance penalty because purchases involve backend processing, stock updates, replication, and invalidation. Only three requests were measured per configuration.

Cache consistency was tested by populating the frontend cache, updating catalog stock, and reading the book again. The first read after the update returned a cache miss, while the next read returned a cache hit. Both catalog replicas reflected the updated stock.

Purchase idempotency was tested by submitting the same purchase key twice. Both requests returned success, but stock was decremented only once.

Detailed results are documented in `docs/experiments.md`.

## 8. Limitations and Future Improvements

The implementation has several limitations:

- The frontend cache is in-memory and is not shared between multiple frontend instances.
- The frontend is not replicated and therefore remains a potential single point of failure.
- Round-robin load balancing does not currently consider backend health or response times.
- Performance measurements were collected locally with small sample sizes.
- SQLite may become a bottleneck under heavier concurrent workloads.
- Replication and recovery mechanisms could be extended with more comprehensive failure detection and monitoring.

Future improvements could include frontend replication, distributed caching, health-aware load balancing, more extensive concurrency testing, and migration to a database system designed for larger workloads.

## 9. Conclusion

Bazar.com demonstrates how a simple online bookstore can be implemented using distributed microservices. The project extends a basic three-service application with backend replication, round-robin load balancing, caching, server-push invalidation, persistent storage, and idempotent purchase processing.

The experiments demonstrate the benefit of caching repeated read requests and verify that catalog updates and purchase operations are reflected across replicas.
