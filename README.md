@'
# Bazar.com — Distributed Online Bookstore

A distributed online bookstore built with Python, Flask, SQLite, Docker, and REST APIs.

The project consists of three logical microservices:
- **Frontend:** Client-facing API, round-robin load balancing, and read cache.
- **Catalog:** Book information, stock management, and catalog replication.
- **Order:** Purchase processing, order persistence, and order replication.

The second project stage adds two catalog replicas, two order replicas, cache invalidation, and idempotent purchase processing.

## Architecture

| Component | Instances | Port |
|---|---:|---:|
| Frontend | 1 | 5000 |
| Catalog primary | 1 | 5001 |
| Order primary | 1 | 5002 |
| Catalog replica | 1 | 5003 |
| Order replica | 1 | 5004 |

All services communicate through REST APIs and JSON over Docker's internal network.

## Requirements

- Docker Desktop
- Docker Compose v2
- PowerShell or another HTTP client for testing

Python is not required on the host because the services run inside Docker containers.

## Configuration

The project uses three authentication tokens for internal replication and cache invalidation:

- `CATALOG_REPLICATION_TOKEN`
- `ORDER_REPLICATION_TOKEN`
- `CACHE_INVALIDATION_TOKEN`

Create a `.env` file in the project root with three separate, randomly generated 64-character hexadecimal tokens.

Example format (replace the placeholder values with real random tokens):

```env
CATALOG_REPLICATION_TOKEN=REPLACE_WITH_64_HEX_CHARACTERS
ORDER_REPLICATION_TOKEN=REPLACE_WITH_64_HEX_CHARACTERS
CACHE_INVALIDATION_TOKEN=REPLACE_WITH_64_HEX_CHARACTERS