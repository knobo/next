<script lang="ts">
	interface Props {
		label: string;
		used: number;
		ceiling?: number | null;
	}
	let { label, used = 0, ceiling = null }: Props = $props();

	let clampedUsed = $derived(Math.max(0, Math.min(100, Math.round(used))));
	let clampedCeil = $derived(
		ceiling != null && ceiling > 0 ? Math.max(0, Math.min(100, Math.round(ceiling))) : null
	);
	let over = $derived(clampedCeil != null && clampedUsed >= clampedCeil);
	let near = $derived(clampedCeil != null && !over && clampedUsed >= clampedCeil * 0.85);
</script>

<div class="qbar">
	<div class="qbar-top">
		<span class="mono qbar-lbl">{label}</span>
		<span class="mono qbar-val" class:over class:near>
			{clampedUsed}%{#if clampedCeil != null}<span class="muted">/{clampedCeil}%</span>{/if}
		</span>
	</div>
	<div class="track">
		<div class="fill" class:over class:near style={`width:${clampedUsed}%`}></div>
		{#if clampedCeil != null}
			<div class="ceil" style={`left:${clampedCeil}%`} title={`Tak: ${clampedCeil}%`}></div>
		{/if}
	</div>
</div>

<style>
	.qbar {
		display: flex;
		flex-direction: column;
		gap: 3px;
		min-width: 96px;
		flex: 1;
	}
	.qbar-top {
		display: flex;
		justify-content: space-between;
		font-size: 11px;
	}
	.qbar-lbl {
		color: var(--muted);
		font-weight: 600;
	}
	.qbar-val {
		font-weight: 600;
	}
	.qbar-val.over {
		color: var(--danger);
	}
	.qbar-val.near {
		color: var(--warn);
	}
	.track {
		position: relative;
		height: 6px;
		border-radius: 999px;
		background: var(--surface-2);
		border: 1px solid var(--border);
		overflow: visible;
	}
	.fill {
		height: 100%;
		border-radius: 999px;
		background: var(--accent);
		transition: width 0.2s ease;
	}
	.fill.near {
		background: var(--warn);
	}
	.fill.over {
		background: var(--danger);
	}
	.ceil {
		position: absolute;
		top: -2px;
		bottom: -2px;
		width: 2px;
		background: var(--text);
		opacity: 0.7;
		border-radius: 1px;
	}
</style>
