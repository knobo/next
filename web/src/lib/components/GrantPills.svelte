<script lang="ts">
	import { untrack } from 'svelte';
	import { api } from '$lib/api';
	import { store } from '$lib/store.svelte';

	interface Props {
		agentId: string;
		project: string;
		grants: string[];
		knownGrants?: string[];
		human?: boolean;
		onUpdated?: (nextGrants: string[]) => void;
	}

	let {
		agentId,
		project,
		grants = [],
		knownGrants = ['merge', 'deploy-dev', 'deploy-prod'],
		human = false,
		onUpdated
	}: Props = $props();

	let pending = $state<Record<string, boolean>>({});
	let optimistic = $state<string[] | null>(null);

	let activeGrants = $derived(optimistic ?? grants);

	let allGrants = $derived(
		Array.from(new Set([...knownGrants, ...activeGrants])).sort((a, b) => {
			const order = ['merge', 'deploy-dev', 'deploy-prod'];
			const ia = order.indexOf(a);
			const ib = order.indexOf(b);
			if (ia !== -1 && ib !== -1) return ia - ib;
			if (ia !== -1) return -1;
			if (ib !== -1) return 1;
			return a.localeCompare(b);
		})
	);

	// Reset optimistic override whenever parent prop changes to fresh server data
	$effect(() => {
		void grants;
		untrack(() => {
			optimistic = null;
		});
	});

	async function toggle(grant: string) {
		if (!human || pending[grant]) return;
		const had = activeGrants.includes(grant);
		const prev = [...activeGrants];
		optimistic = had ? prev.filter((g) => g !== grant) : [...prev, grant];
		pending = { ...pending, [grant]: true };
		try {
			const res = had
				? await api.grantRevoke(agentId, project, grant)
				: await api.grantAdd(agentId, project, grant);
			optimistic = res.grants;
			onUpdated?.(res.grants);
			store.toast(
				had ? `Fjernet ${grant} fra ${agentId}` : `Ga ${grant} til ${agentId}`,
				'ok'
			);
		} catch (e) {
			optimistic = prev;
			store.toast(e instanceof Error ? e.message : 'Kunne ikke oppdatere tilgang', 'err');
		} finally {
			pending = { ...pending, [grant]: false };
		}
	}
</script>

<div class="grants-wrap">
	{#if human}
		{#each allGrants as g (g)}
			{@const on = activeGrants.includes(g)}
			<button
				type="button"
				class="grant-chip"
				class:on
				class:prod={g === 'deploy-prod'}
				aria-pressed={on ? 'true' : 'false'}
				disabled={Boolean(pending[g])}
				title={on ? `Trekk tilbake ${g}` : `Gi tilgang til ${g}`}
				data-testid={`grant-toggle-${agentId}-${g}`}
				onclick={() => toggle(g)}
			>
				<span class="grant-dot" aria-hidden="true"></span>
				{g}
			</button>
		{/each}
	{:else if activeGrants.length}
		{#each activeGrants as g (g)}
			<span class="badge badge-ok mono">{g}</span>
		{/each}
	{:else}
		<span class="muted" style="font-size:12px">ingen tilganger</span>
	{/if}
</div>

<style>
	.grants-wrap {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
		align-items: center;
	}
</style>
