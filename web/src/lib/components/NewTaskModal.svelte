<script lang="ts">
	import { api } from '$lib/api';
	import { store } from '$lib/store.svelte';

	interface Props {
		project: string;
		milestones?: string[];
		onClose: () => void;
		onCreated?: (tid: string) => void;
	}

	let { project, milestones = [], onClose, onCreated }: Props = $props();

	let title = $state('');
	let spec = $state('');
	let kind = $state('feature');
	let priority = $state<number | null>(50);
	let risk = $state('normal');
	let milestone = $state('');
	let human = $state(false);
	let saving = $state(false);

	async function submit(e: Event) {
		e.preventDefault();
		if (!title.trim() || saving) return;
		saving = true;
		try {
			const hasPriority =
				priority !== null &&
				priority !== undefined &&
				String(priority).trim() !== '' &&
				Number.isFinite(Number(priority));
			const res = await api.createTask({
				project,
				title: title.trim(),
				spec: spec.trim() || undefined,
				kind,
				priority: hasPriority ? Number(priority) : 50,
				risk,
				milestone: milestone.trim() || undefined,
				human
			});
			store.toast(`Opprettet ${res.id}`, 'ok');
			onCreated?.(res.id);
			onClose();
		} catch (err) {
			store.toast(err instanceof Error ? err.message : 'Kunne ikke opprette oppgave', 'err');
		} finally {
			saving = false;
		}
	}
</script>

<svelte:window
	onkeydown={(e) => {
		if (e.key === 'Escape') onClose();
	}}
/>

<!-- svelte-ignore a11y_click_events_have_key_events -->
<!-- svelte-ignore a11y_no_static_element_interactions -->
<div class="overlay overlay-center" onclick={(e) => e.target === e.currentTarget && onClose()}>
	<div class="modal" role="dialog" aria-modal="true" aria-label="Ny oppgave">
		<div class="mhead">
			<h3>Ny oppgave i <span class="mono">{project}</span></h3>
			<button type="button" class="btn btn-ghost btn-sm" onclick={onClose}>✕</button>
		</div>
		<form class="mform" onsubmit={submit}>
			<label class="field">
				<span>Tittel</span>
				<input class="input" type="text" required bind:value={title} placeholder="Hva skal gjøres?" />
			</label>
			<label class="field">
				<span>Spesifikasjon (markdown)</span>
				<textarea class="textarea" rows="4" bind:value={spec} placeholder="Valgfri beskrivelse, akseptansekriterier…"></textarea>
			</label>
			<div class="row2">
				<label class="field">
					<span>Type</span>
					<select class="select" bind:value={kind}>
						<option value="feature">feature</option>
						<option value="bug">bug</option>
						<option value="incident">incident</option>
						<option value="chore">chore</option>
						<option value="support">support</option>
					</select>
				</label>
				<label class="field">
					<span>Risiko</span>
					<select class="select" bind:value={risk}>
						<option value="low">low</option>
						<option value="normal">normal</option>
						<option value="high">high</option>
					</select>
				</label>
			</div>
			<div class="row2">
				<label class="field">
					<span>Prioritet (0–100)</span>
					<input class="input" type="number" min="0" max="100" bind:value={priority} />
				</label>
				<label class="field">
					<span>Milepæl</span>
					<input class="input" type="text" list="ms-list" bind:value={milestone} placeholder="valgfri" />
					<datalist id="ms-list">
						{#each milestones as m (m)}
							<option value={m}></option>
						{/each}
					</datalist>
				</label>
			</div>
			<label class="chk">
				<input type="checkbox" bind:checked={human} />
				<span>Oppgave for menneske (ikke agent)</span>
			</label>
			<div class="mfoot">
				<button type="button" class="btn" onclick={onClose}>Avbryt</button>
				<button type="submit" class="btn btn-primary" disabled={saving || !title.trim()}>
					{saving ? 'Oppretter…' : 'Opprett oppgave'}
				</button>
			</div>
		</form>
	</div>
</div>

<style>
	.mhead {
		display: flex;
		align-items: center;
		justify-content: space-between;
		margin-bottom: 14px;
	}
	.mhead h3 {
		margin: 0;
		font-size: 16px;
	}
	.mform {
		display: flex;
		flex-direction: column;
		gap: 11px;
	}
	.field {
		display: flex;
		flex-direction: column;
		gap: 4px;
		font-size: 12.5px;
		font-weight: 500;
	}
	.row2 {
		display: grid;
		grid-template-columns: 1fr 1fr;
		gap: 10px;
	}
	.chk {
		display: flex;
		align-items: center;
		gap: 8px;
		font-size: 13px;
		cursor: pointer;
	}
	.mfoot {
		display: flex;
		justify-content: flex-end;
		gap: 8px;
		margin-top: 6px;
	}
</style>
