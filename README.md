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
```

## Run the project

Open PowerShell in the repository folder and run:

```powershell
docker compose up -d --build
docker compose ps
```

Once the five services are up, open `http://localhost:5000/` or run these commands to try the API:

```powershell
Invoke-RestMethod 'http://localhost:5000/search/distributed%20systems'
Invoke-RestMethod 'http://localhost:5000/info/1'

$body = @{ item_id = 1; quantity = 1; purchase_key = [guid]::NewGuid().ToString('N') } | ConvertTo-Json
Invoke-RestMethod 'http://localhost:5000/order' -Method Post -ContentType 'application/json' -Body $body
```

Each new purchase gets its own `purchase_key`. If you retry the same purchase, reuse its key.

## Try the cache

Run the following command twice after a successful purchase. The first response should show `MISS` and the updated quantity. The second should show `HIT` and the same quantity.

```powershell
curl.exe -i 'http://localhost:5000/info/1'
```

The cache is enabled in Docker Compose by default. To run the same test with the cache disabled, recreate the frontend with this temporary override:

```powershell
@'
services:
  frontend:
    environment:
      CACHE_ENABLED: 'false'
'@ | docker compose -f docker-compose.yml -f - up -d frontend
```

To enable the cache again, run `docker compose up -d frontend`.
To stop the services and keep the database volumes, run `docker compose down`.

See [the design](docs/design.md) and [the experiment results](docs/experiments.md) for more details.
