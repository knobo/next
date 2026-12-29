<script lang="ts">
	import '../app.css';
	import { onMount } from 'svelte';
	import { page } from '$app/stores';
	import { base } from '$app/paths';
	import { store } from '$lib/store.svelte';
	import TaskDrawer from '$lib/components/TaskDrawer.svelte';

	let { children } = $props();

	let currentPath = $derived($page.url.pathname);
	let activeProject = $derived($page.params.project ?? null);

	let legacyHref = $derived(
		activeProject ? `/p/${encodeURIComponent(activeProject)}` : '/status'
	);

	function projectStats(name: string) {
		const p = store.status?.projects.find((x) => x.name === name);
		if (!p) return { blockers: 0, live: 0, open: 0, paused: false };
		const live = p.agents.filter((a) => a.status === 'alive' || a.status === 'stalled').length;
		const qs = p.questions.length;
		const humanOpen = p.tasks.filter((t) => t.human && t.status === 'open').length;
		const blocked = p.tasks.filter((t) => t.status === 'blocked').length;
		return {
			blockers: qs + humanOpen + blocked,
			live,
			open: p.tasks.length,
			paused: Boolean(p.paused)
		};
	}

	function shouldPausePoll(): boolean {
		if (store.drawerTaskId) return true;
		const el = document.activeElement;
		if (!el) return false;
		const tag = el.tagName;
		return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
	}

	function switchWorkspace(ws: string) {
		const url = new URL(window.location.href);
		url.searchParams.set('ws', ws);
		window.location.assign(url.toString());
	}

	onMount(() => {
		store.initTheme();
		store.loadAll();

		const timer = setInterval(() => {
			if (store.autoPoll && !document.hidden && !shouldPausePoll()) {
				store.loadAll(true);
			}
		}, 10000);

		const onKey = (e: KeyboardEvent) => {
			if (e.key === 'Escape') {
				if (store.drawerTaskId) store.closeTask();
				if (store.mobileMenuOpen) store.mobileMenuOpen = false;
			}
		};
		window.addEventListener('keydown', onKey);

		return () => {
			clearInterval(timer);
			window.removeEventListener('keydown', onKey);
		};
	});
</script>

<div class="shell">
	{#if store.mobileMenuOpen}
		<!-- svelte-ignore a11y_click_events_have_key_events -->
		<!-- svelte-ignore a11y_no_static_element_interactions -->
		<div class="sb-backdrop" onclick={() => (store.mobileMenuOpen = false)}></div>
	{/if}

	<aside class="sidebar" class:open={store.mobileMenuOpen}>
		<div class="sb-brand">
			<a href={`${base}/`} class="brand-link" onclick={() => (store.mobileMenuOpen = false)}>
				<span class="brand-dot" aria-hidden="true"></span>
				<span>board</span>
				<span class="badge badge-accent">v2</span>
			</a>
			<button
				type="button"
				class="btn btn-ghost btn-xs sb-close"
				aria-label="Lukk meny"
				onclick={() => (store.mobileMenuOpen = false)}
			>
				✕
			</button>
		</div>

		{#if store.me && store.me.workspaces.length > 1}
			<div class="sb-ws">
				<label class="muted" style="font-size:11px;display:block;margin-bottom:4px" for="ws-sel">
					WORKSPACE
				</label>
				<select
					id="ws-sel"
					class="select"
					value={store.me.workspace}
					onchange={(e) => switchWorkspace((e.currentTarget as HTMLSelectElement).value)}
				>
					{#each store.me.workspaces as ws (ws)}
						<option value={ws}>{ws}</option>
					{/each}
				</select>
			</div>
		{/if}

		<nav class="sb-nav">
			<a
				class="nav-item"
				class:active={currentPath === `${base}/` || currentPath === base}
				href={`${base}/`}
				onclick={() => (store.mobileMenuOpen = false)}
			>
				<span>Oversikt</span>
			</a>
			<a
				class="nav-item"
				class:active={currentPath.startsWith(`${base}/agents`)}
				href={`${base}/agents`}
				onclick={() => (store.mobileMenuOpen = false)}
			>
				<span>Agenter & tilganger</span>
				{#if store.status}
					{@const totalLive = store.status.projects.reduce(
						(acc, p) => acc + p.agents.filter((a) => a.status === 'alive').length,
						0
					)}
					<span class="badge">{totalLive}</span>
				{/if}
			</a>

			<div class="sb-section">PROSJEKTER</div>
			{#if store.status?.projects.length}
				{#each store.status.projects as p (p.name)}
					{@const st = projectStats(p.name)}
					<a
						class="nav-item"
						class:active={activeProject === p.name}
						href={`${base}/p/${encodeURIComponent(p.name)}`}
						onclick={() => (store.mobileMenuOpen = false)}
					>
						<span class="proj-name">
							{p.name}
							{#if st.paused}<span class="muted" title="Pauset">⏸</span>{/if}
						</span>
						<span class="nav-badges">
							{#if st.blockers > 0}
								<span class="badge badge-warn" title="Trenger oppmerksomhet">{st.blockers}</span>
							{/if}
							{#if st.live > 0}
								<span class="badge badge-ok" title="Aktive agenter">{st.live}</span>
							{/if}
						</span>
					</a>
				{/each}
			{:else if store.me?.projects.length}
				{#each store.me.projects as name (name)}
					<a
						class="nav-item"
						class:active={activeProject === name}
						href={`${base}/p/${encodeURIComponent(name)}`}
						onclick={() => (store.mobileMenuOpen = false)}
					>
						<span class="proj-name">{name}</span>
					</a>
				{/each}
			{:else}
				<p class="muted" style="padding:4px 10px;font-size:12px">Ingen prosjekter ennå</p>
			{/if}
		</nav>

		<div class="sb-foot">
			<a class="btn btn-ghost btn-sm" style="width:100%;justify-content:flex-start" href={legacyHref}>
				← Klassisk UI
			</a>
		</div>
	</aside>

	<div class="main-col">
		<header class="topbar">
			<div class="tb-left">
				<button
					type="button"
					class="btn btn-ghost btn-sm menu-btn"
					aria-label="Meny"
					onclick={() => (store.mobileMenuOpen = !store.mobileMenuOpen)}
				>
					☰
				</button>
				<div class="search-wrap">
					<input
						type="search"
						class="input search-input"
						placeholder="Søk oppgaver, agenter…"
						bind:value={store.searchQuery}
					/>
				</div>
			</div>

			<div class="tb-right">
				<button
					type="button"
					class="btn btn-xs"
					class:btn-ok={store.autoPoll}
					title="Automatisk oppdatering hvert 10. sekund"
					onclick={() => (store.autoPoll = !store.autoPoll)}
				>
					{store.autoPoll ? '● Auto 10s' : '○ Auto av'}
				</button>
				<button
					type="button"
					class="btn btn-xs"
					disabled={store.loading}
					title="Oppdater nå"
					onclick={() => store.loadAll()}
				>
					↻
				</button>
				<div class="seg theme-seg" role="group" aria-label="Tema">
					<button
						type="button"
						class:active={store.theme === 'system'}
						onclick={() => store.setTheme('system')}
					>
						Auto
					</button>
					<button
						type="button"
						class:active={store.theme === 'light'}
						onclick={() => store.setTheme('light')}
					>
						Lys
					</button>
					<button
						type="button"
						class:active={store.theme === 'dark'}
						onclick={() => store.setTheme('dark')}
					>
						Mørk
					</button>
				</div>
				{#if store.me}
					<span
						class="badge"
						class:badge-ok={store.me.human}
						class:badge-warn={!store.me.human}
						title={store.me.human ? 'Innlogget med full kontroll' : 'Read-only (agent-token)'}
					>
						{store.me.human ? store.me.actor : 'Read-only'}
					</span>
				{/if}
			</div>
		</header>

		{#if store.error}
			<div class="banner-err banner-err-flex" role="alert">
				<span>Kunne ikke oppdatere data: {store.error}</span>
				<button
					type="button"
					class="btn btn-xs"
					disabled={store.loading}
					onclick={() => store.loadAll()}
				>
					Prøv igjen
				</button>
			</div>
		{/if}

		{#if store.status && (store.status.ntfy_failures_since_success ?? 0) > 0}
			<div class="banner-err">
				Push-varsler (ntfy) feiler ({store.status.ntfy_failures_since_success} feilet).
			</div>
		{/if}

		<main class="content">
			{@render children()}
		</main>
	</div>
</div>

{#if store.drawerTaskId}
	<TaskDrawer
		taskId={store.drawerTaskId}
		onClose={() => store.closeTask()}
		onMutated={() => store.loadAll(true)}
	/>
{/if}

{#if store.toasts.length}
	<div class="toast-stack" role="status" aria-live="polite">
		{#each store.toasts as t (t.id)}
			<div class={`toast toast-${t.kind}`}>
				<span>{t.text}</span>
				<button type="button" class="toast-x" onclick={() => store.dismissToast(t.id)}>✕</button>
			</div>
		{/each}
	</div>
{/if}

<style>
	.shell {
		display: flex;
		min-height: 100vh;
		width: 100%;
		overflow-x: clip;
	}
	.sidebar {
		width: 236px;
		flex-shrink: 0;
		background: var(--surface);
		border-right: 1px solid var(--border);
		display: flex;
		flex-direction: column;
		position: sticky;
		top: 0;
		height: 100vh;
		overflow-y: auto;
	}
	.sb-brand {
		display: flex;
		align-items: center;
		justify-content: space-between;
		padding: 13px 14px;
		border-bottom: 1px solid var(--border);
	}
	.brand-link {
		display: inline-flex;
		align-items: center;
		gap: 8px;
		font-weight: 750;
		font-size: 16px;
		color: var(--text);
		letter-spacing: -0.02em;
	}
	.brand-link:hover {
		text-decoration: none;
	}
	.brand-dot {
		width: 10px;
		height: 10px;
		border-radius: 3px;
		background: var(--accent);
	}
	.sb-close {
		display: none;
	}
	.sb-ws {
		padding: 10px 12px;
		border-bottom: 1px solid var(--border);
	}
	.sb-nav {
		flex: 1;
		padding: 10px 8px;
		display: flex;
		flex-direction: column;
		gap: 2px;
	}
	.sb-section {
		font-size: 11px;
		font-weight: 700;
		letter-spacing: 0.06em;
		color: var(--muted);
		padding: 14px 10px 5px;
	}
	.nav-item {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 6px;
		padding: 7px 10px;
		border-radius: var(--radius-sm);
		color: var(--text);
		font-size: 13.5px;
		font-weight: 500;
		min-width: 0;
	}
	.nav-item:hover {
		background: var(--surface-2);
		text-decoration: none;
	}
	.nav-item.active {
		background: var(--accent-soft);
		color: var(--accent-text);
		font-weight: 650;
	}
	.proj-name {
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.nav-badges {
		display: inline-flex;
		gap: 4px;
		flex-shrink: 0;
	}
	.sb-foot {
		padding: 10px 8px;
		border-top: 1px solid var(--border);
	}

	.main-col {
		flex: 1;
		min-width: 0;
		display: flex;
		flex-direction: column;
	}
	.topbar {
		position: sticky;
		top: 0;
		z-index: 30;
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 10px;
		padding: 9px 18px;
		background: var(--surface);
		border-bottom: 1px solid var(--border);
		flex-wrap: wrap;
	}
	.tb-left,
	.tb-right {
		display: flex;
		align-items: center;
		gap: 8px;
		min-width: 0;
	}
	.tb-left {
		flex: 1;
		min-width: 140px;
	}
	.tb-right {
		flex-wrap: wrap;
	}
	.menu-btn {
		display: none;
	}
	.search-wrap {
		flex: 1;
		max-width: 340px;
		min-width: 0;
	}
	.search-input {
		padding: 5px 10px;
		min-height: 30px;
	}
	.banner-err {
		padding: 8px 18px;
		background: var(--danger-soft);
		color: var(--danger);
		font-size: 13px;
		font-weight: 600;
		border-bottom: 1px solid var(--border);
	}
	.banner-err-flex {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 10px;
		flex-wrap: wrap;
	}
	.content {
		padding: 18px;
		flex: 1;
		min-width: 0;
		max-width: 1440px;
		width: 100%;
		margin: 0 auto;
	}

	.toast-stack {
		position: fixed;
		right: 16px;
		bottom: 16px;
		z-index: 90;
		display: flex;
		flex-direction: column;
		gap: 8px;
		max-width: min(360px, calc(100vw - 32px));
	}
	.toast {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 10px;
		padding: 10px 12px;
		border-radius: var(--radius-sm);
		background: var(--surface);
		border: 1px solid var(--border-strong);
		box-shadow: var(--shadow-lg);
		font-size: 13px;
		font-weight: 500;
	}
	.toast-ok {
		border-left: 4px solid var(--ok);
	}
	.toast-err {
		border-left: 4px solid var(--danger);
	}
	.toast-info {
		border-left: 4px solid var(--accent);
	}
	.toast-x {
		border: none;
		background: transparent;
		color: var(--muted);
		cursor: pointer;
	}

	.sb-backdrop {
		display: none;
	}

	@media (max-width: 860px) {
		.menu-btn {
			display: inline-flex;
		}
		.sb-close {
			display: inline-flex;
		}
		.sidebar {
			position: fixed;
			left: 0;
			top: 0;
			bottom: 0;
			z-index: 70;
			transform: translateX(-100%);
			transition: transform 0.18s ease;
		}
		.sidebar.open {
			transform: translateX(0);
			box-shadow: var(--shadow-lg);
		}
		.sb-backdrop {
			display: block;
			position: fixed;
			inset: 0;
			background: rgba(0, 0, 0, 0.45);
			z-index: 65;
		}
		.topbar {
			padding: 8px 12px;
		}
		.content {
			padding: 12px;
		}
		.theme-seg button {
			padding: 4px 7px;
			font-size: 11.5px;
		}
	}
</style>
