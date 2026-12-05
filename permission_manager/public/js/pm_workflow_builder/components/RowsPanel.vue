<!-- permission_manager/public/js/pm_workflow_builder/components/RowsPanel.vue
     Every transition row as the engine stores it, in table order, with a filter. Click a row
     to open its route. -->
<script setup>
import { computed, inject, ref } from "vue";

const store = inject("store");
const s = store.state;
const q = ref("");

const rows = computed(() => {
	const name = (k) => store.stateByKey(k)?.state || "?";
	const out = [];
	s.routes.forEach((r) =>
		r.rows.forEach((t) =>
			out.push({
				key: t._key,
				route: r.key,
				order: t._order,
				from: name(r.from),
				action: r.action || "?",
				to: name(r.to),
				who: +t.use_approver_matrix ? __("Chain L{0}", [t.matrix_level || 1]) : t.allowed || "",
				cond: t.condition || "",
				gen: +t.is_generated,
			})
		)
	);
	out.sort((a, b) => a.order - b.order);
	const needle = q.value.trim().toLowerCase();
	if (!needle) return out;
	return out.filter((r) => [r.from, r.action, r.to, r.who, r.cond].join(" ").toLowerCase().includes(needle));
});
</script>

<template>
	<div class="pmwfb-rows">
		<input v-model="q" class="form-control input-sm" :placeholder="__('Filter rows')" />
		<div class="count text-muted small">{{ __("{0} rows", [rows.length]) }}</div>
		<div
			v-for="(r, i) in rows"
			:key="r.key"
			class="row-line"
			:class="{ sel: s.selection && s.selection.key === r.route }"
			@click="store.select({ type: 'route', key: r.route })"
		>
			<div class="top">
				<span class="n">{{ i + 1 }}</span>
				<span>{{ r.from }}</span>
				<span class="act">{{ r.action }}</span>
				<span>{{ r.to }}</span>
				<span v-if="r.gen" class="gen">{{ __("gen") }}</span>
			</div>
			<div class="who text-muted">{{ r.who }}</div>
			<code v-if="r.cond" class="cond">{{ r.cond }}</code>
		</div>
	</div>
</template>

<style scoped>
.count {
	margin: 6px 0;
}
.row-line {
	padding: 6px 4px;
	border-bottom: 1px solid var(--border-color);
	cursor: pointer;
	font-size: var(--text-sm);
}
.row-line:hover,
.row-line.sel {
	background: var(--gray-50, #f9fafb);
}
.top {
	display: flex;
	flex-wrap: wrap;
	gap: 5px;
	align-items: center;
}
.n {
	color: var(--text-light);
	min-width: 18px;
}
.act {
	padding: 0 6px;
	border-radius: 4px;
	background: var(--gray-600, #6b6b6b);
	color: #fff;
	font-size: var(--text-xs);
}
.gen {
	font-size: 10px;
	padding: 0 4px;
	border-radius: 4px;
	background: var(--gray-200);
}
.who {
	font-size: var(--text-xs);
	margin-left: 23px;
}
.cond {
	display: block;
	margin: 2px 0 0 23px;
	font-size: 11px;
	white-space: pre-wrap;
	word-break: break-word;
}
</style>
