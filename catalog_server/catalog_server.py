
from contextlib import contextmanager
from flask import Flask, jsonify, request
from threading import Lock
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import hmac
import json
import sqlite3
import os
import math

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.getenv(
    "CATALOG_DB_PATH",
    os.path.join(BASE_DIR, "catalog.db")
)
PRIMARY_URL = os.getenv("CATALOG_PRIMARY_URL", "").rstrip("/")
REPLICA_URL = os.getenv("CATALOG_REPLICA_URL", "").rstrip("/")
REPLICATION_TOKEN = os.getenv("CATALOG_REPLICATION_TOKEN", "")
write_lock = Lock()


@contextmanager
def get_db_connection():
    conn = sqlite3.connect(DB_FILE, timeout=10)

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db_connection() as conn:
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                topic TEXT NOT NULL,
                price REAL NOT NULL,
                quantity INTEGER NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS pending_changes (
                version INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id INTEGER NOT NULL,
                price REAL NOT NULL,
                quantity INTEGER NOT NULL
            )
        """)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS replica_versions (
                book_id INTEGER PRIMARY KEY,
                version INTEGER NOT NULL
            )
        """)

        initial_books = [
            ("How to get a good grade in DOS in 40 minutes a day",
             "distributed systems", 40.0, 10),
            ("RPCs for Noobs", "distributed systems", 50.0, 5),
            ("Xen and the Art of Surviving Undergraduate School",
             "undergraduate school", 30.0, 8),
            ("Cooking for the Impatient Undergrad",
             "undergraduate school", 25.0, 12),
            ("How to finish Project 3 on time", "distributed systems", 35.0, 10),
            ("Why theory classes are so hard.", "undergraduate school", 30.0, 8),
            ("Spring in the Pioneer Valley", "undergraduate school", 25.0, 12)
        ]

        # Add missing books without changing the price or stock of existing books.
        for title, topic, price, quantity in initial_books:
            cursor.execute("""
                INSERT INTO books (title, topic, price, quantity)
                SELECT ?, ?, ?, ?
                WHERE NOT EXISTS (SELECT 1 FROM books WHERE title = ?)
            """, (title, topic, price, quantity, title))

def send_catalog_request(url, method, data, *, token="", timeout=5):
    outgoing = Request(url, data=json.dumps(data).encode(), method=method,
                       headers={"Content-Type": "application/json"})
    if token:
        outgoing.add_header("X-Replication-Token", token)
    try:
        with urlopen(outgoing, timeout=timeout) as response:
            return json.load(response), response.status
    except HTTPError as error:
        with error:
            try:
                return json.load(error), error.code
            except ValueError:
                return {"error": "Invalid catalog response"}, 502
    except (URLError, TimeoutError, ValueError):
        return {"error": "Could not reach the catalog server"}, 503


def queue_change(conn, item_id):
    if REPLICA_URL:
        # Store the final values in the same transaction as the book update.
        conn.execute("""
            INSERT INTO pending_changes (book_id, price, quantity)
            SELECT id, price, quantity FROM books WHERE id = ?
        """, (item_id,))


def sync_pending_changes():
    if not REPLICA_URL:
        return True

    with get_db_connection() as conn:
        changes = conn.execute("""
            SELECT version, book_id, price, quantity
            FROM pending_changes ORDER BY version
        """).fetchall()

    for version, item_id, price, quantity in changes:
        _, status = send_catalog_request(f"{REPLICA_URL}/replication/book", "PUT", {
            "version": version, "id": item_id, "price": price, "quantity": quantity
        }, token=REPLICATION_TOKEN, timeout=2)
        if status != 200:
            return False
        with get_db_connection() as conn:
            conn.execute("DELETE FROM pending_changes WHERE version = ?", (version,))

    return True


@app.route('/replication/book', methods=['PUT'])
def apply_book_change():
    token = request.headers.get("X-Replication-Token", "")
    if (not PRIMARY_URL or not REPLICATION_TOKEN
            or not hmac.compare_digest(token.encode(), REPLICATION_TOKEN.encode())):
        return jsonify({"error": "Replication request forbidden"}), 403

    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not {"version", "id", "price", "quantity"} <= data.keys():
        return jsonify({"error": "A book update with a version is required"}), 400
    if (type(data['version']) is not int or data['version'] <= 0
            or type(data['id']) is not int or data['id'] <= 0
            or type(data['quantity']) is not int or data['quantity'] < 0
            or type(data['price']) not in (int, float)
            or not math.isfinite(data['price']) or data['price'] <= 0):
        return jsonify({"error": "Invalid replicated book values"}), 400

    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        previous = conn.execute(
            "SELECT version FROM replica_versions WHERE book_id = ?", (data['id'],)
        ).fetchone()
        if previous is None or data['version'] > previous[0]:
            updated = conn.execute("""
                UPDATE books SET price = ?, quantity = ? WHERE id = ?
            """, (data['price'], data['quantity'], data['id']))
            if updated.rowcount == 0:
                return jsonify({"error": "Item not found on replica"}), 404
            conn.execute("""
                INSERT INTO replica_versions (book_id, version) VALUES (?, ?)
                ON CONFLICT(book_id) DO UPDATE SET version = excluded.version
            """, (data['id'], data['version']))

    return jsonify({"status": "success"})


@app.route('/search/<path:topic>', methods=['GET'])
def search_books(topic):
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, title
            FROM books
            WHERE LOWER(topic) = LOWER(?)
        """, (topic.strip(),))

        rows = cursor.fetchall()

    items = [{"id": row[0], "title": row[1]} for row in rows]
    return jsonify(items)


@app.route('/info/<int:item_number>', methods=['GET'])
def book_info(item_number):
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT title, quantity, price
            FROM books
            WHERE id = ?
        """, (item_number,))

        row = cursor.fetchone()

    if row:
        return jsonify({
            "title": row[0],
            "quantity": row[1],
            "price": row[2]
        })

    return jsonify({"error": "Item not found"}), 404


@app.route('/update', methods=['PUT', 'POST'])
def update_catalog():
    return process_write(save_catalog_update)


def process_write(save_change):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required"}), 400

    if PRIMARY_URL:
        body, status = send_catalog_request(PRIMARY_URL + request.path, request.method, data)
        return jsonify(body), status

    with write_lock:
        if REPLICA_URL and not REPLICATION_TOKEN:
            return jsonify({"error": "Catalog replication token is missing"}), 503
        if not sync_pending_changes():
            return jsonify({"error": "A previous catalog change is waiting for replication"}), 503

        response, status = save_change(data)
        if status == 200 and not sync_pending_changes():
            return jsonify({"error": "Catalog change saved locally and waiting for replication"}), 503
        return response, status


def save_catalog_update(data):

    item_id = data.get('id')
    price = data.get('price')
    quantity_change = data.get('quantity_change', 0)

    if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id <= 0:
        return jsonify({"error": "A valid book ID is required"}), 400

    if isinstance(quantity_change, bool) or not isinstance(quantity_change, int):
        return jsonify({"error": "quantity_change must be an integer"}), 400

    if price is not None:
        if (isinstance(price, bool)
                or not isinstance(price, (int, float))
                or not math.isfinite(price)
                or price <= 0):
            return jsonify({"error": "Price must be a positive number"}), 400

    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.cursor()

        cursor.execute("SELECT price, quantity FROM books WHERE id = ?", (item_id,))
        book = cursor.fetchone()
        if book is None:
            return jsonify({"error": "Item not found"}), 404

        new_quantity = book[1] + quantity_change
        if new_quantity < 0:
            return jsonify({"error": "Quantity cannot become negative"}), 400
        if price is not None or quantity_change != 0:
            cursor.execute("""
                UPDATE books SET price = ?, quantity = ? WHERE id = ?
            """, (book[0] if price is None else price, new_quantity, item_id))
            queue_change(conn, item_id)

    return jsonify({
        "status": "success",
        "message": "Catalog updated successfully"
    }), 200


@app.route('/purchase', methods=['POST'])
def purchase_book():
    return process_write(save_purchase)


def save_purchase(data):
    item_id = data.get('id')
    quantity = data.get('quantity')

    if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id <= 0:
        return jsonify({"error": "A valid book ID is required"}), 400

    if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity <= 0:
        return jsonify({"error": "Quantity must be a positive integer"}), 400

    with get_db_connection() as conn:
        cursor = conn.cursor()

        # This single conditional UPDATE prevents overselling.
        cursor.execute("""
            UPDATE books
            SET quantity = quantity - ?
            WHERE id = ? AND quantity >= ?
        """, (quantity, item_id, quantity))

        if cursor.rowcount == 0:
            cursor.execute(
                "SELECT id FROM books WHERE id = ?",
                (item_id,)
            )

            if cursor.fetchone() is None:
                return jsonify({"error": "Item not found"}), 404

            return jsonify({
                "error": "Out of stock or insufficient quantity"
            }), 400

        cursor.execute("""
            SELECT title, quantity
            FROM books
            WHERE id = ?
        """, (item_id,))

        title, remaining_quantity = cursor.fetchone()
        queue_change(conn, item_id)

    return jsonify({
        "status": "success",
        "title": title,
        "quantity_remaining": remaining_quantity,
        "message": "Inventory updated successfully"
    }), 200


if __name__ == '__main__':
    init_db()
    app.run(host='0.0.0.0', port=5001)
