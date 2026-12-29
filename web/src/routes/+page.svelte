<script lang="ts">
	import { base } from '$app/paths';
	import { api } from '$lib/api';
	import { parseList } from '$lib/md';
	import { store } from '$lib/store.svelte';
	import type { ProjectStatus, QuestionRow, TaskSummary } from '$lib/types';
	import QuestionCard from '$lib/components/QuestionCard.svelte';
	import QuotaBar from '$lib/components/QuotaBar.svelte';

	let busyKey = $state<Record<string, boolean>>({});
	let isHuman = $derived(Boolean(store.me?.human));
	let projects = $derived(store.status?.projects ?? []);

	let q = $derived(store.searchQuery.trim().toLowerCase());

	let filteredProjects = $derived(
		q
			? projects.filter(
					(p) =>
						p.name.toLowerCase().includes(q) ||
						(p.goal ?? '').toLowerCase().includes(q) ||
						p.tasks.some((t) => t.title.toLowerCase().includes(q) || t.id.toLowerCase().includes(q))
				)
			: projects
	);

	// Cross-project attention items
	let openQuestions = $derived<QuestionRow[]>(
		projects.flatMap((p) => [...p.questions, ...p.questions_defaulted])
	);

	interface MissingGrantItem {
		key: string;
		project: string;
		taskId: string;
		taskTitle: string;
		agentId: string;
		grant: string;
	}

	let missingGrants = $derived.by(() => {
		const out: MissingGrantItem[] = [];
		for (const p of projects) {
			const live = p.agents
				.filter((a) => a.status === 'alive')
				.sort((a, b) => (b.last_seen || '').localeCompare(a.last_seen || ''));
			if (!live.length) continue;
			for (const t of p.tasks) {
				const needed = parseList(t.needs_grants);
				if (!needed.length) continue;
				if (t.owner) {
					const ag = p.agents.find((a) => a.id === t.owner);
					if (ag) {
						const miss = needed.find((g) => !ag.grants.includes(g));
						if (miss) {
							out.push({
								key: `${p.name}:${t.id}:${ag.id}:${miss}`,
								project: p.name,
								taskId: t.id,
								taskTitle: t.title,
								agentId: ag.id,
								grant: miss
							});
						}
					}
				} else if (t.status === 'open') {
					const anyone = live.some((a) => needed.every((g) => a.grants.includes(g)));
					if (!anyone) {
						const target = live[0];
						const miss = needed.find((g) => !target.grants.includes(g))!;
						out.push({
							key: `${p.name}:${t.id}:${target.id}:${miss}`,
							project: p.name,
							taskId: t.id,
							taskTitle: t.title,
							agentId: target.id,
							grant: miss
						});
					}
				}
			}
		}
		return out;
	});

	let humanTasks = $derived<TaskSummary[]>(
		projects
			.flatMap((p) => p.tasks.filter((t) => (t.human && t.status === 'open') || t.status === 'blocked'))
			.sort((a, b) => (b.priority ?? 50) - (a.priority ?? 50))
	);

	let attentionCount = $derived(openQuestions.length + missingGrants.length + humanTasks.length);

	async function approveGrant(item: MissingGrantItem) {
		if (!isHuman || busyKey[item.key]) return;
		busyKey = { ...busyKey, [item.key]: true };
		try {
			await api.grantAdd(item.agentId, item.project, item.grant);
			store.toast(`Ga ${item.grant} til ${item.agentId} (${item.project})`, 'ok');
			await store.loadAll(true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Kunne ikke gi tilgang', 'err');
		} finally {
			busyKey = { ...busyKey, [item.key]: false };
		}
	}

	async function togglePause(p: ProjectStatus) {
		const k = `pause:${p.name}`;
		if (!isHuman || busyKey[k]) return;
		busyKey = { ...busyKey, [k]: true };
		try {
			if (p.paused) {
				await api.resumeProject(p.name);
				store.toast(`Gjenopptok ${p.name}`, 'ok');
			} else {
				await api.pauseProject(p.name);
				store.toast(`Pauset ${p.name}`, 'info');
			}
			await store.loadAll(true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Feilet', 'err');
		} finally {
			busyKey = { ...busyKey, [k]: false };
		}
	}

	async function checkoffHuman(t: TaskSummary) {
		const k = `done:${t.id}`;
		if (!isHuman || busyKey[k]) return;
		busyKey = { ...busyKey, [k]: true };
		try {
			await api.doneTask(t.id);
			store.toast(`${t.id} markert gjort`, 'ok');
			await store.loadAll(true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Kunne ikke fullføre', 'err');
		} finally {
			busyKey = { ...busyKey, [k]: false };
		}
	}
</script>

<div class="overview">
	<div class="page-head">
		<div>
			<h1>Kontrollsenter</h1>
			<p class="muted sub">
				{projects.length} {projects.length === 1 ? 'prosjekt' : 'prosjekter'} ·
				{projects.reduce((s, p) => s + p.agents.filter((a) => a.status === 'alive').length, 0)} aktive agenter ·
				{attentionCount} trenger deg nå
			</p>
		</div>
	</div>

	{#if attentionCount > 0}
		<section class="attention card">
			<div class="sec-head">
				<h2>Trenger deg nå</h2>
				<span class="badge badge-warn">{attentionCount}</span>
			</div>

			{#if missingGrants.length}
				<div class="att-group">
					<h3 class="sub-lbl">Manglende tilganger</h3>
					<div class="att-list">
						{#each missingGrants as g (g.key)}
							<div class="att-row">
								<div class="att-info">
									<span class="badge badge-warn mono">{g.grant}</span>
									<button type="button" class="link-btn mono" onclick={() => store.openTask(g.taskId)}>
										{g.taskId}
									</button>
									<span class="att-title">{g.taskTitle}</span>
									<span class="muted mono" style="font-size:12px">
										{g.agentId} · {g.project}
									</span>
								</div>
								{#if isHuman}
									<button
										type="button"
										class="btn btn-primary btn-sm"
										disabled={busyKey[g.key]}
										onclick={() => approveGrant(g)}
									>
										Gi {g.grant}
									</button>
								{/if}
							</div>
						{/each}
					</div>
				</div>
			{/if}

			{#if openQuestions.length}
				<div class="att-group">
					<h3 class="sub-lbl">Åpne spørsmål ({openQuestions.length})</h3>
					<div class="q-grid">
						{#each openQuestions as qItem (qItem.id)}
							<QuestionCard
								question={qItem}
								human={isHuman}
								onAnswered={() => store.loadAll(true)}
							/>
						{/each}
					</div>
				</div>
			{/if}

			{#if humanTasks.length}
				<div class="att-group">
					<h3 class="sub-lbl">Dine oppgaver & blokkerte ({humanTasks.length})</h3>
					<div class="att-list">
						{#each humanTasks as t (t.id)}
							<div class="att-row">
								<div class="att-info">
									<span class={`badge ${t.status === 'blocked' ? 'badge-danger' : 'badge-warn'}`}>
										{t.status === 'blocked' ? 'blokkert' : 'til deg'}
									</span>
									<button type="button" class="link-btn mono" onclick={() => store.openTask(t.id)}>
										{t.id}
									</button>
									<span class="att-title">{t.title}</span>
									<a class="muted" style="font-size:12px" href={`${base}/p/${encodeURIComponent(t.project)}`}>
										{t.project}
									</a>
								</div>
								<div class="att-acts">
									{#if isHuman && t.human && t.status === 'open' && !t.pr && !t.merge_sha}
										<button
											type="button"
											class="btn btn-ok btn-sm"
											disabled={busyKey[`done:${t.id}`]}
											onclick={() => checkoffHuman(t)}
										>
											✓ Gjort
										</button>
									{/if}
									<button type="button" class="btn btn-sm" onclick={() => store.openTask(t.id)}>
										Åpne
									</button>
								</div>
							</div>
						{/each}
					</div>
				</div>
			{/if}
		</section>
	{:else if store.status}
		<div class="card calm-banner">
			<span class="badge badge-ok">✓ Alt klart</span>
			<span>Ingen blokkerte agenter eller ubesvarte spørsmål akkurat nå.</span>
		</div>
	{/if}

	<section class="projects-sec">
		<div class="sec-head">
			<h2>Prosjekter</h2>
		</div>
		{#if !store.status && store.loading}
			<p class="muted">Laster prosjekter…</p>
		{:else if !filteredProjects.length}
			<div class="card" style="padding:24px;text-align:center">
				<p class="muted">Ingen prosjekter funnet.</p>
			</div>
		{:else}
			<div class="pgrid">
				{#each filteredProjects as p (p.name)}
					{@const liveAgents = p.agents.filter((a) => a.status === 'alive').length}
					{@const blockedTasks = p.tasks.filter((t) => t.status === 'blocked' || t.status === 'orphaned').length}
					{@const ceilings = p.budget?.ceilings ?? {}}
					{@const wins = p.budget?.windows ?? {}}
					<article class="card pcard" class:paused={Boolean(p.paused)}>
						<div class="pcard-top">
							<div class="pcard-title">
								<a class="pname" href={`${base}/p/${encodeURIComponent(p.name)}`}>{p.name}</a>
								<span class="badge badge-accent">{p.phase}</span>
								{#if p.paused}
									<span class="badge badge-warn">pauset</span>
								{/if}
							</div>
							{#if isHuman}
								<button
									type="button"
									class="btn btn-xs"
									class:btn-warn={!p.paused}
									class:btn-ok={Boolean(p.paused)}
									disabled={busyKey[`pause:${p.name}`]}
									onclick={() => togglePause(p)}
								>
									{p.paused ? '▶ Gjenoppta' : '⏸ Pause'}
								</button>
							{/if}
						</div>

						{#if p.goal}
							<p class="pgoal muted">{p.goal}</p>
						{/if}

						<div class="pstats">
							<div class="stat">
								<span class="stat-n">{liveAgents}</span>
								<span class="stat-l muted">agenter</span>
							</div>
							<div class="stat">
								<span class="stat-n">{p.tasks.length}</span>
								<span class="stat-l muted">aktive</span>
							</div>
							<div class="stat">
								<span class="stat-n" class:warn-txt={p.questions.length > 0}>{p.questions.length}</span>
								<span class="stat-l muted">spørsmål</span>
							</div>
							<div class="stat">
								<span class="stat-n" class:danger-txt={blockedTasks > 0}>{blockedTasks}</span>
								<span class="stat-l muted">stoppet</span>
							</div>
						</div>

						{#if Object.keys(ceilings).length || Object.keys(wins).length}
							<div class="gauges">
								{#each ['5h', '7d'] as w (w)}
									{#if ceilings[w] !== undefined || wins[w] !== undefined}
										<QuotaBar label={w} used={wins[w] ?? 0} ceiling={ceilings[w] ?? null} />
									{/if}
								{/each}
							</div>
						{/if}

						<div class="pcard-foot">
							<a class="btn btn-primary btn-sm" style="width:100%" href={`${base}/p/${encodeURIComponent(p.name)}`}>
								Åpne prosjekt →
							</a>
						</div>
					</article>
				{/each}
			</div>
		{/if}
	</section>
</div>

<style>
	.overview {
		display: flex;
		flex-direction: column;
		gap: 20px;
	}
	.page-head h1 {
		margin: 0;
		font-size: 22px;
		letter-spacing: -0.02em;
	}
	.sub {
		margin: 4px 0 0;
		font-size: 13px;
	}
	.attention {
		padding: 16px;
		border-left: 4px solid var(--warn);
		display: flex;
		flex-direction: column;
		gap: 14px;
	}
	.sec-head {
		display: flex;
		align-items: center;
		gap: 8px;
	}
	.sec-head h2 {
		margin: 0;
		font-size: 16px;
	}
	.sub-lbl {
		margin: 0 0 8px;
		font-size: 12px;
		text-transform: uppercase;
		letter-spacing: 0.04em;
		color: var(--muted);
	}
	.att-list {
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.att-row {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 10px;
		flex-wrap: wrap;
		padding: 9px 12px;
		border-radius: var(--radius-sm);
		background: var(--surface-2);
		border: 1px solid var(--border);
	}
	.att-info {
		display: flex;
		align-items: center;
		gap: 8px;
		flex-wrap: wrap;
		min-width: 0;
	}
	.att-title {
		font-weight: 500;
	}
	.att-acts {
		display: flex;
		gap: 6px;
	}
	.link-btn {
		border: none;
		background: transparent;
		color: var(--accent-text);
		font-weight: 600;
		cursor: pointer;
		padding: 0;
	}
	.link-btn:hover {
		text-decoration: underline;
	}
	.q-grid {
		display: grid;
		grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr));
		gap: 10px;
	}
	.calm-banner {
		padding: 13px 16px;
		display: flex;
		align-items: center;
		gap: 10px;
		flex-wrap: wrap;
	}
	.projects-sec {
		display: flex;
		flex-direction: column;
		gap: 12px;
	}
	.pgrid {
		display: grid;
		grid-template-columns: repeat(auto-fill, minmax(min(100%, 310px), 1fr));
		gap: 14px;
	}
	.pcard {
		padding: 15px;
		display: flex;
		flex-direction: column;
		gap: 12px;
	}
	.pcard.paused {
		opacity: 0.85;
		border-style: dashed;
	}
	.pcard-top {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
	}
	.pcard-title {
		display: flex;
		align-items: center;
		gap: 7px;
		flex-wrap: wrap;
		min-width: 0;
	}
	.pname {
		font-size: 16px;
		font-weight: 700;
		color: var(--text);
	}
	.pgoal {
		margin: 0;
		font-size: 12.5px;
		line-height: 1.45;
		display: -webkit-box;
		-webkit-line-clamp: 2;
		line-clamp: 2;
		-webkit-box-orient: vertical;
		overflow: hidden;
	}
	.pstats {
		display: grid;
		grid-template-columns: repeat(4, 1fr);
		gap: 6px;
		padding: 8px;
		background: var(--surface-2);
		border-radius: var(--radius-sm);
		text-align: center;
	}
	.stat {
		display: flex;
		flex-direction: column;
	}
	.stat-n {
		font-size: 16px;
		font-weight: 700;
		font-family: var(--mono);
	}
	.stat-l {
		font-size: 11px;
	}
	.warn-txt {
		color: var(--warn);
	}
	.danger-txt {
		color: var(--danger);
	}
	.gauges {
		display: flex;
		gap: 12px;
		flex-wrap: wrap;
	}
	.pcard-foot {
		margin-top: auto;
	}
</style>
