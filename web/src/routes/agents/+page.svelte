<script lang="ts">
	import { base } from '$app/paths';
	import { api } from '$lib/api';
	import { relTime } from '$lib/md';
	import { store } from '$lib/store.svelte';
	import type { AgentRow } from '$lib/types';
	import GrantPills from '$lib/components/GrantPills.svelte';

	let projectFilter = $state('all');
	let showDead = $state(false);
	let busyCleanup = $state(false);

	let isHuman = $derived(Boolean(store.me?.human));
	let projects = $derived(store.status?.projects ?? []);

	interface FleetItem {
		project: string;
		agent: AgentRow;
		knownGrants: string[];
	}

	let rows = $derived.by(() => {
		const out: FleetItem[] = [];
		const q = store.searchQuery.trim().toLowerCase();
		for (const p of projects) {
			if (projectFilter !== 'all' && p.name !== projectFilter) continue;
			const known = Array.from(
				new Set(['merge', 'deploy-dev', 'deploy-prod', ...p.agents.flatMap((a) => a.grants)])
			);
			for (const a of p.agents) {
				if (!showDead && (a.status === 'dead' || a.status === 'finished')) continue;
				if (
					q &&
					!a.id.toLowerCase().includes(q) &&
					!(a.model ?? '').toLowerCase().includes(q) &&
					!(a.host ?? '').toLowerCase().includes(q) &&
					!p.name.toLowerCase().includes(q)
				) {
					continue;
				}
				out.push({ project: p.name, agent: a, knownGrants: known });
			}
		}
		return out.sort((a, b) => {
			const aliveA = a.agent.status === 'alive' ? 0 : 1;
			const aliveB = b.agent.status === 'alive' ? 0 : 1;
			if (aliveA !== aliveB) return aliveA - aliveB;
			return (b.agent.last_seen || '').localeCompare(a.agent.last_seen || '');
		});
	});

	let deadCount = $derived(
		projects
			.filter((p) => projectFilter === 'all' || p.name === projectFilter)
			.reduce(
				(n, p) => n + p.agents.filter((a) => a.status === 'dead' || a.status === 'finished').length,
				0
			)
	);

	async function cleanupAll() {
		if (!isHuman || busyCleanup) return;
		busyCleanup = true;
		try {
			const res = await api.cleanupAgents(projectFilter === 'all' ? undefined : projectFilter, '0');
			store.toast(`Ryddet ${res.cleaned} døde agenter`, 'ok');
			await store.loadAll(true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Opprydding feilet', 'err');
		} finally {
			busyCleanup = false;
		}
	}
</script>

<div class="fleet-page">
	<header class="fhead">
		<div>
			<h1>Agenter & tilgangsmatrise</h1>
			<p class="muted" style="margin:4px 0 0;font-size:13px">
				1-klikks kontroll over <span class="mono">merge</span>, <span class="mono">deploy-dev</span> og <span class="mono">deploy-prod</span> uten sidelasting.
			</p>
		</div>
		<div class="fcontrols">
			<select class="select" style="width:auto" bind:value={projectFilter} aria-label="Filtrer på prosjekt">
				<option value="all">Alle prosjekter</option>
				{#each projects as p (p.name)}
					<option value={p.name}>{p.name}</option>
				{/each}
			</select>
			<label class="chk-lbl">
				<input type="checkbox" bind:checked={showDead} />
				<span>Vis døde ({deadCount})</span>
			</label>
			{#if isHuman && deadCount > 0}
				<button type="button" class="btn btn-sm" disabled={busyCleanup} onclick={cleanupAll}>
					Rydd døde
				</button>
			{/if}
		</div>
	</header>

	{#if !rows.length}
		<div class="card" style="padding:24px;text-align:center">
			<p class="muted">Ingen agenter matcher filteret.</p>
		</div>
	{:else}
		<div class="fgrid">
			{#each rows as r (`${r.project}:${r.agent.id}`)}
				<article class="card fcard" class:dead={r.agent.status === 'dead' || r.agent.status === 'finished'}>
					<div class="fcard-top">
						<div class="fcard-id">
							<span class={`dot dot-${r.agent.status}`} title={r.agent.status}></span>
							<strong class="mono">{r.agent.id}</strong>
						</div>
						<a class="badge" href={`${base}/p/${encodeURIComponent(r.project)}`}>{r.project}</a>
					</div>

					<div class="fcard-meta muted">
						<span class="mono">{r.agent.model || r.agent.harness}</span>
						<span>·</span>
						<span>{r.agent.host}</span>
						<span>·</span>
						<span>sett {relTime(r.agent.last_seen)}</span>
						{#if r.agent.ctx_pct != null}
							<span>·</span>
							<span class="mono">ctx {Math.round(r.agent.ctx_pct)}%</span>
						{/if}
					</div>

					{#if r.agent.current_task}
						<div class="fcard-task">
							<span class="muted" style="font-size:12px">Oppgave:</span>
							<button
								type="button"
								class="link-btn mono"
								onclick={() => store.openTask(r.agent.current_task!)}
							>
								{r.agent.current_task}
							</button>
						</div>
					{/if}

					<div class="fcard-grants">
						<GrantPills
							agentId={r.agent.id}
							project={r.project}
							grants={r.agent.grants}
							knownGrants={r.knownGrants}
							human={isHuman}
							onUpdated={() => store.loadAll(true)}
						/>
					</div>
				</article>
			{/each}
		</div>
	{/if}
</div>

<style>
	.fleet-page {
		display: flex;
		flex-direction: column;
		gap: 16px;
	}
	.fhead {
		display: flex;
		align-items: flex-end;
		justify-content: space-between;
		gap: 12px;
		flex-wrap: wrap;
	}
	.fhead h1 {
		margin: 0;
		font-size: 21px;
	}
	.fcontrols {
		display: flex;
		align-items: center;
		gap: 10px;
		flex-wrap: wrap;
	}
	.chk-lbl {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		font-size: 13px;
		color: var(--muted);
		cursor: pointer;
	}
	.fgrid {
		display: grid;
		grid-template-columns: repeat(auto-fill, minmax(min(100%, 340px), 1fr));
		gap: 12px;
	}
	.fcard {
		padding: 13px 14px;
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.fcard.dead {
		opacity: 0.65;
	}
	.fcard-top {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
	}
	.fcard-id {
		display: flex;
		align-items: center;
		gap: 7px;
		word-break: break-all;
		min-width: 0;
	}
	.fcard-meta {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
		font-size: 12px;
	}
	.fcard-task {
		display: flex;
		align-items: center;
		gap: 6px;
	}
	.fcard-grants {
		padding-top: 6px;
		border-top: 1px solid var(--border);
	}
	.link-btn {
		border: none;
		background: transparent;
		color: var(--accent-text);
		font-weight: 700;
		cursor: pointer;
		padding: 0;
	}
	.link-btn:hover {
		text-decoration: underline;
	}
</style>
