// Permission Manager — Warehouse Dashboard

var _dash_data          = null;
var _active_wh          = null;   // top-level warehouse chip filter
var _fulfill_wh_filter  = null;   // To Fulfil → destination warehouse
var _fulfill_pri_filter = null;   // To Fulfil → custom_priority
var _loading            = false;  // a dashboard call is in flight
var _loaded_at          = null;   // time the shown data was fetched
var _stale_since        = null;   // time of the first approval event after that

// No auto-refresh, by request: the dashboard data call is heavy, and reloading it on a timer
// and on every approval event kept the page stuck on "Loading…". The page loads once when
// opened; staff click Refresh. Approval events only flag the data as out of date (banner).

frappe.pages["pm-warehouse-dashboard"].on_page_load = function (wrapper) {
    var page = frappe.ui.make_app_page({
        parent: wrapper,
        title: __("Warehouse Dashboard"),
        single_column: true,
    });

    _inject_css();

    page.add_inner_button(__("Refresh"), function () { _refresh(page); });
    page.add_inner_button(__("New Material Request"), function () {
        frappe.new_doc("Material Request", { material_request_type: "Material Transfer" });
    });

    // A new approval event (realtime or cross-tab) only marks the data stale.
    try {
        var bc = new BroadcastChannel("pm_approval_notifications");
        bc.onmessage = function () { _mark_stale(page); };
    } catch (_) {}

    (function _hook_realtime(attempt) {
        try {
            if (frappe.realtime && frappe.realtime.socket) {
                frappe.realtime.on("pm_new_approval_action", function () { _mark_stale(page); });
                return;
            }
        } catch (_) {}
        if (attempt < 100) setTimeout(function () { _hook_realtime(attempt + 1); }, 300);
    })(0);

    _setup_events(page);
    wrapper._wh_page = page;
    _load(page);
};

function _refresh(page) {
    if (_loading) return;   // one call at a time: repeated clicks must not pile up
    _active_wh = _fulfill_wh_filter = _fulfill_pri_filter = null;
    _load(page);
}

function _mark_stale(page) {
    if (!_stale_since) _stale_since = frappe.datetime.now_time();
    _paint_refresh_banner(page);
}

// ── Events (delegated — survive re-renders) ────────────────────────────────────

function _setup_events(page) {
    // Refresh button inside the banner
    page.main.on("click", ".wh-rb-btn", function (e) {
        e.preventDefault();
        _refresh(page);
    });

    // Top-level warehouse chip
    page.main.on("click", ".wh-chip[data-wh]", function () {
        var wh = $(this).data("wh") || null;
        _active_wh = (_active_wh === wh) ? null : wh;
        _draw(page);
    });

    // Clear top-level filter
    page.main.on("click", ".wh-clear-filter", function (e) {
        e.preventDefault();
        _active_wh = null;
        _draw(page);
    });

    // To Fulfil: destination warehouse chip
    page.main.on("click", ".wh-ff-chip[data-ff-wh]", function () {
        var wh = $(this).data("ff-wh") || null;
        _fulfill_wh_filter = (_fulfill_wh_filter === wh) ? null : wh;
        _draw(page);
    });

    // To Fulfil: priority chip
    page.main.on("click", ".wh-ff-chip[data-ff-pri]", function () {
        var pri = $(this).data("ff-pri") || null;
        _fulfill_pri_filter = (_fulfill_pri_filter === pri) ? null : pri;
        _draw(page);
    });

    // Open document — whole-row click (fires when user clicks anywhere except the <a> link itself)
    page.main.on("click", ".wh-row[data-doctype][data-name]", function (e) {
        if ($(e.target).closest("a.wh-doc-link").length) return; // let the link handle it
        frappe.set_route("Form", $(this).data("doctype"), $(this).data("name"));
    });

    // Approval: toggle inline Stock Entry preview (lazy-loaded)
    page.main.on("click", ".wh-ap-preview-btn", function (e) {
        e.stopPropagation();
        var se = $(this).data("se");
        var $box = page.main.find(".wh-ap-preview").filter(function () { return $(this).data("se") === se; });
        if (!$box.length) return;
        if ($box.is(":visible")) { $box.slideUp(120); return; }
        if ($box.data("loaded")) { $box.slideDown(120); return; }
        $box.html('<div class="wh-ap-pv-loading">' + __("Loading…") + "</div>").slideDown(120);
        frappe.call({
            method: "permission_manager.permission_manager.api.warehouse_dashboard.get_stock_entry_preview",
            args: { stock_entry: se },
            callback: function (r) {
                if (r.message) { $box.html(_preview_html(r.message)).data("loaded", true); }
                else { $box.html('<div class="wh-ap-pv-loading">' + __("No data") + "</div>"); }
            },
            error: function () { $box.html('<div class="wh-ap-pv-loading">' + __("Failed to load preview") + "</div>"); },
        });
    });

    // Approval: apply a workflow action (Accept / Reject …) inline
    page.main.on("click", ".wh-ap-btn[data-ap-action]", function (e) {
        e.stopPropagation();
        var $b       = $(this);
        var action   = $b.data("ap-action");
        var doctype  = $b.data("doctype");
        var docname  = $b.data("name");
        var reqCmt   = String($b.data("req-comment")) === "1";
        var reqAttach = String($b.data("req-attach")) === "1";

        // Attachment-gated transitions can't be satisfied from the dashboard.
        if (reqAttach) {
            frappe.msgprint({
                title: __("Attachment Required"),
                message: __("This action needs a supporting attachment. Open {0} to attach a file, then act.", [docname]),
                indicator: "orange",
            });
            return;
        }

        function _apply(comment) {
            $b.prop("disabled", true).css("opacity", 0.6);
            frappe.call({
                method: "permission_manager.permission_manager.api.approvals.quick_apply_workflow_action",
                args: { doctype: doctype, docname: docname, action: action, comment: comment || "" },
                callback: function () {
                    frappe.show_alert({ message: __("{0} applied to {1}", [__(action), docname]), indicator: "green" });
                    _load(page);
                },
                error: function () { $b.prop("disabled", false).css("opacity", 1); _load(page); },
            });
        }

        if (reqCmt) {
            // Return-for-correction style transitions require a reason.
            frappe.prompt(
                [{ fieldname: "comment", fieldtype: "Small Text", label: __("Reason"), reqd: 1 }],
                function (values) { _apply(values.comment); },
                __("{0} — {1}", [__(action), docname]),
                __(action)
            );
        } else {
            frappe.confirm(__("{0} — {1}?", [__(action), docname]), function () { _apply(); });
        }
    });
}

// ── Load ───────────────────────────────────────────────────────────────────────

function _load(page) {
    if (_loading) return;
    _loading = true;
    page.main.html(_skeleton_html());
    frappe.call({
        method: "permission_manager.permission_manager.api.warehouse_dashboard.get_warehouse_dashboard_data",
        callback: function (r) {
            _loading = false;
            if (r.message) {
                _dash_data   = r.message;
                _loaded_at   = frappe.datetime.now_time();
                _stale_since = null;
                _draw(page);
            } else {
                page.main.html('<div class="wh-dash"><p class="wh-error">' + __("No data returned. Click Refresh to try again.") + "</p></div>");
            }
        },
        error: function () {
            _loading = false;
            page.main.html('<div class="wh-dash"><p class="wh-error">' + __("Failed to load dashboard. Click Refresh to try again.") + "</p></div>");
        },
    });
}

// ── Refresh banner ─────────────────────────────────────────────────────────────

function _refresh_banner_html() {
    var e = frappe.utils.escape_html;
    var stale = !!_stale_since;
    var text = stale
        ? __("New approval activity at {0}. Click Refresh to see it.", [e(_stale_since)])
        : __("Updated at {0}. This page does not refresh by itself. Click Refresh to see the latest.", [e(_loaded_at || "")]);
    return '<div class="wh-refresh-banner' + (stale ? " wh-rb-stale" : "") + '">'
        + '<span class="wh-rb-text">' + text + "</span>"
        + '<button class="wh-rb-btn">' + __("Refresh") + "</button>"
        + "</div>";
}

function _paint_refresh_banner(page) {
    // Swap only the banner: a full redraw would reset scroll and open previews.
    var $b = page.main.find(".wh-refresh-banner");
    if ($b.length) $b.replaceWith(_refresh_banner_html());
}

// ── Draw ───────────────────────────────────────────────────────────────────────

function _draw(page) {
    var d = _dash_data;
    if (!d) return;
    var e = frappe.utils.escape_html;

    // ── Apply top-level warehouse filter ─────────────────────────────
    var mr_fulfill = _active_wh
        ? (d.mr_to_fulfill || []).filter(function (mr) { return mr.set_from_warehouse === _active_wh; })
        : (d.mr_to_fulfill || []);

    var my_mrs = _active_wh
        ? (d.my_mrs || []).filter(function (mr) { return mr.set_warehouse === _active_wh; })
        : (d.my_mrs || []);

    var approvals = _active_wh
        ? (d.pending_approvals || []).filter(function (ap) { return !ap.to_warehouse || ap.to_warehouse === _active_wh; })
        : (d.pending_approvals || []);

    // ── Header ────────────────────────────────────────────────────────
    // Every warehouse the user is permitted, default first; a chip narrows the page to one.
    var defaults = d.default_warehouses || [];
    var wh_chips = (d.warehouses || []).map(function (w) {
        var is_default = defaults.indexOf(w) !== -1;
        var cls = "wh-chip" + (_active_wh === w ? " wh-chip-active" : "");
        var title = is_default ? __("Default warehouse. Click to show only this warehouse")
                               : __("Click to show only this warehouse");
        return '<span class="' + cls + '" data-wh="' + e(w) + '" title="' + e(title) + '">'
            + e(w) + (is_default ? ' <span class="wh-chip-default">' + __("Default") + "</span>" : "")
            + "</span>";
    }).join("");

    var html = '<div class="wh-dash">';
    html += '<div class="wh-header">';
    html += '<div class="wh-header-left">';
    html += '<h2 class="wh-title">' + __("Warehouse Dashboard") + "</h2>";
    html += wh_chips
        ? '<div class="wh-chips">' + wh_chips + "</div>"
        : '<div class="wh-chips"><span class="wh-chip wh-chip-muted">' + __("No warehouse assigned") + "</span></div>";
    if (_active_wh) {
        html += '<div class="wh-filter-note">' + frappe.utils.icon("filter", "xs") + " "
            + __("Filtered: {0}", [e(_active_wh)])
            + ' — <a class="wh-clear-filter">' + __("Show all") + "</a></div>";
    }
    html += "</div>";
    html += '<div class="wh-header-right"><span class="wh-date">'
        + frappe.datetime.str_to_user(frappe.datetime.get_today()) + "</span></div>";
    html += "</div>";

    html += _refresh_banner_html();

    // ── Duplicate transfers (Administrator only) ──────────────────────
    // Sits above the KPIs on purpose: it explains a Pending Approvals count of zero, so it has
    // to be read before that zero is. Only the Administrator gets it — they are the one who can
    // delete the extra Stock Entries.
    var dupes = _active_wh
        ? (d.duplicate_transfers || []).filter(function (t) {
              return (t.stock_entries || []).some(function (se) {
                  return !se.to_warehouse || se.to_warehouse === _active_wh;
              });
          })
        : (d.duplicate_transfers || []);

    if (dupes.length) {
        // Collapsed by default: it is a cleanup queue, not something to read every visit.
        html += '<details class="wh-dup-banner">';
        html += '<summary class="wh-dup-hdr">' + frappe.utils.icon("solid-warning", "sm") + " "
            + __("{0} request(s) with more transferred than requested", [dupes.length])
            + '<span class="wh-dup-sub">'
            + __("Approvals for these are hidden until the extra transfers are cancelled")
            + "</span></summary>";

        dupes.forEach(function (t) {
            var tot = t.totals || {};
            html += '<div class="wh-dup-mr">';
            html += '<div class="wh-dup-mr-top">';
            html += '<a href="/app/material-request/' + encodeURIComponent(t.material_request) + '">'
                + e(t.material_request) + "</a>";
            html += '<span class="wh-dup-nums">'
                + __("requested {0} · transferred {1} · {2} line(s) over", [
                      format_number(tot.requested, null, 2),
                      format_number((tot.submitted || 0) + (tot.pending || 0), null, 2),
                      t.over_lines,
                  ])
                + "</span>";
            html += "</div>";

            (t.stock_entries || []).forEach(function (se) {
                var state = se.docstatus === 1 ? __("Submitted") : (se.workflow_state || __("Draft"));
                html += '<div class="wh-dup-se">'
                    + '<a href="/app/stock-entry/' + encodeURIComponent(se.name) + '">' + e(se.name) + "</a>"
                    + '<span class="wh-dup-se-state">' + e(state) + "</span>"
                    + '<span class="wh-dup-se-qty">' + format_number(se.qty, null, 2) + "</span>"
                    + "</div>";
            });
            html += "</div>";
        });
        html += "</details>";
    }

    // ── KPI row ───────────────────────────────────────────────────────
    html += '<div class="wh-kpi-row">';
    html += _kpi("📋", mr_fulfill.length,             __("To Fulfil"),         "fulfil");
    html += _kpi("📬", my_mrs.length,                 __("My Open Requests"),  "my");
    html += _kpi("⏳", approvals.length,              __("Pending Approvals"), "approval");
    html += _kpi("✅", (d.kpis || {}).transferred_today || 0, __("Transferred Today"), "done");
    html += "</div>";

    // ── Main grid: 3 columns ──────────────────────────────────────────
    html += '<div class="wh-grid">';

    // ── Col 1: To Fulfil ─────────────────────────────────────────────
    html += '<div class="wh-col wh-col-fulfill">';
    html += '<div class="wh-col-hdr"><span>📋</span> ' + __("To Fulfil")
        + '<span class="wh-col-count">' + mr_fulfill.length + "</span></div>";

    // Build filter bar (to-warehouse + priority)
    var dest_whs = [], priorities = [];
    mr_fulfill.forEach(function (mr) {
        if (mr.set_warehouse && dest_whs.indexOf(mr.set_warehouse) === -1) dest_whs.push(mr.set_warehouse);
        if (mr.custom_priority && priorities.indexOf(mr.custom_priority) === -1) priorities.push(mr.custom_priority);
    });

    var PRI_ORDER = ["Critical", "Urgent", "High", "Medium", "Low"];
    priorities.sort(function (a, b) {
        var ai = PRI_ORDER.indexOf(a), bi = PRI_ORDER.indexOf(b);
        return (ai < 0 ? 99 : ai) - (bi < 0 ? 99 : bi);
    });

    if (dest_whs.length > 0 || priorities.length > 0) {
        html += '<div class="wh-ff-bar">';

        if (dest_whs.length > 0) {
            html += '<div class="wh-ff-group">';
            html += '<span class="wh-ff-label">' + __("To:") + "</span>";
            var wh_all_cls = "wh-ff-chip" + (!_fulfill_wh_filter ? " wh-ff-active" : "");
            html += '<span class="' + wh_all_cls + '" data-ff-wh="">' + __("All") + "</span>";
            dest_whs.forEach(function (wh) {
                var cls = "wh-ff-chip" + (_fulfill_wh_filter === wh ? " wh-ff-active" : "");
                html += '<span class="' + cls + '" data-ff-wh="' + e(wh) + '">' + e(wh) + "</span>";
            });
            html += "</div>";
        }

        if (priorities.length > 0) {
            html += '<div class="wh-ff-group">';
            html += '<span class="wh-ff-label">' + __("Priority:") + "</span>";
            var pri_all_cls = "wh-ff-chip" + (!_fulfill_pri_filter ? " wh-ff-active" : "");
            html += '<span class="' + pri_all_cls + '" data-ff-pri="">' + __("All") + "</span>";
            priorities.forEach(function (pri) {
                var cls = "wh-ff-chip wh-ff-pri-" + pri.toLowerCase() + (_fulfill_pri_filter === pri ? " wh-ff-active" : "");
                html += '<span class="' + cls + '" data-ff-pri="' + e(pri) + '">' + e(pri) + "</span>";
            });
            html += "</div>";
        }

        html += "</div>";
    }

    // Apply section-level filters
    var shown = mr_fulfill;
    if (_fulfill_wh_filter)  shown = shown.filter(function (mr) { return mr.set_warehouse    === _fulfill_wh_filter; });
    if (_fulfill_pri_filter) shown = shown.filter(function (mr) { return mr.custom_priority  === _fulfill_pri_filter; });

    if (shown.length) {
        html += '<div class="wh-list">';
        shown.forEach(function (mr) { html += _mr_row(mr); });
        html += "</div>";
    } else {
        html += _empty_panel(__("No pending requests"));
    }
    html += "</div>"; // .wh-col-fulfill

    // ── Col 2: Pending Approvals ──────────────────────────────────────
    html += '<div class="wh-col wh-col-approvals">';
    html += '<div class="wh-col-hdr"><span>⏳</span> ' + __("Pending Approvals")
        + '<span class="wh-col-count">' + approvals.length + "</span></div>";
    if (approvals.length) {
        html += '<div class="wh-list">';
        approvals.forEach(function (ap) { html += _approval_row(ap); });
        html += "</div>";
    } else {
        html += _empty_panel(__("No pending approvals"));
    }
    html += "</div>";

    html += "</div>"; // .wh-grid

    // ── My Material Requests (full width) ────────────────────────────
    html += '<div class="wh-section">';
    html += '<div class="wh-col-hdr wh-hdr-full"><span>📬</span> ' + __("My Material Requests")
        + '<span class="wh-col-count">' + my_mrs.length + "</span></div>";
    if (my_mrs.length) {
        html += '<div class="wh-list wh-list-full">';
        my_mrs.forEach(function (mr) { html += _mr_row(mr); });
        html += "</div>";
    } else {
        html += _empty_full(__("No open requests created by you"));
    }
    html += "</div>";

    html += "</div>"; // .wh-dash
    page.main.html(html);

    // Staggered fade-in
    setTimeout(function () {
        page.main.find(".wh-kpi-card, .wh-row").each(function (i) {
            var $el = $(this);
            setTimeout(function () { $el.addClass("wh-visible"); }, i * 18);
        });
    }, 30);
}

// ── Row builders ───────────────────────────────────────────────────────────────

function _doc_link(doctype, name) {
    return "/app/" + doctype.toLowerCase().replace(/ /g, "-") + "/" + encodeURIComponent(name);
}

var _PRI_CLS = {
    Critical: "wh-pri-critical",
    Urgent:   "wh-pri-urgent",
    High:     "wh-pri-high",
    Medium:   "wh-pri-medium",
    Low:      "wh-pri-low",
};

function _mr_row(mr) {
    var e      = frappe.utils.escape_html;
    var status = mr.status || "Submitted";
    var left_cls = "wh-row-left";
    if (status === "Partially Ordered") left_cls += " wh-row-partial";

    // Priority pill
    var pri_html = mr.custom_priority
        ? '<span class="wh-pri ' + (_PRI_CLS[mr.custom_priority] || "") + '">' + e(mr.custom_priority) + "</span>"
        : "";

    // Item count
    var count_html = mr.item_count
        ? '<span class="wh-count">' + mr.item_count + " " + __("items")
            + (mr.total_qty ? " · " + _fmt_qty(mr.total_qty) : "") + "</span>"
        : "";

    // Requestor
    var req_html = mr.requester_name
        ? '<span class="wh-req">' + e(mr.requester_name) + "</span>"
        : "";

    return '<div class="wh-row" data-doctype="Material Request" data-name="' + e(mr.name) + '">'
        + '<div class="wh-row-name">'
        + '<a class="wh-doc-link" href="' + _doc_link("Material Request", mr.name) + '">' + e(mr.name) + "</a>"
        + pri_html + "</div>"
        + '<div class="wh-row-route">'
        + '<span class="wh-wh">' + e(mr.set_from_warehouse || "—") + "</span>"
        + '<span class="wh-arr">→</span>'
        + '<span class="wh-wh wh-wh-to">' + e(mr.set_warehouse || "—") + "</span>"
        + "</div>"
        + '<div class="wh-row-meta">'
        + req_html
        + '<span class="wh-date-lbl">' + frappe.datetime.str_to_user(mr.transaction_date) + "</span>"
        + count_html
        + '<span class="wh-st wh-st-' + status.toLowerCase().replace(/ /g, "-") + '">' + e(__(status)) + "</span>"
        + "</div>"
        + "</div>";
}

function _approval_row(ap) {
    var e        = frappe.utils.escape_html;
    var date_str = ap.creation ? ap.creation.substring(0, 10) : "";

    var wh_html = (ap.from_warehouse || ap.to_warehouse)
        ? '<div class="wh-row-route">'
            + '<span class="wh-wh">' + e(ap.from_warehouse || "—") + "</span>"
            + '<span class="wh-arr">→</span>'
            + '<span class="wh-wh wh-wh-to">' + e(ap.to_warehouse || "—") + "</span>"
            + "</div>"
        : "";

    // Classify an action label → approve / reject / other
    // NB: check "send" first — "Send for Acceptance" contains "accept".
    var _ap_kind = function (label) {
        var al = (label || "").toLowerCase();
        if (al.indexOf("send") > -1) return "other";
        if (al.indexOf("reject") > -1 || al.indexOf("decline") > -1 || al.indexOf("cancel") > -1) return "reject";
        if (al.indexOf("accept") > -1 || al.indexOf("approve") > -1 || al.indexOf("authoriz") > -1) return "approve";
        return "other";
    };
    var _ap_rank = { approve: 0, other: 1, reject: 2 };

    // Inline action buttons — only approve/reject decisions (never submitter
    // actions like "Send for Acceptance"), Accept first and Reject last.
    var btns = (ap.available_actions || []).slice()
        .filter(function (a) { var k = _ap_kind(a.action); return k === "approve" || k === "reject"; })
        .sort(function (a, b) { return _ap_rank[_ap_kind(a.action)] - _ap_rank[_ap_kind(b.action)]; })
        .map(function (a) {
        var label = a.action || "";
        var kind  = _ap_kind(label);
        return '<button class="wh-ap-btn wh-ap-' + kind + '" data-ap-action="' + e(label) + '"'
            + ' data-req-comment="' + (a.requires_comment ? 1 : 0) + '"'
            + ' data-req-attach="' + (a.requires_attachment ? 1 : 0) + '"'
            + ' data-doctype="' + e(ap.reference_doctype) + '" data-name="' + e(ap.reference_name) + '">'
            + e(__(label)) + "</button>";
    }).join("");

    var actions_html = btns
        + '<button class="wh-ap-btn wh-ap-ghost wh-ap-preview-btn" data-se="' + e(ap.reference_name) + '">'
        + __("Preview") + "</button>"
        + '<a class="wh-ap-btn wh-ap-ghost wh-doc-link" href="' + _doc_link(ap.reference_doctype, ap.reference_name) + '">'
        + __("Open") + "</a>";

    return '<div class="wh-row wh-ap-row" data-se="' + e(ap.reference_name) + '">'
        + '<div class="wh-row-name">'
        + '<a class="wh-doc-link" href="' + _doc_link(ap.reference_doctype, ap.reference_name) + '">' + e(ap.reference_name) + "</a>"
        + '<span class="wh-state-pill">' + e(ap.workflow_state || "") + "</span>"
        + "</div>"
        + wh_html
        + '<div class="wh-row-meta">'
        + '<span class="wh-date-lbl">' + frappe.datetime.str_to_user(date_str) + "</span>"
        + '<span class="wh-role">' + e(ap.role_label || "") + "</span>"
        + "</div>"
        + '<div class="wh-ap-actions">' + actions_html + "</div>"
        + '<div class="wh-ap-preview" data-se="' + e(ap.reference_name) + '" style="display:none"></div>'
        + "</div>";
}

function _preview_html(se) {
    var e = frappe.utils.escape_html;
    var rows = (se.items || []).map(function (it) {
        var iname = (it.item_name && it.item_name !== it.item_code)
            ? '<div class="wh-ap-iname">' + e(it.item_name) + "</div>" : "";
        return "<tr>"
            + "<td>" + e(it.item_code || "") + iname + "</td>"
            + '<td class="wh-ap-num">' + _fmt_qty(it.qty) + " " + e(it.uom || "") + "</td>"
            + "<td>" + e(it.s_warehouse || "—") + "</td>"
            + "<td>" + e(it.t_warehouse || "—") + "</td>"
            + "</tr>";
    }).join("");
    return '<div class="wh-ap-pv">'
        + '<div class="wh-ap-pv-hdr"><span>' + e(se.name) + "</span>"
        + '<span class="wh-ap-pv-meta">' + e(se.item_count) + " " + __("items")
        + " · " + _fmt_qty(se.total_qty) + " " + __("qty") + "</span></div>"
        + '<table class="wh-ap-tbl"><thead><tr>'
        + "<th>" + __("Item") + '</th><th class="wh-ap-num">' + __("Qty")
        + "</th><th>" + __("Source") + "</th><th>" + __("Target") + "</th>"
        + "</tr></thead><tbody>" + rows + "</tbody></table>"
        + (se.remarks ? '<div class="wh-ap-remarks">' + e(se.remarks) + "</div>" : "")
        + "</div>";
}

// ── Helpers ────────────────────────────────────────────────────────────────────

function _kpi(emoji, value, label, type) {
    return '<div class="wh-kpi-card wh-kpi-' + type + '">'
        + '<div class="wh-kpi-top"><span class="wh-kpi-emoji">' + emoji + "</span>"
        + '<span class="wh-kpi-label">' + frappe.utils.escape_html(label) + "</span></div>"
        + '<div class="wh-kpi-value">' + value + "</div>"
        + "</div>";
}

function _empty_panel(msg) {
    return '<div class="wh-empty">' + frappe.utils.escape_html(msg) + "</div>";
}

function _empty_full(msg) {
    return '<div class="wh-empty wh-empty-full">' + frappe.utils.escape_html(msg) + "</div>";
}

function _fmt_qty(qty) {
    var n = parseFloat(qty);
    return isNaN(n) ? "" : (n % 1 === 0 ? n.toString() : n.toFixed(2));
}

function _skeleton_html() {
    var rows = "";
    for (var i = 0; i < 5; i++) rows += '<div class="wh-skel-row"><div class="wh-skel-a"></div><div class="wh-skel-b"></div></div>';
    return '<div class="wh-dash"><div class="wh-loading"><div class="wh-spinner"></div><span>' + __("Loading…") + "</span></div>"
        + '<div class="wh-skel-wrap">' + rows + "</div></div>";
}

// ── CSS ────────────────────────────────────────────────────────────────────────

function _inject_css() {
    if (document.getElementById("wh-dash-style")) return;
    var s = document.createElement("style");
    s.id  = "wh-dash-style";
    s.textContent = `
/* ── Base ─────────────────────────────── */
.wh-dash { padding: 20px 24px; max-width: 1400px; margin: 0 auto; font-family: inherit; }
.wh-loading { display: flex; align-items: center; justify-content: center; gap: 10px;
    padding: 70px 20px; color: var(--text-muted); font-size: 14px; }
.wh-spinner { width: 20px; height: 20px; border: 2px solid var(--border-color);
    border-top-color: var(--primary); border-radius: 50%; animation: wh-spin .65s linear infinite; }
@keyframes wh-spin { to { transform: rotate(360deg); } }
.wh-error { color: var(--red); text-align: center; padding: 60px; font-size: 14px; }

/* ── Skeleton ─────────────────────────── */
.wh-skel-wrap { padding: 0 4px; }
.wh-skel-row { display: flex; gap: 12px; margin-bottom: 8px; }
.wh-skel-a, .wh-skel-b { height: 12px; border-radius: 4px;
    background: var(--bg-color); animation: wh-pulse 1.4s ease-in-out infinite; }
.wh-skel-a { flex: 0 0 120px; }
.wh-skel-b { flex: 1; }
@keyframes wh-pulse { 0%,100%{opacity:.5} 50%{opacity:1} }

/* ── Header ───────────────────────────── */
.wh-header { display: flex; justify-content: space-between; align-items: flex-start;
    margin-bottom: 18px; padding-bottom: 14px; border-bottom: 1px solid var(--border-color); }
.wh-title { font-size: 20px; font-weight: 800; color: var(--heading-color);
    margin: 0 0 6px; letter-spacing: -.4px; }
.wh-chips { display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 4px; }
.wh-chip { font-size: 11px; font-weight: 600; background: var(--control-bg);
    color: var(--text-color); border: 1px solid var(--border-color);
    padding: 2px 9px; border-radius: 20px;
    transition: background .15s, color .15s, border-color .15s; }
.wh-chip[data-wh] { cursor: pointer; }
.wh-chip[data-wh]:hover { background: var(--primary-light); border-color: var(--primary); color: var(--primary); }
.wh-chip-active { background: var(--primary) !important; color: #fff !important; border-color: var(--primary) !important; }
.wh-chip-muted { color: var(--text-muted); font-weight: 400; }
.wh-chip-default { font-size: 9px; font-weight: 700; text-transform: uppercase; opacity: .7; margin-left: 2px; }
.wh-filter-note { font-size: 11px; color: var(--text-muted); display: flex; align-items: center; gap: 4px; }
.wh-clear-filter { color: var(--primary); cursor: pointer; text-decoration: underline; }
.wh-date { font-size: 11px; color: var(--text-muted); background: var(--control-bg);
    padding: 4px 10px; border-radius: 20px; white-space: nowrap; }

/* ── Manual refresh banner ────────────── */
.wh-refresh-banner { display: flex; align-items: center; gap: 10px; flex-wrap: wrap;
    padding: 8px 12px; margin-bottom: 16px; font-size: 12px;
    border: 1px solid var(--border-color); border-left: 3px solid #2563eb;
    border-radius: 8px; background: var(--card-bg); color: var(--text-muted); }
.wh-rb-text { flex: 1 1 auto; }
.wh-rb-btn { font-size: 11px; font-weight: 700; padding: 3px 12px; border-radius: 6px;
    border: 1px solid var(--primary); background: transparent; color: var(--primary);
    cursor: pointer; line-height: 1.7; }
.wh-rb-btn:hover { background: var(--primary); color: #fff; }
.wh-rb-stale { border-left-color: #BA7517; background: #fffbeb; color: #854F0B; font-weight: 600; }
.wh-rb-stale .wh-rb-btn { background: #BA7517; border-color: #BA7517; color: #fff; }

/* ── Duplicate transfer banner (admin) ── */
.wh-dup-banner { border: 1px solid var(--border-color); border-left: 3px solid #BA7517;
    border-radius: 0; background: var(--card-bg); padding: 12px 14px; margin-bottom: 16px; }
.wh-dup-hdr { font-size: 13px; font-weight: 700; color: #854F0B;
    display: flex; align-items: center; gap: 6px; flex-wrap: wrap; cursor: pointer; }
.wh-dup-hdr::-webkit-details-marker { display: none; }
.wh-dup-hdr::marker { content: ""; }
.wh-dup-hdr::after { content: "▾"; margin-left: auto; font-size: 11px; opacity: .7; }
details[open] > .wh-dup-hdr::after { content: "▴"; }
.wh-dup-sub { flex: 1 1 100%; font-size: 11px; font-weight: 400; color: var(--text-muted); }
.wh-dup-mr { margin-top: 10px; padding: 8px 10px; border: 1px solid var(--border-color);
    border-radius: 8px; background: var(--control-bg); }
.wh-dup-mr-top { display: flex; justify-content: space-between; align-items: baseline;
    flex-wrap: wrap; gap: 6px; font-size: 12px; font-weight: 600; }
.wh-dup-nums { font-weight: 400; font-size: 11px; color: var(--text-muted); }
.wh-dup-se { display: flex; align-items: center; gap: 10px; font-size: 11px;
    padding: 3px 0; border-top: 1px solid var(--border-color); margin-top: 4px; }
.wh-dup-se-state { color: var(--text-muted); }
.wh-dup-se-qty { margin-left: auto; color: var(--text-color); }

/* ── KPI Cards ────────────────────────── */
.wh-kpi-row { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 20px; }
.wh-kpi-card { background: var(--card-bg); border: 1px solid var(--border-color);
    border-radius: 12px; padding: 14px; position: relative; overflow: hidden;
    opacity: 0; transform: translateY(8px); transition: opacity .3s, transform .3s; }
.wh-kpi-card.wh-visible { opacity: 1; transform: translateY(0); }
.wh-kpi-card::before { content: ""; position: absolute; top: 0; left: 0; right: 0; height: 3px; }
.wh-kpi-fulfil::before   { background: #f59e0b; }
.wh-kpi-my::before       { background: #3b82f6; }
.wh-kpi-approval::before { background: #ef4444; }
.wh-kpi-done::before     { background: #10b981; }
.wh-kpi-top { display: flex; align-items: center; gap: 6px; margin-bottom: 8px; }
.wh-kpi-emoji { font-size: 14px; line-height: 1; }
.wh-kpi-label { font-size: 10px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .6px; color: var(--text-muted); }
.wh-kpi-value { font-size: 30px; font-weight: 800; line-height: 1; letter-spacing: -1px; }
.wh-kpi-fulfil .wh-kpi-value   { color: #d97706; }
.wh-kpi-my .wh-kpi-value       { color: #2563eb; }
.wh-kpi-approval .wh-kpi-value { color: #dc2626; }
.wh-kpi-done .wh-kpi-value     { color: #059669; }

/* ── Main grid (2 columns) ────────────── */
.wh-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-bottom: 16px; align-items: start; }
.wh-section { margin-bottom: 8px; }

/* ── Column header ────────────────────── */
.wh-col-hdr {
    font-size: 12px; font-weight: 700;
    padding: 7px 12px;
    background: var(--control-bg);
    border: 1px solid var(--border-color);
    border-bottom: none;
    border-radius: 8px 8px 0 0;
    display: flex; align-items: center; gap: 6px;
    color: var(--heading-color);
}
.wh-hdr-full { border-radius: 8px 8px 0 0; }
.wh-col-count {
    margin-left: auto;
    font-size: 11px; font-weight: 700;
    background: var(--primary);
    color: #fff;
    padding: 1px 7px; border-radius: 10px;
    min-width: 20px; text-align: center;
}

/* ── Filter bar ───────────────────────── */
.wh-ff-bar {
    display: flex; flex-wrap: wrap; align-items: center;
    gap: 4px 10px;
    padding: 6px 10px;
    background: var(--bg-color);
    border: 1px solid var(--border-color);
    border-top: none;
}
.wh-ff-group { display: flex; align-items: center; flex-wrap: wrap; gap: 4px; }
.wh-ff-label { font-size: 10px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .4px; color: var(--text-muted); white-space: nowrap; }
.wh-ff-chip {
    font-size: 10px; font-weight: 600;
    padding: 2px 8px; border-radius: 12px;
    border: 1px solid var(--border-color);
    background: var(--card-bg); color: var(--text-muted);
    cursor: pointer; white-space: nowrap;
    transition: background .12s, color .12s, border-color .12s;
}
.wh-ff-chip:hover { border-color: var(--primary); color: var(--primary); }
.wh-ff-active { background: var(--primary) !important; color: #fff !important; border-color: var(--primary) !important; }

/* priority filter chip colors (unselected) */
.wh-ff-pri-critical:not(.wh-ff-active) { color: #dc2626; border-color: #fca5a5; background: #fee2e2; }
.wh-ff-pri-urgent:not(.wh-ff-active)   { color: #d97706; border-color: #fcd34d; background: #fef3c7; }
.wh-ff-pri-high:not(.wh-ff-active)     { color: #d97706; border-color: #fde68a; background: #fffbeb; }
.wh-ff-pri-medium:not(.wh-ff-active)   { color: #2563eb; border-color: #bfdbfe; background: #eff6ff; }
.wh-ff-pri-low:not(.wh-ff-active)      { color: #6b7280; border-color: #d1d5db; background: #f9fafb; }

/* ── List ─────────────────────────────── */
.wh-list {
    background: var(--card-bg);
    border: 1px solid var(--border-color);
    border-top: none;
    border-radius: 0 0 8px 8px;
    overflow-y: auto;
    max-height: 420px;
}
.wh-list-full {
    border-radius: 0 0 8px 8px;
    max-height: 280px;
    overflow-y: auto;
}
/* thin scrollbar */
.wh-list::-webkit-scrollbar,
.wh-list-full::-webkit-scrollbar { width: 5px; }
.wh-list::-webkit-scrollbar-track,
.wh-list-full::-webkit-scrollbar-track { background: transparent; }
.wh-list::-webkit-scrollbar-thumb,
.wh-list-full::-webkit-scrollbar-thumb { background: var(--border-color); border-radius: 3px; }
.wh-list::-webkit-scrollbar-thumb:hover,
.wh-list-full::-webkit-scrollbar-thumb:hover { background: var(--text-muted); }

/* ── Row ──────────────────────────────── */
.wh-row {
    display: grid;
    grid-template-columns: 1fr auto;
    grid-template-rows: auto auto;
    column-gap: 10px;
    padding: 7px 12px;
    border-bottom: 1px solid var(--border-color);
    cursor: pointer;
    opacity: 0;
    transform: translateX(-4px);
    transition: opacity .22s ease, transform .22s ease, background .12s;
}
.wh-row.wh-visible { opacity: 1; transform: translateX(0); }
.wh-row:last-child { border-bottom: 0; }
.wh-row:hover { background: var(--fg-color); }

/* row grid areas */
.wh-row-name  { grid-column: 1; grid-row: 1; display: flex; align-items: center; gap: 6px;
    font-size: 12px; font-weight: 700; }
.wh-doc-link { color: var(--primary); text-decoration: none; font-weight: 700; }
.wh-doc-link:hover { text-decoration: underline; color: var(--primary-dark, var(--primary)); }
.wh-row-route { grid-column: 1; grid-row: 2; display: flex; align-items: center; gap: 4px;
    margin-top: 2px; flex-wrap: wrap; }
.wh-row-meta  { grid-column: 2; grid-row: 1 / 3; display: flex; flex-direction: column;
    align-items: flex-end; justify-content: center; gap: 3px; white-space: nowrap; }

/* warehouse pill */
.wh-wh { font-size: 10px; color: var(--text-muted); background: var(--control-bg);
    padding: 1px 6px; border-radius: 3px;
    max-width: 140px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.wh-wh-to { color: #2563eb; background: #eff6ff; }
.wh-arr { color: var(--text-muted); font-size: 10px; }

/* status badge */
.wh-st { font-size: 9px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .4px; padding: 1px 6px; border-radius: 3px; }
.wh-st-submitted         { color: #d97706; background: #fffbeb; }
.wh-st-partially-ordered { color: #2563eb; background: #eff6ff; }
.wh-st-ordered           { color: #059669; background: #ecfdf5; }
.wh-st-pending           { color: #7c3aed; background: #f5f3ff; }

/* state pill (approvals) */
.wh-state-pill { font-size: 9px; font-weight: 600; padding: 1px 6px; border-radius: 3px;
    color: #2563eb; background: #eff6ff; }

/* meta atoms */
.wh-date-lbl { font-size: 10px; color: var(--text-muted); }
.wh-req  { font-size: 10px; font-weight: 600; color: #1d4ed8; }
.wh-count { font-size: 10px; font-weight: 600; color: #6d28d9; }
.wh-role { font-size: 10px; font-weight: 600; color: #5b21b6;
    background: #f5f3ff; padding: 1px 6px; border-radius: 3px; border: 1px solid #ede9fe; }

/* priority badge (inline in name row) */
.wh-pri { font-size: 9px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .3px; padding: 1px 5px; border-radius: 3px; flex-shrink: 0; }
.wh-pri-critical { color: #dc2626; background: #fee2e2; }
.wh-pri-urgent   { color: #d97706; background: #fef3c7; }
.wh-pri-high     { color: #d97706; background: #fffbeb; }
.wh-pri-medium   { color: #2563eb; background: #eff6ff; }
.wh-pri-low      { color: #6b7280; background: #f9fafb; }

/* section title */
.wh-section-title { font-size: 12px; font-weight: 700; text-transform: uppercase;
    letter-spacing: .5px; color: var(--text-muted); margin: 22px 0 8px; }

/* empty states */
.wh-empty { text-align: center; padding: 24px 16px; font-size: 12px;
    color: var(--text-muted); background: var(--card-bg);
    border: 1px solid var(--border-color); border-top: none;
    border-radius: 0 0 8px 8px; }
.wh-empty-full { border-radius: 0 0 8px 8px; border-top: none; }

/* ── Inline approval actions + preview ── */
.wh-ap-row { cursor: default; grid-template-rows: auto auto auto auto; }
.wh-ap-actions { grid-column: 1 / 3; grid-row: 3; display: flex; flex-wrap: wrap;
    gap: 6px; margin-top: 5px; }
.wh-ap-btn { font-size: 11px; font-weight: 700; padding: 3px 12px; border-radius: 6px;
    border: 1px solid var(--border-color); background: var(--card-bg); color: var(--text-color);
    cursor: pointer; text-decoration: none; line-height: 1.7; transition: filter .12s, background .12s; }
.wh-ap-btn:hover { filter: brightness(.97); }
.wh-ap-approve { background: #059669; color: #fff; border-color: #059669; }
.wh-ap-approve:hover { background: #047857; }
.wh-ap-reject { background: #fff; color: #dc2626; border-color: #fca5a5; }
.wh-ap-reject:hover { background: #fee2e2; }
.wh-ap-other { background: #2563eb; color: #fff; border-color: #2563eb; }
.wh-ap-ghost { background: transparent; color: var(--text-muted); }
.wh-ap-ghost:hover { color: var(--primary); border-color: var(--primary); }
.wh-ap-preview { grid-column: 1 / 3; grid-row: 4; }
.wh-ap-pv-loading { padding: 10px; font-size: 12px; color: var(--text-muted); text-align: center; }
.wh-ap-pv { border: 1px solid var(--border-color); border-radius: 8px; overflow: hidden;
    margin-top: 6px; background: var(--bg-color); }
.wh-ap-pv-hdr { display: flex; justify-content: space-between; align-items: center;
    padding: 6px 10px; font-size: 11px; font-weight: 700; background: var(--control-bg);
    border-bottom: 1px solid var(--border-color); }
.wh-ap-pv-meta { font-weight: 600; color: var(--text-muted); }
.wh-ap-tbl { width: 100%; border-collapse: collapse; font-size: 11px; }
.wh-ap-tbl th { text-align: left; padding: 5px 10px; font-size: 9px; text-transform: uppercase;
    letter-spacing: .4px; color: var(--text-muted); border-bottom: 1px solid var(--border-color); }
.wh-ap-tbl td { padding: 5px 10px; border-bottom: 1px solid var(--border-color); vertical-align: top; }
.wh-ap-tbl tr:last-child td { border-bottom: 0; }
.wh-ap-num { text-align: right; white-space: nowrap; }
.wh-ap-iname { font-size: 10px; color: var(--text-muted); font-weight: 400; }
.wh-ap-remarks { padding: 6px 10px; font-size: 11px; color: var(--text-muted);
    border-top: 1px solid var(--border-color); }

/* ── Responsive ───────────────────────── */
@media (max-width: 900px) {
    .wh-grid { grid-template-columns: 1fr; }
    .wh-kpi-row { grid-template-columns: repeat(2, 1fr); }
}
@media (max-width: 560px) {
    .wh-dash { padding: 12px; }
    .wh-kpi-value { font-size: 24px; }
    .wh-header { flex-direction: column; gap: 8px; }
    .wh-dup-mr-top { flex-direction: column; }
    .wh-row { grid-template-columns: 1fr; grid-template-rows: auto auto auto; }
    .wh-row-meta { grid-column: 1; grid-row: 3; flex-direction: row; flex-wrap: wrap;
        align-items: center; justify-content: flex-start; }
}
    `;
    document.head.appendChild(s);
}
