
let books = [];
let selectedBook = null;
let activeTopic = "all";
let cacheChart = null;
let benchmarkChart = null;
let monitorTimer = null;

const $ = (id) => document.getElementById(id);

function toast(message) {
    const element = $("toast");
    element.textContent = message;
    element.classList.add("show");
    setTimeout(() => element.classList.remove("show"), 2600);
}

async function api(url, options = {}) {
    const response = await fetch(url, {
        headers: { "Content-Type": "application/json" },
        ...options
    });

    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
        throw new Error(data.error || `Request failed (${response.status})`);
    }
    return data;
}

function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, char => ({
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#039;"
    })[char]);
}

async function loadBooks() {
    $("book-grid").innerHTML = '<div class="loading">Loading catalog...</div>';

    try {
        const topics = ["distributed systems", "undergraduate school"];
        const results = await Promise.all(
            topics.map(topic =>
                api(`/search/${encodeURIComponent(topic)}`)
                    .then(items => items.map(book => ({ ...book, topic })))
            )
        );

        const unique = new Map();
        results.flat().forEach(book => unique.set(book.id, book));
        books = [...unique.values()];

        const detailed = await Promise.all(
            books.map(async book => {
                try {
                    const info = await api(`/info/${book.id}`);
                    return { ...book, ...info };
                } catch {
                    return { ...book, price: null, quantity: null };
                }
            })
        );

        books = detailed;
        renderBooks();
    } catch (error) {
        $("book-grid").innerHTML =
            `<div class="loading">Could not load books: ${escapeHtml(error.message)}. Is Docker running?</div>`;
    }
}

function renderBooks() {
    const query = $("search-input").value.trim().toLowerCase();

    const visible = books.filter(book => {
        const matchesTopic = activeTopic === "all" || book.topic === activeTopic;
        const matchesSearch = book.title.toLowerCase().includes(query);
        return matchesTopic && matchesSearch;
    });

    if (!visible.length) {
        $("book-grid").innerHTML = '<div class="loading">No books found.</div>';
        return;
    }

    $("book-grid").innerHTML = visible.map((book, index) => {
        const stock = Number(book.quantity || 0);
        const price = book.price == null ? "—" : `$${Number(book.price).toFixed(2)}`;

        return `
        <article class="book-card">
            <div class="book-cover">▤</div>
            <h3>${escapeHtml(book.title)}</h3>
            <div class="book-topic">${escapeHtml(book.topic)}</div>
            <div class="book-bottom">
                <div>
                    <div class="price">${price}</div>
                    <div class="stock ${stock <= 0 ? "out" : ""}">
                        ${stock > 0 ? `${stock} in stock` : "Out of stock"}
                    </div>
                </div>
                <button class="primary-btn" ${stock <= 0 ? "disabled" : ""}
                    onclick="openBook(${book.id})">Details</button>
            </div>
        </article>`;
    }).join("");
}

async function openBook(id) {
    try {
        const info = await api(`/info/${id}`);
        const book = books.find(item => item.id === id);
        selectedBook = { id, ...info, topic: book?.topic || "" };

        $("modal-title").textContent = info.title;
        $("modal-meta").textContent =
            `${book?.topic || "Book"} · $${Number(info.price).toFixed(2)} · ${info.quantity} available`;
        $("buy-quantity").value = 1;
        $("buy-quantity").max = info.quantity;
        $("buy-quantity").disabled = Number(info.quantity) <= 0;
        $("buy-button").disabled = Number(info.quantity) <= 0;
        $("order-result").textContent = "";
        $("book-modal").classList.add("show");
    } catch (error) {
        toast(error.message);
    }
}

function closeModal() {
    $("book-modal").classList.remove("show");
    selectedBook = null;
}

async function buyBook() {
    if (!selectedBook) return;

    const quantity = Number($("buy-quantity").value);
    if (!Number.isInteger(quantity) || quantity <= 0) {
        toast("Enter a valid quantity.");
        return;
    }

    if (quantity > Number(selectedBook.quantity)) {
        toast("Quantity exceeds available stock.");
        return;
    }

    const button = $("buy-button");
    button.disabled = true;
    button.textContent = "Processing...";

    const purchaseKey = crypto.randomUUID().replaceAll("-", "");

    try {
        const result = await api("/order", {
            method: "POST",
            body: JSON.stringify({
                item_id: selectedBook.id,
                quantity,
                purchase_key: purchaseKey
            })
        });

        $("order-result").innerHTML =
            `<strong style="color:#16a36a">Order successful!</strong><br>
             ${escapeHtml(result.message || "Your order was completed.")}<br>
             <small>Purchase key: ${escapeHtml(result.purchase_key || purchaseKey)}</small>`;

        toast("Purchase completed successfully.");
        await loadBooks();
        await refreshMonitor();
    } catch (error) {
        $("order-result").textContent = error.message;
        toast(error.message);
    } finally {
        button.disabled = false;
        button.textContent = "Place order";
    }
}

function showPage(page) {
    document.querySelectorAll(".page").forEach(element =>
        element.classList.remove("active-page")
    );
    document.querySelectorAll(".nav").forEach(element =>
        element.classList.remove("active")
    );

    $(`page-${page}`).classList.add("active-page");
    document.querySelector(`.nav[data-page="${page}"]`).classList.add("active");

    const titles = {
        store: "Online bookstore",
        dashboard: "System overview",
        cache: "Cache monitor",
        replication: "Replication monitor",
        performance: "Performance lab"
    };
    $("page-title").textContent = titles[page];

    if (page !== "store") refreshMonitor();
}

function renderEvents(events) {
    $("event-list").innerHTML = events.length
        ? events.slice(0, 15).map(event => `
            <div class="event ${escapeHtml(event.type)}">
                <span>${escapeHtml(event.message)}</span>
                <time>${escapeHtml(event.time)}</time>
            </div>`).join("")
        : '<div class="loading">No activity recorded yet.</div>';
}

function renderServices(services) {
    const html = services.map(service => `
        <div class="service-item">
            <span>${escapeHtml(service.name)}</span>
            <span class="pill ${service.status}">
                ● ${service.status.toUpperCase()}
            </span>
        </div>`).join("");

    $("service-list").innerHTML = html;
    $("replica-list").innerHTML = services
        .filter(service => service.name.includes("Catalog") || service.name.includes("Order"))
        .map(service => `
            <div class="replica-card">
                <h3>${escapeHtml(service.name)}</h3>
                <p>${escapeHtml(service.url)}</p>
                <p class="pill ${service.status}" style="margin-top:13px">
                    ● ${service.status.toUpperCase()}
                </p>
            </div>`).join("");
}

async function refreshMonitor() {
    try {
        const data = await api("/api/monitor");

        $("dash-hit").textContent = `${data.cache_hit_ratio}%`;
        $("dash-entries").textContent = data.cache_entries;
        $("dash-requests").textContent = data.info_requests;
        $("dash-orders").textContent = data.successful_orders;

        $("cache-hits").textContent = data.cache_hits;
        $("cache-misses").textContent = data.cache_misses;
        $("cache-ratio").textContent = `${data.cache_hit_ratio}%`;
        $("cache-entries").textContent = data.cache_entries;

        renderServices(data.services);
        renderEvents(data.events);

        const canvas = $("cache-chart");
        if (canvas) {
            const chartData = {
                labels: ["Hits", "Misses", "Invalidations"],
                datasets: [{
                    label: "Events",
                    data: [
                        data.cache_hits,
                        data.cache_misses,
                        data.cache_invalidations
                    ],
                    backgroundColor: ["#16a36a", "#5146e5", "#e5a33e"],
                    borderRadius: 7
                }]
            };

            if (cacheChart) {
                cacheChart.data = chartData;
                cacheChart.update();
            } else {
                cacheChart = new Chart(canvas, {
                    type: "bar",
                    data: chartData,
                    options: {
                        responsive: true,
                        plugins: { legend: { display: false } },
                        scales: { y: { beginAtZero: true } }
                    }
                });
            }
        }
    } catch (error) {
        console.error("Monitoring error:", error);
    }
}

async function clearCache() {
    if (!confirm("Clear all cached book information?")) return;

    try {
        const result = await api("/api/cache/clear", { method: "POST" });
        toast(`Cleared ${result.cleared_entries} cache entries.`);
        await refreshMonitor();
    } catch (error) {
        toast(error.message);
    }
}

async function runBenchmark() {
    const itemId = Number($("bench-id").value);
    const iterations = Number($("bench-count").value);

    if (!Number.isInteger(itemId) || itemId <= 0 ||
        !Number.isInteger(iterations) || iterations < 1 || iterations > 50) {
        toast("Use a valid book ID and 1–50 iterations.");
        return;
    }

    const button = $("run-benchmark");
    button.disabled = true;
    button.textContent = "Running...";

    try {
        const result = await api("/api/benchmark", {
            method: "POST",
            body: JSON.stringify({ item_id: itemId, iterations })
        });

        $("bench-avg").textContent = `${result.average_ms} ms`;
        $("bench-min").textContent = `${result.min_ms} ms`;
        $("bench-max").textContent = `${result.max_ms} ms`;
        $("bench-errors").textContent = result.errors;

        const canvas = $("benchmark-chart");
        const chartData = {
            labels: result.results_ms.map((_, i) => `Request ${i + 1}`),
            datasets: [{
                label: "Latency (ms)",
                data: result.results_ms,
                borderColor: "#5146e5",
                backgroundColor: "#5146e522",
                fill: true,
                tension: 0.3
            }]
        };

        if (benchmarkChart) {
            benchmarkChart.data = chartData;
            benchmarkChart.update();
        } else {
            benchmarkChart = new Chart(canvas, {
                type: "line",
                data: chartData,
                options: {
                    responsive: true,
                    plugins: { legend: { display: false } },
                    scales: { y: { beginAtZero: true } }
                }
            });
        }

        toast("Benchmark completed.");
        await refreshMonitor();
    } catch (error) {
        toast(error.message);
    } finally {
        button.disabled = false;
        button.textContent = "Run benchmark";
    }
}

document.querySelectorAll(".nav").forEach(button => {
    button.addEventListener("click", () => showPage(button.dataset.page));
});

document.querySelectorAll(".filter").forEach(button => {
    button.addEventListener("click", () => {
        document.querySelectorAll(".filter").forEach(item =>
            item.classList.remove("active")
        );
        button.classList.add("active");
        activeTopic = button.dataset.topic;
        renderBooks();
    });
});

$("search-input").addEventListener("input", renderBooks);

$("book-modal").addEventListener("click", event => {
    if (event.target === $("book-modal")) closeModal();
});

loadBooks();
refreshMonitor();
monitorTimer = setInterval(refreshMonitor, 5000);
