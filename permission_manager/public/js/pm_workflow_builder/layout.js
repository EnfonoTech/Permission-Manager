// permission_manager/public/js/pm_workflow_builder/layout.js
// Left-to-right layered layout. Columns are the forward distance from the start state;
// states reached only by a send-back route sit under the column they are sent back from, and
// states nothing reaches go on a row of their own at the bottom.

import { isBackRoute } from "./model.js";

const COLUMN = 270;
const ROW = 150;

export function autoLayout(states, routes) {
	if (!states.length) return;
	const start = states[0]._key;
	const forward = {};
	routes.forEach((r) => {
		if (r.from === r.to || isBackRoute(r)) return;
		(forward[r.from] = forward[r.from] || []).push(r.to);
	});

	const level = { [start]: 0 };
	const lane = { [start]: 0 };
	const order = [start];
	const queue = [start];
	while (queue.length) {
		const node = queue.shift();
		(forward[node] || []).forEach((next) => {
			if (next in level) return;
			level[next] = level[node] + 1;
			lane[next] = 0;
			order.push(next);
			queue.push(next);
		});
	}

	// reached only through a send-back route (Rejected, say)
	let changed = true;
	while (changed) {
		changed = false;
		routes.forEach((r) => {
			if (r.from in level && !(r.to in level)) {
				level[r.to] = level[r.from];
				lane[r.to] = 1;
				order.push(r.to);
				changed = true;
			}
		});
	}

	const columns = {};
	order.forEach((key) => {
		(columns[level[key]] = columns[level[key]] || []).push(key);
	});
	let tallest = 0;
	Object.values(columns).forEach((keys) => {
		keys.sort((a, b) => lane[a] - lane[b] || order.indexOf(a) - order.indexOf(b));
		tallest = Math.max(tallest, keys.length);
	});

	const pos = {};
	Object.entries(columns).forEach(([col, keys]) => {
		keys.forEach((key, i) => {
			pos[key] = { x: Number(col) * COLUMN, y: i * ROW + (lane[key] ? ROW * 0.35 : 0) };
		});
	});

	let spare = 0;
	states.forEach((s) => {
		if (!(s._key in pos)) {
			pos[s._key] = { x: spare * COLUMN, y: (tallest + 1) * ROW };
			spare += 1;
		}
	});
	states.forEach((s) => {
		s.x = pos[s._key].x;
		s.y = pos[s._key].y;
	});
}
