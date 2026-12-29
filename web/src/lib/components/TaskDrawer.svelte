<script lang="ts">
	import { untrack } from 'svelte';
	import { base } from '$app/paths';
	import { api } from '$lib/api';
	import { fmtTokens, parseList, relTime, safeHref } from '$lib/md';
	import { store } from '$lib/store.svelte';
	import type { TaskDetail } from '$lib/types';
	import Markdown from './Markdown.svelte';
	import QuestionCard from './QuestionCard.svelte';

	interface Props {
		taskId: string;
		asPage?: boolean;
		onClose?: () => void;
		onMutated?: () => void;
	}

	let { taskId, asPage = false, onClose, onMutated }: Props = $props();

	let task = $state<TaskDetail | null>(null);
	let loading = $state(true);
	let err = $state<string | null>(null);
	let commentText = $state('');
	let busy = $state(false);
	let editingMeta = $state(false);
	let copiedCmd = $state<string | null>(null);

	// Editable metadata state
	let editPriority = $state<number | null>(50);
	let editRisk = $state('normal');
	let editKind = $state('feature');
	let editMilestone = $state('');
	let editHuman = $state(false);

	let isHuman = $derived(Boolean(store.me?.human));
	let loadSeq = 0;

	async function load(id: string) {
		const seq = ++loadSeq;
		loading = true;
		err = null;
		if (task && task.id !== id) {
			task = null;
		}
		try {
			const d = await api.task(id);
			if (seq !== loadSeq) return;
			task = d;
			editPriority = d.priority ?? 50;
			editRisk = d.risk || 'normal';
			editKind = d.kind || 'feature';
			editMilestone = d.milestone || '';
			editHuman = Boolean(d.human);
		} catch (e) {
			if (seq !== loadSeq) return;
			err = e instanceof Error ? e.message : 'Kunne ikke laste oppgave';
		} finally {
			if (seq === loadSeq) loading = false;
		}
	}

	$effect(() => {
		const id = taskId;
		untrack(() => {
			if (id) {
				load(id);
			} else {
				loadSeq++;
				task = null;
				err = null;
				loading = false;
			}
		});
	});

	function statusBadge(st?: string): string {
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

	async function bump(dir: 'up' | 'down') {
		if (!task || !isHuman || busy) return;
		busy = true;
		try {
			task = await api.bumpTask(task.id, dir);
			editPriority = task.priority ?? 50;
			onMutated?.();
			store.triggerRefresh();
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Feil ved prioritering', 'err');
		} finally {
			busy = false;
		}
	}

	async function saveMeta(e: Event) {
		e.preventDefault();
		if (!task || !isHuman || busy) return;
		busy = true;
		try {
			const hasPriority =
				editPriority !== null &&
				editPriority !== undefined &&
				String(editPriority).trim() !== '' &&
				Number.isFinite(Number(editPriority));
			task = await api.patchTask(task.id, {
				priority: hasPriority ? Number(editPriority) : (task.priority ?? 50),
				risk: editRisk,
				kind: editKind,
				milestone: editMilestone.trim(),
				human: editHuman
			});
			editPriority = task.priority ?? 50;
			editingMeta = false;
			store.toast(`Oppdaterte ${task.id}`, 'ok');
			onMutated?.();
			store.triggerRefresh();
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Kunne ikke lagre', 'err');
		} finally {
			busy = false;
		}
	}

	async function postComment(e: Event) {
		e.preventDefault();
		if (!task || !commentText.trim() || busy) return;
		busy = true;
		try {
			const res = await api.commentTask(task.id, commentText.trim());
			commentText = '';
			store.toast(
				res.status === 'open' ? 'Kommentar lagret og oppgaven ble åpnet igjen' : 'Kommentar lagret',
				'ok'
			);
			await load(task.id);
			onMutated?.();
			store.triggerRefresh();
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Kunne ikke lagre kommentar', 'err');
		} finally {
			busy = false;
		}
	}

	async function doAction(kind: 'done' | 'release' | 'archive') {
		if (!task || !isHuman || busy) return;
		busy = true;
		try {
			if (kind === 'done') {
				await api.doneTask(task.id);
				store.toast(`${task.id} markert som ferdig`, 'ok');
			} else if (kind === 'release') {
				await api.releaseTask(task.id);
				store.toast(`${task.id} sluppet tilbake i køen`, 'ok');
			} else {
				await api.archiveTask(task.id);
				store.toast(`${task.id} arkivert`, 'ok');
			}
			await load(task.id);
			onMutated?.();
			store.triggerRefresh();
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Handling feilet', 'err');
		} finally {
			busy = false;
		}
	}

	async function copyCmd(cmd: string) {
		try {
			await navigator.clipboard.writeText(cmd);
			copiedCmd = cmd;
			setTimeout(() => {
				if (copiedCmd === cmd) copiedCmd = null;
			}, 1400);
		} catch {
			store.toast('Kopiering feilet', 'err');
		}
	}
</script>

{#snippet inner()}
	<header class="dhead">
		<div class="dhead-left">
			<span class="mono tid">{taskId}</span>
			{#if task}
				<span class={`badge ${statusBadge(task.status)}`}>{task.status}</span>
				{#if task.human}
					<span class="badge badge-warn">menneske</span>
				{/if}
				{#if task.risk === 'high'}
					<span class="badge badge-danger">høy risiko</span>
				{/if}
			{/if}
		</div>
		<div class="dhead-right">
			{#if !asPage}
				<a class="btn btn-ghost btn-xs" href={`${base}/t/${encodeURIComponent(taskId)}`} onclick={() => onClose?.()}>
					Åpne side ↗
				</a>
				<button
					type="button"
					class="btn btn-ghost btn-sm"
					data-testid="close-drawer"
					aria-label="Lukk"
					onclick={() => onClose?.()}
				>
					✕
				</button>
			{/if}
		</div>
	</header>

	<div class="dbody">
		{#if loading && !task}
			<p class="muted">Laster {taskId}…</p>
		{:else if err}
			<div class="err-box">{err}</div>
		{:else if task}
			<h2 class="dtitle">{task.title}</h2>

			<div class="meta-strip">
				<a class="badge" href={`${base}/p/${encodeURIComponent(task.project)}`}>{task.project}</a>
				{#if task.milestone}
					<span class="badge">milepæl: {task.milestone}</span>
				{/if}
				{#if task.owner}
					<span class="badge mono">eier: {task.owner}</span>
				{/if}
				{#if task.branch}
					<span class="badge mono">{task.branch}</span>
				{/if}
				{#if task.pr}
					{@const prHref = safeHref(task.pr)}
					{#if prHref}
						<a class="badge badge-accent mono" href={prHref} target="_blank" rel="noopener noreferrer">
							PR ↗
						</a>
					{:else}
						<span class="badge mono">{task.pr}</span>
					{/if}
				{/if}
				<span class="badge mono">prio {task.priority ?? 50}</span>
				{#if task.cost?.tokens}
					<span class="badge mono">{fmtTokens(task.cost.tokens)} tok</span>
				{/if}
				{#if parseList(task.needs_grants).length}
					{#each parseList(task.needs_grants) as g (g)}
						<span class="badge badge-warn mono">krever: {g}</span>
					{/each}
				{/if}
			</div>

			{#if isHuman && task.status !== 'archived'}
				<div class="action-bar">
					<div class="prio-ctl">
						<button type="button" class="btn btn-xs" disabled={busy} onclick={() => bump('up')}>▲ +5</button>
						<button type="button" class="btn btn-xs" disabled={busy} onclick={() => bump('down')}>▼ -5</button>
					</div>
					<button type="button" class="btn btn-xs" onclick={() => (editingMeta = !editingMeta)}>
						{editingMeta ? 'Lukk redigering' : 'Rediger felt'}
					</button>
					{#if task.human && !task.pr && !task.merge_sha && task.status !== 'done'}
						<button type="button" class="btn btn-ok btn-xs" disabled={busy} onclick={() => doAction('done')}>
							✓ Marker gjort
						</button>
					{/if}
					{#if task.status !== 'done'}
						<button type="button" class="btn btn-xs" disabled={busy} onclick={() => doAction('release')}>
							Slipp i køen
						</button>
					{/if}
					<button type="button" class="btn btn-danger btn-xs" disabled={busy} onclick={() => doAction('archive')}>
						Arkiver
					</button>
				</div>

				{#if editingMeta}
					<form class="meta-form" onsubmit={saveMeta}>
						<label>
							<span>Prioritet</span>
							<input class="input" type="number" min="0" max="100" bind:value={editPriority} />
						</label>
						<label>
							<span>Risiko</span>
							<select class="select" bind:value={editRisk}>
								<option value="low">low</option>
								<option value="normal">normal</option>
								<option value="high">high</option>
							</select>
						</label>
						<label>
							<span>Type</span>
							<select class="select" bind:value={editKind}>
								<option value="feature">feature</option>
								<option value="bug">bug</option>
								<option value="incident">incident</option>
								<option value="chore">chore</option>
								<option value="support">support</option>
							</select>
						</label>
						<label>
							<span>Milepæl</span>
							<input class="input" type="text" bind:value={editMilestone} />
						</label>
						<label class="chk-inline">
							<input type="checkbox" bind:checked={editHuman} />
							<span>For menneske</span>
						</label>
						<button type="submit" class="btn btn-primary btn-sm" disabled={busy}>Lagre</button>
					</form>
				{/if}
			{/if}

			{#if task.questions && task.questions.length}
				<section class="dsec">
					<h4>Åpne spørsmål ({task.questions.length})</h4>
					<div class="stack">
						{#each task.questions as q (q.id)}
							<QuestionCard
								question={q}
								human={isHuman}
								compact
								onAnswered={() => {
									load(task!.id);
									onMutated?.();
									store.triggerRefresh();
								}}
							/>
						{/each}
					</div>
				</section>
			{/if}

			{#if task.commands && task.commands.length}
				<section class="dsec">
					<h4>Kommandoer</h4>
					<div class="stack">
						{#each task.commands as c (c.cmd)}
							<div class="cmd-item">
								<div class="cmd-top">
									<code class="mono">{c.cmd}</code>
									<button type="button" class="copy-btn" onclick={() => copyCmd(c.cmd)}>
										{copiedCmd === c.cmd ? 'Kopiert ✓' : 'Kopier'}
									</button>
								</div>
								{#if c.why || c.by}
									<span class="muted" style="font-size:11px">{c.why ?? ''} {c.by ? `· ${c.by}` : ''}</span>
								{/if}
							</div>
						{/each}
					</div>
				</section>
			{/if}

			{#if task.spec}
				<section class="dsec">
					<h4>Spesifikasjon</h4>
					<div class="spec-box">
						<Markdown text={task.spec} />
					</div>
				</section>
			{/if}

			{#if task.dispatches && task.dispatches.length}
				<section class="dsec">
					<h4>Kostnad & kjøringer ({fmtTokens(task.cost?.tokens)} tokens)</h4>
					<div class="tbl-wrap">
						<table class="mini-tbl">
							<thead>
								<tr>
									<th>Rolle</th>
									<th>Modell</th>
									<th>Tokens</th>
									<th>Resultat</th>
								</tr>
							</thead>
							<tbody>
								{#each task.dispatches as d, idx (idx)}
									<tr>
										<td>{d.role ?? '—'}</td>
										<td class="mono">{d.model ?? '—'}</td>
										<td class="mono">{fmtTokens(d.tokens)}</td>
										<td class="muted">{d.result ?? ''}</td>
									</tr>
								{/each}
							</tbody>
						</table>
					</div>
				</section>
			{/if}

			<section class="dsec">
				<h4>Kommentar {#if task.status === 'blocked' && isHuman}<span class="badge badge-ok">åpner blokkert oppgave</span>{/if}</h4>
				{#if isHuman}
					<form class="cmt-form" onsubmit={postComment}>
						<textarea
							class="textarea"
							rows="2"
							placeholder={task.status === 'blocked'
								? 'Skriv svar/kommentar for å åpne oppgaven igjen…'
								: 'Legg til en kommentar på oppgaven…'}
							bind:value={commentText}
							disabled={busy}
						></textarea>
						<div style="display:flex;justify-content:flex-end">
							<button type="submit" class="btn btn-primary btn-sm" disabled={busy || !commentText.trim()}>
								Send kommentar
							</button>
						</div>
					</form>
				{:else}
					<p class="muted" style="font-size:12.5px">Read-only visning — human-token kreves for kommentarer.</p>
				{/if}
			</section>

			{#if task.events && task.events.length}
				<section class="dsec">
					<h4>Tidslinje ({task.events.length})</h4>
					<ul class="timeline">
						{#each [...task.events].reverse() as ev, idx (idx)}
							<li class:is-comment={ev.type === 'task.comment'}>
								<div class="ev-top">
									<span class="mono ev-type">{ev.type}</span>
									<span class="mono muted">{ev.actor}</span>
									<span class="muted ev-ts">{relTime(ev.ts)}</span>
								</div>
								{#if ev.note}
									<div class="ev-note">
										<Markdown text={ev.note} />
									</div>
								{/if}
							</li>
						{/each}
					</ul>
				</section>
			{/if}
		{/if}
	</div>
{/snippet}

{#if asPage}
	<div class="card page-shell" data-testid="task-drawer">
		{@render inner()}
	</div>
{:else}
	<!-- svelte-ignore a11y_click_events_have_key_events -->
	<!-- svelte-ignore a11y_no_static_element_interactions -->
	<div class="overlay" onclick={(e) => e.target === e.currentTarget && onClose?.()}>
		<div class="drawer" role="dialog" aria-modal="true" aria-label={`Oppgave ${taskId}`} data-testid="task-drawer">
			{@render inner()}
		</div>
	</div>
{/if}

<style>
	.page-shell {
		max-width: 920px;
		margin: 0 auto;
		overflow: hidden;
	}
	.dhead {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		padding: 12px 16px;
		border-bottom: 1px solid var(--border);
		background: var(--surface);
		flex-shrink: 0;
	}
	.dhead-left,
	.dhead-right {
		display: flex;
		align-items: center;
		gap: 7px;
		flex-wrap: wrap;
	}
	.tid {
		font-weight: 700;
		font-size: 14px;
	}
	.dbody {
		padding: 16px;
		overflow-y: auto;
		flex: 1;
		display: flex;
		flex-direction: column;
		gap: 16px;
	}
	.dtitle {
		margin: 0;
		font-size: 17px;
		line-height: 1.35;
	}
	.meta-strip {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
	}
	.action-bar {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 7px;
		padding: 9px 10px;
		background: var(--surface-2);
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
	}
	.prio-ctl {
		display: inline-flex;
		gap: 4px;
	}
	.meta-form {
		display: grid;
		grid-template-columns: repeat(auto-fit, minmax(120px, 1fr));
		gap: 10px;
		padding: 12px;
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
		background: var(--surface-2);
		align-items: end;
	}
	.meta-form label {
		display: flex;
		flex-direction: column;
		gap: 4px;
		font-size: 12px;
	}
	.meta-form .chk-inline {
		flex-direction: row;
		align-items: center;
		gap: 6px;
	}
	.dsec {
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.dsec h4 {
		margin: 0;
		font-size: 12.5px;
		text-transform: uppercase;
		letter-spacing: 0.04em;
		color: var(--muted);
		display: flex;
		align-items: center;
		gap: 8px;
	}
	.stack {
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.spec-box {
		padding: 12px 14px;
		background: var(--surface-2);
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
	}
	.cmd-item {
		padding: 8px 10px;
		background: var(--surface-2);
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
		display: flex;
		flex-direction: column;
		gap: 4px;
	}
	.cmd-top {
		display: flex;
		justify-content: space-between;
		align-items: center;
		gap: 8px;
		overflow-x: auto;
	}
	.cmt-form {
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.tbl-wrap {
		overflow-x: auto;
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
	}
	.mini-tbl {
		width: 100%;
		border-collapse: collapse;
		font-size: 12.5px;
	}
	.mini-tbl th,
	.mini-tbl td {
		padding: 6px 9px;
		text-align: left;
		border-bottom: 1px solid var(--border);
	}
	.mini-tbl tr:last-child td {
		border-bottom: none;
	}
	.timeline {
		list-style: none;
		padding: 0;
		margin: 0;
		display: flex;
		flex-direction: column;
		gap: 8px;
	}
	.timeline li {
		padding: 8px 10px;
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
		background: var(--surface);
	}
	.timeline li.is-comment {
		border-left: 3px solid var(--accent);
		background: var(--surface-2);
	}
	.ev-top {
		display: flex;
		align-items: center;
		gap: 8px;
		flex-wrap: wrap;
		font-size: 11.5px;
	}
	.ev-type {
		font-weight: 600;
	}
	.ev-ts {
		margin-left: auto;
	}
	.ev-note {
		margin-top: 5px;
		font-size: 13px;
	}
	.err-box {
		padding: 12px;
		border-radius: var(--radius-sm);
		background: var(--danger-soft);
		color: var(--danger);
	}
</style>
