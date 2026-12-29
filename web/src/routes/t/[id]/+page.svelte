<script lang="ts">
	import { page } from '$app/stores';
	import { base } from '$app/paths';
	import { store } from '$lib/store.svelte';
	import TaskDrawer from '$lib/components/TaskDrawer.svelte';

	let id = $derived($page.params.id ?? '');
</script>

<div class="tpage">
	<div style="margin-bottom:10px">
		<a class="btn btn-ghost btn-sm" href={`${base}/`}>← Til oversikt</a>
	</div>
	<TaskDrawer taskId={id} asPage onMutated={() => store.loadAll(true)} />
</div>
