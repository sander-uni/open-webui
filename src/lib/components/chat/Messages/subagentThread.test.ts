import { describe, expect, it } from 'vitest';
import { buildOutputDisplayItems } from './structuredOutput';
import {
	countSteps,
	latestActivity,
	dispatchRunId,
	parseDispatch,
	parseSubagentArgs,
	plainLine,
	runMessages,
	runOutcome,
	subagentState,
	threadMessages,
	workedSeconds
} from './subagentThread';

const CHAT = '0f5b6c1e-2d3a-4b5c-8d9e-0a1b2c3d4e5f';
const result = (text: string) => ({
	type: 'function_call_output',
	call_id: 'c1',
	output: [{ type: 'input_text', text }]
});

describe('sub-agent threads', () => {
	it('gives each run of a continued sub-agent chat its own turns', () => {
		const msg = (id: string, role: string, meta?: Record<string, unknown>, extra = {}) => ({
			id,
			role,
			meta,
			done: true,
			...extra
		});
		const thread = [
			msg('a1', 'assistant'), // first run (deleg_1)
			msg('u2', 'user', { internal: true, type: 'message', delegation_id: 'deleg_1' }), // joined
			msg('a2', 'assistant'),
			msg('u3', 'user', { internal: true, type: 'message', delegation_id: 'deleg_2' }), // a later run
			msg('a3', 'assistant', undefined, { done: false })
		];
		const first = runMessages(thread, 'deleg_1', 'deleg_1');
		expect(first.messages.map((m) => m.id)).toEqual(['a1', 'u2', 'a2']);
		expect(first.latest).toBe(false);
		const second = runMessages(thread, 'deleg_2', 'deleg_1');
		expect(second.messages.map((m) => m.id)).toEqual(['u3', 'a3']);
		expect(second.latest).toBe(true);
		// a follow-up run that has not added its turn yet is the latest, with nothing to show
		expect(runMessages(thread, 'deleg_3', 'deleg_1')).toEqual({ messages: [], latest: true });
		// no run ids known (a waiting lead, an old result): the whole chat
		expect(runMessages(thread, '', 'deleg_1').messages).toHaveLength(5);
		// an earlier run is judged by its own replies, not by the chat's state
		expect(subagentState({ chatId: CHAT, queued: false, error: '' }, 'done', first.messages, true).state).toBe(
			'done'
		);
		expect(
			dispatchRunId(result(JSON.stringify({ status: 'joined', delegation_id: 'deleg_1', subagent_chat_id: CHAT })))
		).toBe('deleg_1');
		expect(dispatchRunId(result(`Subagent chat: ${CHAT}`))).toBe('');
	});

	it('reads a follow-up run that ended before its turn from the chat', () => {
		const runs = { deleg_2: { state: 'stopped' }, deleg_3: { state: 'failed', error: 'boom' } };
		expect(runOutcome(runs, 'deleg_2')).toEqual({ state: 'stopped', error: '' });
		expect(runOutcome(runs, 'deleg_3')).toEqual({ state: 'failed', error: 'boom' });
		expect(runOutcome(runs, 'deleg_1')).toBeNull();
		expect(runOutcome(null, 'deleg_2')).toBeNull();
		expect(runOutcome(runs, '')).toBeNull();
	});

	it('counts a run from its first reply to its own end', () => {
		const run = [
			{ id: 'u', role: 'user', timestamp: 1000 },
			{ id: 'a', role: 'assistant', timestamp: 1010, done: true, meta: { response_ended_at: 1025.4 } }
		];
		expect(workedSeconds(run, 5000, false, 4000)).toBe(15); // not the chat's later update
		expect(workedSeconds(run, 1030, true, 4000)).toBe(20);
	});

	it('shows a run as working between two of its turns', () => {
		const done = [{ id: 'a', role: 'assistant', done: true }];
		expect(subagentState({ chatId: CHAT, queued: false, error: '' }, 'running', done, true).state).toBe(
			'running'
		);
	});

	it('shows the first line of a reply without markdown marks', () => {
		expect(plainLine('Count: **16 primes** between 1000 and 1100.')).toBe('Count: 16 primes between 1000 and 1100.');
		expect(plainLine('\n## Result\nmore')).toBe('Result');
		expect(plainLine('- `run.py` changed')).toBe('run.py changed');
		expect(plainLine('1. my_file__init__.py stays')).toBe('my_file__init__.py stays');
	});

	it('reads title and task, also while the arguments still stream', () => {
		expect(
			parseSubagentArgs({ type: 'function_call', arguments: '{"task":"Do x","title":"Number 1"}' })
		).toEqual({ title: 'Number 1', task: 'Do x', followUp: false });
		expect(parseSubagentArgs({ type: 'function_call', arguments: '{"title":"Num' }).title).toBe('');
		expect(
			parseSubagentArgs({ type: 'function_call', arguments: '{"title":"Number 2","task":"Fact' })
		).toEqual({ title: 'Number 2', task: 'Fact', followUp: false });
		expect(parseSubagentArgs({ type: 'function_call', arguments: '{"task":"Only a task"}' }).title).toBe(
			'Only a task'
		);
		// a follow-up for a sub-agent (continue by id), also while its arguments still stream
		const id = '08be5137-0113-45bd-939e-fe2fc6407129';
		expect(
			parseSubagentArgs({ type: 'function_call', arguments: `{"task":"Count them","subagent_id":"${id}"}` })
				.followUp
		).toBe(true);
		expect(
			parseSubagentArgs({ type: 'function_call', arguments: `{"task":"Count","subagent_id":"${id.slice(0, 8)}` })
				.followUp
		).toBe(true);
		expect(
			parseSubagentArgs({ type: 'function_call', arguments: '{"task":"x","subagent_id":""}' }).followUp
		).toBe(false);
	});

	it('never breaks on arguments that are not an object (fork audit r6)', () => {
		for (const raw of ['null', '[1,2]', '7', '"text"']) {
			expect(parseSubagentArgs({ type: 'function_call', arguments: raw })).toEqual({
				title: '',
				task: '',
				followUp: false
			});
		}
		expect(parseSubagentArgs({ type: 'function_call', arguments: null as any }).task).toBe('');
	});

	it('gives every run of a merged follow-up message its turns (fork audit r6)', () => {
		const msg = (id: string, role: string, meta?: Record<string, unknown>) => ({ id, role, meta, done: true });
		const thread = [
			msg('a1', 'assistant'),
			msg('u2', 'user', { internal: true, type: 'message', delegation_ids: ['deleg_2', 'deleg_3'] }),
			msg('a2', 'assistant'),
			msg('u4', 'user', { internal: true, type: 'message', delegation_id: 'deleg_4' }),
			msg('a4', 'assistant')
		];
		for (const run of ['deleg_2', 'deleg_3']) {
			const got = runMessages(thread, run, 'deleg_1');
			expect(got.messages.map((m) => m.id)).toEqual(['u2', 'a2']);
			expect(got.latest).toBe(false); // a later run (deleg_4) took over: never stuck as the latest
		}
		expect(runMessages(thread, 'deleg_4', 'deleg_1').latest).toBe(true);
	});

	it('a report from its own sub-agent does not start a run of this chat (fork audit r7)', () => {
		const msg = (id: string, role: string, meta?: Record<string, unknown>) => ({ id, role, meta, done: true });
		const thread = [
			msg('a1', 'assistant'),
			msg('u2', 'user', { internal: true, type: 'message', delegation_id: 'deleg_2' }),
			msg('a2', 'assistant'),
			msg('r3', 'user', { internal: true, type: 'subagent', delegation_id: 'deleg_nested', subagent_chat_id: CHAT }),
			msg('a3', 'assistant', undefined)
		];
		const got = runMessages(thread, 'deleg_2', 'deleg_1');
		expect(got.messages.map((m) => m.id)).toEqual(['u2', 'a2', 'r3', 'a3']);
		expect(got.latest).toBe(true);
	});

	it('names the latest step even when a tool call has null arguments (fork audit r7)', () => {
		const messages = [
			{
				id: 'a1',
				role: 'assistant',
				done: false,
				output: [{ type: 'function_call', call_id: 'c1', name: 'run_command', arguments: 'null', status: 'in_progress' }]
			}
		];
		expect(() => latestActivity(messages as any)).not.toThrow();
	});

	it('finds the chat in background, queued, waiting and failed dispatches', () => {
		expect(
			parseDispatch(result(JSON.stringify({ status: 'dispatched', subagent_chat_id: CHAT })))
		).toEqual({ chatId: CHAT, queued: false, error: '' });
		expect(parseDispatch(result(JSON.stringify({ status: 'queued', subagent_chat_id: CHAT })))).toEqual({
			chatId: CHAT,
			queued: true,
			error: ''
		});
		expect(parseDispatch(result(`Subagent chat: ${CHAT}\n\nreport`)).chatId).toBe(CHAT);
		expect(parseDispatch(result('Error: sub-agents cannot delegate recursively.'))).toEqual({
			chatId: '',
			queued: false,
			error: 'Error: sub-agents cannot delegate recursively.'
		});
		expect(parseDispatch(undefined)).toEqual({ chatId: '', queued: false, error: '' });
	});

	it('follows the current branch and leaves the task out', () => {
		const history = {
			currentId: 'a2',
			messages: {
				u1: { id: 'u1', parentId: null, role: 'user', content: 'task' },
				a1: { id: 'a1', parentId: 'u1', role: 'assistant', output: [] },
				old: { id: 'old', parentId: 'u1', role: 'assistant', output: [] },
				u2: { id: 'u2', parentId: 'a1', role: 'user', content: 'from the lead' },
				a2: { id: 'a2', parentId: 'u2', role: 'assistant', output: [] }
			}
		};
		expect(threadMessages(history).map((message) => message.id)).toEqual(['a1', 'u2', 'a2']);
		expect(threadMessages(null)).toEqual([]);
	});

	it('names the latest step', () => {
		const running = [
			{
				id: 'a',
				role: 'assistant',
				done: false,
				output: [
					{ type: 'reasoning', content: [] },
					{ type: 'function_call', call_id: 'x', name: 'run_command', arguments: '{"command":"ls -la"}' }
				]
			}
		];
		expect(latestActivity(running)).toEqual({ kind: 'tool', text: 'run_command · ls -la' });
		expect(countSteps(running)).toBe(1);
		const thinking = [{ id: 'a', role: 'assistant', done: false, output: [{ type: 'reasoning' }] }];
		expect(latestActivity(thinking).kind).toBe('thinking');
		const answered = [
			{
				id: 'a',
				role: 'assistant',
				done: true,
				output: [{ type: 'message', content: [{ type: 'output_text', text: '\nResult: 42\nmore' }] }]
			}
		];
		expect(latestActivity(answered)).toEqual({ kind: 'text', text: 'Result: 42' });
	});

	it('takes queued and waiting from the children list, the rest from the reply', () => {
		const dispatch = { chatId: CHAT, queued: true, error: '' };
		expect(subagentState(dispatch, 'queued', [], true).state).toBe('queued');
		expect(subagentState(dispatch, undefined, [], false).state).toBe('queued');
		expect(subagentState(dispatch, 'waiting', [], true).state).toBe('waiting');
		// fork: paused while the lead runs a media job, also mid-reply
		expect(subagentState(dispatch, 'paused', [{ id: 'a', role: 'assistant', done: false }], true).state).toBe(
			'paused'
		);
		const live = [{ id: 'a', role: 'assistant', done: false }];
		expect(subagentState(dispatch, 'running', live, true).state).toBe('running');
		const done = [{ id: 'a', role: 'assistant', done: true }];
		// its run still works on it (a follow-up turn about to start); the end of the run updates the list at once
		expect(subagentState(dispatch, 'running', done, true).state).toBe('running');
		expect(subagentState(dispatch, 'done', done, true).state).toBe('done');
		const stopped = [{ id: 'a', role: 'assistant', done: true, error: { content: 'Sub-agent cancelled.' } }];
		expect(subagentState(dispatch, 'done', stopped, true)).toEqual({
			state: 'stopped',
			error: 'Sub-agent cancelled.'
		});
		expect(subagentState({ chatId: '', queued: false, error: '' }, undefined, [], false).state).toBe(
			'starting'
		);
		expect(subagentState({ chatId: '', queued: false, error: 'Error: x' }, undefined, [], false)).toEqual({
			state: 'failed',
			error: 'Error: x'
		});
	});

	it('counts worked seconds', () => {
		const messages = [{ id: 'a', role: 'assistant', timestamp: 100 }];
		expect(workedSeconds(messages, 130, true)).toBe(30);
		expect(workedSeconds(messages, 999, false, 160)).toBe(60);
		expect(workedSeconds([], 130, true)).toBeNull();
	});

	it('groups one turn of delegate_task calls into one list, apart from other tools', () => {
		const call = (id: string, name = 'delegate_task') => ({
			type: 'function_call',
			call_id: id,
			name,
			arguments: '{"task":"t"}',
			status: 'completed'
		});
		const items = buildOutputDisplayItems([
			call('d1'),
			call('d2'),
			call('d3'),
			{ ...result('{"status":"dispatched"}'), call_id: 'd1' },
			call('r1', 'read_file'),
			{ ...result('ok'), call_id: 'r1' },
			call('d4')
		]);
		const groups = items.filter((item) => item.type === 'subagents') as any[];
		expect(groups.map((group) => group.calls.map((entry: any) => entry.call.call_id))).toEqual([
			['d1', 'd2', 'd3'],
			['d4']
		]);
		expect(groups[0].calls[0].result?.call_id).toBe('d1');
		expect(items.some((item) => item.type !== 'subagents')).toBe(true);
	});

	it('shows an interrupted run as stopped once nothing runs for it', () => {
		const dispatch = { chatId: CHAT, queued: false, error: '' };
		const unfinished = [{ id: 'a', role: 'assistant', done: false }];
		expect(subagentState(dispatch, 'done', unfinished, true).state).toBe('stopped');
		expect(subagentState(dispatch, 'running', unfinished, true).state).toBe('running');
	});

	it('leaves a delegation waiting for approval to the normal tool block', () => {
		const items = buildOutputDisplayItems([
			{ type: 'function_call', call_id: 'p1', name: 'delegate_task', arguments: '{"task":"t"}', status: 'pending' }
		]);
		expect(items.some((item) => item.type === 'subagents')).toBe(false);
	});
});
