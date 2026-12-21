
from flask import Flask, jsonify, request, render_template
from itertools import cycle
from threading import Lock
from urllib.parse import quote
import requests
import os
import time
import socket
import uuid
from collections import deque

# Get the directory containing the current Python file.
# This ensures that templates and static files are located correctly
# regardless of the directory from which the application is executed.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Initialize the Flask application and configure the paths
# for HTML templates and static frontend resources.
app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static")
)

# Read the default catalog and order service URLs from environment variables.
# These URLs are used when multiple service instances are not configured.
CATALOG_SERVER_URL = os.getenv(
    "CATALOG_SERVER_URL", "http://127.0.0.1:5001"
).rstrip("/")

ORDER_SERVER_URL = os.getenv(
    "ORDER_SERVER_URL", "http://127.0.0.1:5002"
).rstrip("/")


# Create a round-robin iterator for distributing requests between
# multiple instances of a service.
# Each call to next() selects the next server in the configured list.
def round_robin_urls(env_var, default_url):
    urls = [
        url.strip().rstrip("/")
        for url in os.getenv(env_var, "").split(",")
        if url.strip()
    ]
    return cycle(urls or [default_url])


# Read all configured catalog and order service instances.
# Multiple URLs can be provided as comma-separated environment variables.
catalog_urls = [
    u.strip().rstrip("/")
    for u in os.getenv(
        "CATALOG_SERVER_URLS", CATALOG_SERVER_URL
    ).split(",") if u.strip()
]

order_urls = [
    u.strip().rstrip("/")
    for u in os.getenv(
        "ORDER_SERVER_URLS", ORDER_SERVER_URL
    ).split(",") if u.strip()
]

# Create round-robin iterators to distribute incoming requests
# across the available catalog and order service instances.
catalog_servers = cycle(catalog_urls or [CATALOG_SERVER_URL])
order_servers = cycle(order_urls or [ORDER_SERVER_URL])

# Enable or disable the in-memory caching mechanism through an
# environment variable. Caching is disabled by default.
CACHE_ENABLED = (
    os.getenv("CACHE_ENABLED", "false").strip().lower()
    in ("1", "true", "yes")
)

# Secret token used to authenticate cache invalidation requests
# coming from other services.
CACHE_INVALIDATION_TOKEN = os.getenv(
    "CACHE_INVALIDATION_TOKEN", ""
)

# In-memory cache storing book information.
# The book ID is used as the dictionary key.
info_cache = {}

# Track cache updates for each book.
# Each entry contains (update_id, updating):
# update_id identifies the latest update, while updating indicates
# whether an update is currently in progress.
cache_updates = {}

# Lock protecting cache data structures from concurrent access
# by multiple Flask request threads.
cache_lock = Lock()

# Separate lock protecting application metrics and event history.
metrics_lock = Lock()

# Record the application startup time for uptime calculations.
started_at = time.time()

# Centralized application monitoring metrics.
metrics = {
    "cache_hits": 0,
    "cache_misses": 0,
    "cache_invalidations": 0,
    "info_requests": 0,
    "successful_orders": 0,
    "failed_orders": 0,
    "total_info_latency_ms": 0.0,
    "last_info_latency_ms": 0.0,
    # Store the latest 40 events using a deque.
    "events": deque(maxlen=40)
}


# Add an event to the monitoring history.
# New events are inserted at the beginning of the queue.
# The metrics lock prevents concurrent modifications.
def add_event(message, event_type="info"):
    with metrics_lock:
        metrics["events"].appendleft({
            "message": message,
            "type": event_type,
            "time": time.strftime("%H:%M:%S")
        })


# Forward an HTTP request from the frontend gateway to another service.
# This function centralizes communication with downstream services
# and handles common network errors.
def forward_request(method, url, **kwargs):
    try:
        # Send the request with a 5-second timeout to prevent
        # the gateway from waiting indefinitely for another service.
        response = requests.request(
            method, url, timeout=5, **kwargs
        )

        # Convert the downstream JSON response into a Flask response
        # while preserving its original HTTP status code.
        try:
            return jsonify(response.json()), response.status_code
        except ValueError:
            # Return a Bad Gateway response if the downstream service
            # does not return valid JSON.
            return jsonify({
                "error": "Invalid response from downstream service"
            }), 502

    except requests.exceptions.Timeout:
        # HTTP 504 indicates that the downstream service
        # did not respond within the allowed time.
        return jsonify({
            "error": "Downstream service request timed out"
        }), 504

    except requests.exceptions.RequestException:
        # HTTP 502 indicates a communication failure
        # between the gateway and the downstream service.
        app.logger.exception("Downstream service request failed")
        return jsonify({
            "error": "Could not connect to downstream service"
        }), 502


# Check whether a service is reachable through a TCP connection.
# This is used by the monitoring API to report service availability.
def service_status(url):
    """Check whether a service accepts TCP connections."""
    try:
        from urllib.parse import urlparse

        # Extract the hostname and port from the service URL.
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port or (
            443 if parsed.scheme == "https" else 80
        )

        # Attempt to establish a TCP connection with a short timeout.
        with socket.create_connection((host, port), timeout=1.5):
            return "online"

    except Exception:
        # If the connection fails, consider the service offline.
        return "offline"


# ========================= FRONTEND ROUTES =========================

# Main website route.
# Render the HTML homepage from the templates directory.
@app.route("/", methods=["GET"])
def home():
    return render_template("index.html")


# Search for books by forwarding the search request
# to the next available catalog server using round-robin selection.
@app.route("/search/<path:topic>", methods=["GET"])
def search_books(topic):
    return forward_request(
        "GET",
        f"{next(catalog_servers)}/search/{quote(topic, safe='/')}"
    )


# ========================= CACHE INVALIDATION =========================

# Internal endpoint used by the catalog service to notify the frontend
# that a book's cached information must be invalidated.
#
# The update process supports two actions:
#   begin: Remove the old cached data and mark the book as updating.
#   end: Mark the update as completed.
#
# A secret token authenticates these internal requests.
@app.route(
    "/internal/cache/info/<int:item_id>/<action>",
    methods=["PUT"]
)
def update_info_cache(item_id, action):
    # Read the authentication token from the request headers.
    token = request.headers.get("X-Cache-Token", "")

    import hmac

    # Use constant-time comparison to validate the token.
    # Reject the request if the token is missing or invalid.
    if not CACHE_INVALIDATION_TOKEN or not hmac.compare_digest(
        token.encode(), CACHE_INVALIDATION_TOKEN.encode()
    ):
        return jsonify({"error": "Cache update forbidden"}), 403

    # Only the begin and end actions are supported.
    if action not in ("begin", "end"):
        return jsonify({"error": "Unknown cache update action"}), 404

    # Extract the update ID from the JSON request body.
    # The update ID identifies a particular catalog update operation.
    data = request.get_json(silent=True)
    update_id = data.get("update_id") if isinstance(data, dict) else None

    # Validate that the update ID is a positive integer.
    if type(update_id) is not int or update_id <= 0:
        return jsonify({"error": "A positive update_id is required"}), 400

    # If caching is disabled, there is no cache to invalidate.
    if not CACHE_ENABLED:
        return "", 204

    # Protect cache updates against concurrent requests.
    with cache_lock:
        current_id, updating = cache_updates.get(item_id, (0, False))

        if action == "begin":
            # Repeated begin requests for the same update are idempotent.
            if current_id == update_id:
                return "", 204

            # Reject overlapping updates and outdated update IDs.
            if updating or update_id < current_id:
                return jsonify({"error": "Conflicting cache update"}), 409

            # Remove stale cached information before the catalog update.
            # Mark the book as updating so readers cannot access
            # potentially inconsistent data.
            info_cache.pop(item_id, None)
            cache_updates[item_id] = (update_id, True)

        else:
            # An update cannot finish unless it has previously started.
            if update_id > current_id:
                return jsonify({"error": "Cache update has not started"}), 409

            # Mark the matching update as completed.
            if update_id == current_id:
                cache_updates[item_id] = (update_id, False)

    # Update the cache invalidation metric.
    with metrics_lock:
        metrics["cache_invalidations"] += 1

    # Record the invalidation event for the monitoring dashboard.
    add_event(f"Cache invalidated for book #{item_id}", "warning")
    return "", 204


# ========================= BOOK INFORMATION / CACHE =========================

# Retrieve information about a specific book.
#
# Implements a cache-aside strategy:
#   1. Check whether the requested book exists in the cache.
#   2. If found, return the cached information (cache HIT).
#   3. Otherwise, retrieve the information from a catalog server (cache MISS).
#   4. Store successful responses in the cache for future requests.
#
# Cache locks protect shared data, while update tracking prevents
# readers from receiving potentially inconsistent information.
@app.route("/info/<int:item_id>", methods=["GET"])
def get_book_info(item_id):
    # Start measuring the request processing time.
    started = time.perf_counter()
    cache_result = "DISABLED"

    if CACHE_ENABLED:
        # Read the cache and update state safely.
        with cache_lock:
            update_id, updating = cache_updates.get(item_id, (0, False))
            cached_book = info_cache.get(item_id)

        # Do not serve information while the catalog is updating the book.
        if updating:
            return jsonify({"error": "Book is being updated"}), 503

        # CACHE HIT: The requested book already exists in memory.
        if cached_book is not None:
            cache_result = "HIT"

            # Update cache hit and request counters.
            with metrics_lock:
                metrics["cache_hits"] += 1
                metrics["info_requests"] += 1

            # Return cached data without contacting the catalog service.
            response = jsonify(cached_book)
            response.headers["X-Cache"] = "HIT"

            # Calculate and record request latency.
            elapsed = (time.perf_counter() - started) * 1000
            with metrics_lock:
                metrics["last_info_latency_ms"] = elapsed
                metrics["total_info_latency_ms"] += elapsed

            # Record the cache hit event.
            add_event(f"Cache HIT for book #{item_id}", "success")
            return response

        # CACHE MISS: The requested book is not in memory.
        cache_result = "MISS"

    # Retrieve the book information from a catalog server.
    # Round-robin selection distributes requests between catalog instances.
    response, status = forward_request(
        "GET", f"{next(catalog_servers)}/info/{item_id}"
    )

    if CACHE_ENABLED:
        # Before storing the response, verify that the book was not
        # updated while this request was retrieving its information.
        with cache_lock:
            current_state = cache_updates.get(item_id, (0, False))

            # Reject the response if an update started or finished
            # while the catalog request was in progress.
            if current_state != (update_id, False):
                return jsonify({
                    "error": "Book was updated during this read"
                }), 503

            # Store only successful responses in the in-memory cache.
            if status == 200:
                info_cache[item_id] = response.get_json()

        # Add the cache result to the HTTP response headers.
        response.headers["X-Cache"] = "MISS"

    # Calculate total request latency in milliseconds.
    elapsed = (time.perf_counter() - started) * 1000

    # Update monitoring counters and latency statistics.
    with metrics_lock:
        metrics["info_requests"] += 1
        metrics["cache_misses"] += 1 if CACHE_ENABLED else 0
        metrics["last_info_latency_ms"] = elapsed
        metrics["total_info_latency_ms"] += elapsed

    # Record whether the request resulted in a cache hit or miss.
    add_event(
        f"Cache {cache_result} for book #{item_id}",
        "warning" if cache_result == "MISS" else "info"
    )

    return response, status


# ========================= ORDER PROCESSING =========================

# Handle customer purchase requests.
# Forward orders to the order service using round-robin load balancing.
@app.route("/order", methods=["POST"])
def place_order():
    # Read the JSON request body.
    data = request.get_json(silent=True)

    # Reject requests that do not contain a valid JSON object.
    if not isinstance(data, dict):
        return jsonify({"error": "A valid JSON object is required"}), 400

    # Generate a unique purchase key if the client did not provide one.
    # This key can be used by the order service for idempotency,
    # preventing duplicate purchases when the same request is retried.
    if not data.get("purchase_key"):
        data["purchase_key"] = uuid.uuid4().hex

    # Forward the order to the next available order service instance.
    response, status = forward_request(
        "POST", f"{next(order_servers)}/order", json=data
    )

    # Update successful and failed order counters.
    with metrics_lock:
        if status == 200:
            metrics["successful_orders"] += 1
        else:
            metrics["failed_orders"] += 1

    # Record the order result in the monitoring event history.
    if status == 200:
        add_event(
            f"Purchase completed: {data.get('purchase_key')}",
            "success"
        )
    else:
        add_event("Purchase failed", "error")

    return response, status


# ========================= MONITORING API =========================

# Provide application monitoring information in JSON format.
#
# Returns:
#   - Cache statistics and hit ratio.
#   - Number of cached entries.
#   - Number of active cache updates.
#   - Order statistics.
#   - Request latency measurements.
#   - Application uptime.
#   - Downstream service availability.
#   - Recent application events.
@app.route("/api/monitor", methods=["GET"])
def monitor():
    # Read cache statistics safely.
    with cache_lock:
        cache_entries = len(info_cache)

        # Count books that are currently being updated.
        active_updates = sum(
            1 for _, updating in cache_updates.values() if updating
        )

    # Create a snapshot of monitoring metrics.
    with metrics_lock:
        data = dict(metrics)
        data["events"] = list(metrics["events"])

    # Calculate the cache hit ratio.
    hits = data["cache_hits"]
    misses = data["cache_misses"]
    total = hits + misses

    # Add cache information to the monitoring response.
    data["cache_entries"] = cache_entries
    data["active_cache_updates"] = active_updates
    data["cache_enabled"] = CACHE_ENABLED
    data["cache_hit_ratio"] = round(
        (hits / total * 100) if total else 0, 2
    )

    # Calculate average response latency for book information requests.
    data["average_info_latency_ms"] = round(
        data["total_info_latency_ms"] / data["info_requests"]
        if data["info_requests"] else 0, 2
    )

    # Calculate application uptime in seconds.
    data["uptime_seconds"] = int(time.time() - started_at)

    # Report the availability of the frontend, catalog servers,
    # and order servers.
    # The first configured instance is labeled Primary;
    # additional instances are labeled Replicas.
    data["services"] = [
        {"name": "Frontend Gateway", "url": "localhost:5000", "status": "online"},
        *[
            {
                "name": f"Catalog {'Primary' if i == 0 else 'Replica'}",
                "url": url,
                "status": service_status(url)
            }
            for i, url in enumerate(catalog_urls)
        ],
        *[
            {
                "name": f"Order {'Primary' if i == 0 else 'Replica'}",
                "url": url,
                "status": service_status(url)
            }
            for i, url in enumerate(order_urls)
        ]
    ]

    # Return all monitoring information as JSON.
    return jsonify(data)


# Health-check endpoint used to verify that the frontend service
# is running and responding to HTTP requests.
@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "healthy",
        "service": "Bazar Frontend",
        "cache_enabled": CACHE_ENABLED
    })


# ========================= PERFORMANCE BENCHMARK =========================

# Execute multiple requests to the book information endpoint
# and measure their response times.
#
# Returns average, minimum, and maximum latency, along with
# the individual response times and number of failed requests.
@app.route("/api/benchmark", methods=["POST"])
def benchmark():
    # Read benchmark parameters from the JSON request body.
    data = request.get_json(silent=True) or {}
    item_id = data.get("item_id", 1)
    iterations = data.get("iterations", 10)

    # Validate the requested book ID and iteration count.
    # The benchmark is limited to a maximum of 50 requests.
    if (
        type(item_id) is not int or item_id <= 0
        or type(iterations) is not int
        or not 1 <= iterations <= 50
    ):
        return jsonify({"error": "Invalid item_id or iterations (1-50)"}), 400

    # Store individual request durations and count failed requests.
    times = []
    errors = 0

    # Execute the benchmark requests sequentially.
    for _ in range(iterations):
        start = time.perf_counter()

        try:
            # Send a request to the frontend gateway and measure its latency.
            response = requests.get(
                f"http://127.0.0.1:5000/info/{item_id}",
                timeout=6
            )

            # Count any non-successful HTTP response as an error.
            if response.status_code != 200:
                errors += 1

        except requests.RequestException:
            # Count network failures and timeouts.
            errors += 1

        # Record the duration of the current request in milliseconds.
        times.append((time.perf_counter() - start) * 1000)

    # Return the benchmark results.
    return jsonify({
        "iterations": iterations,
        "errors": errors,
        "average_ms": round(sum(times) / len(times), 2),
        "min_ms": round(min(times), 2),
        "max_ms": round(max(times), 2),
        "results_ms": [round(x, 2) for x in times]
    })


# ========================= CACHE MANAGEMENT =========================

# Manually clear all cached book information.
# This endpoint is useful for testing cache behavior
# and observing the effect of cache misses after clearing.
@app.route("/api/cache/clear", methods=["POST"])
def clear_cache():
    # Acquire the cache lock before modifying the shared dictionary.
    with cache_lock:
        count = len(info_cache)
        info_cache.clear()

    # Record the manual cache clearing operation.
    add_event(f"Cache manually cleared ({count} entries)", "warning")

    # Return the number of entries that were removed.
    return jsonify({"status": "success", "cleared_entries": count})


# ========================= APPLICATION ENTRY POINT =========================

# Start the Flask frontend gateway.
# 0.0.0.0 allows the application to accept connections from
# other machines and containers, not just localhost.
# The frontend gateway listens on port 5000.
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)