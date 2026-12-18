<script lang="ts">
	// fork: one sub-agent as a mini chat: a row with its state and latest step, opening to its live work.
	import { afterUpdate, getContext, onDestroy, onMount, tick } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { socket } from '$lib/stores';
	import { managerState } from '$lib/components/model-manager/state'; // fork: multi-chat slots
	import { stopTasksByChatId } from '$lib/apis';
	import { getChatById, type ChatChild } from '$lib/apis/chats';
	import type { AppLayoutContext } from '$lib/types';
	import Spinner from '$lib/components/common/Spinner.svelte';
	import ChevronDown from '$lib/components/icons/ChevronDown.svelte';
	import Check from '$lib/components/icons/Check.svelte';
	import XMark from '$lib/components/icons/XMark.svelte';
	import { applyResponseStreamEvent, getOutputText, type OutputItem } from './structuredOutput';
	import {
		countSteps,
		dispatchRunId,
		latestActivity,
		parseDispatch,
		parseSubagentArgs,
		runMessages,
		runOutcome,
		subagentState,
		threadMessages,
		workedSeconds,
		type SubagentMessage,
		type SubagentState
	} from './subagentThread';

	const i18n = getContext<any>('i18n');
	const appLayout = getContext<AppLayoutContext | undefined>('appLayout');

	export let call: OutputItem;
	export let result: OutputItem | undefined = undefined;
	export let child: ChatChild | null = null;
	export let now = Date.now() / 1000;
	export let compactPreview = false;
	export let onState: (state: SubagentState) => void = () => {};

	let expanded = false;
	let showTask = false;
	let history: { messages: Record<string, SubagentMessage>; currentId: string | null } | null = null;
	let chatUpdatedAt: number | null = null;
	let chatTitle = ''; // the sub-agent's own title: a follow-up card shows it
	let firstRunId = ''; // the delegation id of the chat's first run (a follow-up run has its own)
	let runs: unknown = null; // the chat's meta.runs: follow-up runs that ended before their turn
	let loaded = false;
	let missing = false; // the chat is gone (deleted)
	let stopping = false;
	let Renderer: any = null; // StructuredOutputRenderer, imported when first opened (it renders this component)
	let scroller: HTMLDivElement | null = null;
	let stick = true;

	$: args = parseSubagentArgs(call);
	$: title = (args.followUp && chatTitle) || args.title;
	$: dispatch = parseDispatch(result);
	$: chatId = dispatch.chatId;
	// This card's run only: a chat continued later has more runs, each with its own card.
	$: run = runMessages(threadMessages(history), dispatchRunId(result), firstRunId);
	$: messages = run.messages;
	$: outcome = runOutcome(runs, dispatchRunId(result));
	$: ({ state, error } = missing
		? { state: 'failed' as SubagentState, error: $i18n.t('This sub-agent chat no longer exists.') }
		: (outcome ?? subagentState(dispatch, run.latest ? child?.status : 'done', messages, loaded)));
	$: busy = state === 'running' || state === 'queued' || state === 'paused' || state === 'starting';
	// fork (multi-chat slots): its reply waits in the model manager's line for a free slot (the owner's chats first)
	$: lastReplyId = [...messages].reverse().find((message) => message.role === 'assistant')?.id ?? '';
	// fork (mixed sub-agents): or waits while a media job (another chat's too) or a load has the GPU (modelmgr 0.29.0)
	$: waitWhy =
		state === 'running' && !!lastReplyId
			? (($managerState?.waits ?? []).find((e) => e?.message === lastReplyId)?.why ?? '')
			: '';
	$: slotWaiting =
		(state === 'running' &&
			!!lastReplyId &&
			($managerState?.slot_wait ?? []).some((e) => e?.message === lastReplyId)) ||
		waitWhy === 'media' ||
		waitWhy === 'load';
	$: shownState = (slotWaiting ? 'queued' : state) as SubagentState;
	$: onState(shownState); // r1 Gemini #4: the group header counts what the rows show
	$: activity = latestActivity(messages);
	$: steps = countSteps(messages);
	$: seconds = workedSeconds(messages, now, state === 'running', chatUpdatedAt);
	$: replies = messages.filter((message) => message.role === 'assistant' || message.role === 'user');

	const formatSeconds = (value: number | null) => {
		if (value === null) return '';
		if (value < 60) return `${value}s`;
		const minutes = Math.floor(value / 60);
		return minutes < 60 ? `${minutes}m ${value % 60}s` : `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
	};

	let loading = false;
	let again = false;
	const load = async () => {
		const id = chatId;
		if (!id) return;
		if (loading) {
			again = true;
			return;
		}
		loading = true;
		try {
			let gone = false;
			const chat = await getChatById(localStorage.token, id).catch((err) => {
				gone = /not found|could not find/i.test(`${err?.detail ?? err ?? ''}`); // 404, not a network error
				return null;
			});
			if (id === chatId && chat) {
				history = chat.chat?.history ?? null;
				chatUpdatedAt = typeof chat.updated_at === 'number' ? chat.updated_at : null;
				chatTitle = typeof chat.title === 'string' ? chat.title : '';
				firstRunId = typeof chat.meta?.delegation_id === 'string' ? chat.meta.delegation_id : '';
				runs = chat.meta?.runs ?? null;
				loaded = true;
				missing = false;
			} else if (id === chatId && gone) {
				missing = true;
				loaded = true;
			}
		} finally {
			loading = false;
			if (again) {
				again = false;
				load();
			}
		}
	};

	let loadedFor = '';
	$: if (chatId && chatId !== loadedFor) {
		loadedFor = chatId;
		history = null;
		loaded = false;
		missing = false;
		load();
	}
	// The chat's children list says when it starts, ends or waits for the user: read it again then, unless the
	// thread already shows that (its own events usually got there first).
	let lastStatus = '';
	$: if (child?.status && child.status !== lastStatus) {
		const changed = lastStatus !== '';
		lastStatus = child.status;
		const shownDone = messages.length > 0 && messages[messages.length - 1].done !== false;
		if (changed && !(child.status === 'done' && shownDone)) load();
	}

	const onEvent = (event: any) => {
		if (!chatId || event?.chat_id !== chatId) return;
		const type = event?.data?.type;
		const data = event?.data?.data ?? {};
		if (!loaded) {
			// the first read is under way and brings the latest state; one that failed (network) reads again
			if (!loading) load();
			return;
		}
		const known = !!(history && event.message_id && history.messages[event.message_id]);
		if (type === 'response:completion' && known && history) {
			// streaming deltas between the snapshots
			const message = history.messages[event.message_id];
			message.output = applyResponseStreamEvent(message.output ?? [], data);
			if (data?.type === 'response.completed' || String(data?.type ?? '').endsWith('.done')) {
				message.content = getOutputText(message.output) || message.content;
			}
			history = history;
			return;
		}
		if (type === 'chat:completion' && known && history) {
			const message = history.messages[event.message_id];
			if (Array.isArray(data.output)) {
				message.output = data.output;
				message.content = getOutputText(data.output);
			}
			if (data.done) message.done = true;
			if (data.error) message.error = data.error;
			history = history;
			chatUpdatedAt = Date.now() / 1000;
		} else if (
			['chat:completion', 'response:completion', 'chat:active', 'chat:reload', 'chat:message:error',
				'chat:tasks:cancel'].includes(type)
		) {
			load(); // a reply this thread has not seen yet, or the run ended
		}
	};

	onMount(() => $socket?.on('events', onEvent));
	onDestroy(() => $socket?.off('events', onEvent));

	const toggle = async () => {
		expanded = !expanded;
		if (expanded && !loaded && !loading) load(); // fork audit r6 (Gemini): its first read failed
		if (expanded && !Renderer) {
			Renderer = (await import('./StructuredOutputRenderer.svelte')).default;
		}
		if (expanded) {
			stick = true;
			await tick();
			if (scroller) scroller.scrollTop = scroller.scrollHeight;
		}
	};

	const onScroll = () => {
		if (!scroller) return;
		stick = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 40;
	};

	afterUpdate(() => {
		if (expanded && stick && scroller && busy) scroller.scrollTop = scroller.scrollHeight;
	});

	const stop = async () => {
		if (!chatId || stopping) return;
		stopping = true;
		try {
			await stopTasksByChatId(localStorage.token, chatId);
		} catch (err) {
			toast.error(`${err}`);
		} finally {
			stopping = false;
			load();
		}
	};

	const open = () => {
		if (chatId) appLayout?.openPageTab?.({ href: `/c/${chatId}`, label: title || 'Sub-agent' });
	};

	const stateLabel = (state: SubagentState) =>
		({
			starting: $i18n.t('Starting'),
			queued: $i18n.t('Waiting for a free slot'),
			paused: $i18n.t('Paused for a media job'),
			running: $i18n.t('Working'),
			waiting: $i18n.t('Waiting for your answer'),
			done: $i18n.t('Done'),
			failed: $i18n.t('Failed'),
			stopped: $i18n.t('Stopped')
		})[state];

	$: activityText =
		shownState === 'queued' && waitWhy === 'media'
			? $i18n.t('Waiting: a media job has the GPU')
			: shownState === 'queued' && waitWhy === 'load'
				? $i18n.t('Waiting for the model to load')
				: shownState === 'queued' || state === 'paused'
			? stateLabel(shownState)
			: state === 'failed' || state === 'stopped'
				? error || stateLabel(state)
				: activity.kind === 'thinking'
					? $i18n.t('Thinking…')
					: activity.text || (busy ? stateLabel(state) : '');
</script>

<div
	class="subagent-thread w-full min-w-0 {compactPreview ? 'text-xs' : 'text-[0.90625rem]'}"
	data-state={shownState}
	data-chat-id={chatId}
>
	<button
		type="button"
		class="flex w-full min-w-0 min-h-8 items-center gap-2 rounded-lg px-1 -mx-1 text-left text-base-600 transition hover:bg-base-50 dark:text-base-300 dark:hover:bg-base-850"
		aria-expanded={expanded}
		on:click={toggle}
	>
		<span class="flex size-4 shrink-0 items-center justify-center" aria-label={stateLabel(shownState)}>
			{#if shownState === 'running' || shownState === 'starting'}
				<Spinner className="size-3.5" />
			{:else if shownState === 'queued'}
				<span class="size-2 rounded-full border border-base-400 dark:border-base-500"></span>
			{:else if state === 'waiting'}
				<span class="size-2 rounded-full bg-yellow-500"></span>
			{:else if state === 'done'}
				<Check className="size-3.5 text-green-600 dark:text-green-500" strokeWidth="2.5" />
			{:else if state === 'failed'}
				<XMark className="size-3.5 text-red-600 dark:text-red-500" strokeWidth="2.5" />
			{:else}
				<span class="size-2 rounded-sm bg-base-400 dark:bg-base-500"></span>
			{/if}
		</span>
		<span dir="auto" class="shrink-0 max-w-[45%] truncate font-medium">{title || $i18n.t('Sub-agent')}</span>
		{#if args.followUp}
			<span class="shrink-0 text-xs text-base-400 dark:text-base-500">{$i18n.t('follow-up')}</span>
		{/if}
		<span dir="auto" class="min-w-0 flex-1 truncate text-base-400 dark:text-base-500">{activityText}</span>
		{#if steps}
			<span class="hidden shrink-0 text-xs tabular-nums text-base-400 dark:text-base-500 sm:inline"
				>{steps === 1 ? $i18n.t('1 step') : $i18n.t('{{COUNT}} steps', { COUNT: steps })}</span
			>
		{/if}
		{#if seconds !== null}
			<span class="shrink-0 text-xs tabular-nums text-base-400 dark:text-base-500">{formatSeconds(seconds)}</span>
		{/if}
		<ChevronDown
			strokeWidth="3"
			className="size-3 shrink-0 text-base-400 transition {expanded ? 'rotate-180' : ''}"
		/>
	</button>

	{#if expanded}
		<div class="mb-2 ml-2 border-l border-base-100 pl-3 dark:border-base-800">
			{#if args.task}
				<button
					type="button"
					class="block w-full py-1 text-left text-xs text-base-500 dark:text-base-400"
					on:click={() => (showTask = !showTask)}
				>
					<span class="font-medium">{$i18n.t('Task')}:</span>
					<span dir="auto" class="whitespace-pre-wrap break-words {showTask ? '' : 'line-clamp-2'}"
						>{args.task}</span
					>
				</button>
			{/if}

			<div
				bind:this={scroller}
				on:scroll={onScroll}
				class="subagent-thread-body max-h-[28rem] overflow-y-auto overscroll-contain pr-1"
			>
				{#if !chatId}
					<div class="py-1 text-xs text-base-400">
						{dispatch.error || stateLabel(state)}
					</div>
				{:else if !loaded}
					<div class="flex items-center gap-2 py-1 text-xs text-base-400">
						<Spinner className="size-3" />{$i18n.t('Loading')}
					</div>
				{:else if !replies.length || (replies.length === 1 && !(replies[0].output ?? []).length && !replies[0].content)}
					<div class="py-1 text-xs text-base-400">{stateLabel(state)}</div>
				{:else}
					{#each replies as message (message.id)}
						{#if message.role === 'user'}
							<div
								dir="auto"
								class="my-1 rounded-lg bg-base-50 px-2 py-1 text-xs whitespace-pre-wrap break-words text-base-600 dark:bg-base-850 dark:text-base-300"
							>
								{typeof message.content === 'string' ? message.content : ''}
							</div>
						{:else if Renderer}
							<svelte:component
								this={Renderer}
								id={`subagent-${chatId}-${message.id}`}
								{chatId}
								messageId={message.id}
								output={message.output ?? []}
								done={message.done !== false}
								compactPreview={true}
							/>
							{#if message.error && message.done !== false}
								<div class="py-1 text-xs text-red-600 dark:text-red-400">
									{typeof message.error === 'string' ? message.error : String((message.error as any)?.content ?? '')}
								</div>
							{/if}
						{/if}
					{/each}
				{/if}
			</div>

			<div class="flex items-center gap-3 pt-1 text-xs text-base-400 dark:text-base-500">
				{#if chatId && busy}
					<button
						type="button"
						class="min-h-7 hover:text-base-700 dark:hover:text-base-200 disabled:opacity-50"
						disabled={stopping}
						on:click={stop}>{$i18n.t('Stop')}</button
					>
				{/if}
				{#if chatId && appLayout?.openPageTab}
					<button
						type="button"
						class="min-h-7 hover:text-base-700 dark:hover:text-base-200"
						on:click={open}>{$i18n.t('Open thread')}</button
					>
				{/if}
			</div>
		</div>
	{/if}
</div>
