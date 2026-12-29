<script lang="ts">
	import { renderMarkdown } from '$lib/md';

	interface Props {
		text?: string | null;
	}
	let { text = '' }: Props = $props();

	let html = $derived(renderMarkdown(text));

	async function handleClick(e: MouseEvent) {
		const target = e.target as HTMLElement | null;
		const btn = target?.closest?.('[data-copy-code]') as HTMLButtonElement | null;
		if (!btn) return;
		const code = btn.closest('.code-block')?.querySelector('code')?.textContent ?? '';
		try {
			await navigator.clipboard.writeText(code);
			btn.textContent = 'Kopiert ✓';
			setTimeout(() => {
				btn.textContent = 'Kopier';
			}, 1400);
		} catch {
			btn.textContent = 'Feilet';
		}
	}
</script>

<!-- svelte-ignore a11y_click_events_have_key_events -->
<!-- svelte-ignore a11y_no_static_element_interactions -->
<div class="md-body" onclick={handleClick}>
	{@html html}
</div>
