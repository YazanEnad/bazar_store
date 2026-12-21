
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

# Initialize the Flask application.
app = Flask(__name__)

# Catalog service URL.
# The order service communicates with the catalog to process purchases
# and update book inventory.
CATALOG_SERVER_URL = os.getenv(
    "CATALOG_SERVER_URL",
    "http://127.0.0.1:5001"
).rstrip("/")

# Get the directory containing this Python file.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Configure the SQLite database location.
# ORDER_DB_PATH can override the default database location.
DB_FILE = os.getenv(
    "ORDER_DB_PATH",
    os.path.join(BASE_DIR, "orders.db")
)

# Primary/replica configuration.
# PRIMARY_URL is empty when this instance is the primary order server.
# Secondary instances forward incoming order requests to the primary.
PRIMARY_URL = os.getenv("ORDER_PRIMARY_URL", "").rstrip("/")
REPLICA_URL = os.getenv("ORDER_REPLICA_URL", "").rstrip("/")
REPLICATION_TOKEN = os.getenv("ORDER_REPLICATION_TOKEN", "")

# Time interval between automatic recovery attempts, in seconds.
RECOVERY_INTERVAL = 5

# Lock used to serialize purchase processing on the primary order server.
# This prevents concurrent requests from interfering with the same
# purchase attempt or its recovery process.
purchase_lock = Lock()


# ========================= DATABASE CONNECTION =========================

# Open and configure an SQLite database connection.
# The busy timeout allows SQLite to wait for another transaction
# to release its database lock instead of failing immediately.
def get_connection():
    conn = sqlite3.connect(DB_FILE, timeout=10)
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


# ========================= DATABASE INITIALIZATION =========================

# Initialize the database tables required by the order service.
# Existing tables and records are preserved when the application restarts.
def init_db():

    # closing() ensures the connection is closed automatically.
    # The connection context manager commits successful transactions
    # and rolls back transactions when an exception occurs.
    with closing(get_connection()) as conn, conn:

        # Main orders table.
        # Stores successfully processed purchases.
        #
        # order_key is a unique identifier used to prevent
        # duplicate order records.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                status TEXT NOT NULL,
                order_key TEXT
            )
        """)

        # Inspect the existing table structure to support older databases.
        columns = [
            row[1] for row in conn.execute(
                "PRAGMA table_info(orders)"
            )
        ]

        # Add order_key if it does not exist in an older database version.
        if "order_key" not in columns:
            conn.execute(
                "ALTER TABLE orders ADD COLUMN order_key TEXT"
            )

        # Ensure every non-null order key is unique.
        # This provides an additional layer of protection against
        # duplicate order records.
        conn.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS orders_key
            ON orders (order_key)
        """)

        # Persistent queue of orders waiting to be replicated
        # to the secondary order server.
        # Once replication succeeds, the corresponding record is deleted.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_orders (
                order_key TEXT PRIMARY KEY
            )
        """)

        # Persist purchase requests before contacting the Catalog service.
        #
        # purchase_key: Unique identifier for the purchase attempt.
        # item_id: Book being purchased.
        # quantity: Requested purchase quantity.
        # state: Current processing state (PENDING, SUCCESS, or FAILED).
        # title: Book title returned after successful processing.
        # response_json: Stored response for previously processed attempts.
        #
        # This table allows the service to recover incomplete purchases
        # after crashes, restarts, or temporary network failures.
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


# ========================= ORDER REPLICATION =========================

# Synchronize locally saved orders with the secondary order replica.
#
# This function:
#   1. Retrieves orders waiting for replication.
#   2. Sends each order to the replica.
#   3. Authenticates the replication request.
#   4. Removes the pending record after successful replication.
#
# Failed replication attempts remain in the database
# and can be retried later.
def sync_pending_orders():
    """Send locally saved orders to the secondary order replica."""

    # Replication is unnecessary when no replica is configured.
    if not REPLICA_URL:
        return True

    # Do not send unauthenticated replication requests.
    if not REPLICATION_TOKEN:
        return False

    # Retrieve all orders that have not yet been replicated.
    with closing(get_connection()) as conn:
        orders = conn.execute("""
            SELECT orders.order_key, item_id, quantity
            FROM orders
            JOIN pending_orders USING (order_key)
            ORDER BY orders.id
        """).fetchall()

    # Process pending orders one by one.
    for order_key, item_id, quantity in orders:

        try:
            # Send the order to the replica using an HTTP PUT request.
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
            # Stop synchronization if the replica cannot be reached.
            # The current and remaining orders stay in the pending queue.
            return False

        # Consider replication successful only when HTTP 200 is returned.
        if response.status_code != 200:
            return False

        # Remove the order from the pending queue after successful replication.
        # This deletion is performed in a database transaction.
        with closing(get_connection()) as conn, conn:
            conn.execute("""
                DELETE FROM pending_orders
                WHERE order_key = ?
            """, (order_key,))

    # All pending orders have been replicated successfully.
    return True


# ========================= REPLICA API =========================

# Endpoint used by the primary order server to replicate completed orders.
#
# Responsibilities:
#   - Authenticate incoming replication requests.
#   - Validate order information.
#   - Insert the replicated order into the local database.
#   - Prevent duplicate records using the unique order_key.
#
# The endpoint is available only on a configured secondary instance.
@app.route('/replication/order', methods=['PUT'])
def receive_order():

    # Read the replication authentication token from the request headers.
    token = request.headers.get("X-Replication-Token", "")

    # Verify that this instance is a replica and that the supplied
    # authentication token matches the configured token.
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

    # Read the incoming JSON order record.
    data = request.get_json(silent=True)

    # Reject requests that do not contain a JSON object.
    if not isinstance(data, dict):
        return jsonify({
            "error": "A valid order record is required"
        }), 400

    # Extract the order information.
    order_key = data.get("order_key")
    item_id = data.get("item_id")
    quantity = data.get("quantity")

    # Validate the order identifier, book ID, and quantity.
    # type() checks ensure that booleans are not accepted as integers.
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

    # Idempotent replication:
    # Receiving the same order multiple times must not create
    # duplicate records on the replica.
    with closing(get_connection()) as conn, conn:

        # Insert the order if it does not already exist.
        # ON CONFLICT DO NOTHING makes repeated replication requests safe.
        conn.execute("""
            INSERT INTO orders (
                order_key, item_id, quantity, status
            )
            VALUES (?, ?, ?, 'SUCCESS')
            ON CONFLICT(order_key) DO NOTHING
        """, (order_key, item_id, quantity))

        # Retrieve the saved record to verify that the existing order
        # has the same item ID and quantity as the incoming request.
        saved = conn.execute("""
            SELECT item_id, quantity
            FROM orders
            WHERE order_key = ?
        """, (order_key,)).fetchone()

        # Reject reuse of an existing order key with different values.
        if saved != (item_id, quantity):
            return jsonify({
                "error": "Order identifier already has different values"
            }), 409

    # Confirm successful replication.
    return jsonify({"status": "success"}), 200


# ========================= PRIMARY COMMUNICATION =========================

# Forward order requests from a secondary order server to the primary.
# The original purchase key is preserved so that retries remain idempotent.
def forward_order(data):
    """Forward secondary requests to the primary order server."""

    try:
        # Send the purchase request to the primary order server.
        response = requests.post(
            f"{PRIMARY_URL}/order",
            json=data,
            timeout=10
        )

        # Parse the primary server's JSON response.
        try:
            result = response.json()
        except ValueError:
            return jsonify({
                "error": "Invalid response from primary order server"
            }), 502

        # Return the primary response and preserve its HTTP status code.
        return jsonify(result), response.status_code

    except requests.exceptions.Timeout:
        # The primary did not respond within the allowed time.
        # Include the purchase key so the client can retry
        # using the same identifier.
        return jsonify({
            "error": "Primary order server timed out",
            "purchase_key": data.get("purchase_key")
        }), 504

    except requests.exceptions.RequestException:
        # Handle connection failures and other network errors.
        app.logger.exception("Could not contact primary order server")

        return jsonify({
            "error": "Could not contact primary order server",
            "purchase_key": data.get("purchase_key")
        }), 502


# ========================= PURCHASE PROCESSING =========================

# Process or resume a purchase using its persistent idempotency key.
#
# The purchase key connects the order service's purchase attempt
# to the corresponding purchase request in the Catalog service.
#
# Possible states:
#   PENDING: The purchase is not yet confirmed.
#   SUCCESS: The purchase has been completed successfully.
#   FAILED: A permanent business error occurred.
#
# A retry always sends the same purchase key to Catalog.
# This prevents inventory from being decremented multiple times.
def process_purchase_attempt(purchase_key):
    """
    Process or resume a purchase using its persistent idempotency key.

    A retry always sends the same key to Catalog. Catalog therefore
    returns the original result instead of decrementing stock again.
    """

    # Retrieve the persisted purchase attempt.
    with closing(get_connection()) as conn:
        attempt = conn.execute("""
            SELECT item_id, quantity, state, title, response_json
            FROM purchase_attempts
            WHERE purchase_key = ?
        """, (purchase_key,)).fetchone()

    # Reject requests for nonexistent purchase attempts.
    if attempt is None:
        return jsonify({"error": "Purchase request not found"}), 404

    # Extract the saved purchase information.
    item_id, quantity, state, title, response_json = attempt

    # --------------------------------------------------
    # 1. Purchase already completed successfully.
    # --------------------------------------------------
    # Return the original result without contacting Catalog again.
    # This prevents duplicate inventory deductions.
    if state == "SUCCESS":
        return jsonify({
            "status": "success",
            "message": f"Successfully ordered {quantity} copy/copies of '{title}'",
            "purchase_key": purchase_key
        }), 200

    # --------------------------------------------------
    # 2. Purchase permanently failed.
    # --------------------------------------------------
    # Return the previously stored error response.
    # Repeated requests with the same key receive the same failure.
    if state == "FAILED":
        result = json.loads(response_json or "{}")
        result["purchase_key"] = purchase_key
        return jsonify(result), result.get("http_status", 400)

    # --------------------------------------------------
    # 3. Purchase is still pending.
    # --------------------------------------------------
    # Contact Catalog using the original purchase key.
    # Catalog uses this key to prevent processing the same purchase twice.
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
        # The request may have reached Catalog even if the connection failed.
        # Therefore, the purchase outcome is potentially unknown.
        #
        # Keep the state as PENDING and retry using the same key.
        # Never generate a new key for this purchase attempt.
        return jsonify({
            "error": "Catalog request failed; purchase can be retried",
            "purchase_key": purchase_key,
            "status": "pending"
        }), 503

    # Parse the response returned by Catalog.
    try:
        purchase_info = catalog_response.json()
    except ValueError:
        # An invalid response does not prove that the purchase failed.
        # Keep the attempt pending so it can be safely retried.
        return jsonify({
            "error": "Invalid Catalog response; purchase can be retried",
            "purchase_key": purchase_key,
            "status": "pending"
        }), 503

    # --------------------------------------------------
    # 4. Handle permanent business failures.
    # --------------------------------------------------
    # HTTP 400, 404, and 409 represent definitive failures
    # such as insufficient stock, missing books, or conflicting keys.
    if catalog_response.status_code in (400, 404, 409):

        # Save the original HTTP status in the response data.
        purchase_info["http_status"] = catalog_response.status_code

        # Persist the failure so subsequent retries return the same result.
        with closing(get_connection()) as conn, conn:
            conn.execute("""
                UPDATE purchase_attempts
                SET state = 'FAILED', response_json = ?
                WHERE purchase_key = ?
            """, (json.dumps(purchase_info), purchase_key))

        # Include the purchase key in the returned response.
        purchase_info["purchase_key"] = purchase_key

        return jsonify(purchase_info), catalog_response.status_code

    # --------------------------------------------------
    # 5. Handle uncertain server-side failures.
    # --------------------------------------------------
    # A server error may occur after Catalog committed the purchase
    # but before the response reached this service.
    # Keep the purchase PENDING so a retry can retrieve the original result.
    if catalog_response.status_code != 200:
        return jsonify({
            "error": "Catalog could not confirm the purchase",
            "purchase_key": purchase_key,
            "status": "pending"
        }), 503

    # Extract and validate the book title returned by Catalog.
    book_title = purchase_info.get("title")

    if not isinstance(book_title, str):
        return jsonify({
            "error": "Catalog returned an invalid purchase result",
            "purchase_key": purchase_key,
            "status": "pending"
        }), 503

    # --------------------------------------------------
    # 6. Save the successful order locally.
    # --------------------------------------------------
    # Insert the order and mark the purchase attempt as successful
    # within one database transaction.
    #
    # The purchase key is also used as the unique order key.
    with closing(get_connection()) as conn, conn:

        # Acquire an immediate write transaction.
        conn.execute("BEGIN IMMEDIATE")

        # Insert the successful order if it does not already exist.
        conn.execute("""
            INSERT INTO orders (
                order_key, item_id, quantity, status
            )
            VALUES (?, ?, ?, 'SUCCESS')
            ON CONFLICT(order_key) DO NOTHING
        """, (purchase_key, item_id, quantity))

        # Verify that the existing order matches this purchase.
        saved = conn.execute("""
            SELECT item_id, quantity
            FROM orders
            WHERE order_key = ?
        """, (purchase_key,)).fetchone()

        # Reject conflicting data associated with the same purchase key.
        if saved != (item_id, quantity):
            raise sqlite3.IntegrityError(
                "Purchase key conflicts with an existing order"
            )

        # If replication is enabled, add the order to the persistent queue.
        # The background recovery worker will retry it until replication succeeds.
        if REPLICA_URL:
            conn.execute("""
                INSERT OR IGNORE INTO pending_orders (order_key)
                VALUES (?)
            """, (purchase_key,))

        # Mark the purchase attempt as successful.
        # Save the book title and original Catalog response for future retries.
        conn.execute("""
            UPDATE purchase_attempts
            SET state = 'SUCCESS', title = ?, response_json = ?
            WHERE purchase_key = ?
        """, (
            book_title,
            json.dumps(purchase_info),
            purchase_key
        ))

    # Return the final successful purchase response.
    return jsonify({
        "status": "success",
        "message": f"Successfully ordered {quantity} copy/copies of '{book_title}'",
        "purchase_key": purchase_key
    }), 200


# ========================= ORDER API =========================

# Main endpoint for receiving customer purchase requests.
#
# Responsibilities:
#   - Validate the requested book and quantity.
#   - Generate or validate a purchase key.
#   - Forward requests to the primary when running as a secondary.
#   - Persist purchase attempts before contacting Catalog.
#   - Process the purchase and synchronize successful orders.
#
# The purchase lock serializes purchase processing on the primary.
@app.route('/order', methods=['POST'])
def place_order():

    # Read the incoming JSON request.
    data = request.get_json(silent=True)

    # Reject requests without a valid JSON object.
    if not isinstance(data, dict):
        return jsonify({
            "error": "A valid JSON object is required"
        }), 400

    # Extract the book ID and requested quantity.
    item_id = data.get("item_id")
    quantity = data.get("quantity", 1)

    # Validate the book ID.
    # Booleans are explicitly rejected even though bool is a subclass of int.
    if (
        isinstance(item_id, bool)
        or not isinstance(item_id, int)
        or item_id <= 0
    ):
        return jsonify({
            "error": "item_id must be a positive integer"
        }), 400

    # Validate the requested purchase quantity.
    if (
        isinstance(quantity, bool)
        or not isinstance(quantity, int)
        or quantity <= 0
    ):
        return jsonify({
            "error": "quantity must be a positive integer"
        }), 400

    # --------------------------------------------------
    # Generate or validate the purchase identifier.
    # --------------------------------------------------
    # Accept a client-supplied stable key for retries.
    purchase_key = data.get("purchase_key")

    # Generate a UUID-based key if the client did not provide one.
    if purchase_key is None:
        purchase_key = uuid.uuid4().hex

    # Ensure that the key is a non-empty string with a maximum length of 128.
    if (
        not isinstance(purchase_key, str)
        or not purchase_key.strip()
        or len(purchase_key) > 128
    ):
        return jsonify({
            "error": "purchase_key must be a non-empty string of at most 128 characters"
        }), 400

    # Remove leading and trailing whitespace.
    purchase_key = purchase_key.strip()

    # --------------------------------------------------
    # Forward requests received by a secondary instance.
    # --------------------------------------------------
    # The same purchase key is forwarded unchanged to the primary.
    # This preserves idempotency across multiple order server instances.
    if PRIMARY_URL:
        data["purchase_key"] = purchase_key
        return forward_order(data)

    # The primary cannot replicate orders without an authentication token.
    if REPLICA_URL and not REPLICATION_TOKEN:
        return jsonify({
            "error": "Order replication token is missing",
            "purchase_key": purchase_key
        }), 503

    # Serialize purchase processing on the primary server.
    with purchase_lock:
        try:

            # --------------------------------------------------
            # Persist the purchase attempt before contacting Catalog.
            # --------------------------------------------------
            # This ensures that the service can recover the operation
            # if it crashes or loses communication with Catalog.
            with closing(get_connection()) as conn, conn:
                conn.execute("""
                    INSERT INTO purchase_attempts (
                        purchase_key, item_id, quantity, state
                    )
                    VALUES (?, ?, ?, 'PENDING')
                    ON CONFLICT(purchase_key) DO NOTHING
                """, (purchase_key, item_id, quantity))

                # Retrieve the saved item ID and quantity.
                # This also checks whether an existing key was reused
                # with different purchase information.
                saved = conn.execute("""
                    SELECT item_id, quantity
                    FROM purchase_attempts
                    WHERE purchase_key = ?
                """, (purchase_key,)).fetchone()

                # Reject a purchase key associated with different values.
                if saved != (item_id, quantity):
                    return jsonify({
                        "error": "Purchase key already used with different values",
                        "purchase_key": purchase_key
                    }), 409

            # Process the purchase or resume an existing attempt.
            result, status = process_purchase_attempt(purchase_key)

            # If the purchase succeeded, attempt to replicate the order.
            # The order remains in the pending queue if replication fails.
            if status == 200 and not sync_pending_orders():
                return jsonify({
                    "status": "success",
                    "message": result.get_json().get("message"),
                    "purchase_key": purchase_key,
                    "replication": "pending"
                }), 503

            return result, status

        except sqlite3.Error:
            # Handle database errors during purchase processing.
            app.logger.exception("Failed to process purchase")
            return jsonify({
                "error": "Failed to process purchase",
                "purchase_key": purchase_key
            }), 500


# ========================= AUTOMATIC RECOVERY =========================

# Background worker responsible for recovering incomplete purchases
# and replicating successful orders.
#
# It operates independently of incoming client requests.
# This allows the service to retry unfinished operations automatically.
def recovery_worker():
    """Automatically retry incomplete purchases and order replication."""

    while True:

        # Wait before starting the next recovery cycle.
        time.sleep(RECOVERY_INTERVAL)

        # Only the primary order server manages purchase recovery.
        if PRIMARY_URL:
            continue

        try:
            # Prevent recovery operations from running concurrently
            # with new purchase requests.
            with purchase_lock:

                # Retrieve all purchase attempts still marked as PENDING.
                with closing(get_connection()) as conn:
                    pending = conn.execute("""
                        SELECT purchase_key
                        FROM purchase_attempts
                        WHERE state = 'PENDING'
                        ORDER BY rowid
                    """).fetchall()

                # Retry every incomplete purchase using its original key.
                for (purchase_key,) in pending:
                    try:
                        process_purchase_attempt(purchase_key)

                    except Exception:
                        # Log individual purchase failures and continue
                        # processing other pending attempts.
                        app.logger.exception(
                            "Could not recover purchase %s",
                            purchase_key
                        )

                # Retry replication of successfully processed orders.
                if not sync_pending_orders():
                    app.logger.warning(
                        "Some orders are still waiting for replication"
                    )

        except Exception:
            # Log unexpected recovery worker errors.
            # The loop continues and attempts recovery again later.
            app.logger.exception("Order recovery worker failed")


# ========================= APPLICATION ENTRY POINT =========================

if __name__ == '__main__':

    # Initialize the database and create the required tables.
    init_db()

    # Only the primary order server starts the recovery worker.
    # The daemon thread automatically terminates when the main process exits.
    if not PRIMARY_URL:
        Thread(
            target=recovery_worker,
            daemon=True,
            name="order-recovery"
        ).start()

    # Start the Flask order service on port 5002.
    # Binding to 0.0.0.0 allows connections from other machines
    # and Docker containers, not only localhost.
    app.run(host='0.0.0.0', port=5002)
