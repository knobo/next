export interface Me {
	human: boolean;
	admin: boolean;
	actor: string;
	workspace: string;
	workspaces: string[];
	projects: string[];
}

export interface BudgetWindow {
	window: string;
	used_pct: number;
	resets?: string;
}

export interface AgentRow {
	id: string;
	harness: string;
	host: string;
	model: string;
	session?: string;
	current_project: string;
	capabilities?: string;
	last_seen: string;
	status: 'alive' | 'stale' | 'stalled' | 'dead' | 'finished' | string;
	registered?: string;
	ctx_pct?: number | null;
	budget?: BudgetWindow[] | null;
	current_task?: string | null;
	roles?: string[];
	grants: string[];
	stop?: string | null;
	effective_ceilings?: Record<string, number>;
	silent_min?: number | null;
	nudge?: string | null;
}

export interface FocusAgent {
	id: string;
	task: string | null;
	task_title: string | null;
	task_status: string | null;
	alive: boolean;
	status: string;
	waiting_on: string | null;
	grants: string[];
	row: AgentRow;
}

export interface TaskCost {
	tokens: number;
	dispatches: number;
	complete: boolean;
	by_model?: Record<string, number>;
}

export interface TaskSummary {
	id: string;
	project: string;
	repo?: string | null;
	title: string;
	spec?: string | null;
	status: 'open' | 'claimed' | 'in_review' | 'merging' | 'blocked' | 'orphaned' | 'done' | 'archived' | string;
	requires?: string | string[];
	needs_grants?: string | string[];
	touches?: string | string[];
	risk?: string | null;
	owner?: string | null;
	lease_until?: string | null;
	worktree?: string | null;
	branch?: string | null;
	pr?: string | null;
	merge_sha?: string | null;
	review_open?: number | null;
	review_fixed?: number | null;
	created: string;
	updated: string;
	priority?: number | null;
	estimate?: number | null;
	kind?: string | null;
	milestone?: string | null;
	after?: string | string[] | null;
	human?: number | boolean | null;
	cost?: TaskCost | null;
	waiting_on?: string[];
	last_activity?: string;
}

export interface TaskCommand {
	cmd: string;
	why?: string;
	by?: string;
}

export interface TaskDispatch {
	ts?: string;
	role?: string;
	model?: string;
	tokens?: number | null;
	result?: string;
}

export interface TaskEvent {
	ts: string;
	type: string;
	actor: string;
	note?: string | null;
}

export interface QuestionRow {
	id: string;
	project: string;
	task?: string | null;
	asked_by?: string | null;
	kind: string;
	text: string;
	options?: string | string[] | null;
	options_list?: string[];
	default_answer?: string | null;
	deadline?: string | null;
	status: 'open' | 'defaulted' | 'answered' | string;
	answer?: string | null;
	answered_by?: string | null;
	answered?: string | null;
	cmds?: string | string[] | null;
	cmds_list?: string[];
	created: string;
	task_info?: { id: string; project: string; title: string; status: string } | null;
}

export interface TaskDetail extends TaskSummary {
	phase?: string;
	progress?: { ts: string; actor: string; note: string }[];
	dispatches?: TaskDispatch[];
	events?: TaskEvent[];
	questions?: QuestionRow[];
	commands?: TaskCommand[];
	url?: string;
	owner_status?: string | null;
	owner_agent?: {
		last_seen?: string;
		ctx_pct?: number | null;
		budget?: Record<string, number>;
		model?: string;
		status?: string;
	} | null;
}

export interface MilestoneInfo {
	name: string;
	tasks: number;
	closed: number;
	points: number;
	points_closed: number;
	open_decisions?: number;
}

export interface ProjectBudget {
	ceilings: Record<string, number>;
	overridden?: Record<string, boolean>;
	windows?: Record<string, number>;
	ceilings_missing?: boolean;
	note?: string;
}

export interface ProjectStatus {
	name: string;
	phase: string;
	goal?: string | null;
	paused?: string | null;
	wip?: number;
	unreviewed?: number;
	agents: AgentRow[];
	tasks: TaskSummary[];
	milestones: MilestoneInfo[];
	questions: QuestionRow[];
	questions_defaulted: QuestionRow[];
	budget?: ProjectBudget;
	roles?: { project: string; role: string; agent: string; source: string; pinned_by?: string }[];
}

export interface StatusData {
	generated: string;
	projects: ProjectStatus[];
	ntfy_failures_since_success?: number;
}

export interface Blocker {
	kind: 'question' | 'grant' | 'human_task' | 'needs_human';
	id: string;
	title: string;
	unblocks: number;
	priority: number;
	task?: string;
	text?: string;
	qkind?: string;
	options?: string | string[] | null;
	default_answer?: string | null;
	deadline?: string | null;
	status?: string;
	cmds?: string | string[] | null;
	asked_by?: string | null;
	created?: string;
	agent?: string;
	grant?: string;
	note?: string;
	task_row?: TaskSummary;
	agent_row?: AgentRow;
}

export interface FocusData {
	project: ProjectStatus;
	blockers: Blocker[];
	agents: FocusAgent[];
	decisions: QuestionRow[];
	tasks: TaskSummary[];
	milestones: MilestoneInfo[];
	known_grants: string[];
}
