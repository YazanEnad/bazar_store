
from flask import Flask, jsonify, render_template, request
from itertools import cycle
from threading import Lock
import hmac
import requests
import os

app = Flask(__name__)


@app.route('/demo')
def demo():
    return render_template('demo.html')


@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "service": "Bazar.com Frontend",
        "status": "running",
        "endpoints": {
            "search": "GET /search/<topic>",
            "info": "GET /info/<item_id>",
            "purchase": "POST /order"
        }
    })

# Service URLs
CATALOG_SERVER_URL = os.getenv(
    "CATALOG_SERVER_URL",
    "http://127.0.0.1:5001"
).rstrip("/")

ORDER_SERVER_URL = os.getenv(
    "ORDER_SERVER_URL",
    "http://127.0.0.1:5002"
).rstrip("/")


def round_robin_urls(env_var, default_url):
    urls = [
        url.strip().rstrip("/")
        for url in os.getenv(env_var, "").split(",")
        if url.strip()
    ]
    return cycle(urls or [default_url])


# Catalog reads and order requests use separate round-robin rotations.
catalog_servers = round_robin_urls(
    "CATALOG_SERVER_URLS",
    CATALOG_SERVER_URL
)

order_servers = round_robin_urls(
    "ORDER_SERVER_URLS",
    ORDER_SERVER_URL
)

# Cache configuration
CACHE_ENABLED = (
    os.getenv("CACHE_ENABLED", "false").strip().lower()
    in ("1", "true", "yes")
)

CACHE_INVALIDATION_TOKEN = os.getenv(
    "CACHE_INVALIDATION_TOKEN",
    ""
)

info_cache = {}
cache_updates = {}
cache_lock = Lock()


def forward_request(method, url, **kwargs):
    """Forward a request and return the downstream response."""

    try:
        response = requests.request(
            method,
            url,
            timeout=5,
            **kwargs
        )

        try:
            result = response.json()

            return jsonify(result), response.status_code

        except ValueError:
            return jsonify({
                "error": "Invalid response from downstream service",
                "details": response.text
            }), 502

    except requests.exceptions.Timeout:
        return jsonify({
            "error": "Downstream service request timed out"
        }), 504

    except requests.exceptions.RequestException:
        app.logger.exception(
            "Could not connect to downstream service"
        )

        return jsonify({
            "error": "Could not connect to downstream service"
        }), 502


@app.route('/search/<path:topic>', methods=['GET'])
def search_books(topic):
    return forward_request(
        "GET",
        f"{next(catalog_servers)}/search/{topic}"
    )


@app.route(
    '/internal/cache/info/<int:item_id>/<action>',
    methods=['PUT']
)
def update_info_cache(item_id, action):
    """Handle authenticated cache invalidation requests."""

    token = request.headers.get("X-Cache-Token", "")

    if not CACHE_INVALIDATION_TOKEN or not hmac.compare_digest(
        token.encode(),
        CACHE_INVALIDATION_TOKEN.encode()
    ):
        return jsonify({
            "error": "Cache update forbidden"
        }), 403

    if action not in ("begin", "end"):
        return jsonify({
            "error": "Unknown cache update action"
        }), 404

    data = request.get_json(silent=True)

    update_id = (
        data.get("update_id")
        if isinstance(data, dict)
        else None
    )

    if type(update_id) is not int or update_id <= 0:
        return jsonify({
            "error": "A positive update_id is required"
        }), 400

    if not CACHE_ENABLED:
        return "", 204

    with cache_lock:
        current_id, updating = cache_updates.get(
            item_id,
            (0, False)
        )

        if action == "begin":

            # Repeated BEGIN for the same update is idempotent.
            # If it has already completed, do not reactivate the lock.
            if current_id == update_id:
                return "", 204

            # Reject older updates and conflicting active updates.
            if updating or update_id < current_id:
                return jsonify({
                    "error": "Conflicting cache update"
                }), 409

            # Remove the old cached book before the database write.
            info_cache.pop(item_id, None)

            cache_updates[item_id] = (
                update_id,
                True
            )

        else:
            # END cannot refer to a future update.
            if update_id > current_id:
                return jsonify({
                    "error": "Cache update has not started"
                }), 409

            # Only the currently active update can release the lock.
            if update_id == current_id:
                cache_updates[item_id] = (
                    update_id,
                    False
                )

    return "", 204


@app.route('/info/<int:item_id>', methods=['GET'])
def get_book_info(item_id):
    """Return book information using the in-memory cache."""

    if CACHE_ENABLED:

        with cache_lock:
            update_id, updating = cache_updates.get(
                item_id,
                (0, False)
            )

            cached_book = info_cache.get(item_id)

        # Do not serve data while a catalog update is active.
        if updating:
            return jsonify({
                "error": "Book is being updated"
            }), 503

        # Cache hit.
        if cached_book is not None:
            response = jsonify(cached_book)
            response.headers["X-Cache"] = "HIT"

            return response

    # Cache miss: retrieve information from a catalog replica.
    response, status = forward_request(
        "GET",
        f"{next(catalog_servers)}/info/{item_id}"
    )

    if CACHE_ENABLED:

        with cache_lock:

            # An update may have started while this request was
            # waiting for the catalog response.
            current_state = cache_updates.get(
                item_id,
                (0, False)
            )

            if current_state != (update_id, False):
                return jsonify({
                    "error": "Book was updated during this read"
                }), 503

            if status == 200:
                info_cache[item_id] = response.get_json()

        response.headers["X-Cache"] = "MISS"

    return response, status


@app.route('/order', methods=['POST'])
def place_order():
    """Forward purchases to an order-service replica."""

    data = request.get_json(silent=True)

    return forward_request(
        "POST",
        f"{next(order_servers)}/order",
        json=data
    )


if __name__ == '__main__':
    app.run(
        host='0.0.0.0',
        port=5000
    )
