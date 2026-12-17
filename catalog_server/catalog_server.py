
from contextlib import contextmanager
from flask import Flask, jsonify, request
from threading import Lock, Thread
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import hmac
import json
import sqlite3
import os
import math
import time

app = Flask(__name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_FILE = os.getenv(
    "CATALOG_DB_PATH",
    os.path.join(BASE_DIR, "catalog.db")
)

PRIMARY_URL = os.getenv("CATALOG_PRIMARY_URL", "").rstrip("/")
REPLICA_URL = os.getenv("CATALOG_REPLICA_URL", "").rstrip("/")
REPLICATION_TOKEN = os.getenv("CATALOG_REPLICATION_TOKEN", "")

FRONTEND_URL = os.getenv("FRONTEND_URL", "").rstrip("/")
CACHE_INVALIDATION_TOKEN = os.getenv("CACHE_INVALIDATION_TOKEN", "")

write_lock = Lock()
RECOVERY_INTERVAL = 5


@contextmanager
def get_db_connection():
    conn = sqlite3.connect(DB_FILE, timeout=10)

    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db_connection() as conn:
        conn.execute("PRAGMA journal_mode = WAL")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                topic TEXT NOT NULL,
                price REAL NOT NULL,
                quantity INTEGER NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_changes (
                version INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id INTEGER NOT NULL,
                price REAL NOT NULL,
                quantity INTEGER NOT NULL,
                cache_update_id INTEGER
            )
        """)

        columns = [
            row[1] for row in conn.execute(
                "PRAGMA table_info(pending_changes)"
            )
        ]

        if "cache_update_id" not in columns:
            conn.execute("""
                ALTER TABLE pending_changes
                ADD COLUMN cache_update_id INTEGER
            """)

        # Durable record of each cache invalidation operation.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_cache_updates (
                update_id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending'
            )
        """)

        update_columns = [
            row[1] for row in conn.execute(
                "PRAGMA table_info(pending_cache_updates)"
            )
        ]

        if "state" not in update_columns:
            conn.execute("""
                ALTER TABLE pending_cache_updates
                ADD COLUMN state TEXT NOT NULL DEFAULT 'pending'
            """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS replica_versions (
                book_id INTEGER PRIMARY KEY,
                version INTEGER NOT NULL
            )
        """)

        # Store completed purchases so retries cannot decrement stock twice.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_purchases (
                purchase_key TEXT PRIMARY KEY,
                item_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                title TEXT NOT NULL,
                quantity_remaining INTEGER NOT NULL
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
            ("How to finish Project 3 on time",
             "distributed systems", 35.0, 10),
            ("Why theory classes are so hard.",
             "undergraduate school", 30.0, 8),
            ("Spring in the Pioneer Valley",
             "undergraduate school", 25.0, 12)
        ]

        for title, topic, price, quantity in initial_books:
            conn.execute("""
                INSERT INTO books (title, topic, price, quantity)
                SELECT ?, ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM books WHERE title = ?
                )
            """, (title, topic, price, quantity, title))


def send_catalog_request(url, method, data, *, token="", timeout=5):
    outgoing = Request(
        url,
        data=json.dumps(data).encode(),
        method=method,
        headers={"Content-Type": "application/json"}
    )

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


def invalidate_cache(item_id, action, update_id):
    """Notify the frontend before or after a catalog update."""

    if not FRONTEND_URL:
        return True

    if not CACHE_INVALIDATION_TOKEN:
        return False

    url = (
        f"{FRONTEND_URL}/internal/cache/info/"
        f"{item_id}/{action}"
    )

    outgoing = Request(
        url,
        data=json.dumps({"update_id": update_id}).encode(),
        method="PUT",
        headers={
            "Content-Type": "application/json",
            "X-Cache-Token": CACHE_INVALIDATION_TOKEN
        }
    )

    try:
        with urlopen(outgoing, timeout=5) as response:
            return response.status == 204

    except (HTTPError, URLError, TimeoutError):
        app.logger.exception(
            "Cache invalidation failed: item=%s action=%s",
            item_id,
            action
        )
        return False


def create_cache_update(item_id):
    """Persist an invalidation intent before contacting the frontend."""

    with get_db_connection() as conn:
        cursor = conn.execute("""
            INSERT INTO pending_cache_updates (book_id, state)
            VALUES (?, 'pending')
        """, (item_id,))

        return cursor.lastrowid


def set_cache_update_state(update_id, state):
    with get_db_connection() as conn:
        conn.execute("""
            UPDATE pending_cache_updates
            SET state = ?
            WHERE update_id = ?
        """, (state, update_id))


def queue_change(conn, item_id, cache_update_id):
    if REPLICA_URL:
        conn.execute("""
            INSERT INTO pending_changes
                (book_id, price, quantity, cache_update_id)
            SELECT id, price, quantity, ?
            FROM books
            WHERE id = ?
        """, (cache_update_id, item_id))


def replicate_change(version, item_id, price, quantity):
    if not REPLICA_URL:
        return False

    _, status = send_catalog_request(
        f"{REPLICA_URL}/replication/book",
        "PUT",
        {
            "version": version,
            "id": item_id,
            "price": price,
            "quantity": quantity
        },
        token=REPLICATION_TOKEN,
        timeout=2
    )

    return status == 200


def sync_pending_changes():
    """
    Recover pending replication and cache invalidations.

    Caller must hold write_lock.
    """

    # Handle old/orphaned records without a matching cache update intent.
    with get_db_connection() as conn:
        legacy_changes = conn.execute("""
            SELECT pc.version, pc.book_id, pc.price, pc.quantity
            FROM pending_changes pc
            LEFT JOIN pending_cache_updates pcu
                ON pc.cache_update_id = pcu.update_id
            WHERE pc.cache_update_id IS NULL
               OR pcu.update_id IS NULL
            ORDER BY pc.version
        """).fetchall()

    for version, item_id, price, quantity in legacy_changes:
        if not replicate_change(version, item_id, price, quantity):
            return False

        with get_db_connection() as conn:
            conn.execute(
                "DELETE FROM pending_changes WHERE version = ?",
                (version,)
            )

    # Process durable invalidation intents.
    with get_db_connection() as conn:
        updates = conn.execute("""
            SELECT update_id, book_id, state
            FROM pending_cache_updates
            ORDER BY update_id
        """).fetchall()

    for update_id, item_id, state in updates:

        # Replay BEGIN to restore frontend state after a restart.
        if not invalidate_cache(item_id, "begin", update_id):
            return False

        if state == "committed":

            with get_db_connection() as conn:
                changes = conn.execute("""
                    SELECT version, book_id, price, quantity
                    FROM pending_changes
                    WHERE cache_update_id = ?
                    ORDER BY version
                """, (update_id,)).fetchall()

            for version, book_id, price, quantity in changes:
                if not replicate_change(
                    version, book_id, price, quantity
                ):
                    return False

        # Pending means the database write did not commit.
        # Committed means replication has completed.
        if not invalidate_cache(item_id, "end", update_id):
            return False

        with get_db_connection() as conn:
            conn.execute("""
                DELETE FROM pending_changes
                WHERE cache_update_id = ?
            """, (update_id,))

            conn.execute("""
                DELETE FROM pending_cache_updates
                WHERE update_id = ?
            """, (update_id,))

    return True


def recovery_worker():
    """Retry incomplete work periodically without new client requests."""

    while True:
        time.sleep(RECOVERY_INTERVAL)

        # Only the primary catalog owns replication and invalidation.
        if PRIMARY_URL:
            continue

        try:
            with write_lock:
                if not sync_pending_changes():
                    app.logger.warning(
                        "Catalog recovery still has pending operations"
                    )
        except Exception:
            app.logger.exception("Catalog recovery worker failed")


@app.route('/replication/book', methods=['PUT'])
def apply_book_change():
    token = request.headers.get("X-Replication-Token", "")

    if (
        not PRIMARY_URL
        or not REPLICATION_TOKEN
        or not hmac.compare_digest(
            token.encode(),
            REPLICATION_TOKEN.encode()
        )
    ):
        return jsonify({"error": "Replication request forbidden"}), 403

    data = request.get_json(silent=True)

    if (
        not isinstance(data, dict)
        or not {"version", "id", "price", "quantity"} <= data.keys()
    ):
        return jsonify({
            "error": "A book update with a version is required"
        }), 400

    if (
        type(data["version"]) is not int
        or data["version"] <= 0
        or type(data["id"]) is not int
        or data["id"] <= 0
        or type(data["quantity"]) is not int
        or data["quantity"] < 0
        or type(data["price"]) not in (int, float)
        or not math.isfinite(data["price"])
        or data["price"] <= 0
    ):
        return jsonify({"error": "Invalid replicated book values"}), 400

    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")

        previous = conn.execute(
            "SELECT version FROM replica_versions WHERE book_id = ?",
            (data["id"],)
        ).fetchone()

        if previous is None or data["version"] > previous[0]:
            updated = conn.execute("""
                UPDATE books
                SET price = ?, quantity = ?
                WHERE id = ?
            """, (
                data["price"],
                data["quantity"],
                data["id"]
            ))

            if updated.rowcount == 0:
                return jsonify({
                    "error": "Item not found on replica"
                }), 404

            conn.execute("""
                INSERT INTO replica_versions (book_id, version)
                VALUES (?, ?)
                ON CONFLICT(book_id)
                DO UPDATE SET version = excluded.version
            """, (data["id"], data["version"]))

    return jsonify({"status": "success"})


@app.route('/search/<path:topic>', methods=['GET'])
def search_books(topic):
    with get_db_connection() as conn:
        rows = conn.execute("""
            SELECT id, title
            FROM books
            WHERE LOWER(topic) = LOWER(?)
        """, (topic.strip(),)).fetchall()

    return jsonify([
        {"id": row[0], "title": row[1]}
        for row in rows
    ])


@app.route('/info/<int:item_number>', methods=['GET'])
def book_info(item_number):
    with get_db_connection() as conn:
        row = conn.execute("""
            SELECT title, quantity, price
            FROM books
            WHERE id = ?
        """, (item_number,)).fetchone()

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


@app.route('/purchase', methods=['POST'])
def purchase_book():
    return process_write(save_purchase)


def process_write(save_change):
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required"}), 400

    # Secondary writes are forwarded to the primary.
    if PRIMARY_URL:
        body, status = send_catalog_request(
            PRIMARY_URL + request.path,
            request.method,
            data
        )
        return jsonify(body), status

    with write_lock:
        if REPLICA_URL and not REPLICATION_TOKEN:
            return jsonify({
                "error": "Catalog replication token is missing"
            }), 503

        if FRONTEND_URL and not CACHE_INVALIDATION_TOKEN:
            return jsonify({
                "error": "Cache invalidation token is missing"
            }), 503

        # Finish previous work before accepting another write.
        if not sync_pending_changes():
            return jsonify({
                "error": "A previous catalog operation is still pending"
            }), 503

        item_id = data.get("id")

        if type(item_id) is not int or item_id <= 0:
            return save_change(data)

        # Persist invalidation intent before BEGIN.
        update_id = create_cache_update(item_id)

        if not invalidate_cache(item_id, "begin", update_id):
            return jsonify({
                "error": "Could not invalidate frontend cache; retry pending"
            }), 503

        response, status = save_change(data, update_id)

        if status != 200:
            set_cache_update_state(update_id, "release")

            if not sync_pending_changes():
                return jsonify({
                    "error": "Write failed; cache release is pending"
                }), 503

            return response, status

        # The successful database transaction marks the intent committed.
        if not sync_pending_changes():
            return jsonify({
                "error": "Catalog updated locally; recovery is pending"
            }), 503

        return response, status


def save_catalog_update(data, cache_update_id=None):
    item_id = data.get("id")
    price = data.get("price")
    quantity_change = data.get("quantity_change", 0)

    if (
        isinstance(item_id, bool)
        or not isinstance(item_id, int)
        or item_id <= 0
    ):
        return jsonify({"error": "A valid book ID is required"}), 400

    if (
        isinstance(quantity_change, bool)
        or not isinstance(quantity_change, int)
    ):
        return jsonify({
            "error": "quantity_change must be an integer"
        }), 400

    if price is not None:
        if (
            isinstance(price, bool)
            or not isinstance(price, (int, float))
            or not math.isfinite(price)
            or price <= 0
        ):
            return jsonify({
                "error": "Price must be a positive number"
            }), 400

    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")

        book = conn.execute(
            "SELECT price, quantity FROM books WHERE id = ?",
            (item_id,)
        ).fetchone()

        if book is None:
            return jsonify({"error": "Item not found"}), 404

        new_quantity = book[1] + quantity_change

        if new_quantity < 0:
            return jsonify({
                "error": "Quantity cannot become negative"
            }), 400

        if price is not None or quantity_change != 0:
            conn.execute("""
                UPDATE books
                SET price = ?, quantity = ?
                WHERE id = ?
            """, (
                book[0] if price is None else price,
                new_quantity,
                item_id
            ))

            queue_change(conn, item_id, cache_update_id)

        if cache_update_id is not None:
            conn.execute("""
                UPDATE pending_cache_updates
                SET state = 'committed'
                WHERE update_id = ?
            """, (cache_update_id,))

    return jsonify({
        "status": "success",
        "message": "Catalog updated successfully"
    }), 200


def save_purchase(data, cache_update_id=None):
    item_id = data.get("id")
    quantity = data.get("quantity")
    purchase_key = data.get("purchase_key")

    if (
        isinstance(item_id, bool)
        or not isinstance(item_id, int)
        or item_id <= 0
    ):
        return jsonify({"error": "A valid book ID is required"}), 400

    if (
        isinstance(quantity, bool)
        or not isinstance(quantity, int)
        or quantity <= 0
    ):
        return jsonify({
            "error": "Quantity must be a positive integer"
        }), 400

    if (
        not isinstance(purchase_key, str)
        or not purchase_key.strip()
        or len(purchase_key) > 128
    ):
        return jsonify({
            "error": "A valid purchase_key is required"
        }), 400

    purchase_key = purchase_key.strip()

    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")

        # Check whether this request was already processed.
        previous = conn.execute("""
            SELECT item_id, quantity, title, quantity_remaining
            FROM processed_purchases
            WHERE purchase_key = ?
        """, (purchase_key,)).fetchone()

        if previous:
            # A key must never be reused for a different purchase.
            if previous[0] != item_id or previous[1] != quantity:
                return jsonify({
                    "error": "Purchase key already used with different values"
                }), 409

            # Return the original result without decrementing stock again.
            return jsonify({
                "status": "success",
                "title": previous[2],
                "quantity_remaining": previous[3],
                "message": "Purchase already processed"
            }), 200

        cursor = conn.execute("""
            UPDATE books
            SET quantity = quantity - ?
            WHERE id = ? AND quantity >= ?
        """, (quantity, item_id, quantity))

        if cursor.rowcount == 0:
            exists = conn.execute(
                "SELECT id FROM books WHERE id = ?",
                (item_id,)
            ).fetchone()

            if exists is None:
                return jsonify({"error": "Item not found"}), 404

            return jsonify({
                "error": "Out of stock or insufficient quantity"
            }), 400

        title, remaining_quantity = conn.execute("""
            SELECT title, quantity
            FROM books
            WHERE id = ?
        """, (item_id,)).fetchone()

        # Record the key and stock change in the same transaction.
        conn.execute("""
            INSERT INTO processed_purchases (
                purchase_key,
                item_id,
                quantity,
                title,
                quantity_remaining
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            purchase_key,
            item_id,
            quantity,
            title,
            remaining_quantity
        ))

        queue_change(conn, item_id, cache_update_id)

        if cache_update_id is not None:
            conn.execute("""
                UPDATE pending_cache_updates
                SET state = 'committed'
                WHERE update_id = ?
            """, (cache_update_id,))

    return jsonify({
        "status": "success",
        "title": title,
        "quantity_remaining": remaining_quantity,
        "message": "Inventory updated successfully"
    }), 200


if __name__ == '__main__':
    init_db()

    if not PRIMARY_URL:
        Thread(
            target=recovery_worker,
            daemon=True,
            name="catalog-recovery"
        ).start()

    app.run(host='0.0.0.0', port=5001)
