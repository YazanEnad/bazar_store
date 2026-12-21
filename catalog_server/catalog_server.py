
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

# Initialize the Flask application.
app = Flask(__name__)

# Get the directory containing this Python file.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Configure the SQLite database location.
# The path can be overridden using the CATALOG_DB_PATH environment variable.
DB_FILE = os.getenv(
    "CATALOG_DB_PATH",
    os.path.join(BASE_DIR, "catalog.db")
)

# Primary/replica configuration.
# PRIMARY_URL is empty when this instance acts as the primary catalog.
# If configured, this instance forwards write operations to the primary.
PRIMARY_URL = os.getenv("CATALOG_PRIMARY_URL", "").rstrip("/")
REPLICA_URL = os.getenv("CATALOG_REPLICA_URL", "").rstrip("/")
REPLICATION_TOKEN = os.getenv("CATALOG_REPLICATION_TOKEN", "")

# Frontend gateway configuration for cache invalidation.
FRONTEND_URL = os.getenv("FRONTEND_URL", "").rstrip("/")
CACHE_INVALIDATION_TOKEN = os.getenv("CACHE_INVALIDATION_TOKEN", "")

# Lock used to serialize write operations and recovery operations.
# This prevents multiple threads from performing conflicting writes
# or replication recovery operations simultaneously.
write_lock = Lock()

# Interval between automatic recovery attempts, in seconds.
RECOVERY_INTERVAL = 5


# ========================= DATABASE CONNECTION =========================

# Context manager responsible for managing SQLite connections.
#
# It automatically:
#   1. Opens a database connection.
#   2. Configures the SQLite busy timeout.
#   3. Commits the transaction if everything succeeds.
#   4. Rolls back the transaction if an exception occurs.
#   5. Closes the connection in all cases.
#
# Using a context manager ensures consistent transaction handling
# throughout the application.
@contextmanager
def get_db_connection():
    conn = sqlite3.connect(DB_FILE, timeout=10)

    try:
        # Wait up to 10 seconds if another connection is locking the database.
        conn.execute("PRAGMA busy_timeout = 10000")

        yield conn

        # Commit all successful database operations.
        conn.commit()

    except Exception:
        # Undo database changes if an error occurs.
        conn.rollback()
        raise

    finally:
        # Always release the database connection.
        conn.close()


# ========================= DATABASE INITIALIZATION =========================

# Create the required database tables and insert initial book records.
# CREATE TABLE IF NOT EXISTS ensures that existing databases are preserved.
def init_db():
    with get_db_connection() as conn:

        # Enable Write-Ahead Logging (WAL).
        # WAL improves concurrency by allowing readers and writers
        # to operate more efficiently at the same time.
        conn.execute("PRAGMA journal_mode = WAL")

        # Main catalog table containing book information and inventory.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS books (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                topic TEXT NOT NULL,
                price REAL NOT NULL,
                quantity INTEGER NOT NULL
            )
        """)

        # Persistent queue of changes waiting to be replicated.
        # Each change receives an automatically generated version number.
        # The cache_update_id connects a replication operation
        # to its corresponding cache invalidation operation.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_changes (
                version INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id INTEGER NOT NULL,
                price REAL NOT NULL,
                quantity INTEGER NOT NULL,
                cache_update_id INTEGER
            )
        """)

        # Read existing columns to support database schema migration.
        columns = [
            row[1] for row in conn.execute(
                "PRAGMA table_info(pending_changes)"
            )
        ]

        # Add cache_update_id to older database versions if it is missing.
        if "cache_update_id" not in columns:
            conn.execute("""
                ALTER TABLE pending_changes
                ADD COLUMN cache_update_id INTEGER
            """)

        # Durable record of each cache invalidation operation.
        # This table allows incomplete operations to be recovered
        # even if the application crashes or restarts.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_cache_updates (
                update_id INTEGER PRIMARY KEY AUTOINCREMENT,
                book_id INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending'
            )
        """)

        # Check whether the state column exists in older database versions.
        update_columns = [
            row[1] for row in conn.execute(
                "PRAGMA table_info(pending_cache_updates)"
            )
        ]

        # Migrate the table if the state column is missing.
        if "state" not in update_columns:
            conn.execute("""
                ALTER TABLE pending_cache_updates
                ADD COLUMN state TEXT NOT NULL DEFAULT 'pending'
            """)

        # Track the latest replicated version of each book.
        # This prevents replicas from applying outdated updates.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS replica_versions (
                book_id INTEGER PRIMARY KEY,
                version INTEGER NOT NULL
            )
        """)

        # Store completed purchases to support idempotency.
        # A repeated purchase request with the same purchase_key
        # must not decrement the inventory more than once.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS processed_purchases (
                purchase_key TEXT PRIMARY KEY,
                item_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL,
                title TEXT NOT NULL,
                quantity_remaining INTEGER NOT NULL
            )
        """)

        # Initial catalog data inserted when the database is empty.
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

        # Insert each initial book only if its title does not already exist.
        # This prevents duplicate records when the application restarts.
        for title, topic, price, quantity in initial_books:
            conn.execute("""
                INSERT INTO books (title, topic, price, quantity)
                SELECT ?, ?, ?, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM books WHERE title = ?
                )
            """, (title, topic, price, quantity, title))


# ========================= SERVICE COMMUNICATION =========================

# Send an HTTP request to another catalog service.
#
# Used for:
#   - Forwarding requests from replicas to the primary.
#   - Sending updates from the primary to replicas.
#
# Supports JSON request bodies, authentication tokens, configurable
# timeouts, and handling of HTTP/network errors.
def send_catalog_request(url, method, data, *, token="", timeout=5):

    # Construct an HTTP request with a JSON-encoded body.
    outgoing = Request(
        url,
        data=json.dumps(data).encode(),
        method=method,
        headers={"Content-Type": "application/json"}
    )

    # Add the replication authentication token when provided.
    if token:
        outgoing.add_header("X-Replication-Token", token)

    try:
        # Execute the request and return the JSON response and HTTP status.
        with urlopen(outgoing, timeout=timeout) as response:
            return json.load(response), response.status

    except HTTPError as error:
        # Handle HTTP error responses returned by the remote service.
        with error:
            try:
                return json.load(error), error.code
            except ValueError:
                return {"error": "Invalid catalog response"}, 502

    except (URLError, TimeoutError, ValueError):
        # Handle connection failures, timeouts, and invalid JSON responses.
        return {"error": "Could not reach the catalog server"}, 503


# ========================= CACHE INVALIDATION =========================

# Notify the frontend gateway before or after a catalog update.
#
# Two actions are supported:
#   begin: Remove the cached book information and mark it as updating.
#   end: Allow the frontend to serve the updated book information again.
#
# The update_id identifies the specific operation and prevents
# conflicting updates from being mixed together.
def invalidate_cache(item_id, action, update_id):
    """Notify the frontend before or after a catalog update."""

    # If no frontend is configured, cache invalidation is unnecessary.
    if not FRONTEND_URL:
        return True

    # Refuse to perform invalidation without an authentication token.
    if not CACHE_INVALIDATION_TOKEN:
        return False

    # Construct the internal frontend cache invalidation endpoint.
    url = (
        f"{FRONTEND_URL}/internal/cache/info/"
        f"{item_id}/{action}"
    )

    # Prepare the authenticated PUT request.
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
        # Send the invalidation request.
        # HTTP 204 indicates successful cache invalidation.
        with urlopen(outgoing, timeout=5) as response:
            return response.status == 204

    except (HTTPError, URLError, TimeoutError):
        # Log failures so they can be investigated or recovered later.
        app.logger.exception(
            "Cache invalidation failed: item=%s action=%s",
            item_id,
            action
        )
        return False


# Create a persistent cache invalidation record.
# The record is stored before contacting the frontend so that
# incomplete operations can be recovered after a restart.
def create_cache_update(item_id):
    """Persist an invalidation intent before contacting the frontend."""

    with get_db_connection() as conn:
        cursor = conn.execute("""
            INSERT INTO pending_cache_updates (book_id, state)
            VALUES (?, 'pending')
        """, (item_id,))

        # Return the automatically generated update ID.
        return cursor.lastrowid


# Change the state of a previously created cache invalidation operation.
# This allows the recovery worker to determine whether the operation
# is still pending or whether the database update was committed.
def set_cache_update_state(update_id, state):
    with get_db_connection() as conn:
        conn.execute("""
            UPDATE pending_cache_updates
            SET state = ?
            WHERE update_id = ?
        """, (state, update_id))


# ========================= REPLICATION QUEUE =========================

# Add the latest book state to the persistent replication queue.
# This operation is performed within the same database transaction
# as the actual catalog update.
#
# Storing the change locally ensures that it can be retried
# if the replica is temporarily unavailable.
def queue_change(conn, item_id, cache_update_id):

    # Only create replication records when a replica is configured.
    if REPLICA_URL:
        conn.execute("""
            INSERT INTO pending_changes
                (book_id, price, quantity, cache_update_id)
            SELECT id, price, quantity, ?
            FROM books
            WHERE id = ?
        """, (cache_update_id, item_id))


# Send a specific book update to the replica.
# The version number allows the replica to reject outdated updates.
def replicate_change(version, item_id, price, quantity):

    # Replication is unnecessary if no replica is configured.
    if not REPLICA_URL:
        return False

    # Send the book's latest state to the replica.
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

    # Consider replication successful only when HTTP 200 is returned.
    return status == 200


# ========================= RECOVERY MECHANISM =========================

# Process incomplete replication and cache invalidation operations.
#
# This function provides recovery after temporary network failures
# or application restarts.
#
# The caller must hold write_lock to prevent concurrent recovery
# and conflicting write operations.
def sync_pending_changes():
    """
    Recover pending replication and cache invalidations.

    Caller must hold write_lock.
    """

    # --------------------------------------------------
    # 1. Handle old/orphaned replication records.
    # --------------------------------------------------
    # Find replication records that do not have a corresponding
    # cache invalidation record.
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

    # Retry each legacy replication operation.
    for version, item_id, price, quantity in legacy_changes:

        # Stop recovery if the replica is still unavailable.
        if not replicate_change(version, item_id, price, quantity):
            return False

        # Remove the replication record after successful replication.
        with get_db_connection() as conn:
            conn.execute(
                "DELETE FROM pending_changes WHERE version = ?",
                (version,)
            )

    # --------------------------------------------------
    # 2. Process durable cache invalidation records.
    # --------------------------------------------------
    # Retrieve all outstanding invalidation operations.
    with get_db_connection() as conn:
        updates = conn.execute("""
            SELECT update_id, book_id, state
            FROM pending_cache_updates
            ORDER BY update_id
        """).fetchall()

    for update_id, item_id, state in updates:

        # Replay BEGIN to restore frontend state after a restart.
        # This ensures the frontend does not serve stale information
        # while the corresponding operation is being recovered.
        if not invalidate_cache(item_id, "begin", update_id):
            return False

        # If the database update was committed, replicate its changes.
        if state == "committed":

            # Retrieve all replication records belonging to this update.
            with get_db_connection() as conn:
                changes = conn.execute("""
                    SELECT version, book_id, price, quantity
                    FROM pending_changes
                    WHERE cache_update_id = ?
                    ORDER BY version
                """, (update_id,)).fetchall()

            # Retry replication for every associated change.
            for version, book_id, price, quantity in changes:
                if not replicate_change(
                    version, book_id, price, quantity
                ):
                    return False

        # Pending means the database write did not commit.
        # Committed means the database write and replication are complete.
        # In either case, release the frontend cache after recovery.
        if not invalidate_cache(item_id, "end", update_id):
            return False

        # Remove completed replication and invalidation records.
        with get_db_connection() as conn:
            conn.execute("""
                DELETE FROM pending_changes
                WHERE cache_update_id = ?
            """, (update_id,))

            conn.execute("""
                DELETE FROM pending_cache_updates
                WHERE update_id = ?
            """, (update_id,))

    # All pending operations have been processed successfully.
    return True


# Background worker responsible for automatically retrying incomplete work.
# It runs independently of incoming HTTP requests.
def recovery_worker():
    """Retry incomplete work periodically without new client requests."""

    while True:

        # Wait before starting the next recovery attempt.
        time.sleep(RECOVERY_INTERVAL)

        # Only the primary catalog manages replication and invalidation.
        # Secondary instances forward their writes to the primary.
        if PRIMARY_URL:
            continue

        try:
            # Serialize recovery with other write operations.
            with write_lock:

                # Attempt to complete all pending operations.
                if not sync_pending_changes():
                    app.logger.warning(
                        "Catalog recovery still has pending operations"
                    )

        except Exception:
            # Log unexpected errors without terminating the worker thread.
            app.logger.exception("Catalog recovery worker failed")


# ========================= REPLICA API =========================

# Endpoint called by the primary catalog to apply replicated book updates.
#
# Responsibilities:
#   - Authenticate replication requests.
#   - Validate incoming book data and version numbers.
#   - Apply updates only when their version is newer.
#   - Track the latest applied version for each book.
#
# This prevents old replication messages from overwriting newer data.
@app.route('/replication/book', methods=['PUT'])
def apply_book_change():

    # Read the replication token from the request headers.
    token = request.headers.get("X-Replication-Token", "")

    # Accept replication only when:
    #   1. This instance is configured as a replica.
    #   2. A replication token is configured.
    #   3. The supplied token matches the configured token.
    if (
        not PRIMARY_URL
        or not REPLICATION_TOKEN
        or not hmac.compare_digest(
            token.encode(),
            REPLICATION_TOKEN.encode()
        )
    ):
        return jsonify({"error": "Replication request forbidden"}), 403

    # Read and validate the incoming JSON object.
    data = request.get_json(silent=True)

    if (
        not isinstance(data, dict)
        or not {"version", "id", "price", "quantity"} <= data.keys()
    ):
        return jsonify({
            "error": "A book update with a version is required"
        }), 400

    # Validate all replicated values.
    # Reject booleans where integers or numeric prices are expected.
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

    # Start an immediate SQLite transaction.
    # This obtains the write reservation before checking and applying
    # the incoming version, preventing concurrent conflicting updates.
    with get_db_connection() as conn:
        conn.execute("BEGIN IMMEDIATE")

        # Retrieve the latest version previously applied for this book.
        previous = conn.execute(
            "SELECT version FROM replica_versions WHERE book_id = ?",
            (data["id"],)
        ).fetchone()

        # Apply the update only if:
        #   - No previous version exists, or
        #   - The incoming version is newer than the stored version.
        if previous is None or data["version"] > previous[0]:

            # Update the replicated book information.
            updated = conn.execute("""
                UPDATE books
                SET price = ?, quantity = ?
                WHERE id = ?
            """, (
                data["price"],
                data["quantity"],
                data["id"]
            ))

            # Reject the update if the book does not exist on the replica.
            if updated.rowcount == 0:
                return jsonify({
                    "error": "Item not found on replica"
                }), 404

            # Save the latest successfully applied version.
            # ON CONFLICT updates the existing version for this book.
            conn.execute("""
                INSERT INTO replica_versions (book_id, version)
                VALUES (?, ?)
                ON CONFLICT(book_id)
                DO UPDATE SET version = excluded.version
            """, (data["id"], data["version"]))

    # Return success.
    # Older or duplicate versions are ignored without applying changes.
    return jsonify({"status": "success"})


# ========================= CATALOG SEARCH API =========================

# Search for books belonging to a specific topic.
# The search is case-insensitive and returns book IDs and titles.
@app.route('/search/<path:topic>', methods=['GET'])
def search_books(topic):

    with get_db_connection() as conn:
        rows = conn.execute("""
            SELECT id, title
            FROM books
            WHERE LOWER(topic) = LOWER(?)
        """, (topic.strip(),)).fetchall()

    # Convert database rows into a JSON array.
    return jsonify([
        {"id": row[0], "title": row[1]}
        for row in rows
    ])


# ========================= BOOK INFORMATION API =========================

# Retrieve detailed information about a specific book.
# Returns its title, available quantity, and price.
@app.route('/info/<int:item_number>', methods=['GET'])
def book_info(item_number):

    with get_db_connection() as conn:
        row = conn.execute("""
            SELECT title, quantity, price
            FROM books
            WHERE id = ?
        """, (item_number,)).fetchone()

    # Return the book information if the requested ID exists.
    if row:
        return jsonify({
            "title": row[0],
            "quantity": row[1],
            "price": row[2]
        })

    # Return HTTP 404 when the requested book does not exist.
    return jsonify({"error": "Item not found"}), 404


# ========================= WRITE API ROUTES =========================

# Endpoint for updating catalog information.
# Supports both PUT and POST requests.
@app.route('/update', methods=['PUT', 'POST'])
def update_catalog():

    # Delegate write coordination to process_write().
    # save_catalog_update contains the actual database update logic.
    return process_write(save_catalog_update)


# Endpoint for processing customer purchases.
@app.route('/purchase', methods=['POST'])
def purchase_book():

    # Delegate write coordination to process_write().
    # save_purchase contains the actual inventory and purchase logic.
    return process_write(save_purchase)


# ========================= WRITE COORDINATION =========================

# Centralized write coordinator used by catalog updates and purchases.
#
# Responsibilities:
#   1. Validate incoming JSON.
#   2. Forward secondary-instance writes to the primary.
#   3. Acquire the write lock on the primary.
#   4. Recover previous incomplete operations.
#   5. Invalidate frontend cache before modifying catalog data.
#   6. Execute the database operation.
#   7. Replicate the committed change.
#   8. Release the frontend cache after completion.
#
# This coordinates database writes, cache invalidation, and replication.
def process_write(save_change):

    # Read the JSON request body.
    data = request.get_json(silent=True)

    # Reject requests without a valid JSON object.
    if not isinstance(data, dict):
        return jsonify({"error": "A JSON object is required"}), 400

    # Secondary writes are forwarded to the primary.
    # This ensures that all catalog modifications originate
    # from one authoritative database instance.
    if PRIMARY_URL:
        body, status = send_catalog_request(
            PRIMARY_URL + request.path,
            request.method,
            data
        )
        return jsonify(body), status

    # Serialize write operations on the primary instance.
    with write_lock:

        # Replication cannot be safely authenticated without a token.
        if REPLICA_URL and not REPLICATION_TOKEN:
            return jsonify({
                "error": "Catalog replication token is missing"
            }), 503

        # Cache invalidation cannot be authenticated without a token.
        if FRONTEND_URL and not CACHE_INVALIDATION_TOKEN:
            return jsonify({
                "error": "Cache invalidation token is missing"
            }), 503

        # Complete any previous unfinished operations before
        # accepting a new write.
        if not sync_pending_changes():
            return jsonify({
                "error": "A previous catalog operation is still pending"
            }), 503

        # Extract the target book ID.
        item_id = data.get("id")

        # Requests without a valid integer ID are handled directly
        # by the corresponding save function.
        if type(item_id) is not int or item_id <= 0:
            return save_change(data)

        # Persist the cache invalidation intent before contacting
        # the frontend. This allows recovery after an application crash.
        update_id = create_cache_update(item_id)

        # Invalidate the frontend cache before modifying the database.
        # If this fails, do not proceed with the write.
        if not invalidate_cache(item_id, "begin", update_id):
            return jsonify({
                "error": "Could not invalidate frontend cache; retry pending"
            }), 503

        # Execute the actual database operation.
        response, status = save_change(data, update_id)

        # If the database operation failed:
        if status != 200:

            # Mark the cache update for release.
            set_cache_update_state(update_id, "release")

            # Attempt to finish the invalidation recovery process.
            if not sync_pending_changes():
                return jsonify({
                    "error": "Write failed; cache release is pending"
                }), 503

            return response, status

        # The successful database transaction marks the intent committed.
        # Recovery now handles replication and final cache release.
        if not sync_pending_changes():
            return jsonify({
                "error": "Catalog updated locally; recovery is pending"
            }), 503

        return response, status


# ========================= CATALOG UPDATE LOGIC =========================

# Update the price and/or available quantity of a book.
#
# quantity_change represents the difference to apply to