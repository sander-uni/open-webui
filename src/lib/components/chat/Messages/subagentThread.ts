// fork: what a sub-agent thread shows: its chat from the dispatch result, its state and its latest step.
import { getMessageText, getToolResultText, type OutputItem } from './structuredOutput';

export type SubagentState =
	| 'starting'
	| 'queued'
	| 'paused'
	| 'running'
	| 'waiting'
	| 'done'
	| 'failed'
	| 'stopped';

// followUp: the call continues a sub-agent (subagent_id) instead of starting one
export type SubagentArgs = { title: string; task: string; followUp: boolean };

export type SubagentMessage = {
	id: string;
	parentId?: string | null;
	role: string;
	content?: unknown;
	output?: OutputItem[];
	done?: boolean;
	error?: unknown;
	timestamp?: number;
	meta?: Record<string, unknown> | null;
};

const CHAT_ID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;

export function parseSubagentArgs(call: OutputItem): SubagentArgs {
	let args: Record<string, unknown> = {};
	try {
		const parsed: unknown =
			typeof call.arguments === 'string' ? JSON.parse(call.arguments || '{}') : (call.arguments ?? {});
		// fork audit r6 (Sol): model arguments may decode to null, a list or a number: never read fields of those
		args = parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? (parsed as Record<string, unknown>) : {};
	} catch {
		// Still streaming: the title is often complete before the rest.
		const raw = String(call.arguments ?? '');
		const title = raw.match(/"title"\s*:\s*"((?:[^"\\]|\\.)*)"/)?.[1] ?? '';
		const task = raw.match(/"task"\s*:\s*"((?:[^"\\]|\\.)*)/)?.[1] ?? '';
		const subagent_id = raw.match(/"subagent_id"\s*:\s*"([^"]+)/)?.[1] ?? '';
		args = { title, task, subagent_id };
	}
	const task = typeof args.task === 'string' ? args.task : '';
	const title = typeof args.title === 'string' && args.title.trim() ? args.title : task;
	const followUp = typeof args.subagent_id === 'string' && args.subagent_id.trim() !== '';
	return { title: title.replace(/\s+/g, ' ').trim().slice(0, 80), task, followUp };
}

/** The dispatch result: the sub-agent's chat, whether it waits for a slot, or why it did not start. */
export function parseDispatch(result?: OutputItem): {
	chatId: string;
	queued: boolean;
	error: string;
} {
	if (!result) return { chatId: '', queued: false, error: '' };
	const text = getToolResultText(result).trim();
	try {
		const data = JSON.parse(text);
		if (data && typeof data === 'object') {
			const chatId = typeof data.subagent_chat_id === 'string' ? data.subagent_chat_id : '';
			return { chatId, queued: data.status === 'queued', error: chatId ? '' : text };
		}
	} catch {
		// A lead that waits gets plain text: "Subagent chat: <id>" and the report, or "Error: ...".
	}
	const chatId = text.match(/Subagent chat:\s*([0-9a-f-]{36})/i)?.[1] ?? '';
	if (chatId) return { chatId, queued: false, error: '' };
	return { chatId: '', queued: false, error: text || '' };
}

/** The run a background dispatch started or joined (its delegation id); '' when the result does not say. */
export function dispatchRunId(result?: OutputItem): string {
	if (!result) return '';
	try {
		const data = JSON.parse(getToolResultText(result).trim());
		return data && typeof data.delegation_id === 'string' ? data.delegation_id : '';
	} catch {
		return '';
	}
}

/** The turns of one run of a sub-agent chat (its first run or one continuation) and whether it is the latest run
 * there. A follow-up message carries the id of the run that answers it; the turns before any belong to the first
 * run. A run with no turns yet (a follow-up about to start) counts as the latest. */
export function runMessages(
	messages: SubagentMessage[],
	runId: string,
	firstRunId: string
): { messages: SubagentMessage[]; latest: boolean } {
	if (!runId || !firstRunId) return { messages, latest: true };
	// fork audit r6 (Gemini): one follow-up message may carry several runs (sent together): it and what follows answer all
	let active = [firstRunId];
	const own: SubagentMessage[] = [];
	const seen = new Set([firstRunId]);
	for (const message of messages) {
		// fork audit r7 (Gemini): a report from this sub-agent's own sub-agent (meta.type 'subagent') also carries a
		// delegation id, of that other run: only follow-ups to this chat ('message') start one of its runs
		if (message.role === 'user' && (message.meta ?? {}).type !== 'subagent') {
			const meta = message.meta ?? {};
			const ids = (
				typeof meta.delegation_id === 'string'
					? [meta.delegation_id]
					: Array.isArray(meta.delegation_ids)
						? meta.delegation_ids
						: []
			).filter((id): id is string => typeof id === 'string' && id !== '');
			if (ids.length) active = ids;
			for (const id of active) seen.add(id);
		}
		if (active.includes(runId)) own.push(message);
	}
	return { messages: own, latest: active.includes(runId) || !seen.has(runId) };
}

/** A follow-up run that ended before its turn began (stopped while queued, or failed): the chat's meta.runs says so. */
export function runOutcome(
	runs: unknown,
	runId: string
): { state: SubagentState; error: string } | null {
	const entry = runId && runs && typeof runs === 'object' ? (runs as Record<string, any>)[runId] : null;
	if (!entry || typeof entry !== 'object') return null;
	if (entry.state === 'failed') return { state: 'failed', error: String(entry.error ?? '') };
	if (entry.state === 'stopped') return { state: 'stopped', error: '' };
	return null;
}

export function isChatId(value: string): boolean {
	return CHAT_ID.test(value);
}

/** The messages after the task, in order along the chat's current branch. */
export function threadMessages(
	history: { messages?: Record<string, SubagentMessage>; currentId?: string | null } | null
): SubagentMessage[] {
	const messages = history?.messages ?? {};
	const path: SubagentMessage[] = [];
	const seen = new Set<string>();
	let id = history?.currentId ?? null;
	while (id && messages[id] && !seen.has(id)) {
		seen.add(id);
		path.unshift(messages[id]);
		id = messages[id].parentId ?? null;
	}
	return path.slice(1); // the first is the task
}

export function countSteps(messages: SubagentMessage[]): number {
	return messages.reduce(
		(total, message) =>
			total + (message.output ?? []).filter((item) => item?.type === 'function_call').length,
		0
	);
}

function shortArgument(call: OutputItem): string {
	let args: Record<string, unknown> = {};
	try {
		const parsed: unknown = typeof call.arguments === 'string' ? JSON.parse(call.arguments || '{}') : {};
		// fork audit r7: arguments that decode to null, a list or a number name nothing (null crashed the card)
		if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) args = parsed as Record<string, unknown>;
	} catch {
		return '';
	}
	for (const key of ['command', 'path', 'query', 'url', 'file', 'name', 'title', 'task']) {
		const value = args[key];
		if (typeof value === 'string' && value.trim()) return value.replace(/\s+/g, ' ').trim();
	}
	const first = Object.values(args).find((value) => typeof value === 'string' && value.trim());
	return typeof first === 'string' ? first.replace(/\s+/g, ' ').trim() : '';
}

/** The first line of a reply as plain text: no list, heading or quote marks, bold or code ticks. */
export function plainLine(text: string): string {
	const line = text.split('\n').find((entry) => entry.trim()) ?? text;
	return line
		.trim()
		.replace(/^(?:#{1,6}\s+|>\s*|[-*+]\s+|\d+[.)]\s+)+/, '')
		.replace(/\*\*|`/g, '')
		.trim();
}

/** One line on what the sub-agent does now (or did last). */
export function latestActivity(messages: SubagentMessage[]): { kind: string; text: string } {
	const last = messages[messages.length - 1];
	if (!last) return { kind: 'none', text: '' };
	if (last.role === 'user') {
		return { kind: 'message', text: String(typeof last.content === 'string' ? last.content : '') };
	}
	const output = (last.output ?? []).filter(Boolean);
	const results = new Set(
		output.filter((item) => item.type === 'function_call_output').map((item) => item.call_id)
	);
	for (let index = output.length - 1; index >= 0; index--) {
		const item = output[index];
		if (item.type === 'function_call') {
			const name = item.name || 'tool';
			const arg = shortArgument(item);
			return {
				kind: results.has(item.call_id) ? 'tool_done' : 'tool',
				text: arg ? `${name} · ${arg}` : name
			};
		}
		if (item.type === 'message') {
			const text = getMessageText(item).trim();
			if (text) return { kind: 'text', text: plainLine(text) };
		}
		if (item.type === 'reasoning') return { kind: 'thinking', text: '' };
	}
	const content = typeof last.content === 'string' ? last.content.trim() : '';
	if (content) return { kind: 'text', text: plainLine(content) };
	return { kind: last.done === false ? 'thinking' : 'none', text: '' };
}

function errorText(error: unknown): string {
	if (!error) return '';
	if (typeof error === 'string') return error;
	if (typeof error === 'object' && error && 'content' in error) return String((error as any).content ?? '');
	return '';
}

/** The thread's state: the chat's children status when known (queued, paused, waiting), else its last reply. */
export function subagentState(
	dispatch: { chatId: string; queued: boolean; error: string },
	childStatus: string | undefined,
	messages: SubagentMessage[],
	loaded: boolean
): { state: SubagentState; error: string } {
	if (!dispatch.chatId) {
		return dispatch.error ? { state: 'failed', error: dispatch.error } : { state: 'starting', error: '' };
	}
	if (childStatus === 'waiting') return { state: 'waiting', error: '' };
	if (childStatus === 'queued') return { state: 'queued', error: '' };
	// fork: waits while the lead runs a media job
	if (childStatus === 'paused') return { state: 'paused', error: '' };
	// A run still works on it, also between two of its turns (a follow-up about to start).
	if (childStatus === 'running') return { state: 'running', error: '' };
	const last = [...messages].reverse().find((message) => message.role === 'assistant');
	const error = errorText(last?.error);
	if (last && last.done !== false) {
		if (error) return { state: /cancel/i.test(error) ? 'stopped' : 'failed', error };
		return { state: 'done', error: '' };
	}
	// Nothing runs for it any more, yet its reply never finished: Open WebUI stopped (restart) mid-run.
	if (childStatus === 'done' && loaded && last && last.done === false) {
		return { state: 'stopped', error: 'Interrupted before it finished.' };
	}
	if (childStatus === 'running' || (last && last.done === false)) return { state: 'running', error: '' };
	if (childStatus === 'done') return { state: 'done', error: '' };
	if (!loaded) return { state: dispatch.queued ? 'queued' : 'running', error: '' };
	return { state: 'running', error: '' };
}

/** Seconds the sub-agent has worked: from its first reply to now, or to its chat's last change once it is done. */
export function workedSeconds(
	messages: SubagentMessage[],
	now: number,
	running: boolean,
	chatUpdatedAt?: number | null
): number | null {
	const assistants = messages.filter((message) => message.role === 'assistant');
	const start = assistants[0]?.timestamp;
	if (!start) return null;
	// The run's own end: its last reply's, not the chat's (a later follow-up run changes the chat).
	const ended = assistants[assistants.length - 1]?.meta?.response_ended_at;
	const end = running ? now : typeof ended === 'number' ? ended : (chatUpdatedAt ?? 0);
	return end >= start ? Math.floor(end - start) : null;
}
