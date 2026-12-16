// Permission Manager — Approval Inbox Component
// Author: siva <siva@enfono.com>
//
// One flat list of what is waiting on me, sortable and filterable on what the decision turns on
// (party, amount, company, how long it has been on my desk), with bulk actions that can only touch
// the rows on screen and press the action that MEANS approve or reject. Beside it: what I raised
// and where it is (My Requests), what my team raised (My Team), what came back to me (Sent Back),
// what I did (History), and an out-of-office switch.
//
// The server decides the rules (which buttons a user may press, when a reason or a file is
// required, whose document is whose) and sends them with each row; the page only draws them.

import { esc } from "../utils/helpers";

const API = "permission_manager.permission_manager.api.";

const CATEGORY_LABELS = ["Approval Pending", "Decision Pending", "Acknowledgement Pending"];

const PRIORITY_CLASS = {
    Critical: "ps-ai-pri-critical",
    Urgent:   "ps-ai-pri-urgent",
    High:     "ps-ai-pri-high",
    Medium:   "ps-ai-pri-medium",
    Low:      "ps-ai-pri-low",
};
const PRIORITY_WEIGHT = { Critical: 0, Urgent: 0, High: 1, Medium: 2, Low: 3 };

// What the server lists beside the decisions. Closed until opened, and never counted as waiting.
const SIDE_SECTIONS = [
    { key: "forwarded", buckets: ["forwarded"],
      title: () => __("Forwarded"),
      note: () => __("with somebody else; nothing to do until it comes back") },
    { key: "prepare", buckets: ["prepare"],
      title: () => __("Not yet sent for approval"),
      note: () => __("drafts and returned documents; nobody is waiting on a decision") },
    { key: "held", buckets: ["blocked", "no_access"],
      title: () => __("You cannot act on these"),
      note: () => __("assigned to you, but there is nothing you can approve") },
];

// Rows without a bucket come from an older server: it listed decisions and forwards only.
const _bucket_of = (item) => item.bucket || (item.is_waiting ? "forwarded" : "decide");

// Color action buttons by semantics, not list position
function _action_btn_class(action_name) {
    const n = (action_name || "").toLowerCase();
    if (/\b(accept|approve|submit|confirm|complete|done|pass)\b/.test(n)) return "btn-success";
    if (/\b(reject|decline|cancel|return|refuse|deny)\b/.test(n)) return "btn-danger";
    return "btn-default";
}

function _action_rank(action_name) {
    const cls = _action_btn_class(action_name);
    if (cls === "btn-success") return 0;
    if (cls === "btn-danger")  return 2;
    return 1;
}

// Positive actions first, negative last, on screen. (Bulk actions no longer read this order:
// the server names the action each row's bulk approve / reject presses.)
function _order_actions(items) {
    items.forEach((item) => {
        if (Array.isArray(item.available_actions)) {
            item.available_actions.sort((a, b) => _action_rank(a) - _action_rank(b));
        }
    });
}

// "Party · amount" under a document number; the server sends both blank to somebody who may not
// open the document.
function _party_line(row) {
    const text = [row.party, row.amount_display].filter(Boolean).join(" · ");
    return text ? `<div class="ps-ai-sub">${esc(text)}</div>` : "";
}

// The engine refuses to save a document that links to a cancelled one, so say which before the click.
function _cancelled_text(links) {
    return (links || []).map((l) => __("{0} {1} is cancelled", [__(l.doctype), l.name])).join(", ");
}

function _cancelled_pill(links, advice) {
    const text = _cancelled_text(links);
    return text ? `<div><span class="ps-ai-pill is-danger is-dead-link" title="${esc(advice
        || __("It cannot be approved or rejected while it links to this. Correct the document or delete it."))}">${
        esc(text)}</span></div>` : "";
}

function _days_class(days) {
    return days > 30 ? "ps-ai-days-critical" : days > 7 ? "ps-ai-days-warn" : "ps-ai-days-ok";
}

// Plain text out of a fragment of HTML. DOMParser builds an inert document: nothing in it runs
// and nothing it names is fetched.
function _text_of(html) {
    try {
        return new DOMParser().parseFromString(String(html || ""), "text/html").body.textContent || "";
    } catch (e) {
        return String(html || "");
    }
}

// The text of a server refusal, for a list of failures. frappe.call with `silent` hands the
// response over instead of popping a dialog per document.
function _server_error_text(r) {
    try {
        if (r && r._server_messages) {
            return JSON.parse(r._server_messages)
                .map((m) => {
                    try { m = JSON.parse(m); } catch (e) { /* plain string */ }
                    return _text_of((m && m.message) || m || "");
                })
                .filter(Boolean)
                .join(" ");
        }
        if (r && r.exception) return String(r.exception).split(":").slice(-1)[0].trim();
    } catch (e) { /* fall through */ }
    return __("Failed");
}

function _call(method, args, opts) {
    // a promise that resolves with {ok, message, error}; never pops a dialog
    return new Promise((resolve) => {
        frappe.call(Object.assign({
            method,
            args,
            silent: true,
            callback: (r) => resolve({ ok: true, message: r && r.message }),
            error: (r) => resolve({ ok: false, error: _server_error_text(r) }),
        }, opts || {}));
    });
}

// A master or its change request has no company of its own and may belong to several: the server
// says which (pm_document_companies). One that belongs to none known is listed under every
// company, so a decision that is waiting never drops out of sight.
const companies_of = (item) => (item.companies && item.companies.length) ? item.companies
    : (item.company ? [item.company] : []);
const is_in_company = (item, company) => {
    const own = companies_of(item);
    return !company || !own.length || own.includes(company);
};

export class ApprovalInbox {
    constructor(opts) {
        this.wrapper          = opts.wrapper;
        this.data             = null;
        this.items            = [];       // waiting on this user: listed, counted, bulk-acted on
        this.aside            = {};       // the rest, by SIDE_SECTIONS key
        this._ctx             = { has_team: false, colleagues_enabled: false, away: { mine: [], covering: [] } };
        this._search          = "";
        this._filter_doctype  = "";
        this._from_date       = "";
        this._to_date         = "";
        this._f               = { category: "", company: "", priority: "", role: "", creator: "", state: "", flag: "" };
        // Pending opens on the company of the user's Session Defaults (else the site default), so an
        // approver of two companies is not shown both companies' documents and currencies side by
        // side. Set once: "All companies" or the chip's x shows everything until the page reloads,
        // and _render_filter_bar drops a company with nothing waiting, so no work is ever hidden.
        this._f.company       = frappe.defaults.get_user_default("Company") || "";
        this._sort_key        = "";
        this.collapsed        = {};
        this._requests_count  = null;
        this._sort            = { key: "", dir: "desc" };   // "" = the server's order
        this._active_tab      = "pending";
        this._sent_back_rows  = [];
        this._build_shell();
        this.load();
    }

    // ── Shell ─────────────────────────────────────────────────────────────────
    // Summary tiles, then one row with the tabs as pills on the left and search, Filters,
    // out-of-office and refresh on the right. The filters that are on show as chips.

    _build_shell() {
        const pending_filters = ["category", "company", "priority", "role", "creator", "state"];
        const tile = (key, label, cls) => `
            <button class="ps-ai-tile ${cls || ""}" data-tile="${key}">
                <span class="ps-ai-tile-label">${label}</span>
                <span class="ps-ai-tile-num" data-n="${key}">–</span>
            </button>`;
        this.wrapper.html(`
            <div class="ps-ai-wrap ps-ai-modern">

                <div class="ps-ai-tiles">
                    ${tile("all", __("Waiting on you"), "")}
                    ${tile("high", __("High priority"), "is-danger")}
                    ${tile("overdue", __("Over 30 days"), "is-warning")}
                    ${tile("requests", __("Your requests"), "is-accent")}
                </div>

                <div class="ps-ai-toolbar">
                    <div class="ps-ai-pills">
                        <button class="ps-ai-nav-tab active" data-tab="pending">${__("Pending")}
                            <span class="ps-ai-total-badge" style="display:none"></span></button>
                        <button class="ps-ai-nav-tab" data-tab="requests"
                                title="${__("Documents you raised that are still waiting on an approver")}">${__("My Requests")}
                            <span class="ps-ai-requests-badge" style="display:none"></span></button>
                        <button class="ps-ai-nav-tab" data-tab="sent_back">${__("Sent Back")}
                            <span class="ps-ai-sentback-badge" style="display:none"></span></button>
                        <button class="ps-ai-nav-tab" data-tab="history">${__("History")}</button>
                        <button class="ps-ai-nav-tab ps-ai-team-tab" data-tab="team" style="display:none"
                                title="${__("Documents raised by people who report to you")}">${__("My Team")}</button>
                        <button class="ps-ai-nav-tab ps-ai-colleagues-tab" data-tab="colleagues" style="display:none"
                                title="${__("Approvals done by others who hold one of your approver roles")}">${__("Colleagues")}</button>
                        <button class="ps-ai-nav-tab" data-tab="analytics">${__("Analytics")}</button>
                    </div>
                    <div class="ps-ai-tools">
                        <div class="ps-ai-search-wrap">
                            ${frappe.utils.icon("search", "sm")}
                            <input class="form-control ps-ai-search" type="text"
                                   placeholder="${__("Search documents, parties, people")}" autocomplete="off" />
                        </div>
                        <button class="btn btn-default btn-sm ps-ai-filter-btn" title="${__("Filters")}">
                            ${frappe.utils.icon("filter", "sm")}<span class="ps-ai-btn-text">${__("Filters")}</span><span class="ps-ai-filter-count" style="display:none"></span>
                        </button>
                        <button class="btn btn-default btn-sm ps-ai-icon-btn ps-ai-away-btn" title="${__("Out of office: who covers your approvals")}">
                            ${frappe.utils.icon("users", "sm")}
                        </button>
                        <button class="btn btn-default btn-sm ps-ai-icon-btn ps-ai-refresh-btn" title="${__("Refresh")}">
                            ${frappe.utils.icon("refresh", "sm")}
                        </button>
                    </div>
                </div>

                <div class="ps-ai-filter-panel" style="display:none">
                    <select class="form-control ps-ai-dt-filter">
                        <option value="">${__("All transactions")}</option>
                    </select>
                    <div class="ps-ai-date-range" title="${__("Document date")}">
                        <input class="form-control ps-ai-from-date" type="date" title="${__("From Date")}" />
                        <span class="ps-ai-date-sep">–</span>
                        <input class="form-control ps-ai-to-date" type="date" title="${__("To Date")}" />
                    </div>
                    ${pending_filters.map((f) =>
                        `<select class="form-control ps-ai-f" data-f="${f}" style="display:none"></select>`).join("")}
                    <select class="form-control ps-ai-sort" title="${__("Sort")}">
                        <option value="">${__("Sort: priority, then longest waiting")}</option>
                        <option value="waiting">${__("Sort: longest waiting")}</option>
                        <option value="recent">${__("Sort: newest first")}</option>
                        <option value="amount">${__("Sort: largest amount")}</option>
                        <option value="party">${__("Sort: party A–Z")}</option>
                    </select>
                </div>

                <div class="ps-ai-ctx-banner" style="display:none"></div>
                <div class="ps-ai-stock-note" style="display:none">
                    ${__("Stock transfer approvals are not listed here.")}
                    <a href="/app/pm-warehouse-dashboard">${__("Open the Warehouse Dashboard")} →</a>
                </div>
                <div class="ps-ai-chips" style="display:none"></div>

                <div class="ps-ai-body">
                    <div class="ps-loading">${__("Loading…")}</div>
                </div>

            </div>
        `);

        this.wrapper.find(".ps-ai-refresh-btn").on("click", () => this.load());
        this.wrapper.find(".ps-ai-away-btn").on("click", () => this._do_away());
        this.wrapper.find(".ps-ai-filter-btn").on("click", () => {
            const $p = this.wrapper.find(".ps-ai-filter-panel");
            $p.toggle();
            this.wrapper.find(".ps-ai-filter-btn").toggleClass("active", $p.is(":visible"));
        });

        this.wrapper.find(".ps-ai-tile").on("click", (e) => {
            const key = $(e.currentTarget).data("tile");
            if (key === "requests") {
                this.wrapper.find('.ps-ai-nav-tab[data-tab="requests"]').trigger("click");
                return;
            }
            this._f.flag = key === "all" || this._f.flag === key ? "" : key;
            if (this._active_tab !== "pending") {
                this.wrapper.find('.ps-ai-nav-tab[data-tab="pending"]').trigger("click");
            } else {
                this._on_filter_change("pending");
            }
        });

        this.wrapper.find(".ps-ai-search").on("input", (e) => {
            this._search = $(e.target).val().trim().toLowerCase();
            this._on_filter_change("search");
        });
        this.wrapper.find(".ps-ai-dt-filter").on("change", (e) => {
            this._filter_doctype = $(e.target).val();
            this._on_filter_change("transaction");
        });
        this.wrapper.find(".ps-ai-from-date").on("change", (e) => {
            this._from_date = $(e.target).val();
            this._on_filter_change("date");
        });
        this.wrapper.find(".ps-ai-to-date").on("change", (e) => {
            this._to_date = $(e.target).val();
            this._on_filter_change("date");
        });
        this.wrapper.find(".ps-ai-f").on("change", (e) => {
            this._f[$(e.target).data("f")] = $(e.target).val();
            this._on_filter_change("pending");
        });
        this.wrapper.find(".ps-ai-sort").on("change", (e) => {
            this._sort_key = $(e.target).val();
            if (this._active_tab === "pending") this._render();
        });
        this.wrapper.find(".ps-ai-chips").on("click", ".ps-ai-chip-x, .ps-ai-chip-clear", (e) => {
            const key = $(e.currentTarget).data("key");
            if (key === "__all") {
                ["transaction", "from", "to", ...Object.keys(this._f).map((k) => "f:" + k)]
                    .forEach((k) => this._clear_filter(k));
                this._on_filter_change("transaction");
                return;
            }
            this._on_filter_change(this._clear_filter(key));
        });

        this.wrapper.find(".ps-ai-nav-tab").on("click", (e) => {
            const tab = $(e.currentTarget).data("tab");
            this.wrapper.find(".ps-ai-nav-tab").removeClass("active");
            $(e.currentTarget).addClass("active");
            this._active_tab = tab;
            this._switch_tab(tab);
        });
    }

    // Clear one filter and its control; says which kind it was, so the tab knows whether to
    // refetch (dates, or the transaction on History) or only repaint.
    _clear_filter(key) {
        if (key === "transaction") {
            this._filter_doctype = "";
            this.wrapper.find(".ps-ai-dt-filter").val("");
            return "transaction";
        }
        if (key === "from" || key === "to") {
            if (key === "from") this._from_date = "";
            else this._to_date = "";
            this.wrapper.find(key === "from" ? ".ps-ai-from-date" : ".ps-ai-to-date").val("");
            return "date";
        }
        const f = String(key || "").replace(/^f:/, "");
        if (f in this._f) {
            this._f[f] = "";
            this.wrapper.find(`.ps-ai-f[data-f="${f}"]`).val("");
        }
        return "pending";
    }

    _on_filter_change(source) {
        this._paint_chips();
        this._paint_tiles();
        const tab = this._active_tab;
        if (tab === "pending") {
            this._apply_filter();
        } else if (tab === "history" || tab === "colleagues") {
            // the server filters history by transaction and dates; search only narrows the screen
            if (source === "transaction" || source === "date") this._render_history();
            else this._paint_history();
        } else if (tab === "sent_back") {
            if (source === "date") this._render_sent_back();
            else this._paint_sent_back();
        } else if (tab === "requests" || tab === "team") {
            this._paint_requests();
        }
    }

    _paint_chips() {
        const tab = this._active_tab;
        const chips = [];
        if (tab !== "analytics") {
            if (this._filter_doctype) {
                chips.push({ key: "transaction",
                    label: this.wrapper.find(".ps-ai-dt-filter option:selected").text() || this._filter_doctype });
            }
            if (this._from_date) chips.push({ key: "from", label: __("From {0}", [frappe.datetime.str_to_user(this._from_date)]) });
            if (this._to_date) chips.push({ key: "to", label: __("To {0}", [frappe.datetime.str_to_user(this._to_date)]) });
            if (tab === "pending") {
                Object.entries(this._f).forEach(([k, v]) => {
                    if (!v) return;
                    const label = k === "flag"
                        ? (v === "high" ? __("High priority") : __("Over 30 days"))
                        : __(v);
                    chips.push({ key: "f:" + k, label });
                });
            }
        }
        const count = chips.length;
        // with one company picked, say how many wait in the others and offer them in one click
        const others = tab === "pending" && this._f.company
            ? this.items.length - this._in_company(this.items).length : 0;
        this.wrapper.find(".ps-ai-filter-count").text(count || "").toggle(!!count);
        this.wrapper.find(".ps-ai-chips").html(
            chips.map((c) => `<span class="ps-ai-chip">${esc(c.label)}<button class="ps-ai-chip-x"
                data-key="${esc(c.key)}" title="${__("Remove")}">×</button></span>`).join("")
            + (others ? `<button class="ps-ai-chip-clear" data-key="f:company">${__("All companies (+{0})", [others])}</button>` : "")
            + (count > 1 ? `<button class="ps-ai-chip-clear" data-key="__all">${__("Clear all")}</button>` : "")
        ).toggle(count > 0);
    }

    // The Pending rows of the chosen company, all of them when none is chosen: what the tiles and
    // the Pending badge count, so the numbers on screen agree with the list under them.
    _in_company(items) {
        return items.filter((i) => is_in_company(i, this._f.company));
    }

    // The four tiles: counts from the pending list (and the requests badge); the one whose
    // shortcut is on is marked.
    _paint_tiles() {
        const items = this._in_company(this.items || []);
        const n = {
            all: items.length,
            high: items.filter((i) => ["High", "Urgent", "Critical"].includes(i.priority)).length,
            overdue: items.filter((i) => (i.waiting_days ?? i.days ?? 0) > 30).length,
        };
        Object.entries(n).forEach(([k, v]) => this.wrapper.find(`.ps-ai-tile-num[data-n="${k}"]`).text(v));
        if (this._requests_count != null) {
            this.wrapper.find('.ps-ai-tile-num[data-n="requests"]').text(this._requests_count);
        }
        const flag = this._active_tab === "pending" ? (this._f.flag || "all") : "";
        this.wrapper.find(".ps-ai-tile").each((_, el) => {
            const key = $(el).data("tile");
            $(el).toggleClass("active", key === flag
                || (key === "requests" && this._active_tab === "requests"));
        });
    }

    _switch_tab(tab) {
        const pending = tab === "pending";
        this.wrapper.find(".ps-ai-search-wrap, .ps-ai-filter-btn").toggle(tab !== "analytics");
        if (tab === "analytics") {
            this.wrapper.find(".ps-ai-filter-panel").hide();
            this.wrapper.find(".ps-ai-filter-btn").removeClass("active");
        }
        // category, company, priority ... and the sort order narrow the Pending list only
        this.wrapper.find(".ps-ai-f").each((_, el) =>
            $(el).toggle(pending && $(el).attr("data-useful") === "1"));
        this.wrapper.find(".ps-ai-sort").toggle(pending);
        this._paint_chips();
        this._paint_tiles();
        this._paint_stock_note();

        if (pending) this._render();
        else if (tab === "requests") this._render_requests("mine");
        else if (tab === "team") this._render_requests("team");
        else if (tab === "sent_back") this._render_sent_back();
        else if (tab === "history" || tab === "colleagues") this._render_history();
        else if (tab === "analytics") this._render_analytics();
    }

    // ── Data load ─────────────────────────────────────────────────────────────

    load() {
        const $body = this.wrapper.find(".ps-ai-body");
        if (this._active_tab === "pending") {
            $body.html(`<div class="ps-loading">${__("Loading…")}</div>`);
            this.wrapper.find(".ps-ai-stats-bar").empty();
        }

        frappe.call({
            method: API + "approvals.get_my_pending_approvals",
            callback: (r) => {
                this.data = r.message || { groups: [], total: 0 };
                // one flat list; the heading each row used to sit under is now a filter
                const rows = [];
                (this.data.groups || []).forEach((g) => (g.items || []).forEach((item) => {
                    item.category = item.category || g.label;
                    rows.push(item);
                }));
                rows.push(...(this.data.others || []));
                _order_actions(rows);
                this._split_rows(rows);
                this._upcoming = null;
                this._switch_tab(this._active_tab);
                this._refresh_sent_back_badge();
                this._refresh_requests_badge();
                this._load_upcoming();
            },
            error: () => {
                $body.html(`
                    <div class="ps-ai-empty">
                        ${frappe.utils.icon("alert", "lg")}
                        <p>${__("Failed to load approvals. Check console for errors.")}</p>
                    </div>
                `);
            },
        });
        this._load_context();
    }

    _load_context() {
        frappe.call({
            method: API + "approval_requests.inbox_context",
            callback: (r) => {
                this._ctx = r.message || this._ctx;
                this.wrapper.find(".ps-ai-team-tab").toggle(!!this._ctx.has_team);
                this.wrapper.find(".ps-ai-colleagues-tab").toggle(!!this._ctx.colleagues_enabled);
                if ((!this._ctx.colleagues_enabled && this._active_tab === "colleagues")
                    || (!this._ctx.has_team && this._active_tab === "team")) {
                    this.wrapper.find('.ps-ai-nav-tab[data-tab="pending"]').trigger("click");
                }
                this._paint_context_banner();
            },
        });
    }

    _paint_context_banner() {
        const away = (this._ctx.away && this._ctx.away.mine) || [];
        const covering = (this._ctx.away && this._ctx.away.covering) || [];
        const running = away.find((a) => a.running);
        const parts = [];
        if (running) {
            parts.push(`<span class="ps-ai-ctx-away">${frappe.utils.icon("users", "xs")} ${
                __("You are away until {0}. {1} is covering your approvals.",
                   [esc(frappe.datetime.str_to_user(running.to_date)), esc(running.substitute_name)])}</span>`);
        } else if (away.length) {
            parts.push(`<span class="ps-ai-ctx-away">${
                __("Away from {0} to {1}; {2} will cover.",
                   [esc(frappe.datetime.str_to_user(away[0].from_date)), esc(frappe.datetime.str_to_user(away[0].to_date)),
                    esc(away[0].substitute_name)])}</span>`);
        }
        if (covering.length) {
            parts.push(`<span class="ps-ai-ctx-cover">${
                __("You are covering for {0}.", [covering.map((c) =>
                    `${esc(c.original_name)} (${__("until {0}", [esc(frappe.datetime.str_to_user(c.to_date))])})`).join(", ")])}</span>`);
        }
        this.wrapper.find(".ps-ai-away-label").text(running ? __("Away: on") : __("Away"));
        this.wrapper.find(".ps-ai-away-btn").toggleClass("btn-warning", !!running).toggleClass("btn-default", !running);
        this.wrapper.find(".ps-ai-ctx-banner").html(parts.join(" ")).toggle(parts.length > 0);
        this._paint_stock_note();
    }

    // About the Pending list only: stock transfers do show under My Requests and Sent Back.
    _paint_stock_note() {
        this.wrapper.find(".ps-ai-stock-note")
            .toggle(!!this._ctx.stock_entry_approver && this._active_tab === "pending");
    }

    // Only what waits on a decision is "pending"; the rest sits in closed sections underneath.
    _split_rows(rows) {
        this.items = rows.filter((i) => _bucket_of(i) === "decide");
        this.aside = {};
        SIDE_SECTIONS.forEach((s) => {
            this.aside[s.key] = rows.filter((i) => s.buckets.includes(_bucket_of(i)));
        });
        this._by_name = new Map(rows.map((i) => [i.name, i]));
    }

    _all_rows() {
        return this.items.concat(...SIDE_SECTIONS.map((s) => this.aside[s.key] || []));
    }

    // ── Pending tab ───────────────────────────────────────────────────────────
    // Grouped as before (Approval / Decision / Acknowledgement pending), each group a coloured
    // section with its count. A row: waiting pill, document and type, party, amount, and the
    // approve / reject buttons; anything else behind "⋯". Clicking a row opens its detail.

    _render() {
        const $body = this.wrapper.find(".ps-ai-body");
        if (!this.data) return;
        const items = this.items;

        const in_company = this._in_company(items).length;
        this.wrapper.find(".ps-ai-total-badge").text(in_company || "").toggle(!!in_company);

        // One option per transaction as a human reads it, so a credit note is offered as
        // "Sales Return" and picking it leaves the sales behind.
        const $dt_sel = this.wrapper.find(".ps-ai-dt-filter");
        const keep = this._filter_doctype;
        const options = new Map();
        this._all_rows().forEach((i) => options.set(i.transaction_filter || i.doctype, i.transaction || i.doctype));
        $dt_sel.html(`<option value="">${__("All transactions")}</option>`);
        [...options.entries()]
            .sort((a, b) => a[1].localeCompare(b[1]))
            .forEach(([value, label]) => $dt_sel.append(`<option value="${esc(value)}">${esc(label)}</option>`));
        if (keep && options.has(keep)) $dt_sel.val(keep);
        else this._filter_doctype = "";

        this._render_filter_bar();
        this._paint_tiles();
        this._paint_chips();

        this._multi_company = new Set(this._all_rows().flatMap(companies_of)).size > 1;

        if (!items.length) {
            $body.html(`
                <div class="ps-ai-empty">
                    ${frappe.utils.icon("tick", "xl")}
                    <h4>${__("All clear")}</h4>
                    <p>${__("Nothing is waiting on you.")}</p>
                </div>
                <div class="ps-ai-groups"></div>
            `);
            this._render_side_sections($body.find(".ps-ai-groups"));
            this._apply_filter();
            this._paint_upcoming();
            return;
        }

        $body.html(`
            <div class="ps-ai-selbar" style="display:none">
                <span class="ps-ai-sel-count"></span>
                <button class="btn btn-xs ps-ai-soft-ok ps-ai-bulk-btn">✓ ${__("Approve")}</button>
                <button class="btn btn-xs ps-ai-soft-no ps-ai-bulk-reject-btn">✕ ${__("Reject")}</button>
                <button class="btn btn-xs btn-default ps-ai-bulk-fwd-btn">⇢ ${__("Forward")}</button>
                <button class="btn btn-xs btn-link ps-ai-sel-clear">${__("Clear")}</button>
            </div>
            <div class="ps-ai-groups"></div>
            <div class="ps-ai-filter-empty" style="display:none">${__("Nothing matches the filters.")}</div>
        `);
        const $groups = $body.find(".ps-ai-groups");
        const sorted = this._sorted_items();
        CATEGORY_LABELS.forEach((label) => {
            const group_items = sorted.filter((i) => i.category === label);
            if (group_items.length) this._render_group($groups, label, group_items);
        });
        // anything the server categorised outside the three known headings
        const other = sorted.filter((i) => !CATEGORY_LABELS.includes(i.category));
        if (other.length) this._render_group($groups, __("Other"), other);
        this._render_side_sections($groups);

        $body.find(".ps-ai-bulk-btn").on("click", () => this._bulk_action("approve"));
        $body.find(".ps-ai-bulk-reject-btn").on("click", () => this._bulk_action("reject"));
        $body.find(".ps-ai-bulk-fwd-btn").on("click", () => this._bulk_forward());
        $body.find(".ps-ai-sel-clear").on("click", () => this._clear_selection());

        this._apply_filter();
        this._paint_upcoming();
    }

    // ── Coming to you ─────────────────────────────────────────────────────────
    // Documents still at an earlier step whose route reaches a step this user acts on. Read
    // only: nothing can be approved before it arrives; the row says where it is now.

    _load_upcoming() {
        _call(API + "approval_requests.get_upcoming_approvals", {}).then((r) => {
            this._upcoming = r.ok ? (r.message || []) : [];
            this._upcoming_by_name = new Map(this._upcoming.map((i) => [i.name, i]));
            if (this._active_tab === "pending") this._paint_upcoming();
        });
    }

    _paint_upcoming() {
        const $groups = this.wrapper.find(".ps-ai-groups");
        $groups.find(".ps-ai-sec.is-upcoming").remove();
        const rows = this._upcoming || [];
        if (!$groups.length || !rows.length) return;
        const collapsed = this.collapsed.__upcoming !== false && this.collapsed.__upcoming !== undefined
            ? true : false;
        const $sec = $(`
            <section class="ps-ai-sec is-upcoming${collapsed ? " is-collapsed" : ""}">
                <header class="ps-ai-sec-head">
                    <span class="ps-ai-sec-title">${__("Coming to you")}</span>
                    <span class="ps-ai-sec-count">${rows.length}</span>
                    <span class="ps-ai-dim ps-ai-sec-note">${__("still at an earlier step; it reaches you later")}</span>
                    <span class="ps-ai-sec-toggle">${frappe.utils.icon("small-down", "xs")}</span>
                </header>
                <div class="ps-ai-sec-body">
                    <table class="ps-ai-list">
                        <colgroup>
                            <col class="c-chk"><col class="c-wait"><col class="c-doc">
                            <col class="c-party"><col class="c-amt"><col class="c-act">
                        </colgroup>
                        <tbody class="ps-ai-tbody">${rows.map((row) => {
                            const pri = ["High", "Urgent", "Critical"].includes(row.priority)
                                ? `<span class="ps-ai-pill ${row.priority === "High" ? "is-warning" : "is-danger"}">${esc(__(row.priority))}</span>` : "";
                            return `
                            <tr class="ps-ai-row is-upcoming" data-name="${esc(row.name)}">
                                <td class="c-chk"></td>
                                <td class="c-wait" data-label="${__("At this step")}"><span class="ps-ai-pill is-muted"
                                    title="${__("Days at its current step")}">${row.waiting_days}d</span></td>
                                <td class="c-doc" data-label="${__("Document")}">
                                    <div class="ps-ai-doc"><span class="ps-ai-chev">${frappe.utils.icon("right", "xs")}</span>
                                        <a class="ps-ai-docno" href="${esc(row.doc_url)}" target="_blank">${esc(row.docname)}</a>${pri}</div>
                                    <div class="ps-ai-sub ps-ai-ellipsis">${esc(row.transaction || row.doctype)} · ${__("now at {0}", [esc(row.state)])}</div>
                                </td>
                                <td class="c-party" data-label="${__("Party")}">
                                    <div class="ps-ai-ellipsis" title="${esc(row.party)}">${esc(row.party || "—")}</div>
                                    ${row.creator ? `<div class="ps-ai-sub">${__("by {0}", [esc(row.creator)])}</div>` : ""}
                                </td>
                                <td class="c-amt" data-label="${__("Amount")}">${esc(row.amount_display || "")}</td>
                                <td class="c-act"><div class="ps-ai-actions">
                                    <span class="ps-ai-pill is-accent" title="${__("{0} step(s) away", [row.steps_away])}">${
                                        __("Reaches you at {0}", [esc(row.reaches_at)])}</span>
                                </div></td>
                            </tr>
                            <tr class="ps-ai-detail-row" data-name="${esc(row.name)}" style="display:none">
                                <td colspan="6"><div class="ps-ai-detail"></div></td>
                            </tr>`;
                        }).join("")}</tbody>
                    </table>
                </div>
            </section>
        `);
        $sec.find(".ps-ai-sec-head").on("click", () => {
            const now = !$sec.hasClass("is-collapsed");
            this.collapsed.__upcoming = now;
            $sec.toggleClass("is-collapsed", now);
        });
        $sec.find("tr.ps-ai-row").on("click", (e) => {
            if ($(e.target).closest("a, button, input").length) return;
            const $tr = $(e.currentTarget);
            const row = this._upcoming_by_name.get($tr.attr("data-name"));
            if (row) this._toggle_detail($tr, $tr.next(".ps-ai-detail-row"), row);
        });
        const $aside = $groups.find(".ps-ai-sec.is-aside").first();
        if ($aside.length) $aside.before($sec);
        else $groups.append($sec);
        this._apply_filter({ keep_selection: true });
    }

    _sorted_items() {
        const items = [...this.items];
        const key = this._sort_key || "";
        if (!key) return items;   // the server's order: priority, then longest on my desk
        const by = {
            waiting: (a, b) => (b.waiting_days ?? b.days ?? 0) - (a.waiting_days ?? a.days ?? 0),
            recent:  (a, b) => (b.creation_iso || "").localeCompare(a.creation_iso || ""),
            amount:  (a, b) => (Number(b.amount) || 0) - (Number(a.amount) || 0),
            party:   (a, b) => (a.party || "").localeCompare(b.party || ""),
        }[key];
        return by ? items.sort(by) : items;
    }

    // The Pending-only dropdowns in the Filters panel. One with a single value narrows nothing,
    // so it is not offered.
    _render_filter_bar() {
        const labels = {
            category: __("All categories"), company: __("All companies"), priority: __("All priorities"),
            role: __("Any role"), creator: __("Anyone"), state: __("Any stage"),
        };
        const value_of = {
            category: (i) => i.category, company: companies_of, priority: (i) => i.priority,
            role: (i) => i.role_id, creator: (i) => i.creator, state: (i) => i.state,
        };
        Object.keys(labels).forEach((f) => {
            const values = [...new Set(this.items.flatMap(value_of[f]).filter(Boolean))];
            if (f === "category") values.sort((a, b) => CATEGORY_LABELS.indexOf(a) - CATEGORY_LABELS.indexOf(b));
            else if (f === "priority") values.sort((a, b) => (PRIORITY_WEIGHT[a] ?? 3) - (PRIORITY_WEIGHT[b] ?? 3));
            else values.sort((a, b) => String(a).localeCompare(String(b)));
            const $sel = this.wrapper.find(`.ps-ai-f[data-f="${f}"]`);
            if (this._f[f] && !values.includes(this._f[f])) this._f[f] = "";
            $sel.html(`<option value="">${labels[f]}</option>` +
                values.map((v) => `<option value="${esc(v)}">${esc(__(v))}</option>`).join(""));
            $sel.val(this._f[f]);
            const useful = values.length > 1;
            $sel.attr("data-useful", useful ? "1" : "0").toggle(useful && this._active_tab === "pending");
        });
    }

    // kept for callers that refresh the summary after a change (drop_handled)
    _render_stats_bar() {
        this._paint_tiles();
    }

    _render_side_sections($groups) {
        SIDE_SECTIONS.forEach((side) => {
            const rows = this.aside[side.key] || [];
            if (rows.length) this._render_group($groups, side.title(), rows, side);
        });
    }

    // `side` marks a section of rows that are not waiting: closed at first, nothing to tick.
    _render_group($groups, label, items, side) {
        const tone = side ? "is-other is-aside"
            : { "Approval Pending": "is-approval", "Decision Pending": "is-decision",
                "Acknowledgement Pending": "is-ack" }[label] || "is-other";
        const key = side ? "__" + side.key : label;
        const collapsed = side ? this.collapsed[key] !== false : !!this.collapsed[key];
        const $grp = $(`
            <section class="ps-ai-sec ${tone}${collapsed ? " is-collapsed" : ""}" data-group="${esc(label)}">
                <header class="ps-ai-sec-head">
                    ${side ? "" : `<input type="checkbox" class="ps-ai-sec-chk" title="${__("Select all shown in this group")}" />`}
                    <span class="ps-ai-sec-title">${esc(side ? label : __(label))}</span>
                    <span class="ps-ai-sec-count">${items.length}</span>
                    ${side ? `<span class="ps-ai-dim ps-ai-sec-note">${esc(side.note())}</span>` : ""}
                    <span class="ps-ai-sec-toggle">${frappe.utils.icon("small-down", "xs")}</span>
                </header>
                <div class="ps-ai-sec-body">
                    <table class="ps-ai-list">
                        <colgroup>
                            <col class="c-chk"><col class="c-wait"><col class="c-doc">
                            <col class="c-party"><col class="c-amt"><col class="c-act">
                        </colgroup>
                        <tbody class="ps-ai-tbody"></tbody>
                    </table>
                </div>
            </section>
        `);
        const $tbody = $grp.find(".ps-ai-tbody");
        items.forEach((item) => this._render_row($tbody, item));

        $grp.find(".ps-ai-sec-head").on("click", (e) => {
            if ($(e.target).closest("input").length) return;
            this.collapsed[key] = !$grp.hasClass("is-collapsed");
            $grp.toggleClass("is-collapsed", this.collapsed[key]);
        });
        // only the rows on screen: a filtered-out row is never ticked behind the user's back
        $grp.find(".ps-ai-sec-chk").on("change", (e) => {
            const checked = $(e.target).is(":checked");
            $tbody.find("tr.ps-ai-row:visible .ps-ai-row-chk:not(:disabled)").prop("checked", checked);
            this._update_selection();
        });
        $tbody.on("change", ".ps-ai-row-chk", () => this._update_selection());
        $groups.append($grp);
    }

    // ── One row, and its detail ───────────────────────────────────────────────

    _render_row($tbody, item) {
        const waiting   = item.waiting_days ?? item.days ?? 0;
        const bucket    = _bucket_of(item);
        const aside     = bucket !== "decide";
        // the server blanked it: say which document, offer nothing that would open it
        const no_access = bucket === "no_access";
        const meta_all  = item.action_meta || {};
        // An ad-hoc approver forwarded to with "return to me" gives input only; the engine sends
        // the document back to the forwarder whatever they press.
        const input_only = !!(item.is_adhoc && item.return_to_originator) && !no_access;
        const all_acts  = input_only ? [] : (item.available_actions || []);
        // the engine refuses these to the person who raised the document
        const usable    = all_acts.filter((a) => !(meta_all[a] || {}).self_blocked);
        const own_doc   = all_acts.length > usable.length;
        const pos = usable.find((a) => _action_btn_class(a) === "btn-success");
        const neg = usable.find((a) => _action_btn_class(a) === "btn-danger");
        let inline = [pos, neg].filter(Boolean);
        if (!inline.length && usable.length) inline = [usable[0]];
        const more = usable.filter((a) => !inline.includes(a));
        const can_forward = !item.ladder && !item.is_adhoc && !item.is_waiting;

        const button = (a) => {
            const m = meta_all[a] || {};
            const locked = !!(m.attachment_missing || m.cancelled_link);
            const why = m.cancelled_link ? _cancelled_text(item.cancelled_links)
                : __("Attach a supporting file to the document first");
            const kind = _action_btn_class(a);
            const cls = kind === "btn-success" ? "ps-ai-soft-ok" : kind === "btn-danger" ? "ps-ai-soft-no" : "ps-ai-soft";
            return `<button class="btn btn-xs ${cls} ps-ai-act-btn" data-action="${esc(a)}" ${locked ? "disabled" : ""}
                title="${esc(locked ? why : __(a))}">${
                locked ? "🔒 " : ""}${esc(__(a))}</button>`;
        };

        let act_html = inline.map(button).join("");
        if (input_only) {
            act_html += `<button class="btn btn-xs ps-ai-soft ps-ai-return-btn"
                title="${__("Return to the original approver with your input (no advance)")}">↩ ${__("Return with input")}</button>`;
        }
        if (no_access) {
            act_html += `<span class="ps-ai-tag" title="${
                __("You may not open this document. Forward it, or ask your System Manager.")}">${__("No access")}</span>`;
        } else if (item.is_waiting) {
            act_html += `<span class="ps-ai-tag" title="${__("Forwarded — waiting on {0}",
                [esc(item.waiting_with || __("another approver"))])}">${__("With {0}",
                [esc(item.waiting_with || __("another approver"))])}</span>`;
        } else if (own_doc && !inline.length) {
            act_html += `<span class="ps-ai-tag" title="${
                __("You raised this document; this step has to be taken by somebody else")}">${__("Your document")}</span>`;
        } else if (!usable.length && !input_only) {
            act_html += `<span class="ps-ai-tag">${__("No action")}</span>`;
        }
        // a row nobody may open here has a menu only if it can still be handed on
        if (!no_access || can_forward) {
            act_html += `<button class="btn btn-xs btn-default ps-ai-more-btn" title="${__("More")}">${
                frappe.utils.icon("dot-horizontal", "xs")}</button>`;
        }

        const selectable = !aside && !!(item.bulk_approve || item.bulk_reject || can_forward);
        const doc_days = item.doc_days ?? waiting;
        const tone = waiting > 30 ? "is-danger" : waiting > 7 ? "is-warning" : "is-ok";
        const pri = ["High", "Urgent", "Critical"].includes(item.priority)
            ? `<span class="ps-ai-pill ${item.priority === "High" ? "is-warning" : "is-danger"}">${esc(__(item.priority))}</span>`
            : "";
        const sub = [item.transaction || item.doctype, item.state,
                     item.covering_for ? __("covering for {0}", [item.covering_for]) : "",
                     item.is_adhoc && !input_only ? __("forwarded to you") : ""]
            .filter(Boolean).map((s) => esc(s)).join(" · ");
        const party_sub = [item.creator ? __("by {0}", [item.creator]) : "",
                           this._multi_company ? companies_of(item).join(", ") : ""].filter(Boolean).map((s) => esc(s)).join(" · ");

        const $row = $(`
            <tr class="ps-ai-row${aside ? " is-aside" : ""}" data-name="${esc(item.name)}">
                <td class="c-chk">${aside ? "" : `<input type="checkbox" class="ps-ai-row-chk" ${selectable ? "" : "disabled"} />`}</td>
                <td class="c-wait" data-label="${__("Waiting")}">
                    <span class="ps-ai-pill ${aside ? "is-muted" : tone}" title="${
                        aside ? __("At this step since {0}", [esc(item.waiting_since || item.date)])
                              : __("With you since {0}", [esc(item.waiting_since || item.date)])}">${waiting}d</span>
                    ${doc_days - waiting >= 3 ? `<div class="ps-ai-sub" title="${__("Raised {0}", [esc(item.date)])}">${
                        __("raised {0}d", [doc_days])}</div>` : ""}
                </td>
                <td class="c-doc" data-label="${__("Document")}">
                    <div class="ps-ai-doc">
                        ${no_access
                            ? `<span class="ps-ai-docno">${esc(item.docname)}</span>`
                            : `<span class="ps-ai-chev">${frappe.utils.icon("right", "xs")}</span>
                               <a class="ps-ai-docno" href="${esc(item.doc_url)}" target="_blank">${esc(item.docname)}</a>`}
                        ${pri}
                    </div>
                    <div class="ps-ai-sub ps-ai-ellipsis" title="${esc(item.doctype)}">${sub}</div>
                    ${_cancelled_pill(item.cancelled_links)}
                </td>
                <td class="c-party" data-label="${__("Party")}">
                    <div class="ps-ai-ellipsis" title="${esc(item.party || "")}">${esc(item.party || "—")}</div>
                    ${party_sub ? `<div class="ps-ai-sub ps-ai-ellipsis">${party_sub}</div>` : ""}
                </td>
                <td class="c-amt" data-label="${__("Amount")}">${esc(item.amount_display || "")}</td>
                <td class="c-act"><div class="ps-ai-actions">${act_html}</div></td>
            </tr>
            <tr class="ps-ai-detail-row" data-name="${esc(item.name)}" style="display:none">
                <td colspan="6"><div class="ps-ai-detail"></div></td>
            </tr>
        `);

        const $main = $row.filter(".ps-ai-row");
        const toggle = () => this._toggle_detail($main, $row.filter(".ps-ai-detail-row"), item);
        $main.on("click", (e) => {
            if (no_access || $(e.target).closest("input, button, a, select, label").length) return;
            toggle();
        });
        $main.find(".ps-ai-act-btn").on("click", (e) => this._do_action(item, $(e.currentTarget).data("action")));
        $main.find(".ps-ai-return-btn").on("click", () => this._do_return(item.name, item.docname));
        $main.find(".ps-ai-more-btn").on("click", (e) => {
            e.stopPropagation();
            const entries = more.map((a) => {
                const m = meta_all[a] || {};
                const locked = !!(m.attachment_missing || m.cancelled_link);
                return { label: (locked ? "🔒 " : "") + __(a), disabled: locked, run: () => this._do_action(item, a) };
            });
            if (can_forward) entries.push({ label: __("Forward…"), run: () => this._do_forward([item]) });
            if (!no_access) {
                entries.push({ label: $main.hasClass("is-open") ? __("Hide details") : __("Show details"), run: toggle });
                entries.push({ label: __("Open document"), run: () => window.open(item.doc_url, "_blank", "noopener") });
            }
            this._open_menu($(e.currentTarget), entries);
        });

        $tbody.append($row);
    }

    _toggle_detail($main, $detail_row, item) {
        if ($detail_row.is(":visible")) {
            $detail_row.hide();
            $main.removeClass("is-open");
            return;
        }
        $detail_row.show();
        $main.addClass("is-open");
        const $box = $detail_row.find(".ps-ai-detail");
        if ($box.data("loaded")) return;
        $box.data("loaded", true);
        this._render_detail($box, item);
    }

    // A row somebody else just handled (realtime): take it off the list without reloading the
    // rest, so a half-made selection survives. Only rows at a stage that closed go: a user who
    // holds the next stage too keeps the row the document has just arrived at.
    drop_handled(doctype, docname, by, states) {
        const closed = Array.isArray(states) && states.length ? new Set(states) : null;
        const gone = this._all_rows().filter((i) => i.doctype === doctype && i.docname === docname
            && (!closed || closed.has(i.state)));
        if (!gone.length) return;
        const gone_names = new Set(gone.map((i) => i.name));
        this.items = this.items.filter((i) => !gone_names.has(i.name));
        Object.keys(this.aside).forEach((k) => {
            this.aside[k] = this.aside[k].filter((i) => !gone_names.has(i.name));
        });
        gone.forEach((i) => {
            if (this._by_name) this._by_name.delete(i.name);
            this.wrapper.find("tr").filter((_, tr) => $(tr).attr("data-name") === i.name).remove();
        });
        if (by) {
            frappe.show_alert({ message: __("{0} was handled by {1}", [esc(docname), esc(by)]), indicator: "blue" }, 6);
        }
        if (this._active_tab === "pending") {
            if (!this.items.length) this._render();
            else {
                this._render_stats_bar();
                this._apply_filter({ keep_selection: true });
            }
        }
    }

    // ── Approval chain ────────────────────────────────────────────────────────
    // Drawn per document, not per workflow: these chains fork on the document itself.
    _load_lifecycle($life, item, opts) {
        $life.html(`<div class="ps-ai-life-loading text-muted">${__("Loading approval chain…")}</div>`);
        frappe.call({
            method: API + "approvals.get_document_lifecycle",
            args: { doctype: item.doctype, docname: item.docname },
            callback: (r) => this._paint_lifecycle($life, (r && r.message) || {}, opts),
            error: () => {
                $life.html(`<div class="text-muted">${__("Could not load the approval chain.")}</div>`);
            },
        });
    }

    // The chain on one line (✓ done — ● where it is — ○ still to come), then two one-line
    // toggles: what happened, in order; who can act now.
    _paint_lifecycle($life, d, opts) {
        opts = opts || {};
        const chain = d.chain || [];
        if (!chain.length) {
            $life.html(`<div class="text-muted">${__("No approval chain for this document.")}</div>`);
            return;
        }

        let steps = "";
        chain.forEach((ph, i) => {
            const cls = `ps-ai-ph ps-ai-ph-${ph.status}`;
            const dot = ph.status === "done" ? "✓" : ph.status === "current" ? "●" : "○";
            const who = ph.by
                ? `<span class="ps-ai-ph-by">${esc(ph.by)}</span>`
                : (ph.roles || []).length
                    ? `<span class="ps-ai-ph-role">${esc(ph.roles.join(" / "))}</span>`
                    : "";
            steps += `<div class="${cls}" title="${esc(ph.state)}">
                    <div class="ps-ai-ph-dot">${dot}</div>
                    <div class="ps-ai-ph-label">${esc(ph.state)}</div>
                    ${who}
                </div>`;
            if (i < chain.length - 1) steps += `<div class="ps-ai-ph-link"></div>`;
        });

        const toggle = (label, count, body, open) => `
            <div class="ps-ai-who">
                <div class="ps-ai-who-toggle" role="button" tabindex="0">
                    <span class="ps-ai-who-caret">${open ? "▾" : "▸"}</span>
                    ${label} <span class="text-muted">(${count})</span>
                </div>
                <div class="ps-ai-who-body" style="display:${open ? "block" : "none"}">${body}</div>
            </div>`;
        const names = (users) => (users || []).map((u) => esc(u.full_name)).join(", ");

        let trail = "";
        const events = d.events || [];
        if (events.length) {
            trail = toggle(__("What happened, in order"), events.length, events.map((ev) => `
                <div class="ps-ai-ev">
                    <span class="ps-ai-ev-dot">✓</span>
                    <span class="ps-ai-ev-who">${esc(ev.by || ev.user || __("Unknown"))}</span>
                    ${ev.role ? `<span class="ps-ai-ev-role">${esc(ev.role)}</span>` : ""}
                    <span class="ps-ai-ev-state">${esc(ev.state || __("Draft"))}
                        <span class="ps-ai-ev-arrow">→</span>
                        <b>${esc(ev.to_state || "")}</b></span>
                    <span class="ps-ai-ev-on">${esc(ev.on || "")}</span>
                </div>`).join(""), !!opts.history);
        }

        let holders = "";
        const roles = d.roles || [];
        if (roles.length) {
            const total = roles.reduce((n, r) => n + (r.count || 0), 0);
            holders = toggle(__("Who can act now"), total, roles.map((r) => `
                <div class="ps-ai-who-line"><b>${esc(r.role)}</b> <span class="text-muted">(${r.count})</span> ${
                    (r.users || []).length ? names(r.users) : `<span class="text-muted">${__("nobody holds this role")}</span>`}</div>`
            ).join(""), false);
        }

        $life.html(`<div class="ps-ai-life-chain">${steps}</div>${trail}${holders}`);
        $life.find(".ps-ai-who-toggle").on("click keypress", function (e) {
            if (e.type === "keypress" && e.which !== 13 && e.which !== 32) return;
            e.stopPropagation();
            const $b = $(this).siblings(".ps-ai-who-body");
            $b.toggle();
            $(this).find(".ps-ai-who-caret").text($b.is(":visible") ? "▾" : "▸");
        });
    }

    // ── Detail panel ──────────────────────────────────────────────────────────
    // Where it is in its approval chain, then its key fields; used by Pending and My Requests.
    // Two boxes on purpose: each loader replaces the whole of the box it is given.

    _render_detail($box, item) {
        $box.html(`<div class="ps-ai-dcard"><div class="ps-ai-life"></div><div class="ps-ai-fields"></div></div>`);
        this._load_lifecycle($box.find(".ps-ai-life"), item);
        this._load_preview($box.find(".ps-ai-fields"), item.doctype, item.docname);
    }

    // The document's key fields. Read through frappe.client.get, which checks the document
    // itself and strips the fields above the viewer's level.
    _load_preview($container, doctype, docname) {
        const failed = () => $container.html(
            `<span class="text-muted">${__("Could not load document.")}</span>`);
        frappe.model.with_doctype(doctype, () => frappe.call({
            method: "frappe.client.get",
            args: { doctype, name: docname },
            callback: (r) => {
                const doc  = r && r.message;
                const meta = frappe.get_meta(doctype);
                if (!doc || !meta) return failed();

                const SKIP_TYPES = new Set([
                    "Section Break","Column Break","HTML","Button","Tab Break",
                    "Code","JSON","Long Text","Small Text","Text","Text Editor","Signature",
                    "Attach","Attach Image","Barcode","Geolocation",
                    "Table","Table MultiSelect","Password",
                ]);
                // Noisy / technical fieldnames that clutter the preview
                const SKIP_NAMES = new Set([
                    "exchange_rate","conversion_rate","base_exchange_rate",
                    "naming_series","amended_from","amended_to",
                    "docstatus","idx","owner","modified","modified_by","creation","name",
                    "workflow_state","letter_head","select_print_heading",
                    "tc_name","terms","taxes_and_charges","shipping_rule",
                    "discount_amount","additional_discount_percentage",
                    "apply_discount_on","in_words","base_in_words",
                    "language","meta_image","status_field","source",
                    // base/system fields common across ERPNext doctypes
                    "base_grand_total","base_net_total","base_total","base_tax_withholding_net_total",
                    "outstanding_amount","debit_to","credit_to","against_expense_account",
                    "against_income_account","remarks","user_remark","instructions",
                    "total_advance","total_taxes_and_charges","total_billing_amount",
                    "update_stock","set_warehouse","set_target_warehouse",
                    "scan_barcode","barcode","image","company_address_display","customer_address",
                    "contact_display","contact_email","contact_mobile",
                    "shipping_address_name","billing_address",
                ]);

                // Priority: in_preview → bold → in_list_view → any visible field
                const candidates = meta.fields.filter((f) =>
                    !SKIP_TYPES.has(f.fieldtype) &&
                    !SKIP_NAMES.has(f.fieldname) &&
                    !f.hidden &&
                    !f.print_hide &&
                    doc[f.fieldname] != null &&
                    doc[f.fieldname] !== ""
                );
                const priority = (f) => f.in_preview ? 0 : f.bold ? 1 : f.in_list_view ? 2 : 3;
                candidates.sort((a, b) => priority(a) - priority(b));

                const _strip_html = (s) => {
                    const d = document.createElement("div");
                    d.innerHTML = s;
                    return d.textContent || d.innerText || s;
                };
                const _fmt_val = (f, val) => {
                    if (f.fieldtype === "Check")
                        return val ? __("Yes") : __("No");
                    if (f.fieldtype === "Date")
                        return frappe.datetime.str_to_user(val) || val;
                    if (f.fieldtype === "Datetime")
                        return frappe.datetime.str_to_user(val) || val;
                    if (["Currency","Float","Int","Percent"].includes(f.fieldtype))
                        return _strip_html(frappe.format(val, f, {}, doc) || String(val));
                    if (typeof val === "object" || Array.isArray(val))
                        return null; // skip complex objects
                    return String(val);
                };

                const rows = candidates.slice(0, 8)
                    .map((f) => {
                        const rendered = _fmt_val(f, doc[f.fieldname]);
                        if (rendered === null) return "";
                        return `<div class="ps-ai-prev-row">
                            <span class="ps-ai-prev-label">${esc(__(f.label || f.fieldname))}</span>
                            <span class="ps-ai-prev-val">${esc(rendered)}</span>
                        </div>`;
                    })
                    .filter(Boolean);

                $container.html(rows.length
                    ? `<div class="ps-ai-prev-grid">${rows.join("")}</div>`
                    : `<span class="text-muted">${__("No key fields to preview.")}</span>`
                );
            },
            error: failed,
        }));
    }

    // ── Single action with comment dialog ─────────────────────────────────────

    _do_action(item, action) {
        const meta = (item.action_meta || {})[action] || {};
        const need_reason = !!meta.requires_comment;
        const dlg = new frappe.ui.Dialog({
            title: `${__(action)}: ${item.docname}`,
            fields: [
                {
                    fieldtype: "HTML",
                    fieldname: "doc_info",
                    options: `<div class="ps-ai-dlg-info">
                        <strong>${__("Transaction")}:</strong> ${esc(item.transaction || item.doctype)}<br>
                        <strong>${__("Document")}:</strong> ${esc(item.docname)}
                        ${item.party ? `<br><strong>${__("Party")}:</strong> ${esc(item.party)}` : ""}
                        ${item.amount_display ? `<br><strong>${__("Amount")}:</strong> ${esc(item.amount_display)}` : ""}
                        ${meta.next_state ? `<br><strong>${__("Moves to")}:</strong> ${esc(meta.next_state)}` : ""}
                        ${meta.requires_attachment ? `<br><span class="text-success">📎 ${__("Supporting file attached")}</span>` : ""}
                    </div>`,
                },
                {
                    fieldtype: "Small Text",
                    fieldname: "comment",
                    label: need_reason ? __("Reason") : __("Comment"),
                    reqd: need_reason ? 1 : 0,
                    description: need_reason
                        ? __("Required. Sent to {0} with the {1}.", [esc(item.creator || __("the person who raised it")), __(action)])
                        : __("Optional note added to the document."),
                },
            ],
            primary_action_label: __(action),
            primary_action: (vals) => {
                const comment = (vals.comment || "").trim();
                if (need_reason && !comment) {
                    frappe.msgprint(__("Give a reason for {0}.", [__(action)]));
                    return;
                }
                dlg.hide();
                frappe.dom.freeze(__("Applying — {0}…", [action]));
                frappe.call({
                    method: API + "approvals.quick_apply_workflow_action",
                    args: Object.assign(
                        { doctype: item.doctype, docname: item.docname, action, comment, enforce_reason: 1 },
                        // a ladder row's "state" is a level label, not a workflow state
                        item.ladder ? {} : { expected_state: item.state }
                    ),
                    callback: (r) => {
                        frappe.dom.unfreeze();
                        if (r.message?.success) {
                            frappe.show_alert({ message: __("{0} — {1} applied.", [item.docname, action]), indicator: "green" });
                            this.load();
                        }
                    },
                    error: () => { frappe.dom.unfreeze(); this.load(); },
                });
            },
        });
        dlg.show();
    }

    // ── Forward to ad-hoc approver (one or many) ──────────────────────────────

    _do_forward(items) {
        const many = items.length > 1;
        const dlg = new frappe.ui.Dialog({
            title: many ? __("Forward {0} documents", [items.length]) : __("Forward: {0}", [items[0].docname]),
            fields: [
                {
                    fieldtype: "HTML",
                    fieldname: "info",
                    options: `<p class="text-muted small">${__("The selected user will receive this action as an ad-hoc approver. Your action will be marked Forwarded. They must be able to open the document.")}</p>
                        ${many ? `<div class="ps-ai-bulk-list">${items.map((i) =>
                            `<div>${esc(i.transaction || i.doctype)} <b>${esc(i.docname)}</b></div>`).join("")}</div>` : ""}`,
                },
                {
                    fieldtype: "Link",
                    fieldname: "to_user",
                    label: __("Forward To"),
                    options: "User",
                    reqd: 1,
                    filters: { enabled: 1, user_type: "System User" },
                },
                {
                    fieldtype: "Small Text",
                    fieldname: "comment",
                    label: __("Note"),
                    description: __("Optional reason for forwarding."),
                },
                {
                    fieldtype: "Check",
                    fieldname: "return_to_originator",
                    label: __("Return to me after their input"),
                    description: __("If ticked, the document comes back to you for final approval after the ad-hoc approver responds — instead of the flow advancing to the next stage."),
                },
            ],
            primary_action_label: __("Forward"),
            primary_action: async (vals) => {
                if (!vals.to_user) {
                    frappe.msgprint(__("Please select a user to forward to."));
                    return;
                }
                dlg.hide();
                const results = [];
                for (let n = 0; n < items.length; n++) {
                    frappe.dom.freeze(__("Forwarding {0} of {1}…", [n + 1, items.length]));
                    const res = await _call(
                        "permission_manager.permission_manager.doctype.pm_workflow_action.pm_workflow_action.forward_workflow_action",
                        { action_name: items[n].name, to_user: vals.to_user, comment: vals.comment || "",
                          return_to_originator: vals.return_to_originator ? 1 : 0 });
                    results.push(Object.assign({ item: items[n] }, res));
                }
                frappe.dom.unfreeze();
                this._show_bulk_result(__("Forward"), results);
                this.load();
            },
        });
        dlg.show();
    }

    _bulk_forward() {
        const items = this._selected_items().filter((i) => !i.ladder && !i.is_adhoc && !i.is_waiting);
        if (items.length) this._do_forward(items);
    }

    // ── Return an ad-hoc action to the originator ──────────────────────────────
    _do_return(action_name, docname) {
        const dlg = new frappe.ui.Dialog({
            title: __("Return: {0}", [docname]),
            fields: [
                {
                    fieldtype: "HTML",
                    fieldname: "info",
                    options: `<p class="text-muted small">${__("Send your input back to the original approver for final approval. The workflow does not advance.")}</p>`,
                },
                {
                    fieldtype: "Small Text",
                    fieldname: "comment",
                    label: __("Comment / Recommendation"),
                },
            ],
            primary_action_label: __("Return to Originator"),
            primary_action: (vals) => {
                dlg.hide();
                frappe.dom.freeze(__("Returning…"));
                frappe.call({
                    method: "permission_manager.permission_manager.doctype.pm_workflow_action.pm_workflow_action.return_adhoc_to_originator",
                    args: { action_name, comment: vals.comment || "" },
                    callback: (r) => {
                        frappe.dom.unfreeze();
                        if (r.message) {
                            frappe.show_alert({ message: __("Returned to the original approver."), indicator: "blue" });
                            this.load();
                        }
                    },
                    error: () => frappe.dom.unfreeze(),
                });
            },
        });
        dlg.show();
    }

    // ── Selection and bulk actions ────────────────────────────────────────────

    _selected_items() {
        return this.wrapper.find("tr.ps-ai-row .ps-ai-row-chk:checked").closest("tr")
            .toArray()
            .map((tr) => this._by_name && this._by_name.get($(tr).attr("data-name")))
            .filter(Boolean);
    }

    // The bar above the list appears only while something is ticked.
    _update_selection() {
        const sel = this._selected_items();
        const $body = this.wrapper.find(".ps-ai-body");
        const $bar = $body.find(".ps-ai-selbar");
        $bar.toggle(sel.length > 0);
        $bar.find(".ps-ai-sel-count").text(__("{0} selected", [sel.length]));
        $bar.find(".ps-ai-bulk-btn").toggle(sel.some((i) => i.bulk_approve));
        $bar.find(".ps-ai-bulk-reject-btn").toggle(sel.some((i) => i.bulk_reject));
        $bar.find(".ps-ai-bulk-fwd-btn").toggle(sel.some((i) => !i.ladder && !i.is_adhoc && !i.is_waiting));
        $body.find("tr.ps-ai-row").each((_, tr) =>
            $(tr).toggleClass("is-selected", $(tr).find(".ps-ai-row-chk").is(":checked")));
        $body.find(".ps-ai-sec").each((_, sec) => {
            const $sec = $(sec);
            const shown = $sec.find("tr.ps-ai-row:visible .ps-ai-row-chk:not(:disabled)");
            $sec.find(".ps-ai-sec-chk").prop("checked", shown.length > 0 && shown.filter(":checked").length === shown.length);
        });
    }

    _clear_selection() {
        this.wrapper.find(".ps-ai-row-chk, .ps-ai-sec-chk").prop("checked", false);
        this._update_selection();
    }

    // A small menu for a row's less common actions, on Frappe's dropdown styles and hung off
    // <body> so the list does not clip it. Labels are set as text, never as HTML.
    _open_menu($btn, entries) {
        $(".ps-ai-menu").remove();
        const $m = $('<div class="dropdown-menu show ps-ai-menu" role="menu"></div>');
        entries.forEach((entry) => {
            const $i = $('<a class="dropdown-item" href="#" role="menuitem"></a>').text(entry.label);
            if (entry.disabled) $i.addClass("disabled");
            $i.on("click", (ev) => {
                ev.preventDefault();
                ev.stopPropagation();
                close();
                if (!entry.disabled) entry.run();
            });
            $m.append($i);
        });
        $("body").append($m);
        const off = $btn.offset();
        const left = Math.max(8, off.left + $btn.outerWidth() - $m.outerWidth());
        $m.css({ position: "absolute", top: off.top + $btn.outerHeight() + 4, left, zIndex: 1050 });
        const close = () => {
            $m.remove();
            $(document).off("click.psaimenu keydown.psaimenu");
            $(window).off("scroll.psaimenu resize.psaimenu");
        };
        setTimeout(() => {
            $(document).on("click.psaimenu", close).on("keydown.psaimenu", (e) => { if (e.key === "Escape") close(); });
            $(window).on("scroll.psaimenu resize.psaimenu", close);
        }, 0);
    }

    _bulk_action(mode) {
        const selected = this._selected_items();
        if (!selected.length) return;
        const is_reject = mode === "reject";

        const chosen = [], skipped = [];
        selected.forEach((item) => {
            const action = is_reject ? item.bulk_reject : item.bulk_approve;
            if (action) chosen.push({ item, action });
            else {
                const metas = Object.values(item.action_meta || {});
                const why = metas.some((m) => m.self_blocked) ? __("your own document")
                    : metas.some((m) => m.cancelled_link) ? __("links a cancelled document")
                    : metas.some((m) => m.attachment_missing) ? __("needs an attachment")
                    : is_reject ? __("no Reject action") : __("no Approve action");
                skipped.push({ item, why });
            }
        });
        if (!chosen.length) {
            frappe.msgprint(__("None of the selected documents can be {0} in bulk.", [is_reject ? __("rejected") : __("approved")]));
            return;
        }

        // what is about to happen, by transaction type and by action, before anybody confirms
        const by_type = {};
        chosen.forEach(({ item }) => {
            const t = item.transaction || item.doctype;
            by_type[t] = (by_type[t] || 0) + 1;
        });
        const actions = [...new Set(chosen.map((c) => c.action))];
        const need_reason = is_reject || chosen.some(({ item, action }) => ((item.action_meta || {})[action] || {}).requires_comment);

        const dlg = new frappe.ui.Dialog({
            title: is_reject ? __("Reject {0} document(s)", [chosen.length]) : __("Approve {0} document(s)", [chosen.length]),
            fields: [
                {
                    fieldtype: "HTML",
                    fieldname: "summary",
                    options: `<div class="ps-ai-bulk-summary">
                        <p>${Object.entries(by_type).map(([t, n]) => `<b>${n}</b> × ${esc(t)}`).join(", ")}
                           — ${__("action")}: <b>${actions.map((a) => esc(__(a))).join(", ")}</b></p>
                        <div class="ps-ai-bulk-list">${chosen.map(({ item, action }) =>
                            `<div>${esc(item.transaction || item.doctype)} <b>${esc(item.docname)}</b>
                                ${item.party ? `· ${esc(item.party)}` : ""} ${item.amount_display ? `· ${esc(item.amount_display)}` : ""}
                                → ${esc(__(action))}</div>`).join("")}</div>
                        ${skipped.length ? `<p class="text-warning" style="margin-top:8px">${__("Left out")} (${skipped.length}):</p>
                            <div class="ps-ai-bulk-list">${skipped.map(({ item, why }) =>
                                `<div>${esc(item.docname)} — ${esc(why)}</div>`).join("")}</div>` : ""}
                    </div>`,
                },
                {
                    fieldtype: "Small Text",
                    fieldname: "comment",
                    label: need_reason ? __("Reason") : __("Comment"),
                    reqd: need_reason ? 1 : 0,
                    description: need_reason
                        ? __("Required. Sent with each document to the person who raised it.")
                        : __("Optional note added to every document."),
                },
            ],
            primary_action_label: is_reject ? __("Reject {0}", [chosen.length]) : __("Approve {0}", [chosen.length]),
            primary_action: async (vals) => {
                const comment = (vals.comment || "").trim();
                if (need_reason && !comment) {
                    frappe.msgprint(__("Give a reason."));
                    return;
                }
                dlg.hide();
                const results = [];
                for (let n = 0; n < chosen.length; n++) {
                    const { item, action } = chosen[n];
                    frappe.dom.freeze(__("Processing {0} of {1}…", [n + 1, chosen.length]));
                    const res = await _call(API + "approvals.quick_apply_workflow_action",
                        Object.assign({ doctype: item.doctype, docname: item.docname, action, comment, enforce_reason: 1 },
                                      item.ladder ? {} : { expected_state: item.state }));
                    results.push(Object.assign({ item, action }, res));
                }
                frappe.dom.unfreeze();
                this._show_bulk_result(is_reject ? __("Reject") : __("Approve"), results);
                this.load();
            },
        });
        dlg.show();
    }

    _show_bulk_result(label, results) {
        const ok = results.filter((r) => r.ok);
        const failed = results.filter((r) => !r.ok);
        if (!failed.length) {
            frappe.show_alert({ message: __("{0}: {1} done.", [label, ok.length]), indicator: "green" });
            return;
        }
        frappe.msgprint({
            title: __("{0}: {1} done, {2} failed", [label, ok.length, failed.length]),
            indicator: "orange",
            message: `<div class="ps-ai-bulk-list">${failed.map((r) =>
                `<div><b>${esc(r.item.docname)}</b> — ${esc(r.error)}</div>`).join("")}</div>`,
        });
    }

    // ── Filter ────────────────────────────────────────────────────────────────

    _item_visible(item) {
        const q = this._search;
        if (q) {
            const hay = [item.transaction, item.doctype, item.docname, item.creator, item.role_id, item.state,
                         item.party, item.amount_display, ...companies_of(item), item.holder]
                .filter(Boolean).join(" ").toLowerCase();
            if (!hay.includes(q)) return false;
        }
        // the filter matches the transaction as labelled, not the table it lives in
        if (this._filter_doctype && (item.transaction_filter || item.doctype) !== this._filter_doctype) return false;
        const ciso = item.creation_iso || "";
        if (this._from_date && ciso < this._from_date) return false;
        if (this._to_date && ciso > this._to_date) return false;
        const f = this._f;
        if (f.category && item.category !== f.category) return false;
        if (!is_in_company(item, f.company)) return false;
        if (f.priority && item.priority !== f.priority) return false;
        if (f.role && item.role_id !== f.role) return false;
        if (f.creator && item.creator !== f.creator) return false;
        if (f.state && item.state !== f.state) return false;
        if (f.flag === "high" && !["High", "Urgent", "Critical"].includes(item.priority)) return false;
        if (f.flag === "overdue" && !((item.waiting_days ?? item.days ?? 0) > 30)) return false;
        return true;
    }

    _apply_filter(opts) {
        // A filter change clears the selection: a tick on a row that is now hidden would
        // otherwise still be acted on. (A row removed by somebody else's action changes no
        // filter, so the rest of the selection is kept.)
        if (!(opts && opts.keep_selection)) this._clear_selection();
        let shown = 0;
        this.wrapper.find("tr.ps-ai-row").each((_, tr) => {
            const $tr = $(tr);
            const key = $tr.attr("data-name");
            const item = (this._by_name && this._by_name.get(key))
                || (this._upcoming_by_name && this._upcoming_by_name.get(key));
            const show = !!item && this._item_visible(item);
            $tr.toggle(show);
            $tr.next(".ps-ai-detail-row").toggle(show && $tr.hasClass("is-open"));
            if (show) shown++;
        });
        // each group shows how many of its rows are on screen, and hides when none is
        this.wrapper.find(".ps-ai-sec").each((_, sec) => {
            const $sec = $(sec);
            const n = $sec.find("tr.ps-ai-row").filter((_, tr) => tr.style.display !== "none").length;
            $sec.find(".ps-ai-sec-count").text(n);
            $sec.toggle(n > 0);
        });
        const total = this.items.length;
        const in_company = this._in_company(this.items).length;
        this.wrapper.find(".ps-ai-total-badge").text(in_company || "").toggle(!!in_company);
        this.wrapper.find(".ps-ai-filter-empty").toggle(total > 0 && shown === 0);
        if (opts && opts.keep_selection) this._update_selection();
    }

    // ── My Requests / My Team ─────────────────────────────────────────────────
    // What I raised (or my team raised) that is still out with an approver: who holds it, for how
    // long, and -- for my own -- a reminder and a withdraw.

    _refresh_requests_badge() {
        // a count only: who holds each one is worked out when the tab is opened
        frappe.call({
            method: API + "approval_requests.get_my_requests",
            args: { scope: "mine", light: 1 },
            callback: (r) => {
                const count = (r.message || []).length;
                this.wrapper.find(".ps-ai-requests-badge").text(count || "").toggle(!!count);
                this._requests_count = count;
                this._paint_tiles();
            },
        });
    }

    _render_requests(scope) {
        const $body = this.wrapper.find(".ps-ai-body");
        $body.html(`<div class="ps-loading">${__("Loading…")}</div>`);
        this._request_scope = scope;
        this._request_rows = [];
        this._team_sent_back = [];
        const calls = [_call(API + "approval_requests.get_my_requests", { scope })];
        if (scope === "team") calls.push(_call(API + "approvals.get_sent_back_documents", { team: 1 }));
        Promise.all(calls).then(([req, sb]) => {
            if (this._request_scope !== scope) return;
            if (!req.ok) {
                $body.html(`<div class="ps-ai-empty"><p>${__("Failed to load.")}</p><p class="text-muted small">${esc(req.error)}</p></div>`);
                return;
            }
            this._request_rows = req.message || [];
            this._team_sent_back = (sb && sb.ok && sb.message) || [];
            this._paint_requests();
        });
    }

    _filter_rows(rows, fields) {
        const term = (this._search || "").trim().toLowerCase();
        const dt = this._filter_doctype || "";
        return rows.filter((row) => {
            if (dt && (row.transaction_filter || row.doctype) !== dt) return false;
            if (this._from_date && row.creation_iso && row.creation_iso < this._from_date) return false;
            if (this._to_date && row.creation_iso && row.creation_iso > this._to_date) return false;
            if (!term) return true;
            return fields.map((f) => row[f]).filter(Boolean).join(" ").toLowerCase().includes(term);
        });
    }

    _paint_requests() {
        const team = this._request_scope === "team";
        const $body = this.wrapper.find(".ps-ai-body");
        const rows = this._filter_rows(this._request_rows || [],
            ["transaction", "doctype", "docname", "state", "party", "with_text", "submitted_by", "company", "mr_cancelled"]);

        let html = `<div class="ps-ai-hist-bar"><span class="text-muted">${
            team ? __("Raised by people who report to you, still waiting on an approver")
                 : __("Raised by you, still waiting on an approver — longest waiting first")
        }</span></div>`;

        if (!rows.length) {
            html += `<div class="ps-ai-empty">${frappe.utils.icon("tick", "xl")}
                <h4>${team ? __("Nothing in flight") : __("Nothing waiting")}</h4>
                <p>${team ? __("No open approvals on your team's documents.")
                          : __("None of your documents is waiting on an approver.")}</p></div>`;
        } else {
            html += `<section class="ps-ai-sec is-accent"><div class="ps-ai-sec-body"><table class="ps-ai-list ps-ai-req-list">
                <colgroup><col class="c-wait"><col class="c-doc"><col class="c-party"><col class="c-amt"><col class="c-act"></colgroup>
                <tbody>${rows.map((row, i) => {
                    const tone = row.waiting_days > 30 ? "is-danger" : row.waiting_days > 7 ? "is-warning" : "is-ok";
                    // a transfer on a cancelled Material Request is hidden from the Warehouse
                    // Dashboard, so naming its approver would send the author waiting on nobody
                    const who = row.mr_cancelled
                        ? `<span class="ps-ai-pill is-danger" title="${__("The warehouse is not asked to accept a transfer whose Material Request was cancelled")}">${
                            __("MR {0} cancelled — delete this transfer or raise a new MR", [esc(row.mr_cancelled)])}</span>`
                        : (row.cancelled_links || []).length
                        ? _cancelled_pill(row.cancelled_links, __("No approver can get this through. Correct the document or delete it."))
                        : row.no_eligible_approver
                        ? `<span class="ps-ai-pill is-danger" title="${__("No approval is open with anybody who can act on this document")}">${
                            __("Nobody can act — contact your System Manager")}</span>`
                        : `<span class="ps-ai-sub">${row.is_forwarded ? __("forwarded to") + " " : __("with") + " "}${esc(row.with_text)}</span>`;
                    return `
                    <tr class="ps-ai-row ps-ai-req-row" data-idx="${i}">
                        <td class="c-wait" data-label="${__("Waiting")}">
                            <span class="ps-ai-pill ${tone}" title="${__("At this stage since {0}", [esc(row.waiting_since)])}">${row.waiting_days}d</span>
                            ${row.doc_days - row.waiting_days >= 3 ? `<div class="ps-ai-sub">${__("raised {0}d", [row.doc_days])}</div>` : ""}
                        </td>
                        <td class="c-doc" data-label="${__("Document")}">
                            <div class="ps-ai-doc"><span class="ps-ai-chev">${frappe.utils.icon("right", "xs")}</span>
                                <a class="ps-ai-docno" href="${esc(row.doc_url)}" target="_blank">${esc(row.docname)}</a></div>
                            <div class="ps-ai-sub ps-ai-ellipsis" title="${esc(row.doctype)}">${esc([row.transaction || row.doctype, row.state].filter(Boolean).join(" · "))}</div>
                        </td>
                        <td class="c-party" data-label="${__("Party")}">
                            <div class="ps-ai-ellipsis" title="${esc(row.party)}">${esc(row.party || "—")}</div>
                            ${team ? `<div class="ps-ai-sub">${__("by {0}", [esc(row.submitted_by)])}</div>` : ""}
                            <div>${who}</div>
                        </td>
                        <td class="c-amt" data-label="${__("Amount")}">${esc(row.amount_display)}</td>
                        <td class="c-act"><div class="ps-ai-actions">
                            ${row.can_remind ? `<button class="btn btn-xs ps-ai-soft ps-ai-remind-btn" ${row.reminded_recently ? "disabled" : ""}
                                title="${row.reminded_recently ? __("Already reminded in the last 24 hours") : __("Send the approver a reminder")}">${
                                row.reminded_recently ? __("Reminded") : "⏰ " + __("Remind")}</button>` : ""}
                            ${row.can_withdraw ? `<button class="btn btn-xs ps-ai-soft-no ps-ai-withdraw-btn"
                                title="${__("Pull it back to draft, with a reason")}">↶ ${__("Withdraw")}</button>` : ""}
                        </div></td>
                    </tr>
                    <tr class="ps-ai-detail-row" data-idx="${i}" style="display:none">
                        <td colspan="5"><div class="ps-ai-detail"></div></td>
                    </tr>`;
                }).join("")}</tbody></table></div></section>`;
        }

        if (team) {
            const sb = this._filter_rows(this._team_sent_back || [],
                ["transaction", "doctype", "docname", "state", "party", "sent_back_by", "submitted_by", "reason"]);
            html += `<div class="ps-ai-hist-bar ps-ai-section-head"><strong>${__("Sent back to your team")}</strong>
                <span class="ps-ai-count">${sb.length}</span></div>`;
            html += sb.length ? this._sent_back_table(sb) : `<p class="text-muted">${__("Nothing sent back.")}</p>`;
        }
        $body.html(html);

        $body.find("tr.ps-ai-req-row").on("click", (e) => {
            if ($(e.target).closest("input, button, a").length) return;
            const $tr = $(e.currentTarget);
            const row = rows[$tr.data("idx")];
            this._toggle_detail($tr, $tr.next(".ps-ai-detail-row"), row);
        });
        $body.find(".ps-ai-remind-btn").on("click", (e) => this._do_remind(rows[$(e.currentTarget).closest("tr").data("idx")]));
        $body.find(".ps-ai-withdraw-btn").on("click", (e) => this._do_withdraw(rows[$(e.currentTarget).closest("tr").data("idx")]));
    }

    _do_remind(row) {
        frappe.confirm(__("Send a reminder about {0} to whoever holds it? (Once a day.)", [esc(row.docname)]), () => {
            frappe.call({
                method: API + "approval_requests.remind_approver",
                args: { doctype: row.doctype, docname: row.docname },
                freeze: true,
                callback: (r) => {
                    frappe.show_alert({ message: __("Reminder sent to {0} people.", [(r.message || {}).reminded || 0]), indicator: "green" });
                    this._render_requests(this._request_scope);
                },
            });
        });
    }

    _do_withdraw(row) {
        const dlg = new frappe.ui.Dialog({
            title: __("Withdraw {0}", [row.docname]),
            fields: [
                {
                    fieldtype: "HTML",
                    fieldname: "info",
                    options: `<p class="text-muted small">${__("Pulls the document back to its first state so you can correct it. The approver's pending action closes, and the withdrawal and your reason are recorded on the document.")}</p>`,
                },
                { fieldtype: "Small Text", fieldname: "reason", label: __("Reason"), reqd: 1 },
            ],
            primary_action_label: __("Withdraw"),
            primary_action: (vals) => {
                if (!(vals.reason || "").trim()) return;
                dlg.hide();
                frappe.call({
                    method: API + "approval_requests.withdraw_request",
                    args: { doctype: row.doctype, docname: row.docname, reason: vals.reason },
                    freeze: true,
                    callback: (r) => {
                        frappe.show_alert({ message: __("{0} withdrawn to {1}.", [row.docname, (r.message || {}).state || ""]), indicator: "blue" });
                        this._render_requests(this._request_scope);
                        this._refresh_requests_badge();
                    },
                });
            },
        });
        dlg.show();
    }

    // ── Out of office ─────────────────────────────────────────────────────────

    _do_away() {
        const mine = (this._ctx.away && this._ctx.away.mine) || [];
        const covering = (this._ctx.away && this._ctx.away.covering) || [];
        const current = mine.length
            ? `<div class="ps-ai-away-list">${mine.map((a) => `
                <div class="ps-ai-away-row">
                    ${a.running ? `<span class="indicator-pill orange">${__("Running")}</span>` : `<span class="indicator-pill blue">${__("Planned")}</span>`}
                    ${esc(frappe.datetime.str_to_user(a.from_date))} → ${esc(frappe.datetime.str_to_user(a.to_date))},
                    ${__("covered by {0}", [`<b>${esc(a.substitute_name)}</b>`])}
                    <button class="btn btn-xs btn-default ps-ai-end-away" data-name="${esc(a.name)}">${a.running ? __("End now") : __("Call off")}</button>
                </div>`).join("")}</div>`
            : `<p class="text-muted small">${__("No absence recorded.")}</p>`;
        const cover_html = covering.length
            ? `<p class="small">${__("You are covering for:")} ${covering.map((c) => `<b>${esc(c.original_name)}</b> (${__("until {0}", [esc(frappe.datetime.str_to_user(c.to_date))])})`).join(", ")}</p>`
            : "";

        const dlg = new frappe.ui.Dialog({
            title: __("Out of office"),
            fields: [
                { fieldtype: "HTML", fieldname: "current", options: current + cover_html },
                { fieldtype: "Section Break", label: __("Record an absence") },
                {
                    fieldtype: "HTML", fieldname: "help",
                    options: `<p class="text-muted small">${__("While you are away, the person you choose may act on the approvals waiting on your roles, for documents you could open yourself. Approvals sent to you by name through the approval chain go to them too. At most 90 days.")}</p>`,
                },
                { fieldtype: "Link", fieldname: "substitute", label: __("Who covers"), options: "User",
                  filters: { enabled: 1, user_type: "System User" } },
                { fieldtype: "Date", fieldname: "from_date", label: __("From"), default: frappe.datetime.get_today() },
                { fieldtype: "Date", fieldname: "to_date", label: __("To") },
                { fieldtype: "Small Text", fieldname: "reason", label: __("Note") },
            ],
            primary_action_label: __("Save absence"),
            primary_action: (vals) => {
                if (!vals.substitute || !vals.from_date || !vals.to_date) {
                    frappe.msgprint(__("Choose who covers, and the From and To dates."));
                    return;
                }
                frappe.call({
                    method: API + "approver_away.set_my_away",
                    args: { substitute: vals.substitute, from_date: vals.from_date, to_date: vals.to_date, reason: vals.reason || "" },
                    freeze: true,
                    callback: () => {
                        dlg.hide();
                        frappe.show_alert({ message: __("Absence saved."), indicator: "green" });
                        this._load_context();
                    },
                });
            },
        });
        dlg.$wrapper.on("click", ".ps-ai-end-away", (e) => {
            const name = $(e.currentTarget).data("name");
            frappe.call({
                method: API + "approver_away.end_my_away",
                args: { name },
                freeze: true,
                callback: () => {
                    dlg.hide();
                    frappe.show_alert({ message: __("Absence ended."), indicator: "blue" });
                    this._load_context();
                },
            });
        });
        dlg.show();
    }

    // ── Sent Back tab ─────────────────────────────────────────────────────────
    // A document an approver rejected or returned for correction leaves every other view; the
    // person who has to fix it was the only one never shown where it went.

    _refresh_sent_back_badge() {
        frappe.call({
            method: API + "approvals.get_sent_back_documents",
            args: { all_users: 0 },
            callback: (r) => {
                this._sent_back_rows = r.message || [];
                const count = this._sent_back_rows.length;
                this.wrapper.find(".ps-ai-sentback-badge").text(count || "").toggle(!!count);
                if (this._active_tab === "sent_back") this._paint_sent_back();
            },
        });
    }

    _render_sent_back() {
        const $body = this.wrapper.find(".ps-ai-body");
        $body.html(`<div class="ps-loading">${__("Loading…")}</div>`);

        const is_sysmgr = (frappe.user_roles || []).includes("System Manager");
        const all_users = is_sysmgr && !!this._sent_back_all_users;

        frappe.call({
            method: API + "approvals.get_sent_back_documents",
            args: Object.assign(
                { all_users: all_users ? 1 : 0 },
                this._from_date ? { from_date: this._from_date } : {},
                this._to_date ? { to_date: this._to_date } : {}
            ),
            callback: (r) => {
                this._sent_back_rows = r.message || [];
                this._sent_back_showed_all = all_users;
                this._paint_sent_back();
            },
            error: (e) => {
                console.error("Sent Back failed", e);
                $body.html(`<div class="ps-ai-empty"><p>${__("Failed to load returned documents.")}</p></div>`);
            },
        });
    }

    _sent_back_table(rows) {
        return `<div class="ps-ai-table-wrap">
            <table class="ps-matrix-table ps-ai-table ps-ai-sb-table">
                <thead><tr>
                    <th>${__("Sent Back On")}</th>
                    <th>${__("Days")}</th>
                    <th>${__("Transaction")}</th>
                    <th>${__("#")}</th>
                    <th>${__("State")}</th>
                    <th>${__("Sent Back By")}</th>
                    <th>${__("Raised By")}</th>
                    <th>${__("Reason")}</th>
                    <th></th>
                </tr></thead>
                <tbody>${rows.map((row) => `
                    <tr>
                        <td data-label="${__("Sent Back On")}">${esc(row.sent_back_on ? frappe.datetime.str_to_user(row.sent_back_on) : "")}</td>
                        <td data-label="${__("Days")}"><span class="ps-ai-days-badge ${_days_class(row.days)}">${row.days}</span></td>
                        <td data-label="${__("Transaction")}" title="${esc(row.doctype)}">${esc(row.transaction || row.doctype)}</td>
                        <td data-label="${__("#")}"><a href="${esc(row.doc_url)}" target="_blank">${esc(row.docname)}</a>${_party_line(row)}${
                            _cancelled_pill(row.cancelled_links, __("It cannot be sent again while it links to this."))}</td>
                        <td data-label="${__("State")}"><span class="ps-ai-state-badge">${esc(row.state)}</span></td>
                        <td data-label="${__("Sent Back By")}">${esc(row.sent_back_by)}${row.role ? ` <span class="text-muted">(${esc(row.role)})</span>` : ""}</td>
                        <td data-label="${__("Raised By")}">${esc(row.submitted_by)}</td>
                        <td data-label="${__("Reason")}" class="ps-ai-sentback-reason">${esc(row.reason) || `<span class="text-muted">${__("no reason given")}</span>`}</td>
                        <td><a href="${esc(row.doc_url)}" target="_blank"
                               class="btn btn-xs btn-default" title="${__("Open and correct")}">→<span class="ps-ai-btn-label"> ${__("Open")}</span></a></td>
                    </tr>`).join("")}</tbody>
            </table>
        </div>`;
    }

    _paint_sent_back() {
        const $body = this.wrapper.find(".ps-ai-body");
        const is_sysmgr = (frappe.user_roles || []).includes("System Manager");
        const rows = this._filter_rows(this._sent_back_rows || [],
            ["transaction", "doctype", "docname", "state", "party", "sent_back_by", "submitted_by", "reason"]);

        const toggle = is_sysmgr
            ? `<label class="ps-ai-allusers">
                   <input type="checkbox" class="ps-ai-sentback-allusers-chk" ${this._sent_back_showed_all ? "checked" : ""} />
                   ${__("All users")}
               </label>`
            : "";

        if (!rows.length) {
            $body.html(`
                <div class="ps-ai-hist-bar">
                    <span class="text-muted">${__("Documents an approver sent back to you")}</span>${toggle}
                </div>
                <div class="ps-ai-empty">
                    ${frappe.utils.icon("tick", "xl")}
                    <h4>${__("Nothing to correct")}</h4>
                    <p>${__("No document has been rejected or returned for correction.")}</p>
                </div>`);
            this._bind_sent_back_controls();
            return;
        }

        $body.html(`
            <div class="ps-ai-hist-bar">
                <span class="text-muted">${__("{0} document(s) waiting to be corrected — oldest first", [rows.length])}</span>${toggle}
            </div>
            ${this._sent_back_table(rows)}`);
        this._bind_sent_back_controls();
    }

    _bind_sent_back_controls() {
        this.wrapper.find(".ps-ai-sentback-allusers-chk").off("change").on("change", (e) => {
            this._sent_back_all_users = $(e.target).is(":checked");
            this._render_sent_back();
        });
    }

    // ── History tab ───────────────────────────────────────────────────────────

    _render_history() {
        const $body = this.wrapper.find(".ps-ai-body");
        $body.html(`<div class="ps-loading">${__("Loading history…")}</div>`);

        // Only a System Manager may look beyond their own actions, and the server enforces that.
        const is_sysmgr = (frappe.user_roles || []).includes("System Manager");
        const colleagues = this._active_tab === "colleagues";
        const all_users = colleagues || (is_sysmgr && !!this._history_all_users);

        frappe.call({
            method: colleagues
                ? API + "approvals.get_colleague_approvals"
                : API + "approvals.get_my_approval_history",
            // Only send a date when there is one: an empty value reaches the server as "null".
            args: Object.assign(
                colleagues ? { limit: 500 } : { limit: 500, all_users: all_users ? 1 : 0 },
                this._from_date ? { from_date: this._from_date } : {},
                this._to_date ? { to_date: this._to_date } : {},
                this._filter_doctype ? { transaction: this._filter_doctype } : {}
            ),
            callback: (r) => {
                this._history_rows = r.message || [];
                this._history_showed_all = all_users;
                this._paint_history();
            },
            error: (e) => {
                console.error("Approval history failed", e);
                $body.html(`<div class="ps-ai-empty"><p>${__("Failed to load history.")}</p>
                    <p class="text-muted small">${frappe.utils.escape_html(
                        (e && e.message) || (e && e.exc_type) || "")}</p></div>`);
            },
        });
    }

    // Filter what is already loaded. The dates are a server concern; search and transaction only
    // narrow the rows on screen.
    _paint_history() {
        const $body = this.wrapper.find(".ps-ai-body");
        const is_sysmgr = (frappe.user_roles || []).includes("System Manager");
        const colleagues = this._active_tab === "colleagues";
        const all_users = !!this._history_showed_all;
        const loaded = this._history_rows || [];

        // The dropdown is populated from the Pending tab; add any doctype only history has.
        const $dt = this.wrapper.find(".ps-ai-dt-filter");
        const known = new Set($dt.find("option").map((i, o) => $(o).val()).get());
        const extra = new Map();
        loaded.forEach((r) => {
            const value = r.transaction_filter || r.doctype;
            if (value && !known.has(value)) extra.set(value, r.transaction || r.doctype);
        });
        [...extra.entries()]
            .sort((a, b) => a[1].localeCompare(b[1]))
            .forEach(([value, label]) => $dt.append(`<option value="${esc(value)}">${esc(label)}</option>`));

        const term = (this._search || "").trim().toLowerCase();
        const dt = this._filter_doctype || "";
        const rows = loaded.filter((row) => {
            if (dt && (row.transaction_filter || row.doctype) !== dt) return false;
            if (!term) return true;
            return [row.transaction, row.doctype, row.docname, row.party, row.completed_by, row.submitted_by,
                    row.action_state, row.outcome, row.note, row.current_state, row.role]
                .filter(Boolean).join(" ").toLowerCase().includes(term);
        });

        const window_note = this._from_date || this._to_date
            ? __("Showing {0} to {1}", [this._from_date || "…", this._to_date || "…"])
            : __("Showing the last 30 days — set the dates above for another period");

        const toggle = is_sysmgr && !colleagues
            ? `<label class="ps-ai-allusers">
                   <input type="checkbox" class="ps-ai-allusers-chk" ${all_users ? "checked" : ""} />
                   ${__("All users")}
               </label>`
            : "";

        const bar = `<div class="ps-ai-hist-bar">
                <span class="text-muted">${window_note}${
                    loaded.length >= 500 ? " · " + __("first 500 shown") : ""}${
                    rows.length !== loaded.length
                        ? " · " + __("{0} of {1} match the filters", [rows.length, loaded.length])
                        : ""}</span>
                ${toggle}
            </div>`;

        if (!rows.length) {
            const filtered_out = loaded.length > 0;
            $body.html(bar + `<div class="ps-ai-empty"><h4>${
                filtered_out ? __("Nothing matches the filters.")
                    : colleagues ? __("No approvals by colleagues in this period.")
                    : all_users ? __("No approvals in this period.")
                    : __("No approval history yet.")
            }</h4><p class="text-muted">${
                filtered_out
                    ? __("{0} rows were loaded for this period. Clear the search or the transaction filter.", [loaded.length])
                    : colleagues
                        ? __("Approvals done by others who hold one of your approver roles appear here.")
                    : all_users
                        ? __("Nobody completed an approval in the selected dates.")
                        : __("Actions appear here once approvals are processed on your documents.")
            }</p></div>`);
            $body.find(".ps-ai-allusers-chk").on("change", (e) => {
                this._history_all_users = $(e.target).is(":checked");
                this._render_history();
            });
            return;
        }
        const cols = all_users ? 9 : 8;
        const html = `
            <div class="ps-ai-table-wrap">
            <table class="ps-matrix-table ps-ai-table ps-ai-hist-table">
                <thead><tr>
                    <th>${__("Date")}</th>
                    <th>${__("Transaction")}</th>
                    <th>${__("#")}</th>
                    <th>${__("Acted At")}</th>
                    <th>${__("Result")}</th>
                    <th>${__("Current State")}</th>
                    <th>${__("Actioned By")}</th>
                    ${all_users ? `<th>${__("Submitted By")}</th>` : ""}
                    <th>${colleagues ? __("Shared Role") : __("Via Role")}</th>
                </tr></thead>
                <tbody>
                ${rows.map((row, i) => `<tr class="ps-ai-hist-row" data-idx="${i}">
                        <td class="ps-ai-hist-trigger" data-label="${__("Date")}" title="${__("Click for the full route and every approval on it")}" style="cursor:pointer">
                            ${esc(row.date)} <span class="ps-ai-expand-icon">▸</span>
                        </td>
                        <td data-label="${__("Transaction")}" title="${esc(row.doctype)}">${esc(row.transaction || row.doctype)}</td>
                        <td data-label="${__("#")}">
                            <a href="${esc(row.doc_url)}" target="_blank">${esc(row.docname)}</a>
                            ${row.event_count > 1
                                ? `<span class="ps-ai-steps" title="${__("{0} approval steps — expand to see them", [row.event_count])}">${row.event_count}</span>`
                                : ""}
                            ${_party_line(row)}
                        </td>
                        <td data-label="${__("Acted At")}"><span class="ps-ai-state-badge">${esc(row.action_state || "—")}</span></td>
                        <td data-label="${__("Result")}">${esc(row.outcome ? __(row.outcome) : "—")}${
                            row.note ? `<div class="ps-ai-sub ps-ai-sentback-reason">${esc(row.note)}</div>` : ""}</td>
                        <td data-label="${__("Current State")}"><span class="ps-ai-state-badge ps-ai-state-current">${esc(row.current_state || "—")}</span></td>
                        <td data-label="${__("Actioned By")}">${esc(row.completed_by || "—")}</td>
                        ${all_users ? `<td data-label="${__("Submitted By")}">${esc(row.submitted_by || "—")}</td>` : ""}
                        <td data-label="${colleagues ? __("Shared Role") : __("Via Role")}">${esc(row.role || "—")}</td>
                    </tr>
                    <tr class="ps-ai-hist-detail" data-idx="${i}" style="display:none">
                        <td colspan="${cols}" class="ps-ai-preview-cell">
                            <div class="ps-ai-life"></div>
                        </td>
                    </tr>`).join("")}
                </tbody>
            </table>
            </div>
        `;
        $body.html(bar + html);

        $body.find(".ps-ai-allusers-chk").on("change", (e) => {
            this._history_all_users = $(e.target).is(":checked");
            this._render_history();
        });

        $body.find(".ps-ai-hist-trigger").on("click", (e) => {
            const $tr = $(e.currentTarget).closest("tr");
            const idx = $tr.data("idx");
            const row = rows[idx];
            const $detail = $body.find(`tr.ps-ai-hist-detail[data-idx="${idx}"]`);
            const $icon = $tr.find(".ps-ai-expand-icon");
            if ($detail.is(":visible")) {
                $detail.hide();
                $icon.text("▸");
                return;
            }
            $detail.show();
            $icon.text("▾");
            const $life = $detail.find(".ps-ai-life");
            if ($life.data("loaded")) return;
            $life.data("loaded", true);
            this._load_lifecycle($life, row, { history: true });
        });
    }

    // ── Analytics tab ─────────────────────────────────────────────────────────

    _render_analytics() {
        const $body = this.wrapper.find(".ps-ai-body");
        $body.html(`<div class="ps-loading">${__("Loading analytics…")}</div>`);

        frappe.call({
            method: API + "approvals.get_approval_analytics",
            callback: (r) => {
                const d = r.message || {};
                const { summary, volume_by_doctype = [], longest_pending = [], top_approvers = [] } = d;
                if (!summary) {
                    $body.html(`<div class="ps-ai-empty"><h4>${__("No data yet.")}</h4></div>`);
                    return;
                }

                // "mine" unless the server answered with the whole site (System Managers)
                const mine = d.scope !== "all";

                const summary_html = `
                    <div class="ps-ai-analytics-summary">
                        <div class="ps-ai-stat-tile ps-ai-tile-open">
                            <div class="ps-ai-tile-num">${summary.total_open}</div>
                            <div class="ps-ai-tile-label">${mine ? __("Waiting on me") : __("Currently Open")}</div>
                        </div>
                        <div class="ps-ai-stat-tile ps-ai-tile-done">
                            <div class="ps-ai-tile-num">${summary.completed_last_30d}</div>
                            <div class="ps-ai-tile-label">${mine ? __("Completed by me (30 days)") : __("Completed (30 days)")}</div>
                        </div>
                        <div class="ps-ai-stat-tile ps-ai-tile-overdue">
                            <div class="ps-ai-tile-num">${summary.overdue}</div>
                            <div class="ps-ai-tile-label">${__("Overdue (>30 days)")}</div>
                        </div>
                    </div>
                `;

                const volume_html = volume_by_doctype.length ? `
                    <div class="ps-ai-analytics-section">
                        <h5>${mine ? __("My Volume & Avg Response Time (last 90 days)") : __("Volume & Avg Cycle Time (last 90 days)")}</h5>
                        <table class="ps-matrix-table ps-ai-table">
                            <thead><tr>
                                <th>${__("DocType")}</th>
                                <th>${__("Completed")}</th>
                                <th>${__("Avg Days")}</th>
                                <th></th>
                            </tr></thead>
                            <tbody>
                            ${volume_by_doctype.map((v) => `
                                <tr>
                                    <td>${esc(v.doctype)}</td>
                                    <td>${v.count}</td>
                                    <td>${v.avg_days}</td>
                                    <td>
                                        <div class="ps-ai-bar-wrap">
                                            <div class="ps-ai-bar" style="width:${Math.min(100, v.avg_days * 5)}%"></div>
                                        </div>
                                    </td>
                                </tr>
                            `).join("")}
                            </tbody>
                        </table>
                    </div>
                ` : "";

                const pending_html = longest_pending.length ? `
                    <div class="ps-ai-analytics-section">
                        <h5>${mine ? __("Longest Waiting on Me") : __("Longest Pending Approvals")}</h5>
                        <table class="ps-matrix-table ps-ai-table">
                            <thead><tr>
                                <th>${__("Transaction")}</th>
                                <th>${__("#")}</th>
                                <th>${__("State")}</th>
                                <th>${__("Days Waiting")}</th>
                            </tr></thead>
                            <tbody>
                            ${longest_pending.map((a) => `
                                <tr>
                                    <td title="${esc(a.doctype)}">${esc(a.transaction || a.doctype)}</td>
                                    <td><a href="${esc(a.doc_url)}" target="_blank">${esc(a.docname)}</a></td>
                                    <td><span class="ps-ai-state-badge">${esc(a.state)}</span></td>
                                    <td><span class="ps-ai-days-badge ${a.days > 30 ? "ps-ai-days-critical" : "ps-ai-days-warn"}">${a.days}</span></td>
                                </tr>
                            `).join("")}
                            </tbody>
                        </table>
                    </div>
                ` : "";

                const approvers_html = top_approvers.length ? `
                    <div class="ps-ai-analytics-section">
                        <h5>${__("Top Approvers (last 30 days)")}</h5>
                        <div class="ps-ai-approver-list">
                        ${top_approvers.map((a, i) => `
                            <div class="ps-ai-approver-row">
                                <span class="ps-ai-approver-rank">#${i + 1}</span>
                                <span class="ps-ai-approver-name">${esc(a.name)}</span>
                                <span class="ps-ai-approver-count">${a.count} ${__("approvals")}</span>
                                <div class="ps-ai-bar-wrap">
                                    <div class="ps-ai-bar ps-ai-bar-green" style="width:${Math.min(100, (a.count / top_approvers[0].count) * 100)}%"></div>
                                </div>
                            </div>
                        `).join("")}
                        </div>
                    </div>
                ` : "";

                $body.html(`
                    <div class="ps-ai-analytics-wrap">
                        ${summary_html}
                        ${volume_html}
                        ${pending_html}
                        ${approvers_html}
                    </div>
                `);
            },
            error: () => $body.html(`<div class="ps-ai-empty"><p>${__("Failed to load analytics.")}</p></div>`),
        });
    }
}
