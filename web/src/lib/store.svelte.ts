import { api } from './api';
import type { Me, StatusData } from './types';

export interface Toast {
	id: number;
	kind: 'ok' | 'err' | 'info';
	text: string;
}

class BoardStore {
	me = $state<Me | null>(null);
	status = $state<StatusData | null>(null);
	loading = $state<boolean>(false);
	error = $state<string | null>(null);
	theme = $state<'system' | 'light' | 'dark'>('system');
	autoPoll = $state<boolean>(true);
	searchQuery = $state<string>('');
	drawerTaskId = $state<string | null>(null);
	mobileMenuOpen = $state<boolean>(false);
	toasts = $state<Toast[]>([]);
	refreshTick = $state<number>(0);

	private nextToastId = 1;
	private loadSeq = 0;

	initTheme() {
		try {
			const saved = localStorage.getItem('board:theme');
			if (saved === 'light' || saved === 'dark' || saved === 'system') {
				this.theme = saved;
			}
		} catch {
			// ignore storage errors
		}
		this.applyTheme();
	}

	setTheme(next: 'system' | 'light' | 'dark') {
		this.theme = next;
		try {
			localStorage.setItem('board:theme', next);
		} catch {
			// ignore
		}
		this.applyTheme();
	}

	applyTheme() {
		if (typeof document === 'undefined') return;
		const root = document.documentElement;
		if (this.theme === 'light' || this.theme === 'dark') {
			root.setAttribute('data-theme', this.theme);
		} else {
			root.removeAttribute('data-theme');
		}
	}

	toast(text: string, kind: 'ok' | 'err' | 'info' = 'ok') {
		const id = this.nextToastId++;
		this.toasts = [...this.toasts, { id, kind, text }];
		setTimeout(() => {
			this.toasts = this.toasts.filter((t) => t.id !== id);
		}, kind === 'err' ? 5000 : 3000);
	}

	dismissToast(id: number) {
		this.toasts = this.toasts.filter((t) => t.id !== id);
	}

	openTask(id: string) {
		this.drawerTaskId = id;
	}

	closeTask() {
		this.drawerTaskId = null;
	}

	async loadAll(silent = false) {
		const seq = ++this.loadSeq;
		if (!silent) this.loading = true;
		try {
			const [me, st] = await Promise.all([api.me(), api.status()]);
			if (seq !== this.loadSeq) return;
			this.me = me;
			this.status = st;
			this.error = null;
			this.refreshTick++;
		} catch (e) {
			if (seq !== this.loadSeq) return;
			const msg = e instanceof Error ? e.message : String(e);
			this.error = msg;
			if (!silent) this.toast(msg, 'err');
		} finally {
			if (seq === this.loadSeq) this.loading = false;
		}
	}

	triggerRefresh() {
		this.refreshTick++;
	}
}

export const store = new BoardStore();
