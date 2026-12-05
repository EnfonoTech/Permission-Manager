<!-- permission_manager/public/js/pm_workflow_builder/components/AutomationPanel.vue
     What happens around the approvals: who is told when a document enters a state, and when an
     approval that is waiting is chased (reminder) and escalated. A state's own numbers win over
     the workflow's; 0 means "use the workflow's". Reminders run once a day
     (send_approval_reminders); the entry email goes out on the save that moves the document. -->
<script setup>
import { inject } from "vue";
import FieldList from "./FieldList.vue";
import { statusLabel } from "../model.js";

const store = inject("store");
const s = store.state;
const stateFields = [
	"notify_on_enter",
	"notify_recipients",
	"notify_creator",
	"sla_reminder_days",
	"sla_escalate_days",
	"sla_escalate_to",
];
</script>

<template>
	<div class="pmwfb-auto">
		<div class="group">{{ __("Workflow defaults") }}</div>
		<FieldList
			doctype="PM Workflow"
			:fields="['reminder_after_days', 'escalate_after_days', 'escalation_email', 'send_email_alert']"
			:doc="s.header"
			:doc-key="'auto-header:' + s.structure"
			:read-only="!s.canWrite"
		/>
		<p class="text-muted small">
			{{ __("Reminders and escalations are sent once a day for approvals still open. Recipients: users, roles or email addresses.") }}
		</p>
		<div class="group">{{ __("Per state") }}</div>
		<details v-for="st in s.states" :key="st._key + ':' + s.structure" class="state-card">
			<summary>
				<span class="name">{{ st.state || __("(unnamed state)") }}</span>
				<span class="text-muted small">{{ statusLabel(st.doc_status) }}</span>
				<span v-if="+st.notify_on_enter" class="mark">{{ __("notify") }}</span>
				<span v-if="+st.sla_reminder_days || +st.sla_escalate_days" class="mark">{{ __("SLA") }}</span>
			</summary>
			<FieldList
				doctype="PM Workflow Document State"
				:fields="stateFields"
				:doc="st"
				:doc-key="'auto:' + st._key + ':' + s.structure"
				:read-only="!s.canWrite"
				:structural="['notify_on_enter', 'sla_reminder_days', 'sla_escalate_days']"
			/>
		</details>
	</div>
</template>

<style scoped>
.group {
	margin: 4px 0 8px;
	font-size: var(--text-xs);
	font-weight: 600;
	text-transform: uppercase;
	letter-spacing: 0.04em;
	color: var(--text-muted);
	border-bottom: 1px solid var(--border-color);
	padding-bottom: 3px;
}
.state-card {
	border: 1px solid var(--border-color);
	border-radius: var(--border-radius-md);
	padding: 6px 8px;
	margin-bottom: 8px;
}
.state-card summary {
	cursor: pointer;
	display: flex;
	gap: 6px;
	align-items: center;
}
.state-card .name {
	font-weight: 600;
}
.state-card[open] summary {
	margin-bottom: 8px;
}
.mark {
	font-size: 10px;
	padding: 0 5px;
	border-radius: 8px;
	background: var(--bg-blue, #e7f1ff);
	color: var(--blue-600, #2563eb);
}
</style>
