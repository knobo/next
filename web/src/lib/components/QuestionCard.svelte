<script lang="ts">
	import { base } from '$app/paths';
	import { api } from '$lib/api';
	import { parseList, relTime } from '$lib/md';
	import { store } from '$lib/store.svelte';
	import type { QuestionRow } from '$lib/types';
	import Markdown from './Markdown.svelte';

	interface Props {
		question: QuestionRow;
		human?: boolean;
		compact?: boolean;
		onAnswered?: (qid: string, answer: string) => void;
	}

	let { question, human = false, compact = false, onAnswered }: Props = $props();

	let customAnswer = $state('');
	let submitting = $state(false);
	let copiedCmd = $state<string | null>(null);

	let options = $derived(question.options_list ?? parseList(question.options));
	let cmds = $derived(question.cmds_list ?? parseList(question.cmds));
	let isOpen = $derived(question.status === 'open' || question.status === 'defaulted');

	async function acceptDefault() {
		if (!human || submitting) return;
		submitting = true;
		try {
			const res = await api.defaultQuestion(question.id);
			store.toast(`Svarte ${question.id}: «${res.answer}»`, 'ok');
			onAnswered?.(question.id, res.answer);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Kunne ikke lagre standardsvar', 'err');
		} finally {
			submitting = false;
		}
	}

	async function submitAnswer(ans: string) {
		const trimmed = ans.trim();
		if (!human || !trimmed || submitting) return;
		submitting = true;
		try {
			const res = await api.answerQuestion(question.id, trimmed);
			customAnswer = '';
			store.toast(`Svarte ${question.id}: «${res.answer}»`, 'ok');
			onAnswered?.(question.id, res.answer);
		} catch (e) {
			store.toast(e instanceof Error ? e.message : 'Kunne ikke lagre svar', 'err');
		} finally {
			submitting = false;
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

<article class="qcard" class:compact class:defaulted={question.status === 'defaulted'}>
	<header class="qhead">
		<div class="qmeta">
			<a class="mono qid" href={`${base}/q/${encodeURIComponent(question.id)}`}>{question.id}</a>
			<span class="badge" class:badge-warn={question.status === 'defaulted'}>
				{question.status === 'defaulted' ? 'board svarte' : question.kind || 'spørsmål'}
			</span>
			{#if question.task}
				<button
					type="button"
					class="task-ref mono"
					onclick={() => store.openTask(question.task!)}
				>
					{question.task}
				</button>
			{/if}
			{#if question.project && !compact}
				<a class="muted proj-ref" href={`${base}/p/${encodeURIComponent(question.project)}`}>
					{question.project}
				</a>
			{/if}
		</div>
		<span class="muted qtime">{relTime(question.created)}</span>
	</header>

	<div class="qtext">
		<Markdown text={question.text} />
	</div>

	{#if cmds.length}
		<div class="qcmds">
			{#each cmds as cmd (cmd)}
				<div class="cmd-row">
					<code class="mono">{cmd}</code>
					<button type="button" class="copy-btn" onclick={() => copyCmd(cmd)}>
						{copiedCmd === cmd ? 'Kopiert ✓' : 'Kopier'}
					</button>
				</div>
			{/each}
		</div>
	{/if}

	{#if !isOpen}
		<div class="answered-box">
			<span class="badge badge-ok">Besvart</span>
			<strong>{question.answer}</strong>
			{#if question.answered_by}
				<span class="muted">av {question.answered_by}</span>
			{/if}
		</div>
	{:else if human}
		<div class="qactions">
			{#if question.default_answer}
				<button
					type="button"
					class="btn btn-primary btn-sm"
					disabled={submitting}
					data-testid={`question-default-${question.id}`}
					onclick={acceptDefault}
				>
					Bruk standardsvar: «{question.default_answer.length > 48
						? question.default_answer.slice(0, 47) + '…'
						: question.default_answer}»
				</button>
			{/if}
			{#each options as opt (opt)}
				{#if opt !== question.default_answer}
					<button
						type="button"
						class="btn btn-sm"
						disabled={submitting}
						onclick={() => submitAnswer(opt)}
					>
						{opt}
					</button>
				{/if}
			{/each}
		</div>
		<form
			class="qform"
			onsubmit={(e) => {
				e.preventDefault();
				submitAnswer(customAnswer);
			}}
		>
			<input
				type="text"
				class="input"
				placeholder="Eget svar…"
				bind:value={customAnswer}
				disabled={submitting}
			/>
			<button type="submit" class="btn btn-sm" disabled={submitting || !customAnswer.trim()}>
				Svar
			</button>
		</form>
	{:else}
		<p class="muted" style="margin:6px 0 0;font-size:12px">
			Logg inn med human-token for å svare.
		</p>
	{/if}

	{#if question.status === 'defaulted' && question.answer}
		<p class="qfoot">
			Boardet svarte «{question.answer}» automatisk — du kan fortsatt overstyre.
		</p>
	{:else if question.deadline}
		<p class="qfoot muted">Frist: {question.deadline.slice(0, 16).replace('T', ' ')} UTC</p>
	{/if}
</article>

<style>
	.qcard {
		background: var(--surface);
		border: 1px solid var(--border);
		border-left: 3px solid var(--warn);
		border-radius: var(--radius);
		padding: 12px 14px;
		display: flex;
		flex-direction: column;
		gap: 8px;
		min-width: 0;
	}
	.qcard.compact {
		padding: 10px 12px;
	}
	.qhead {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		flex-wrap: wrap;
	}
	.qmeta {
		display: flex;
		align-items: center;
		gap: 7px;
		flex-wrap: wrap;
		min-width: 0;
	}
	.qid {
		font-weight: 700;
		font-size: 13px;
	}
	.task-ref {
		border: 1px solid var(--border);
		background: var(--surface-2);
		color: var(--accent-text);
		border-radius: 4px;
		padding: 1px 6px;
		font-size: 11.5px;
		cursor: pointer;
	}
	.task-ref:hover {
		border-color: var(--accent);
	}
	.proj-ref {
		font-size: 12px;
	}
	.qtime {
		font-size: 11.5px;
	}
	.qtext {
		font-size: 13.5px;
	}
	.qcmds {
		display: flex;
		flex-direction: column;
		gap: 5px;
	}
	.cmd-row {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 8px;
		padding: 6px 9px;
		background: var(--surface-2);
		border: 1px solid var(--border);
		border-radius: var(--radius-sm);
		font-size: 12px;
		overflow-x: auto;
	}
	.qactions {
		display: flex;
		flex-wrap: wrap;
		gap: 6px;
	}
	.qactions .btn {
		white-space: normal;
		text-align: left;
		max-width: 100%;
		overflow-wrap: anywhere;
		height: auto;
	}
	.qform {
		display: flex;
		gap: 6px;
	}
	.qform .input {
		flex: 1;
		min-width: 0;
		padding: 5px 9px;
		min-height: 30px;
	}
	.answered-box {
		display: flex;
		align-items: center;
		gap: 8px;
		flex-wrap: wrap;
		padding: 6px 9px;
		background: var(--surface-2);
		border-radius: var(--radius-sm);
		font-size: 13px;
	}
	.qfoot {
		margin: 0;
		font-size: 11.5px;
		color: var(--warn);
	}
</style>
