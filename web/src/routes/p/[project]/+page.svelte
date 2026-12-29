<script lang="ts">
	import { untrack } from 'svelte';
	import { page } from '$app/stores';
	import { api } from '$lib/api';
	import { fmtTokens, parseList, relTime, safeHref } from '$lib/md';
	import { store } from '$lib/store.svelte';
	import type { AgentRow, Blocker, FocusData, QuestionRow, TaskSummary } from '$lib/types';
	import GrantPills from '$lib/components/GrantPills.svelte';
	import QuestionCard from '$lib/components/QuestionCard.svelte';
	import QuotaBar from '$lib/components/QuotaBar.svelte';
	import NewTaskModal from '$lib/components/NewTaskModal.svelte';

	const PHASES = ['idea', 'build', 'launch', 'live'] as const;

	const KANBAN_DONE_CAP = 25;

	let project = $derived($page.params.project ?? '');
	let isHuman = $derived(Boolean(store.me?.human));

	let focus = $state<FocusData | null>(null);
	let doneTasks = $state<TaskSummary[]>([]);
	let doneLoading = $state(false);
	let doneLoadedFor = $state<string | null>(null);
	let doneLimit = $state(50);
	let loading = $state(true);
	let err = $state<string | null>(null);

	// View & filter state
	let milestone = $state<string | null>(null);
	let viewMode = $state<'focus' | 'kanban' | 'table'>('focus');
	let statusTab = $state<'active' | 'open' | 'in_flight' | 'in_review' | 'blocked' | 'human' | 'done'>('active');
	let localSearch = $state('');
	let showDeadAgents = $state(false);
	let showNewTask = $state(false);
	let busy = $state<Record<string, boolean>>({});

	let reqId = 0;
	let doneReqId = 0;
	let doneLoadedTick = -1;
	let doneReqTick = -1;

	async function loadProject(proj: string, ms: string | null, silent = false) {
		const seq = ++reqId;
		if (!silent) loading = true;
		try {
			const f = await api.focus(proj, ms);
			if (seq !== reqId) return;
			focus = f;
			err = null;
		} catch (e) {
			if (seq !== reqId) return;
			err = e instanceof Error ? e.message : 'Kunne ikke laste prosjekt';
		} finally {
			if (seq === reqId) loading = false;
		}
	}

	async function loadDoneTasks(proj: string, silent = false, tick = store.refreshTick) {
		const seq = ++doneReqId;
		doneReqTick = tick;
		if (!silent) doneLoading = true;
		try {
			const tl = await api.tasks({ project: proj, status: 'done' });
			if (seq !== doneReqId) return;
			doneTasks = [...tl.tasks].sort((a, b) =>
				(b.updated || b.created || '').localeCompare(a.updated || a.created || '')
			);
			doneLoadedFor = proj;
			doneLoadedTick = tick;
		} catch (e) {
			if (seq !== doneReqId) return;
			if (!silent) {
				store.toast(e instanceof Error ? e.message : 'Kunne ikke laste ferdige oppgaver', 'err');
			}
		} finally {
			if (seq === doneReqId) {
				doneLoading = false;
				doneReqTick = -1;
			}
		}
	}

	let lastProject = '';

	// Reload on route project, milestone, or global poll tick
	$effect(() => {
		const proj = project;
		const m = milestone;
		const _tick = store.refreshTick;
		if (proj) {
			untrack(() => {
				if (proj !== lastProject) {
					lastProject = proj;
					reqId++;
					doneReqId++;
					focus = null;
					doneTasks = [];
					doneLoading = false;
					doneLoadedFor = null;
					doneLoadedTick = -1;
					doneReqTick = -1;
					doneLimit = 50;
					err = null;
					loading = true;
					if (m !== null) {
						milestone = null;
						return;
					}
					loadProject(proj, null, false);
					return;
				}
				loadProject(proj, m, Boolean(focus && focus.project.name === proj));
			});
		}
	});

	// Fetch historical done tasks on demand when viewing Done tab or Kanban,
	// and silently refresh them whenever store.refreshTick advances.
	$effect(() => {
		const proj = project;
		const needDone = viewMode === 'kanban' || statusTab === 'done';
		const tick = store.refreshTick;
		if (proj && needDone) {
			untrack(() => {
				const alreadyLoaded = doneLoadedFor === proj;
				if (alreadyLoaded && tick === doneLoadedTick) return;
				if (doneReqTick === tick) return;
				loadDoneTasks(proj, alreadyLoaded, tick);
			});
		}
	});

	// Reset pagination when filters change
	$effect(() => {
		void milestone;
		void combinedSearch;
		void statusTab;
		untrack(() => {
			doneLimit = 50;
		});
	});

	let activeFocus = $derived(focus && focus.project.name === project ? focus : null);
	let p = $derived(activeFocus?.project ?? null);
	let knownGrants = $derived(activeFocus?.known_grants ?? ['merge', 'deploy-dev', 'deploy-prod']);
	let activeTasks = $derived(p?.tasks ?? []);

	let liveAgents = $derived(
		(p?.agents ?? []).filter((a) => a.status !== 'dead' && a.status !== 'finished')
	);
	let deadAgents = $derived(
		(p?.agents ?? []).filter((a) => a.status === 'dead' || a.status === 'finished')
	);
	let displayedAgents = $derived(showDeadAgents ? (p?.agents ?? []) : liveAgents);

	let combinedSearch = $derived((localSearch || store.searchQuery).trim().toLowerCase());

	function matchesMsAndSearch(t: TaskSummary): boolean {
		if (milestone === '-') {
			if (t.milestone) return false;
		} else if (milestone) {
			if (t.milestone !== milestone) return false;
		}
		if (combinedSearch) {
			return (
				t.id.toLowerCase().includes(combinedSearch) ||
				t.title.toLowerCase().includes(combinedSearch) ||
				(t.owner ?? '').toLowerCase().includes(combinedSearch) ||
				(t.milestone ?? '').toLowerCase().includes(combinedSearch)
			);
		}
		return true;
	}

	let filteredTasks = $derived.by(() => {
		if (statusTab === 'done') {
			return doneTasks.filter(matchesMsAndSearch);
		}
		let list = activeTasks.filter(matchesMsAndSearch);
		if (statusTab === 'active') {
			list = list.filter((t) => t.status !== 'done' && t.status !== 'archived');
		} else if (statusTab === 'open') {
			list = list.filter((t) => t.status === 'open');
		} else if (statusTab === 'in_flight') {
			list = list.filter((t) => t.status === 'claimed' || t.status === 'merging');
		} else if (statusTab === 'in_review') {
			list = list.filter((t) => t.status === 'in_review');
		} else if (statusTab === 'blocked') {
			list = list.filter((t) => t.status === 'blocked' || t.status === 'orphaned');
		} else if (statusTab === 'human') {
			list = list.filter((t) => Boolean(t.human) && t.status !== 'done' && t.status !== 'archived');
		}
		return [...list].sort((a, b) => (b.priority ?? 50) - (a.priority ?? 50));
	});

	let visibleTasks = $derived(
		statusTab === 'done' ? filteredTasks.slice(0, doneLimit) : filteredTasks
	);

	let kanbanCols = $derived.by(() => {
		const act = activeTasks
			.filter(matchesMsAndSearch)
			.sort((a, b) => (b.priority ?? 50) - (a.priority ?? 50));
		const doneFiltered = doneTasks.filter(matchesMsAndSearch);
		const openItems = act.filter((t) => t.status === 'open');
		const flightItems = act.filter((t) => t.status === 'claimed' || t.status === 'merging');
		const reviewItems = act.filter((t) => t.status === 'in_review');
		const blockedItems = act.filter((t) => t.status === 'blocked' || t.status === 'orphaned');
		return [
			{ key: 'open', label: 'Åpne', items: openItems, total: openItems.length },
			{ key: 'flight', label: 'Pågår', items: flightItems, total: flightItems.length },
			{ key: 'review', label: 'Review', items: reviewItems, total: reviewItems.length },
			{ key: 'blocked', label: 'Stoppet', items: blockedItems, total: blockedItems.length },
			{
				key: 'done',
				label: 'Ferdige',
				items: doneFiltered.slice(0, KANBAN_DONE_CAP),
				total: doneFiltered.length
			}
		];
	});

	function blockerToQuestion(b: Blocker): QuestionRow {
		return {
			id: b.id,
			project: project,
			task: b.task ?? b.task_row?.id ?? null,
			asked_by: b.asked_by ?? null,
			kind: b.qkind ?? 'question',
			text: b.text ?? b.title,
			options: b.options ?? null,
			default_answer: b.default_answer ?? null,
			deadline: b.deadline ?? null,
			status: b.status ?? 'open',
			cmds: b.cmds ?? null,
			created: b.created ?? ''
		};
	}

	function statusBadge(st: string): string {
		switch (st) {
			case 'done':
				return 'badge-ok';
			case 'blocked':
			case 'orphaned':
				return 'badge-danger';
			case 'claimed':
			case 'merging':
				return 'badge-accent';
			case 'in_review':
				return 'badge-purple';
			default:
				return '';
		}
	}

	async function onPhaseChange(nextPhase: string) {
		if (!isHuman || !p || busy.phase) return;
		busy = { ...busy, phase: true };
		try {
			await api.setPhase(p.name, nextPhase);
			store.toast(`Fase endret til ${nextPhase}`, 'ok');
			await loadProject(p.name, milestone, true);
			store.loadAll(true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Kunne ikke endre fase', 'err');
		} finally {
			busy = { ...busy, phase: false };
		}
	}

	async function togglePause() {
		if (!isHuman || !p || busy.pause) return;
		busy = { ...busy, pause: true };
		try {
			if (p.paused) {
				await api.resumeProject(p.name);
				store.toast(`${p.name} gjenopptatt`, 'ok');
			} else {
				await api.pauseProject(p.name);
				store.toast(`${p.name} pauset`, 'info');
			}
			await loadProject(p.name, milestone, true);
			store.loadAll(true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Feil', 'err');
		} finally {
			busy = { ...busy, pause: false };
		}
	}

	async function approveBlockerGrant(b: Blocker) {
		if (!isHuman || !b.agent || !b.grant) return;
		const k = `bg:${b.id}:${b.agent}:${b.grant}`;
		if (busy[k]) return;
		busy = { ...busy, [k]: true };
		try {
			await api.grantAdd(b.agent, project, b.grant);
			store.toast(`Ga ${b.grant} til ${b.agent}`, 'ok');
			await loadProject(project, milestone, true);
			store.loadAll(true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Kunne ikke gi tilgang', 'err');
		} finally {
			busy = { ...busy, [k]: false };
		}
	}

	async function toggleCoordinator(a: AgentRow) {
		if (!isHuman) return;
		const k = `role:${a.id}`;
		if (busy[k]) return;
		const isCoord = (a.roles ?? []).includes('coordinator');
		busy = { ...busy, [k]: true };
		try {
			if (isCoord) {
				await api.unpinRole(project, 'coordinator');
				store.toast(`Fjernet koordinator-pin i ${project}`, 'info');
			} else {
				await api.pinRole(project, 'coordinator', a.id);
				store.toast(`Festet ${a.id} som koordinator`, 'ok');
			}
			await loadProject(project, milestone, true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Rolleendring feilet', 'err');
		} finally {
			busy = { ...busy, [k]: false };
		}
	}

	async function cleanupDead() {
		if (!isHuman || busy.cleanup) return;
		busy = { ...busy, cleanup: true };
		try {
			const res = await api.cleanupAgents(project, '0');
			store.toast(`Ryddet ${res.cleaned} døde agenter`, 'ok');
			await loadProject(project, milestone, true);
			store.loadAll(true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Opprydding feilet', 'err');
		} finally {
			busy = { ...busy, cleanup: false };
		}
	}

	async function quickBump(t: TaskSummary, dir: 'up' | 'down') {
		const k = `bump:${t.id}`;
		if (!isHuman || busy[k]) return;
		busy = { ...busy, [k]: true };
		try {
			const updated = await api.bumpTask(t.id, dir);
			if (focus && focus.project.name === project) {
				focus = {
					...focus,
					project: {
						...focus.project,
						tasks: focus.project.tasks.map((x) =>
							x.id === t.id ? { ...x, priority: updated.priority } : x
						)
					}
				};
			}
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Feil', 'err');
		} finally {
			busy = { ...busy, [k]: false };
		}
	}

	async function quickToggleHuman(t: TaskSummary) {
		const k = `hum:${t.id}`;
		if (!isHuman || busy[k]) return;
		busy = { ...busy, [k]: true };
		try {
			const nextVal = !t.human;
			await api.patchTask(t.id, { human: nextVal });
			store.toast(nextVal ? `${t.id} merket for menneske` : `${t.id} gitt tilbake til agenter`, 'ok');
			await loadProject(project, milestone, true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Feil', 'err');
		} finally {
			busy = { ...busy, [k]: false };
		}
	}

	async function quickDone(t: TaskSummary) {
		const k = `done:${t.id}`;
		if (!isHuman || busy[k]) return;
		busy = { ...busy, [k]: true };
		try {
			await api.doneTask(t.id);
			store.toast(`${t.id} fullført`, 'ok');
			await loadProject(project, milestone, true);
			if (doneLoadedFor === project) {
				await loadDoneTasks(project, true);
			}
			store.loadAll(true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Kunne ikke fullføre', 'err');
		} finally {
			busy = { ...busy, [k]: false };
		}
	}

	async function quickRelease(t: TaskSummary) {
		const k = `rel:${t.id}`;
		if (!isHuman || busy[k]) return;
		busy = { ...busy, [k]: true };
		try {
			await api.releaseTask(t.id);
			store.toast(`${t.id} sluppet tilbake i køen`, 'ok');
			await loadProject(project, milestone, true);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Feil', 'err');
		} finally {
			busy = { ...busy, [k]: false };
		}
	}

	async function quickArchive(t: TaskSummary) {
		const k = `arc:${t.id}`;
		if (!isHuman || busy[k]) return;
		busy = { ...busy, [k]: true };
		try {
			await api.archiveTask(t.id);
			store.toast(`${t.id} arkivert`, 'info');
			await loadProject(project, milestone, true);
			if (doneLoadedFor === project) {
				await loadDoneTasks(project, true);
			}
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Feil', 'err');
		} finally {
			busy = { ...busy, [k]: false };
		}
	}
</script>

{#if err}
	<div class="card err-banner" role="alert">
		<span>{err}</span>
		<button type="button" class="btn btn-xs" onclick={() => loadProject(project, milestone, false)}>
			Prøv igjen
		</button>
	</div>
{/if}

{#if loading && !activeFocus}
	<p class="muted">Laster {project}…</p>
{:else if activeFocus && p}
	<div class="proj-page">
		<!-- Project Header -->
		<header class="card phead" data-testid="project-header">
			<div class="phead-main">
				<div class="phead-left">
					<div class="title-line">
						<h1>{p.name}</h1>
						{#if isHuman}
							<select
								class="select phase-sel"
								aria-label="Prosjektfase"
								value={p.phase}
								disabled={busy.phase}
								onchange={(e) => onPhaseChange((e.currentTarget as HTMLSelectElement).value)}
							>
								{#each PHASES as ph (ph)}
									<option value={ph}>{ph}</option>
								{/each}
							</select>
						{:else}
							<span class="badge badge-accent">{p.phase}</span>
						{/if}
						{#if p.paused}
							<span class="badge badge-warn">⏸ Pauset</span>
						{/if}
						{#if activeFocus.blockers.length}
							<span class="badge badge-warn">{activeFocus.blockers.length} blokkert</span>
						{/if}
					</div>
					{#if p.goal}
						<p class="muted goal">{p.goal}</p>
					{/if}
				</div>

				<div class="phead-actions">
					{#if isHuman}
						<button
							type="button"
							class="btn btn-sm"
							class:btn-warn={!p.paused}
							class:btn-ok={Boolean(p.paused)}
							disabled={busy.pause}
							onclick={togglePause}
						>
							{p.paused ? '▶ Gjenoppta' : '⏸ Pause'}
						</button>
						<button type="button" class="btn btn-primary btn-sm" onclick={() => (showNewTask = true)}>
							+ Ny oppgave
						</button>
					{/if}
					<div class="seg" role="group" aria-label="Visningsmodus">
						<button type="button" class:active={viewMode === 'focus'} onclick={() => (viewMode = 'focus')}>
							Fokus
						</button>
						<button type="button" class:active={viewMode === 'kanban'} onclick={() => (viewMode = 'kanban')}>
							Kanban
						</button>
						<button type="button" class:active={viewMode === 'table'} onclick={() => (viewMode = 'table')}>
							Tabell
						</button>
					</div>
				</div>
			</div>

			<!-- Budget + Milestones bar -->
			<div class="phead-sub">
				{#if activeFocus.milestones.length}
					<div class="ms-pills">
						<button
							type="button"
							class="ms-pill"
							class:active={milestone === null}
							onclick={() => (milestone = null)}
						>
							Alle milepæler
						</button>
						{#each activeFocus.milestones as m (m.name)}
							{@const pct = Math.round(
								(100 * (m.points ? m.points_closed : m.closed)) / Math.max(1, m.points || m.tasks)
							)}
							<button
								type="button"
								class="ms-pill"
								class:active={milestone === m.name}
								onclick={() => (milestone = m.name)}
							>
								<span>{m.name}</span>
								<span class="mono muted">{m.closed}/{m.tasks} ({pct}%)</span>
								{#if (m.open_decisions ?? 0) > 0}
									<span class="badge badge-warn">{m.open_decisions}</span>
								{/if}
							</button>
						{/each}
						<button
							type="button"
							class="ms-pill"
							class:active={milestone === '-'}
							onclick={() => (milestone = '-')}
						>
							Uten milepæl
						</button>
					</div>
				{/if}

				{#if p.budget && (Object.keys(p.budget.ceilings ?? {}).length || Object.keys(p.budget.windows ?? {}).length)}
					<div class="phead-gauges">
						{#each ['5h', '7d'] as w (w)}
							{#if p.budget.ceilings?.[w] !== undefined || p.budget.windows?.[w] !== undefined}
								<QuotaBar
									label={w}
									used={p.budget.windows?.[w] ?? 0}
									ceiling={p.budget.ceilings?.[w] ?? null}
								/>
							{/if}
						{/each}
					</div>
				{/if}
			</div>
		</header>

		<!-- Blockers & Decisions -->
		{#if activeFocus.blockers.length || activeFocus.decisions.length}
			<section class="card sec blockers-sec">
				<div class="sec-head">
					<h2>Blokkerer & beslutninger</h2>
					<span class="badge badge-warn">{activeFocus.blockers.length + activeFocus.decisions.length}</span>
				</div>

				<div class="blocker-grid">
					{#each activeFocus.blockers as b (`${b.kind}-${b.id}-${b.agent ?? ''}-${b.grant ?? ''}`)}
						{#if b.kind === 'question'}
							<QuestionCard
								question={blockerToQuestion(b)}
								human={isHuman}
								compact
								onAnswered={() => {
									loadProject(project, milestone, true);
									store.loadAll(true);
								}}
							/>
						{:else if b.kind === 'grant'}
							<div class="bcard bcard-grant">
								<div class="bcard-top">
									<span class="badge badge-warn mono">tilgang: {b.grant}</span>
									<button type="button" class="link-btn mono" onclick={() => store.openTask(b.id)}>
										{b.id}
									</button>
									<span class="muted" style="font-size:12px">låser opp {b.unblocks}</span>
								</div>
								<div class="bcard-title">{b.title}</div>
								<div class="bcard-foot">
									<span class="mono muted" style="font-size:12px">{b.agent}</span>
									{#if isHuman}
										<button
											type="button"
											class="btn btn-primary btn-sm"
											disabled={busy[`bg:${b.id}:${b.agent}:${b.grant}`]}
											onclick={() => approveBlockerGrant(b)}
										>
											Gi {b.grant}
										</button>
									{/if}
								</div>
							</div>
						{:else if b.kind === 'human_task'}
							<div class="bcard bcard-human">
								<div class="bcard-top">
									<span class="badge badge-warn">låser opp {b.unblocks}</span>
									<button type="button" class="link-btn mono" onclick={() => store.openTask(b.id)}>
										{b.id}
									</button>
								</div>
								<div class="bcard-title">{b.title}</div>
								<div class="bcard-foot">
									<button type="button" class="btn btn-xs" onclick={() => store.openTask(b.id)}>Detaljer</button>
									{#if isHuman && b.task_row}
										<button
											type="button"
											class="btn btn-ok btn-sm"
											disabled={busy[`done:${b.id}`]}
											onclick={() => quickDone(b.task_row!)}
										>
											✓ Gjort
										</button>
									{/if}
								</div>
							</div>
						{:else}
							<div class="bcard bcard-blocked">
								<div class="bcard-top">
									<span class="badge badge-danger">krever menneske</span>
									<button type="button" class="link-btn mono" onclick={() => store.openTask(b.id)}>
										{b.id}
									</button>
								</div>
								<div class="bcard-title">{b.title}</div>
								{#if b.note}
									<p class="muted" style="margin:0;font-size:12.5px">{b.note}</p>
								{/if}
								<div class="bcard-foot">
									<button type="button" class="btn btn-primary btn-sm" onclick={() => store.openTask(b.id)}>
										Kommenter & åpne
									</button>
								</div>
							</div>
						{/if}
					{/each}

					{#each activeFocus.decisions as qItem (qItem.id)}
						<QuestionCard
							question={qItem}
							human={isHuman}
							compact
							onAnswered={() => {
								loadProject(project, milestone, true);
								store.loadAll(true);
							}}
						/>
					{/each}
				</div>
			</section>
		{/if}

		<!-- Agents & Grants Control Panel -->
		<section class="card sec">
			<div class="sec-head-between">
				<div class="sec-head">
					<h2>Agenter & tilganger</h2>
					<span class="badge badge-ok">{liveAgents.length} aktive</span>
					{#if deadAgents.length}
						<label class="dead-toggle">
							<input type="checkbox" bind:checked={showDeadAgents} />
							<span>Vis døde ({deadAgents.length})</span>
						</label>
					{/if}
				</div>
				{#if isHuman && deadAgents.length}
					<button
						type="button"
						class="btn btn-xs"
						disabled={busy.cleanup}
						onclick={cleanupDead}
					>
						Rydd døde agenter
					</button>
				{/if}
			</div>

			{#if !displayedAgents.length}
				<p class="muted" style="margin:0;font-size:13px">
					Ingen aktive agenter i {p.name}. Kjør <code class="mono">/next</code> i prosjektet for å starte en.
				</p>
			{:else}
				<div class="agent-grid">
					{#each displayedAgents as a (a.id)}
						{@const isCoord = (a.roles ?? []).includes('coordinator')}
						<article class="acard" class:dead={a.status === 'dead' || a.status === 'finished'}>
							<div class="acard-top">
								<div class="acard-id">
									<span class={`dot dot-${a.status}`} title={a.status}></span>
									<strong class="mono">{a.id}</strong>
									{#if isCoord}
										<span class="badge badge-purple">koordinator</span>
									{/if}
								</div>
								<span class="muted mono" style="font-size:11.5px" title={a.last_seen}>
									{relTime(a.last_seen)}
								</span>
							</div>

							<div class="acard-meta muted">
								<span class="mono">{a.model || a.harness}</span>
								<span>·</span>
								<span>{a.host}</span>
								{#if a.ctx_pct != null}
									<span>·</span>
									<span class="mono" class:warn-txt={a.ctx_pct >= 65} class:danger-txt={a.ctx_pct >= 80}>
										ctx {Math.round(a.ctx_pct)}%
									</span>
								{/if}
							</div>

							{#if a.current_task}
								<div class="acard-task">
									<span class="muted" style="font-size:12px">Jobber på:</span>
									<button
										type="button"
										class="link-btn mono"
										onclick={() => store.openTask(a.current_task!)}
									>
										{a.current_task}
									</button>
								</div>
							{:else}
								<div class="acard-task muted" style="font-size:12px">Ledig</div>
							{/if}

							{#if a.stop}
								<div class="acard-stop">{a.stop}</div>
							{:else if a.nudge}
								<div class="acard-warn">Stille i {a.silent_min} min</div>
							{/if}

							<div class="acard-controls">
								<GrantPills
									agentId={a.id}
									project={p.name}
									grants={a.grants}
									{knownGrants}
									human={isHuman}
									onUpdated={(next) => {
										if (focus) {
											focus = {
												...focus,
												project: {
													...focus.project,
													agents: focus.project.agents.map((x) =>
														x.id === a.id ? { ...x, grants: next } : x
													)
												}
											};
										}
										loadProject(project, milestone, true);
									}}
								/>

								{#if isHuman && (a.status === 'alive' || a.status === 'stalled' || isCoord)}
									<button
										type="button"
										class="btn btn-xs"
										disabled={busy[`role:${a.id}`]}
										onclick={() => toggleCoordinator(a)}
									>
										{isCoord ? 'Fjern koordinator' : 'Sett koordinator'}
									</button>
								{/if}
							</div>
						</article>
					{/each}
				</div>
			{/if}
		</section>

		<!-- Tasks Section -->
		<section class="card sec">
			<div class="tasks-toolbar">
				{#if viewMode !== 'kanban'}
					<div class="status-tabs" role="tablist">
						{#each [
							['active', 'Aktive'],
							['open', 'Åpne'],
							['in_flight', 'Pågår'],
							['in_review', 'Review'],
							['blocked', 'Blokkert'],
							['human', 'For meg'],
							['done', 'Ferdige']
						] as [k, lbl] (k)}
							<button
								type="button"
								role="tab"
								aria-selected={statusTab === k}
								class="tab-pill"
								class:active={statusTab === k}
								onclick={() => (statusTab = k as typeof statusTab)}
							>
								{lbl}
							</button>
						{/each}
					</div>
				{:else}
					<span class="muted" style="font-size:12.5px">
						Alle statuser · nyeste {KANBAN_DONE_CAP} ferdige
					</span>
				{/if}
				<input
					type="search"
					class="input task-search"
					placeholder="Filtrer oppgaver…"
					bind:value={localSearch}
				/>
			</div>

			{#if viewMode === 'kanban'}
				<div class="kanban">
					{#each kanbanCols as col (col.key)}
						<div class="kcol">
							<div class="kcol-head">
								<span>{col.label}</span>
								<span class="badge">{col.total}</span>
							</div>
							<div class="kcol-body">
								{#if col.key === 'done' && doneLoading && !col.items.length}
									<p class="muted" style="margin:4px 0;font-size:12px">Laster ferdige…</p>
								{:else if !col.items.length}
									<p class="muted" style="margin:4px 0;font-size:12px">Ingen</p>
								{:else}
									{#each col.items as t (t.id)}
										<article class="kcard">
											<div class="kcard-top">
												<button
													type="button"
													class="link-btn mono"
													data-testid={`open-task-${t.id}`}
													onclick={() => store.openTask(t.id)}
												>
													{t.id}
												</button>
												<span class="mono muted" style="font-size:11.5px">P{t.priority ?? 50}</span>
											</div>
											<button
												type="button"
												class="kcard-title"
												onclick={() => store.openTask(t.id)}
											>
												{t.title}
											</button>
											<div class="kcard-meta">
												{#if t.human}<span class="badge badge-warn">meg</span>{/if}
												{#if t.milestone}<span class="badge">{t.milestone}</span>{/if}
												{#if t.owner}<span class="muted mono" style="font-size:11px">{t.owner}</span>{/if}
											</div>
										</article>
									{/each}
									{#if col.total > col.items.length}
										<p class="muted" style="margin:2px 0 0;font-size:11.5px;text-align:center">
											Viser nyeste {col.items.length} av {col.total}
										</p>
									{/if}
								{/if}
							</div>
						</div>
					{/each}
				</div>
			{:else if statusTab === 'done' && doneLoading && !doneTasks.length}
				<p class="muted" style="margin:8px 0 0">Laster ferdige oppgaver…</p>
			{:else if !filteredTasks.length}
				<p class="muted" style="margin:8px 0 0">Ingen oppgaver matcher filteret.</p>
			{:else if viewMode === 'table'}
				<div class="tbl-wrap">
					<table class="ttbl">
						<thead>
							<tr>
								<th>ID</th>
								<th>Status</th>
								<th>Prio</th>
								<th>Tittel</th>
								<th>Eier</th>
								<th>Milepæl</th>
								<th>Handlinger</th>
							</tr>
						</thead>
						<tbody>
							{#each visibleTasks as t (t.id)}
								<tr>
									<td class="mono">
										<button
											type="button"
											class="link-btn mono"
											data-testid={`open-task-${t.id}`}
											onclick={() => store.openTask(t.id)}
										>
											{t.id}
										</button>
									</td>
									<td><span class={`badge ${statusBadge(t.status)}`}>{t.status}</span></td>
									<td class="mono">
										<div class="inline-prio">
											<span>{t.priority ?? 50}</span>
											{#if isHuman && t.status !== 'done' && t.status !== 'archived'}
												<button type="button" class="btn btn-ghost btn-xs" disabled={!!busy[`bump:${t.id}`]} onclick={() => quickBump(t, 'up')}>▲</button>
												<button type="button" class="btn btn-ghost btn-xs" disabled={!!busy[`bump:${t.id}`]} onclick={() => quickBump(t, 'down')}>▼</button>
											{/if}
										</div>
									</td>
									<td>
										<button type="button" class="title-btn" onclick={() => store.openTask(t.id)}>
											{t.title}
										</button>
										{#if t.human}<span class="badge badge-warn">meg</span>{/if}
										{#if parseList(t.needs_grants).length}
											{#each parseList(t.needs_grants) as g (g)}
												<span class="badge badge-warn mono">{g}</span>
											{/each}
										{/if}
									</td>
									<td class="mono muted" style="font-size:12px">{t.owner ?? '—'}</td>
									<td class="muted">{t.milestone ?? '—'}</td>
									<td>
										{#if isHuman}
											<div class="row-acts">
												{#if t.status !== 'done' && t.status !== 'archived'}
													<button type="button" class="btn btn-xs" disabled={!!busy[`hum:${t.id}`]} onclick={() => quickToggleHuman(t)} title="Bytt menneske/agent">
														{t.human ? '→ agent' : '→ meg'}
													</button>
													{#if t.human && !t.pr && !t.merge_sha}
														<button type="button" class="btn btn-ok btn-xs" disabled={!!busy[`done:${t.id}`]} onclick={() => quickDone(t)}>✓</button>
													{/if}
													{#if t.owner}
														<button type="button" class="btn btn-xs" disabled={!!busy[`rel:${t.id}`]} onclick={() => quickRelease(t)}>Slipp</button>
													{/if}
												{/if}
												{#if t.status !== 'archived'}
													<button type="button" class="btn btn-ghost btn-xs" disabled={!!busy[`arc:${t.id}`]} onclick={() => quickArchive(t)} title="Arkiver">🗑</button>
												{/if}
											</div>
										{/if}
									</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
				{#if statusTab === 'done' && filteredTasks.length > visibleTasks.length}
					<div class="load-more">
						<button type="button" class="btn btn-sm" onclick={() => (doneLimit += 50)}>
							Vis flere ({visibleTasks.length} av {filteredTasks.length})
						</button>
					</div>
				{/if}
			{:else}
				<!-- Focus list view -->
				<div class="task-list">
					{#each visibleTasks as t (t.id)}
						<article class="trow">
							<div class="trow-left">
								<div class="trow-top">
									<button
										type="button"
										class="link-btn mono"
										data-testid={`open-task-${t.id}`}
										onclick={() => store.openTask(t.id)}
									>
										{t.id}
									</button>
									<span class={`badge ${statusBadge(t.status)}`}>{t.status}</span>
									<span class="mono muted" style="font-size:12px">P{t.priority ?? 50}</span>
									{#if t.human}
										<span class="badge badge-warn">for meg</span>
									{/if}
									{#if t.risk === 'high'}
										<span class="badge badge-danger">høy risiko</span>
									{/if}
									{#if t.milestone}
										<span class="badge">{t.milestone}</span>
									{/if}
									{#each parseList(t.needs_grants) as g (g)}
										<span class="badge badge-warn mono">krever: {g}</span>
									{/each}
								</div>
								<button type="button" class="title-btn" onclick={() => store.openTask(t.id)}>
									{t.title}
								</button>
								<div class="trow-sub muted">
									{#if t.owner}<span class="mono">{t.owner}</span>{/if}
									{#if t.pr}
										{@const prHref = safeHref(t.pr)}
										{#if prHref}
											<a href={prHref} target="_blank" rel="noopener noreferrer" class="mono">PR ↗</a>
										{:else}
											<span class="badge mono">{t.pr}</span>
										{/if}
									{/if}
									{#if t.cost?.tokens}
										<span class="mono">{fmtTokens(t.cost.tokens)} tok</span>
									{/if}
									<span>oppdatert {relTime(t.last_activity || t.updated)}</span>
								</div>
							</div>

							<div class="trow-acts">
								{#if isHuman && t.status !== 'done' && t.status !== 'archived'}
									<button type="button" class="btn btn-xs" title="Øk prioritet" disabled={!!busy[`bump:${t.id}`]} onclick={() => quickBump(t, 'up')}>
										▲
									</button>
									<button type="button" class="btn btn-xs" title="Senk prioritet" disabled={!!busy[`bump:${t.id}`]} onclick={() => quickBump(t, 'down')}>
										▼
									</button>
									<button type="button" class="btn btn-xs" disabled={!!busy[`hum:${t.id}`]} onclick={() => quickToggleHuman(t)}>
										{t.human ? '→ Agent' : '→ Meg'}
									</button>
									{#if t.human && !t.pr && !t.merge_sha}
										<button type="button" class="btn btn-ok btn-xs" disabled={!!busy[`done:${t.id}`]} onclick={() => quickDone(t)}>
											✓ Gjort
										</button>
									{/if}
									{#if t.owner}
										<button type="button" class="btn btn-xs" disabled={!!busy[`rel:${t.id}`]} onclick={() => quickRelease(t)}>
											Slipp
										</button>
									{/if}
								{/if}
								<button type="button" class="btn btn-xs" onclick={() => store.openTask(t.id)}>
									Detaljer
								</button>
							</div>
						</article>
					{/each}
				</div>
				{#if statusTab === 'done' && filteredTasks.length > visibleTasks.length}
					<div class="load-more">
						<button type="button" class="btn btn-sm" onclick={() => (doneLimit += 50)}>
							Vis flere ({visibleTasks.length} av {filteredTasks.length})
						</button>
					</div>
				{/if}
			{/if}
		</section>
	</div>

	{#if showNewTask}
		<NewTaskModal
			project={p.name}
			milestones={activeFocus.milestones.map((m) => m.name)}
			onClose={() => (showNewTask = false)}
			onCreated={() => {
				loadProject(project, milestone, true);
				store.loadAll(true);
			}}
		/>
	{/if}
{/if}

<style>
	.proj-page {
		display: flex;
		flex-direction: column;
		gap: 16px;
	}
	.phead {
		padding: 15px 16px;
		display: flex;
		flex-direction: column;
		gap: 12px;
	}
	.phead-main {
		display: flex;
		justify-content: space-between;
		align-items: flex-start;
		gap: 12px;
		flex-wrap: wrap;
	}
	.phead-left {
		min-width: 0;
		flex: 1;
	}
	.title-line {
		display: flex;
		align-items: center;
		gap: 8px;
		flex-wrap: wrap;
	}
	.title-line h1 {
		margin: 0;
		font-size: 21px;
		letter-spacing: -0.02em;
	}
	.phase-sel {
		width: auto;
		padding: 3px 8px;
		min-height: 28px;
		font-weight: 600;
	}
	.goal {
		margin: 5px 0 0;
		font-size: 13px;
	}
	.phead-actions {
		display: flex;
		align-items: center;
		gap: 8px;
		flex-wrap: wrap;
	}
	.phead-sub {
		display: flex;
		justify-content: space-between;
		align-items: center;
		gap: 12px;
		flex-wrap: wrap;
		border-top: 1px solid var(--border);
		padding-top: 10px;
	}
	.ms-pills {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
	}
	.ms-pill {
		display: inline-flex;
		align-items: center;
		gap: 6px;
		padding: 4px 10px;
		border-radius: 999px;
		border: 1px solid var(--border);
		background: var(--surface-2);
		font-size: 12px;
		font-weight: 500;
		cursor: pointer;
	}
	.ms-pill.active {
		border-color: var(--accent);
		background: var(--accent-soft);
		color: var(--accent-text);
		font-weight: 650;
	}
	.phead-gauges {
		display: flex;
		gap: 12px;
		min-width: 200px;
		max-width: 300px;
		flex: 1;
	}

	.sec {
		padding: 15px 16px;
		display: flex;
		flex-direction: column;
		gap: 12px;
	}
	.blockers-sec {
		border-left: 4px solid var(--warn);
	}
	.sec-head {
		display: flex;
		align-items: center;
		gap: 8px;
		flex-wrap: wrap;
	}
	.sec-head h2 {
		margin: 0;
		font-size: 15.5px;
	}
	.sec-head-between {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 10px;
		flex-wrap: wrap;
	}
	.dead-toggle {
		display: inline-flex;
		align-items: center;
		gap: 5px;
		font-size: 12px;
		color: var(--muted);
		cursor: pointer;
	}

	.blocker-grid {
		display: grid;
		grid-template-columns: repeat(auto-fit, minmax(min(100%, 330px), 1fr));
		gap: 10px;
	}
	.bcard {
		background: var(--surface-2);
		border: 1px solid var(--border);
		border-left: 3px solid var(--warn);
		border-radius: var(--radius-sm);
		padding: 11px 13px;
		display: flex;
		flex-direction: column;
		gap: 7px;
	}
	.bcard-blocked {
		border-left-color: var(--danger);
	}
	.bcard-top {
		display: flex;
		align-items: center;
		gap: 7px;
		flex-wrap: wrap;
	}
	.bcard-title {
		font-weight: 600;
		font-size: 13.5px;
	}
	.bcard-foot {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		margin-top: auto;
	}

	.agent-grid {
		display: grid;
		grid-template-columns: repeat(auto-fill, minmax(min(100%, 340px), 1fr));
		gap: 10px;
	}
	.acard {
		background: var(--surface-2);
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
		padding: 12px;
		display: flex;
		flex-direction: column;
		gap: 8px;
		min-width: 0;
	}
	.acard.dead {
		opacity: 0.65;
	}
	.acard-top {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
	}
	.acard-id {
		display: flex;
		align-items: center;
		gap: 7px;
		flex-wrap: wrap;
		min-width: 0;
		word-break: break-all;
	}
	.acard-meta {
		display: flex;
		align-items: center;
		gap: 6px;
		flex-wrap: wrap;
		font-size: 12px;
	}
	.acard-task {
		display: flex;
		align-items: center;
		gap: 6px;
		flex-wrap: wrap;
		font-size: 12.5px;
	}
	.acard-stop {
		padding: 5px 8px;
		border-radius: 4px;
		background: var(--danger-soft);
		color: var(--danger);
		font-size: 12px;
	}
	.acard-warn {
		padding: 4px 8px;
		border-radius: 4px;
		background: var(--warn-soft);
		color: var(--warn);
		font-size: 12px;
	}
	.acard-controls {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		flex-wrap: wrap;
		padding-top: 4px;
		border-top: 1px solid var(--border);
	}

	.tasks-toolbar {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 10px;
		flex-wrap: wrap;
	}
	.status-tabs {
		display: flex;
		flex-wrap: wrap;
		gap: 5px;
	}
	.tab-pill {
		padding: 5px 10px;
		border-radius: 999px;
		border: 1px solid var(--border);
		background: var(--surface-2);
		color: var(--muted);
		font-size: 12.5px;
		font-weight: 500;
		cursor: pointer;
	}
	.tab-pill.active {
		background: var(--accent);
		border-color: var(--accent);
		color: #fff;
	}
	.task-search {
		max-width: 240px;
		padding: 5px 9px;
		min-height: 30px;
	}

	.task-list {
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.trow {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 12px;
		flex-wrap: wrap;
		padding: 10px 12px;
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
		background: var(--surface-2);
	}
	.trow-left {
		display: flex;
		flex-direction: column;
		gap: 4px;
		min-width: 0;
		flex: 1;
	}
	.trow-top {
		display: flex;
		align-items: center;
		gap: 6px;
		flex-wrap: wrap;
	}
	.trow-sub {
		display: flex;
		align-items: center;
		gap: 10px;
		flex-wrap: wrap;
		font-size: 12px;
	}
	.trow-acts {
		display: flex;
		align-items: center;
		gap: 5px;
		flex-wrap: wrap;
	}

	.link-btn {
		border: none;
		background: transparent;
		color: var(--accent-text);
		font-weight: 700;
		cursor: pointer;
		padding: 0;
		font-size: 13px;
	}
	.link-btn:hover {
		text-decoration: underline;
	}
	.title-btn {
		border: none;
		background: transparent;
		color: var(--text);
		font-weight: 600;
		font-size: 14px;
		text-align: left;
		cursor: pointer;
		padding: 0;
		word-break: break-word;
	}
	.title-btn:hover {
		color: var(--accent-text);
	}

	.kanban {
		display: grid;
		grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr));
		gap: 10px;
		align-items: start;
	}
	.kcol {
		background: var(--surface-2);
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
		padding: 10px;
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.kcol-head {
		display: flex;
		align-items: center;
		justify-content: space-between;
		font-weight: 700;
		font-size: 12.5px;
	}
	.kcol-body {
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.kcard {
		background: var(--surface);
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
		padding: 9px;
		display: flex;
		flex-direction: column;
		gap: 5px;
	}
	.kcard-top {
		display: flex;
		justify-content: space-between;
		align-items: center;
	}
	.kcard-title {
		border: none;
		background: transparent;
		padding: 0;
		text-align: left;
		font-weight: 550;
		font-size: 13px;
		cursor: pointer;
		word-break: break-word;
	}
	.kcard-title:hover {
		color: var(--accent-text);
	}
	.kcard-meta {
		display: flex;
		flex-wrap: wrap;
		gap: 5px;
		align-items: center;
	}

	.tbl-wrap {
		overflow-x: auto;
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
	}
	.ttbl {
		width: 100%;
		border-collapse: collapse;
		font-size: 13px;
	}
	.ttbl th,
	.ttbl td {
		padding: 8px 10px;
		text-align: left;
		border-bottom: 1px solid var(--border);
		vertical-align: middle;
	}
	.ttbl th {
		background: var(--surface-2);
		font-size: 11.5px;
		text-transform: uppercase;
		color: var(--muted);
	}
	.ttbl tr:last-child td {
		border-bottom: none;
	}
	.inline-prio,
	.row-acts {
		display: inline-flex;
		align-items: center;
		gap: 4px;
	}
	.warn-txt {
		color: var(--warn);
	}
	.danger-txt {
		color: var(--danger);
	}
	.err-banner {
		padding: 12px 16px;
		margin-bottom: 12px;
		color: var(--danger);
		background: var(--danger-soft);
		border-color: var(--danger);
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 10px;
		flex-wrap: wrap;
	}
	.load-more {
		display: flex;
		justify-content: center;
		padding-top: 6px;
	}
</style>
