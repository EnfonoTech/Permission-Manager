// permission_manager/public/js/pm_workflow_builder/conditions.js
// The visual condition builder's language: a list of clauses joined by "and" / "or", compiled
// to the Python expression the engine evaluates with frappe.safe_eval
// (workflow.get_workflow_safe_globals: `doc` plus frappe.db / frappe.session / a few
// frappe.utils date helpers; builtins limited to int / float / round).
//
// parse() reads back only what compile() writes. Anything else stays a hand-written
// expression and is edited as text, so an existing condition is never rewritten unless
// somebody changes it.

const NUMERIC = ["Int", "Float", "Currency", "Percent", "Rating", "Duration"];
const DATES = ["Date", "Datetime"];

export const OPERATORS = {
	numeric: [
		[">", "is greater than"],
		[">=", "is at least"],
		["<", "is less than"],
		["<=", "is at most"],
		["==", "equals"],
		["!=", "does not equal"],
		["set", "is set"],
		["not_set", "is not set"],
	],
	date: [
		[">=", "is on or after"],
		[">", "is after"],
		["<", "is before"],
		["<=", "is on or before"],
		["set", "is set"],
		["not_set", "is not set"],
	],
	check: [
		["set", "is checked"],
		["not_set", "is not checked"],
	],
	text: [
		["==", "is"],
		["!=", "is not"],
		["in", "is one of"],
		["not_in", "is none of"],
		["contains", "contains"],
		["not_contains", "does not contain"],
		["set", "is set"],
		["not_set", "is not set"],
	],
};

export function kindOf(field) {
	if (!field) return "text";
	if (NUMERIC.includes(field.fieldtype)) return "numeric";
	if (DATES.includes(field.fieldtype)) return "date";
	if (field.fieldtype === "Check") return "check";
	return "text";
}

export function needsValue(op) {
	return !["set", "not_set"].includes(op);
}

const quote = (v) => JSON.stringify(String(v ?? ""));

function number(v) {
	const n = Number(v);
	return Number.isFinite(n) ? String(n) : "0";
}

export function splitList(value) {
	return String(value ?? "")
		.split(",")
		.map((v) => v.trim())
		.filter((v) => v !== "");
}

export function compileClause(clause, field) {
	const f = `doc.${clause.field}`;
	const kind = kindOf(field);
	switch (clause.op) {
		case "set":
			return f;
		case "not_set":
			return `not ${f}`;
		case "in":
		case "not_in": {
			const items = splitList(clause.value).map(quote);
			const tuple = items.length === 1 ? `(${items[0]},)` : `(${items.join(", ")})`;
			return `${f} ${clause.op === "in" ? "in" : "not in"} ${tuple}`;
		}
		case "contains":
			return `${quote(clause.value)} in (${f} or "")`;
		case "not_contains":
			return `not (${quote(clause.value)} in (${f} or ""))`;
		default:
			if (kind === "numeric") return `(${f} or 0) ${clause.op} ${number(clause.value)}`;
			if (kind === "date")
				return `(${f} and frappe.utils.get_datetime(${f}) ${clause.op} frappe.utils.get_datetime(${quote(clause.value)}))`;
			if (kind === "check") return `${f} ${clause.op} ${number(clause.value)}`;
			return `${f} ${clause.op} ${quote(clause.value)}`;
	}
}

export function compile(model, fieldsByName) {
	const parts = (model.clauses || [])
		.filter((c) => c.field && c.op)
		.map((c) => compileClause(c, fieldsByName[c.field]));
	return parts.join(model.match === "any" ? " or " : " and ");
}

// ── parse ──

const STR = `"(?:[^"\\\\]|\\\\.)*"|'(?:[^'\\\\]|\\\\.)*'`;
const NUM = `-?\\d+(?:\\.\\d+)?`;
const RE = {
	set: /^doc\.(\w+)$/,
	notSet: /^not doc\.(\w+)$/,
	numeric: new RegExp(`^\\(doc\\.(\\w+) or 0\\) (==|!=|>=|<=|>|<) (${NUM})$`),
	date: new RegExp(
		`^\\(doc\\.(\\w+) and frappe\\.utils\\.get_datetime\\(doc\\.\\1\\) (>=|<=|>|<) frappe\\.utils\\.get_datetime\\((${STR})\\)\\)$`
	),
	compare: new RegExp(`^doc\\.(\\w+) (==|!=) (${STR}|${NUM})$`),
	list: /^doc\.(\w+) (not in|in) \((.*)\)$/,
	contains: new RegExp(`^(${STR}) in \\(doc\\.(\\w+) or ""\\)$`),
	notContains: new RegExp(`^not \\((${STR}) in \\(doc\\.(\\w+) or ""\\)\\)$`),
};
const STR_G = new RegExp(STR, "g");

function unquote(s) {
	if (s.startsWith('"')) {
		try {
			return JSON.parse(s);
		} catch (e) {
			return s.slice(1, -1);
		}
	}
	return s.slice(1, -1).replace(/\\'/g, "'").replace(/\\\\/g, "\\");
}

// Split on top-level " and " / " or " (outside quotes and brackets). null when both appear.
export function splitTop(expr) {
	const parts = [];
	let depth = 0;
	let quoteChar = null;
	let start = 0;
	let joiner = null;
	for (let i = 0; i < expr.length; i++) {
		const ch = expr[i];
		if (quoteChar) {
			if (ch === "\\") i += 1;
			else if (ch === quoteChar) quoteChar = null;
			continue;
		}
		if (ch === '"' || ch === "'") {
			quoteChar = ch;
		} else if (ch === "(" || ch === "[") {
			depth += 1;
		} else if (ch === ")" || ch === "]") {
			depth -= 1;
		} else if (depth === 0 && /\s/.test(ch)) {
			const m = expr.slice(i).match(/^\s+(and|or)\s+/);
			if (m) {
				if (joiner && joiner !== m[1]) return null;
				joiner = m[1];
				parts.push(expr.slice(start, i).trim());
				start = i + m[0].length;
				i = start - 1;
			}
		}
	}
	if (quoteChar || depth !== 0) return null;
	parts.push(expr.slice(start).trim());
	return { parts, joiner: joiner || "and" };
}

function parseClause(text, fieldsByName) {
	const known = (name) => name in fieldsByName;
	let m = text.match(RE.set);
	if (m && known(m[1])) return { field: m[1], op: "set", value: "" };
	m = text.match(RE.notSet);
	if (m && known(m[1])) return { field: m[1], op: "not_set", value: "" };
	m = text.match(RE.numeric);
	if (m && known(m[1])) return { field: m[1], op: m[2], value: m[3] };
	m = text.match(RE.date);
	if (m && known(m[1])) return { field: m[1], op: m[2], value: unquote(m[3]) };
	m = text.match(RE.compare);
	if (m && known(m[1])) {
		const raw = m[3];
		return { field: m[1], op: m[2], value: /^["']/.test(raw) ? unquote(raw) : raw };
	}
	m = text.match(RE.list);
	if (m && known(m[1])) {
		const inner = m[3];
		if (inner.replace(STR_G, "").replace(/[\s,]/g, "") !== "") return null;
		const items = (inner.match(STR_G) || []).map(unquote);
		return { field: m[1], op: m[2] === "in" ? "in" : "not_in", value: items.join(", ") };
	}
	m = text.match(RE.contains);
	if (m && known(m[2])) return { field: m[2], op: "contains", value: unquote(m[1]) };
	m = text.match(RE.notContains);
	if (m && known(m[2])) return { field: m[2], op: "not_contains", value: unquote(m[1]) };
	return null;
}

// {match, clauses} for a condition the builder can show, else null.
export function parse(condition, fieldsByName) {
	const text = (condition || "").trim();
	if (!text) return { match: "all", clauses: [] };
	const split = splitTop(text);
	if (!split) return null;
	const clauses = [];
	for (const part of split.parts) {
		const clause = parseClause(part, fieldsByName);
		if (!clause) return null;
		clauses.push(clause);
	}
	return { match: split.joiner === "or" ? "any" : "all", clauses };
}
