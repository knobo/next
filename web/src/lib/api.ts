import type { FocusData, Me, QuestionRow, StatusData, TaskDetail, TaskSummary } from './types';

export class ApiError extends Error {
	status: number;
	needsHuman: boolean;
	body: Record<string, unknown>;

	constructor(status: number, message: string, body: Record<string, unknown> = {}) {
		super(message);
		this.status = status;
		this.needsHuman = Boolean(body.needs_human_token);
		this.body = body;
	}
}

async function req<T>(method: string, path: string, body?: unknown): Promise<T> {
	const init: RequestInit = {
		method,
		credentials: 'same-origin',
		headers: {
			Accept: 'application/json',
			...(body !== undefined ? { 'Content-Type': 'application/json' } : {})
		},
		...(body !== undefined ? { body: JSON.stringify(body) } : {})
	};
	const res = await fetch(path, init);
	const text = await res.text();
	let data: Record<string, unknown> = {};
	if (text) {
		try {
			data = JSON.parse(text);
		} catch {
			data = { error: text.slice(0, 200) };
		}
	}
	if (!res.ok) {
		const msg =
			(typeof data.error === 'string' && data.error) ||
			(typeof data.message === 'string' && data.message) ||
			`HTTP ${res.status}`;
		throw new ApiError(res.status, msg, data);
	}
	return data as T;
}

export const api = {
	me: () => req<Me>('GET', '/api/v1/me'),
	status: (project?: string) =>
		req<StatusData>(
			'GET',
			project ? `/api/v1/status?project=${encodeURIComponent(project)}` : '/api/v1/status'
		),
	focus: (project: string, milestone?: string | null) => {
		const q = milestone ? `?m=${encodeURIComponent(milestone)}` : '';
		return req<FocusData>('GET', `/api/v1/projects/${encodeURIComponent(project)}/focus${q}`);
	},
	tasks: (params: Record<string, string | undefined>) => {
		const sp = new URLSearchParams();
		for (const [k, v] of Object.entries(params)) {
			if (v !== undefined && v !== '') sp.set(k, v);
		}
		const qs = sp.toString();
		return req<{ tasks: TaskSummary[] }>('GET', `/api/v1/tasks${qs ? '?' + qs : ''}`);
	},
	task: (id: string) => req<TaskDetail>('GET', `/api/v1/tasks/${encodeURIComponent(id)}`),
	question: (id: string) => req<QuestionRow>('GET', `/api/v1/questions/${encodeURIComponent(id)}`),

	// Grants (instant, zero redirect)
	grantAdd: (agentId: string, project: string, grant: string) =>
		req<{ id: string; project: string; grants: string[] }>(
			'POST',
			`/api/v1/agents/${encodeURIComponent(agentId)}/grants`,
			{ project, grant }
		),
	grantRevoke: (agentId: string, project: string, grant: string) =>
		req<{ id: string; project: string; grants: string[] }>(
			'POST',
			`/api/v1/agents/${encodeURIComponent(agentId)}/grants/revoke`,
			{ project, grant }
		),

	// Questions
	answerQuestion: (id: string, answer: string, note = '') =>
		req<{ id: string; answer: string }>(
			'POST',
			`/api/v1/questions/${encodeURIComponent(id)}/answer`,
			{ answer, note }
		),
	defaultQuestion: (id: string) =>
		req<{ id: string; answer: string }>(
			'POST',
			`/api/v1/questions/${encodeURIComponent(id)}/default`,
			{}
		),

	// Tasks
	createTask: (payload: {
		project: string;
		title: string;
		spec?: string;
		kind?: string;
		priority?: number;
		milestone?: string;
		risk?: string;
		human?: boolean;
		after?: string[];
	}) => req<{ id: string; status: string }>('POST', '/api/v1/tasks', payload),
	patchTask: (id: string, patch: Record<string, unknown>) =>
		req<TaskDetail>('PATCH', `/api/v1/tasks/${encodeURIComponent(id)}`, patch),
	bumpTask: (id: string, dir: 'up' | 'down') =>
		req<TaskDetail>('POST', `/api/v1/tasks/${encodeURIComponent(id)}/bump`, { dir }),
	commentTask: (id: string, text: string) =>
		req<{ ok: boolean; status?: string }>(
			'POST',
			`/api/v1/tasks/${encodeURIComponent(id)}/comment`,
			{ text }
		),
	doneTask: (id: string, opts: Record<string, unknown> = {}) =>
		req<{ ok: boolean }>('POST', `/api/v1/tasks/${encodeURIComponent(id)}/done`, opts),
	archiveTask: (id: string, note = '') =>
		req<{ ok: boolean }>('POST', `/api/v1/tasks/${encodeURIComponent(id)}/archive`, { note }),
	releaseTask: (id: string, note = '') =>
		req<{ ok: boolean }>('POST', `/api/v1/tasks/${encodeURIComponent(id)}/release`, { note }),

	// Projects
	pauseProject: (project: string, note = 'paused from v2 UI') =>
		req<{ project: string; paused: string | null }>(
			'POST',
			`/api/v1/projects/${encodeURIComponent(project)}/pause`,
			{ note }
		),
	resumeProject: (project: string) =>
		req<{ project: string; paused: string | null }>(
			'POST',
			`/api/v1/projects/${encodeURIComponent(project)}/resume`,
			{}
		),
	setPhase: (project: string, phase: string) =>
		req<{ project: string; phase: string }>(
			'POST',
			`/api/v1/projects/${encodeURIComponent(project)}/phase`,
			{ phase }
		),
	setCeilings: (project: string, payload: Record<string, unknown>) =>
		req<Record<string, unknown>>(
			'POST',
			`/api/v1/projects/${encodeURIComponent(project)}/ceilings`,
			payload
		),

	// Roles & Agents
	pinRole: (project: string, role: string, agent: string) =>
		req<Record<string, unknown>>('PUT', `/api/v1/roles/${encodeURIComponent(role)}`, {
			project,
			agent
		}),
	unpinRole: (project: string, role: string) =>
		req<Record<string, unknown>>(
			'DELETE',
			`/api/v1/roles/${encodeURIComponent(role)}?project=${encodeURIComponent(project)}`
		),
	cleanupAgents: (project?: string, older_than = '24h') =>
		req<{ ok: boolean; cleaned: number; agents: string[] }>('POST', '/api/v1/agents/cleanup', {
			...(project ? { project } : { all: true }),
			older_than
		})
};
