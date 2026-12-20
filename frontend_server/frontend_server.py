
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

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(
    __name__,
    template_folder=os.path.join(BASE_DIR, "templates"),
    static_folder=os.path.join(BASE_DIR, "static")
)

CATALOG_SERVER_URL = os.getenv(
    "CATALOG_SERVER_URL", "http://127.0.0.1:5001"
).rstrip("/")

ORDER_SERVER_URL = os.getenv(
    "ORDER_SERVER_URL", "http://127.0.0.1:5002"
).rstrip("/")


def round_robin_urls(env_var, default_url):
    urls = [
        url.strip().rstrip("/")
        for url in os.getenv(env_var, "").split(",")
        if url.strip()
    ]
    return cycle(urls or [default_url])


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

catalog_servers = cycle(catalog_urls or [CATALOG_SERVER_URL])
order_servers = cycle(order_urls or [ORDER_SERVER_URL])

CACHE_ENABLED = (
    os.getenv("CACHE_ENABLED", "false").strip().lower()
    in ("1", "true", "yes")
)

CACHE_INVALIDATION_TOKEN = os.getenv(
    "CACHE_INVALIDATION_TOKEN", ""
)

info_cache = {}
cache_updates = {}
cache_lock = Lock()

metrics_lock = Lock()
started_at = time.time()

metrics = {
    "cache_hits": 0,
    "cache_misses": 0,
    "cache_invalidations": 0,
    "info_requests": 0,
    "successful_orders": 0,
    "failed_orders": 0,
    "total_info_latency_ms": 0.0,
    "last_info_latency_ms": 0.0,
    "events": deque(maxlen=40)
}


def add_event(message, event_type="info"):
    with metrics_lock:
        metrics["events"].appendleft({
            "message": message,
            "type": event_type,
            "time": time.strftime("%H:%M:%S")
        })


def forward_request(method, url, **kwargs):
    try:
        response = requests.request(
            method, url, timeout=5, **kwargs
        )
        try:
            return jsonify(response.json()), response.status_code
        except ValueError:
            return jsonify({
                "error": "Invalid response from downstream service"
            }), 502

    except requests.exceptions.Timeout:
        return jsonify({
            "error": "Downstream service request timed out"
        }), 504

    except requests.exceptions.RequestException:
        app.logger.exception("Downstream service request failed")
        return jsonify({
            "error": "Could not connect to downstream service"
        }), 502


def service_status(url):
    """Check whether a service accepts TCP connections."""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        host = parsed.hostname
        port = parsed.port or (
            443 if parsed.scheme == "https" else 80
        )
        with socket.create_connection((host, port), timeout=1.5):
            return "online"
    except Exception:
        return "offline"


@app.route("/", methods=["GET"])
def home():
    return render_template("index.html")


@app.route("/search/<path:topic>", methods=["GET"])
def search_books(topic):
    return forward_request(
        "GET",
        f"{next(catalog_servers)}/search/{quote(topic, safe='/')}"
    )


@app.route(
    "/internal/cache/info/<int:item_id>/<action>",
    methods=["PUT"]
)
def update_info_cache(item_id, action):
    token = request.headers.get("X-Cache-Token", "")

    import hmac
    if not CACHE_INVALIDATION_TOKEN or not hmac.compare_digest(
        token.encode(), CACHE_INVALIDATION_TOKEN.encode()
    ):
        return jsonify({"error": "Cache update forbidden"}), 403

    if action not in ("begin", "end"):
        return jsonify({"error": "Unknown cache update action"}), 404

    data = request.get_json(silent=True)
    update_id = data.get("update_id") if isinstance(data, dict) else None

    if type(update_id) is not int or update_id <= 0:
        return jsonify({"error": "A positive update_id is required"}), 400

    if not CACHE_ENABLED:
        return "", 204

    with cache_lock:
        current_id, updating = cache_updates.get(item_id, (0, False))

        if action == "begin":
            if current_id == update_id:
                return "", 204
            if updating or update_id < current_id:
                return jsonify({"error": "Conflicting cache update"}), 409

            info_cache.pop(item_id, None)
            cache_updates[item_id] = (update_id, True)

        else:
            if update_id > current_id:
                return jsonify({"error": "Cache update has not started"}), 409
            if update_id == current_id:
                cache_updates[item_id] = (update_id, False)

    with metrics_lock:
        metrics["cache_invalidations"] += 1

    add_event(f"Cache invalidated for book #{item_id}", "warning")
    return "", 204


@app.route("/info/<int:item_id>", methods=["GET"])
def get_book_info(item_id):
    started = time.perf_counter()
    cache_result = "DISABLED"

    if CACHE_ENABLED:
        with cache_lock:
            update_id, updating = cache_updates.get(item_id, (0, False))
            cached_book = info_cache.get(item_id)

        if updating:
            return jsonify({"error": "Book is being updated"}), 503

        if cached_book is not None:
            cache_result = "HIT"
            with metrics_lock:
                metrics["cache_hits"] += 1
                metrics["info_requests"] += 1
            response = jsonify(cached_book)
            response.headers["X-Cache"] = "HIT"
            elapsed = (time.perf_counter() - started) * 1000
            with metrics_lock:
                metrics["last_info_latency_ms"] = elapsed
                metrics["total_info_latency_ms"] += elapsed
            add_event(f"Cache HIT for book #{item_id}", "success")
            return response

        cache_result = "MISS"

    response, status = forward_request(
        "GET", f"{next(catalog_servers)}/info/{item_id}"
    )

    if CACHE_ENABLED:
        with cache_lock:
            current_state = cache_updates.get(item_id, (0, False))
            if current_state != (update_id, False):
                return jsonify({
                    "error": "Book was updated during this read"
                }), 503

            if status == 200:
                info_cache[item_id] = response.get_json()

        response.headers["X-Cache"] = "MISS"

    elapsed = (time.perf_counter() - started) * 1000

    with metrics_lock:
        metrics["info_requests"] += 1
        metrics["cache_misses"] += 1 if CACHE_ENABLED else 0
        metrics["last_info_latency_ms"] = elapsed
        metrics["total_info_latency_ms"] += elapsed

    add_event(
        f"Cache {cache_result} for book #{item_id}",
        "warning" if cache_result == "MISS" else "info"
    )
    return response, status


@app.route("/order", methods=["POST"])
def place_order():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "A valid JSON object is required"}), 400

    if not data.get("purchase_key"):
        data["purchase_key"] = uuid.uuid4().hex

    response, status = forward_request(
        "POST", f"{next(order_servers)}/order", json=data
    )

    with metrics_lock:
        if status == 200:
            metrics["successful_orders"] += 1
        else:
            metrics["failed_orders"] += 1

    if status == 200:
        add_event(
            f"Purchase completed: {data.get('purchase_key')}",
            "success"
        )
    else:
        add_event("Purchase failed", "error")

    return response, status


@app.route("/api/monitor", methods=["GET"])
def monitor():
    with cache_lock:
        cache_entries = len(info_cache)
        active_updates = sum(
            1 for _, updating in cache_updates.values() if updating
        )

    with metrics_lock:
        data = dict(metrics)
        data["events"] = list(metrics["events"])

    hits = data["cache_hits"]
    misses = data["cache_misses"]
    total = hits + misses

    data["cache_entries"] = cache_entries
    data["active_cache_updates"] = active_updates
    data["cache_enabled"] = CACHE_ENABLED
    data["cache_hit_ratio"] = round(
        (hits / total * 100) if total else 0, 2
    )
    data["average_info_latency_ms"] = round(
        data["total_info_latency_ms"] / data["info_requests"]
        if data["info_requests"] else 0, 2
    )
    data["uptime_seconds"] = int(time.time() - started_at)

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

    return jsonify(data)


@app.route("/api/health", methods=["GET"])
def health():
    return jsonify({
        "status": "healthy",
        "service": "Bazar Frontend",
        "cache_enabled": CACHE_ENABLED
    })


@app.route("/api/benchmark", methods=["POST"])
def benchmark():
    data = request.get_json(silent=True) or {}
    item_id = data.get("item_id", 1)
    iterations = data.get("iterations", 10)

    if (
        type(item_id) is not int or item_id <= 0
        or type(iterations) is not int
        or not 1 <= iterations <= 50
    ):
        return jsonify({"error": "Invalid item_id or iterations (1-50)"}), 400

    times = []
    errors = 0

    for _ in range(iterations):
        start = time.perf_counter()
        try:
            response = requests.get(
                f"http://127.0.0.1:5000/info/{item_id}",
                timeout=6
            )
            if response.status_code != 200:
                errors += 1
        except requests.RequestException:
            errors += 1
        times.append((time.perf_counter() - start) * 1000)

    return jsonify({
        "iterations": iterations,
        "errors": errors,
        "average_ms": round(sum(times) / len(times), 2),
        "min_ms": round(min(times), 2),
        "max_ms": round(max(times), 2),
        "results_ms": [round(x, 2) for x in times]
    })


@app.route("/api/cache/clear", methods=["POST"])
def clear_cache():
    with cache_lock:
        count = len(info_cache)
        info_cache.clear()

    add_event(f"Cache manually cleared ({count} entries)", "warning")
    return jsonify({"status": "success", "cleared_entries": count})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)
