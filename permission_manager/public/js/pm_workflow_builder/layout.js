// permission_manager/public/js/pm_workflow_builder/layout.js
// Left-to-right layered layout of the forward flow.
//  - Column: the LONGEST forward distance from the start state, so a chain of approvals reads
//    left to right even when a shortcut route skips steps; a submitted end state goes last.
//  - Order inside a column: by the mean position of the neighbouring states (a few sweeps both
//    ways), which keeps routes from crossing. Every column is centred on the same line.
//  - States only a send-back reaches (Rejected) sit on a row under the flow, under the states
//    that send to them; states nothing reaches sit on a row under that.

import { foldInfo, isBackRoute } from "./model.js";

export const COLUMN = 340;
export const ROW = 140;
const LANE_GAP = 60;

export function autoLayout(states, routes) {
	if (!states.length) return;
	const { reach, backRegion } = foldInfo(states, routes);
	const start = states[0]._key;
	const seq = {};
	const byKey = {};
	states.forEach((s, i) => {
		seq[s._key] = i;
		byKey[s._key] = s;
	});

	// forward routes inside the reachable part
	const out = {};
	routes.forEach((r) => {
		if (r.from === r.to || isBackRoute(r) || !reach.has(r.from) || !reach.has(r.to)) return;
		const list = (out[r.from] = out[r.from] || []);
		if (!list.includes(r.to)) list.push(r.to);
	});
	Object.values(out).forEach((list) => list.sort((a, b) => seq[a] - seq[b]));

	// drop the routes that close a cycle, then order the rest topologically
	const dag = {};
	const mark = {};
	const post = [];
	const visit = (k) => {
		mark[k] = 1;
		(out[k] || []).forEach((n) => {
			if (mark[n] === 1) return;
			(dag[k] = dag[k] || []).push(n);
			if (!mark[n]) visit(n);
		});
		mark[k] = 2;
		post.push(k);
	};
	visit(start);
	const topo = post.reverse();

	const layer = { [start]: 0 };
	topo.forEach((k) => {
		if (!(k in layer)) layer[k] = 0;
		(dag[k] || []).forEach((n) => {
			layer[n] = Math.max(n in layer ? layer[n] : 0, layer[k] + 1);
		});
	});
	const last = Math.max(0, ...topo.map((k) => layer[k]));
	topo.forEach((k) => {
		if (k !== start && !(dag[k] || []).length && String(byKey[k].doc_status) === "1") layer[k] = last;
	});

	const preds = {};
	Object.entries(dag).forEach(([k, list]) => list.forEach((n) => (preds[n] = preds[n] || []).push(k)));
	const cols = [];
	topo.forEach((k) => (cols[layer[k]] = cols[layer[k]] || []).push(k));
	for (let i = 0; i < cols.length; i++) cols[i] = (cols[i] || []).sort((a, b) => seq[a] - seq[b]);

	const centred = () => {
		const idx = {};
		cols.forEach((c) => c.forEach((k, i) => (idx[k] = i - (c.length - 1) / 2)));
		return idx;
	};
	const mean = (k, nbrs, idx) => {
		const list = (nbrs[k] || []).filter((n) => n in idx);
		return list.length ? list.reduce((sum, n) => sum + idx[n], 0) / list.length : idx[k];
	};
	for (let pass = 0; pass < 4; pass++) {
		for (let l = 1; l < cols.length; l++) {
			const idx = centred();
			cols[l].sort((a, b) => mean(a, preds, idx) - mean(b, preds, idx) || seq[a] - seq[b]);
		}
		for (let l = cols.length - 2; l >= 0; l--) {
			const idx = centred();
			cols[l].sort((a, b) => mean(a, dag, idx) - mean(b, dag, idx) || seq[a] - seq[b]);
		}
	}

	const pos = {};
	cols.forEach((c, l) =>
		c.forEach((k, i) => {
			pos[k] = { x: l * COLUMN, y: (i - (c.length - 1) / 2) * ROW };
		})
	);

	// a row of states under the flow, each under the states it is reached from
	const placeRow = (keys, y) => {
		const pending = keys.slice().sort((a, b) => seq[a] - seq[b]);
		const placed = [];
		for (let round = 0; round < 3 && pending.length; round++) {
			for (let i = 0; i < pending.length; ) {
				const k = pending[i];
				const xs = routes.filter((r) => r.to === k && r.from !== k && r.from in pos).map((r) => pos[r.from].x);
				if (!xs.length && round < 2) {
					i++;
					continue;
				}
				placed.push({ k, x: xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : 0 });
				pos[k] = { x: 0, y };
				pending.splice(i, 1);
			}
		}
		placed.sort((a, b) => a.x - b.x || seq[a.k] - seq[b.k]);
		let lastX = -Infinity;
		placed.forEach((p) => {
			const x = Math.max(p.x, lastX + COLUMN * 0.7);
			pos[p.k] = { x, y };
			lastX = x;
		});
	};
	const bottom = () => Math.max(0, ...Object.values(pos).map((p) => p.y));
	const sideKeys = states.map((s) => s._key).filter((k) => backRegion.has(k));
	if (sideKeys.length) placeRow(sideKeys, bottom() + ROW + LANE_GAP);
	const lostKeys = states.map((s) => s._key).filter((k) => !(k in pos));
	if (lostKeys.length) placeRow(lostKeys, bottom() + ROW + LANE_GAP);

	const minX = Math.min(...Object.values(pos).map((p) => p.x));
	const minY = Math.min(...Object.values(pos).map((p) => p.y));
	states.forEach((s) => {
		const p = pos[s._key] || { x: 0, y: 0 };
		s.x = Math.round(p.x - minX);
		s.y = Math.round(p.y - minY);
	});
}
