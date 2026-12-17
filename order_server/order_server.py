
from flask import Flask, jsonify, request
from contextlib import closing
from threading import Lock, Thread
import requests
import sqlite3
import os
import hmac
import json
import uuid
import time

app = Flask(__name__)

CATALOG_SERVER_URL = os.getenv(
    "CATALOG_SERVER_URL",
    "http://127.0.0.1:5001"
).rstrip("/")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DB_FILE = os.getenv(
    "ORDER_DB_PATH",
    os.path.join(BASE_DIR, "orders.db")
)

PRIMARY_URL = os.getenv("ORDER_PRIMARY_URL", "").rstrip("/")
REPLICA_URL = os.getenv("ORDER_REPLICA_URL", "").rstrip("/")
REPLICATION_TOKEN = os.getenv("ORDER_REPLICATION_TOKEN", "")

RECOVERY_INTERVAL = 5

# Serialize purchase processing on the primary order server.
purchase_lock = Lock()


def get_connection():
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_db():
    with closing(get_connection()) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                status TEXT NOT NULL,
                order_key TEXT
            )
        """)

        columns = [
            row[1] for row in conn.execute(
                "PRAGMA table_info(orders)"
            )
        ]

        if "order_key" not in columns:
            conn.execute(
                "ALTER TABLE orders ADD COLUMN order_key TEXT"
            )

        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS orders_key
            ON orders (order_key)
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_orders (
                order_key TEXT PRIMARY KEY
            )
        """)

        # Persist purchase requests before contacting Catalog.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS purchase_attempts (
                purchase_key TEXT PRIMARY KEY,
                item_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                state TEXT NOT NULL,
                title TEXT,
                response_json TEXT
            )
        """)


def sync_pending_orders():
    """Send locally saved orders to the secondary order replica."""

    if not REPLICA_URL:
        return True

    if not REPLICATION_TOKEN:
        return False

    with closing(get_connection()) as conn:
        orders = conn.execute("""
            SELECT orders.order_key, item_id, quantity
            FROM orders
            JOIN pending_orders USING (order_key)
            ORDER BY orders.id
        """).fetchall()

    for order_key, item_id, quantity in orders:
        try:
            response = requests.put(
                f"{REPLICA_URL}/replication/order",
                json={
                    "order_key": order_key,
                    "item_id": item_id,
                    "quantity": quantity
                },
                headers={
                    "X-Replication-Token": REPLICATION_TOKEN
                },
                timeout=3
            )
        except requests.exceptions.RequestException:
            return False

        if response.status_code != 200:
            return False

        with closing(get_connection()) as conn, conn:
            conn.execute("""
                DELETE FROM pending_orders
                WHERE order_key = ?
            """, (order_key,))

    return True


@app.route('/replication/order', methods=['PUT'])
def receive_order():
    token = request.headers.get("X-Replication-Token", "")

    if (
        not PRIMARY_URL
        or not REPLICATION_TOKEN
        or not hmac.compare_digest(
            token.encode(),
            REPLICATION_TOKEN.encode()
        )
    ):
        return jsonify({
            "error": "Replication request forbidden"
        }), 403

    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "error": "A valid order record is required"
        }), 400

    order_key = data.get("order_key")
    item_id = data.get("item_id")
    quantity = data.get("quantity")

    if (
        not isinstance(order_key, str)
        or not order_key
        or type(item_id) is not int
        or item_id <= 0
        or type(quantity) is not int
        or quantity <= 0
    ):
        return jsonify({
            "error": "A valid order record is required"
        }), 400

    # Idempotent replication: receiving the same order twice
    # cannot create duplicate records.
    with closing(get_connection()) as conn, conn:
        conn.execute("""
            INSERT INTO orders (
                order_key, item_id, quantity, status
            )
            VALUES (?, ?, ?, 'SUCCESS')
            ON CONFLICT(order_key) DO NOTHING
        """, (order_key, item_id, quantity))

        saved = conn.execute("""
            SELECT item_id, quantity
            FROM orders
            WHERE order_key = ?
        """, (order_key,)).fetchone()

        if saved != (item_id, quantity):
            return jsonify({
                "error": "Order identifier already has different values"
            }), 409

    return jsonify({"status": "success"}), 200


def forward_order(data):
    """Forward secondary requests to the primary order server."""

    try:
        response = requests.post(
            f"{PRIMARY_URL}/order",
            json=data,
            timeout=10
        )

        try:
            result = response.json()
        except ValueError:
            return jsonify({
                "error": "Invalid response from primary order server"
            }), 502

        return jsonify(result), response.status_code

    except requests.exceptions.Timeout:
        return jsonify({
            "error": "Primary order server timed out",
            "purchase_key": data.get("purchase_key")
        }), 504

    except requests.exceptions.RequestException:
        app.logger.exception("Could not contact primary order server")

        return jsonify({
            "error": "Could not contact primary order server",
            "purchase_key": data.get("purchase_key")
        }), 502


def process_purchase_attempt(purchase_key):
    """
    Process or resume a purchase using its persistent idempotency key.

    A retry always sends the same key to Catalog. Catalog therefore
    returns the original result instead of decrementing stock again.
    """

    with closing(get_connection()) as conn:
        attempt = conn.execute("""
            SELECT item_id, quantity, state, title, response_json
            FROM purchase_attempts
            WHERE purchase_key = ?
        """, (purchase_key,)).fetchone()

    if attempt is None:
        return jsonify({"error": "Purchase request not found"}), 404

    item_id, quantity, state, title, response_json = attempt

    # Already completed: never contact Catalog again.
    if state == "SUCCESS":
        return jsonify({
            "status": "success",
            "message": f"Successfully ordered {quantity} copy/copies of '{title}'",
            "purchase_key": purchase_key
        }), 200

    # A permanent failure is returned consistently on retries.
    if state == "FAILED":
        result = json.loads(response_json or "{}")
        result["purchase_key"] = purchase_key
        return jsonify(result), result.get("http_status", 400)

    # PENDING: contact Catalog with the original key.
    try:
        catalog_response = requests.post(
            f"{CATALOG_SERVER_URL}/purchase",
            json={
                "id": item_id,
                "quantity": quantity,
                "purchase_key": purchase_key
            },
            timeout=7
        )

    except requests.exceptions.RequestException:
        # Outcome may be unknown. Keep PENDING and retry with the
        # same key, never generate a new key for this attempt.
        return jsonify({
            "error": "Catalog request failed; purchase can be retried",
            "purchase_key": purchase_key,
            "status": "pending"
        }), 503

    try:
        purchase_info = catalog_response.json()
    except ValueError:
        return jsonify({
            "error": "Invalid Catalog response; purchase can be retried",
            "purchase_key": purchase_key,
            "status": "pending"
        }), 503

    # These are definitive business failures.
    if catalog_response.status_code in (400, 404, 409):
        purchase_info["http_status"] = catalog_response.status_code

        with closing(get_connection()) as conn, conn:
            conn.execute("""
                UPDATE purchase_attempts
                SET state = 'FAILED', response_json = ?
                WHERE purchase_key = ?
            """, (json.dumps(purchase_info), purchase_key))

        purchase_info["purchase_key"] = purchase_key

        return jsonify(purchase_info), catalog_response.status_code

    # Server errors may mean Catalog committed the purchase but
    # its response was lost. Keep the attempt pending.
    if catalog_response.status_code != 200:
        return jsonify({
            "error": "Catalog could not confirm the purchase",
            "purchase_key": purchase_key,
            "status": "pending"
        }), 503

    book_title = purchase_info.get("title")

    if not isinstance(book_title, str):
        return jsonify({
            "error": "Catalog returned an invalid purchase result",
            "purchase_key": purchase_key,
            "status": "pending"
        }), 503

    # Save the order and mark the attempt successful atomically.
    # The purchase key is also the unique order key.
    with closing(get_connection()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")

        conn.execute("""
            INSERT INTO orders (
                order_key, item_id, quantity, status
            )
            VALUES (?, ?, ?, 'SUCCESS')
            ON CONFLICT(order_key) DO NOTHING
        """, (purchase_key, item_id, quantity))

        saved = conn.execute("""
            SELECT item_id, quantity
            FROM orders
            WHERE order_key = ?
        """, (purchase_key,)).fetchone()

        if saved != (item_id, quantity):
            raise sqlite3.IntegrityError(
                "Purchase key conflicts with an existing order"
            )

        if REPLICA_URL:
            conn.execute("""
                INSERT OR IGNORE INTO pending_orders (order_key)
                VALUES (?)
            """, (purchase_key,))

        conn.execute("""
            UPDATE purchase_attempts
            SET state = 'SUCCESS', title = ?, response_json = ?
            WHERE purchase_key = ?
        """, (
            book_title,
            json.dumps(purchase_info),
            purchase_key
        ))

    return jsonify({
        "status": "success",
        "message": f"Successfully ordered {quantity} copy/copies of '{book_title}'",
        "purchase_key": purchase_key
    }), 200


@app.route('/order', methods=['POST'])
def place_order():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({
            "error": "A valid JSON object is required"
        }), 400

    item_id = data.get("item_id")
    quantity = data.get("quantity", 1)

    if (
        isinstance(item_id, bool)
        or not isinstance(item_id, int)
        or item_id <= 0
    ):
        return jsonify({
            "error": "item_id must be a positive integer"
        }), 400

    if (
        isinstance(quantity, bool)
        or not isinstance(quantity, int)
        or quantity <= 0
    ):
        return jsonify({
            "error": "quantity must be a positive integer"
        }), 400

    # Accept a client-supplied stable key for retries.
    purchase_key = data.get("purchase_key")

    if purchase_key is None:
        purchase_key = uuid.uuid4().hex

    if (
        not isinstance(purchase_key, str)
        or not purchase_key.strip()
        or len(purchase_key) > 128
    ):
        return jsonify({
            "error": "purchase_key must be a non-empty string of at most 128 characters"
        }), 400

    purchase_key = purchase_key.strip()

    # Secondary order server forwards the same key unchanged.
    if PRIMARY_URL:
        data["purchase_key"] = purchase_key
        return forward_order(data)

    if REPLICA_URL and not REPLICATION_TOKEN:
        return jsonify({
            "error": "Order replication token is missing",
            "purchase_key": purchase_key
        }), 503

    with purchase_lock:
        try:
            # Persist the attempt before contacting Catalog.
            with closing(get_connection()) as conn, conn:
                conn.execute("""
                    INSERT INTO purchase_attempts (
                        purchase_key, item_id, quantity, state
                    )
                    VALUES (?, ?, ?, 'PENDING')
                    ON CONFLICT(purchase_key) DO NOTHING
                """, (purchase_key, item_id, quantity))

                saved = conn.execute("""
                    SELECT item_id, quantity
                    FROM purchase_attempts
                    WHERE purchase_key = ?
                """, (purchase_key,)).fetchone()

                if saved != (item_id, quantity):
                    return jsonify({
                        "error": "Purchase key already used with different values",
                        "purchase_key": purchase_key
                    }), 409

            result, status = process_purchase_attempt(purchase_key)

            if status == 200 and not sync_pending_orders():
                return jsonify({
                    "status": "success",
                    "message": result.get_json().get("message"),
                    "purchase_key": purchase_key,
                    "replication": "pending"
                }), 503

            return result, status

        except sqlite3.Error:
            app.logger.exception("Failed to process purchase")
            return jsonify({
                "error": "Failed to process purchase",
                "purchase_key": purchase_key
            }), 500


def recovery_worker():
    """Automatically retry incomplete purchases and order replication."""

    while True:
        time.sleep(RECOVERY_INTERVAL)

        if PRIMARY_URL:
            continue

        try:
            with purchase_lock:
                with closing(get_connection()) as conn:
                    pending = conn.execute("""
                        SELECT purchase_key
                        FROM purchase_attempts
                        WHERE state = 'PENDING'
                        ORDER BY rowid
                    """).fetchall()

                for (purchase_key,) in pending:
                    try:
                        process_purchase_attempt(purchase_key)
                    except Exception:
                        app.logger.exception(
                            "Could not recover purchase %s",
                            purchase_key
                        )

                if not sync_pending_orders():
                    app.logger.warning(
                        "Some orders are still waiting for replication"
                    )

        except Exception:
            app.logger.exception("Order recovery worker failed")


if __name__ == '__main__':
    init_db()

    if not PRIMARY_URL:
        Thread(
            target=recovery_worker,
            daemon=True,
            name="order-recovery"
        ).start()

    app.run(host='0.0.0.0', port=5002)
