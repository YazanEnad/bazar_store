
from flask import Flask, jsonify, request
from contextlib import closing
from uuid import uuid4
import hmac
import requests
import sqlite3
import os

app = Flask(__name__)

# Use localhost during local development.
# Docker Compose will override this with http://catalog:5001.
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


def init_db():
    with closing(sqlite3.connect(DB_FILE, timeout=10)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                status TEXT NOT NULL
            )
        """)
        columns = [row[1] for row in conn.execute("PRAGMA table_info(orders)")]
        if "order_key" not in columns:
            conn.execute("ALTER TABLE orders ADD COLUMN order_key TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS orders_key ON orders (order_key)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_orders (
                order_key TEXT PRIMARY KEY
            )
        """)


def sync_pending_orders():
    if not REPLICA_URL:
        return True

    with closing(sqlite3.connect(DB_FILE, timeout=10)) as conn:
        orders = conn.execute("""
            SELECT orders.order_key, item_id, quantity
            FROM orders JOIN pending_orders USING (order_key)
            ORDER BY orders.id
        """).fetchall()

    for order_key, item_id, quantity in orders:
        try:
            response = requests.put(
                f"{REPLICA_URL}/replication/order",
                json={"order_key": order_key, "item_id": item_id, "quantity": quantity},
                headers={"X-Replication-Token": REPLICATION_TOKEN},
                timeout=2
            )
        except requests.exceptions.RequestException:
            return False
        if response.status_code != 200:
            return False
        with closing(sqlite3.connect(DB_FILE, timeout=10)) as conn, conn:
            conn.execute("DELETE FROM pending_orders WHERE order_key = ?", (order_key,))

    return True


@app.route('/replication/order', methods=['PUT'])
def receive_order():
    token = request.headers.get("X-Replication-Token", "")
    if (not PRIMARY_URL or not REPLICATION_TOKEN
            or not hmac.compare_digest(token.encode(), REPLICATION_TOKEN.encode())):
        return jsonify({"error": "Replication request forbidden"}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "A valid order record is required"}), 400
    order_key = data.get('order_key')
    item_id = data.get('item_id')
    quantity = data.get('quantity')
    if (not isinstance(order_key, str) or not order_key
            or type(item_id) is not int or item_id <= 0
            or type(quantity) is not int or quantity <= 0):
        return jsonify({"error": "A valid order record is required"}), 400

    # Replaying a saved order only touches SQLite and never calls Catalog.
    with closing(sqlite3.connect(DB_FILE, timeout=10)) as conn, conn:
        conn.execute("""
            INSERT INTO orders (order_key, item_id, quantity, status)
            VALUES (?, ?, ?, 'SUCCESS') ON CONFLICT(order_key) DO NOTHING
        """, (order_key, item_id, quantity))
        saved = conn.execute("SELECT item_id, quantity FROM orders WHERE order_key = ?",
                             (order_key,)).fetchone()
        if saved != (item_id, quantity):
            return jsonify({"error": "Order identifier already has different values"}), 409

    return jsonify({"status": "success"})


def forward_order(data):
    try:
        response = requests.post(f"{PRIMARY_URL}/order", json=data, timeout=5)
        return jsonify(response.json()), response.status_code
    except requests.exceptions.Timeout:
        return jsonify({"error": "Primary order server timed out"}), 504
    except (requests.exceptions.RequestException, ValueError):
        return jsonify({"error": "Could not get a response from the primary order server"}), 502


@app.route('/order', methods=['POST'])
def place_order():
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "A valid JSON object is required"}), 400

    item_id = data.get('item_id')
    quantity = data.get('quantity', 1)

    # Validate input. Booleans are rejected even though bool is a Python int.
    if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id <= 0:
        return jsonify({"error": "item_id must be a positive integer"}), 400

    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        return jsonify({"error": "quantity must be a positive integer"}), 400

    if PRIMARY_URL:
        return forward_order(data)

    try:
        if REPLICA_URL and not REPLICATION_TOKEN:
            return jsonify({"error": "Order replication token is missing"}), 503
        if not sync_pending_orders():
            return jsonify({"error": "A previous order is waiting for replication"}), 503

        # Ask Catalog to check and decrease stock atomically.
        catalog_response = requests.post(
            f"{CATALOG_SERVER_URL}/purchase",
            json={
                "id": item_id,
                "quantity": quantity
            },
            timeout=5
        )

        if catalog_response.status_code in (400, 404):
            return jsonify(catalog_response.json()), catalog_response.status_code

        if catalog_response.status_code != 200:
            return jsonify({"error": "Catalog Server failed to process the purchase"}), 502

        purchase_info = catalog_response.json()
        book_title = purchase_info['title']

        # Save the successful order.
        order_key = uuid4().hex
        with closing(sqlite3.connect(DB_FILE, timeout=10)) as conn, conn:
            conn.execute(
                """
                INSERT INTO orders (order_key, item_id, quantity, status)
                VALUES (?, ?, ?, 'SUCCESS')
                """,
                (order_key, item_id, quantity)
            )
            if REPLICA_URL:
                conn.execute("INSERT INTO pending_orders (order_key) VALUES (?)", (order_key,))

        if not sync_pending_orders():
            return jsonify({"error": "Order saved locally and waiting for replication",
                            "order_key": order_key}), 503

        return jsonify({
            "status": "success",
            "message": f"Successfully ordered {quantity} copy/copies of '{book_title}'"
        }), 200

    except requests.exceptions.Timeout:
        return jsonify({"error": "Catalog Server request timed out"}), 504

    except requests.exceptions.RequestException as e:
        return jsonify({
            "error": f"Could not connect to Catalog Server: {str(e)}"
        }), 502

    except (sqlite3.Error, KeyError, ValueError) as e:
        app.logger.exception("Failed to save or process the order")
        return jsonify({"error": "Failed to process the order"}), 500


if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=5002)
