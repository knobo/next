<script lang="ts">
	import { untrack } from 'svelte';
	import { page } from '$app/stores';
	import { base } from '$app/paths';
	import { api } from '$lib/api';
	import { store } from '$lib/store.svelte';
	import type { QuestionRow } from '$lib/types';
	import QuestionCard from '$lib/components/QuestionCard.svelte';

	let id = $derived($page.params.id ?? '');
	let question = $state<QuestionRow | null>(null);
	let loading = $state(true);
	let err = $state<string | null>(null);

	let loadSeq = 0;

	async function load(qid: string) {
		const seq = ++loadSeq;
		loading = true;
		err = null;
		if (question && question.id !== qid) {
			question = null;
		}
		try {
			const res = await api.question(qid);
			if (seq !== loadSeq) return;
			question = res;
		} catch (e) {
			if (seq !== loadSeq) return;
			err = e instanceof Error ? e.message : 'Kunne ikke laste spørsmål';
		} finally {
			if (seq === loadSeq) loading = false;
		}
	}

	$effect(() => {
		const qid = id;
		untrack(() => {
			if (qid) {
				load(qid);
			} else {
				loadSeq++;
				question = null;
				err = null;
				loading = false;
			}
		});
	});
</script>

<div class="qpage">
	<div class="qnav">
		<a class="btn btn-ghost btn-sm" href={`${base}/`}>← Oversikt</a>
		{#if question?.project}
			<a class="btn btn-ghost btn-sm" href={`${base}/p/${encodeURIComponent(question.project)}`}>
				Prosjekt: {question.project}
			</a>
		{/if}
	</div>

	{#if loading && !question}
		<p class="muted">Laster {id}…</p>
	{:else if err}
		<div class="card" style="padding:16px;color:var(--danger)">{err}</div>
	{:else if question}
		<QuestionCard
			{question}
			human={Boolean(store.me?.human)}
			onAnswered={() => {
				load(id);
				store.loadAll(true);
			}}
		/>
		{#if question.task_info}
			<div class="card task-link-box">
				<span class="muted">Tilknyttet oppgave:</span>
				<a class="mono" href={`${base}/t/${encodeURIComponent(question.task_info.id)}`}>
					{question.task_info.id}
				</a>
				<span>{question.task_info.title}</span>
				<span class="badge">{question.task_info.status}</span>
			</div>
		{/if}
	{/if}
</div>

<style>
	.qpage {
		max-width: 760px;
		margin: 0 auto;
		display: flex;
		flex-direction: column;
		gap: 12px;
	}
	.qnav {
		display: flex;
		gap: 8px;
		flex-wrap: wrap;
	}
	.task-link-box {
		padding: 12px 14px;
		display: flex;
		align-items: center;
		gap: 8px;
		flex-wrap: wrap;
		font-size: 13px;
	}
</style>
