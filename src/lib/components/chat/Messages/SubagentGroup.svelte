<script lang="ts">
	// fork: the sub-agents one reply started, each as a live thread (the Claude app's mini chats).
	import { getContext, onDestroy, onMount } from 'svelte';
	import { socket } from '$lib/stores';
	import { getChatChildren, type ChatChild } from '$lib/apis/chats';
	import SubagentThread from './SubagentThread.svelte';
	import { parseDispatch, type SubagentState } from './subagentThread';
	import type { OutputItem } from './structuredOutput';

	const i18n = getContext<any>('i18n');

	export let calls: { call: OutputItem; result?: OutputItem }[] = [];
	export let parentChatId = '';
	export let compactPreview = false;

	let children: Record<string, ChatChild> = {};
	let states: Record<string, SubagentState> = {};
	let now = Date.now() / 1000;
	let loading = false;
	let again = false;

	$: chatIds = calls.map(({ result }) => parseDispatch(result).chatId);
	$: counts = calls.reduce(
		(total, { call }) => {
			const state = states[call.call_id ?? call.id ?? ''] ?? 'starting';
			total[state] = (total[state] ?? 0) + 1;
			return total;
		},
		{} as Record<string, number>
	);
	$: active =
		(counts.running ?? 0) +
		(counts.queued ?? 0) +
		(counts.paused ?? 0) +
		(counts.starting ?? 0) +
		(counts.waiting ?? 0);

	const load = async () => {
		if (!parentChatId || !chatIds.some(Boolean)) return;
		if (loading) {
			again = true;
			return;
		}
		loading = true;
		try {
			const list = await getChatChildren(localStorage.token, parentChatId).catch(() => null);
			if (list) children = Object.fromEntries(list.map((child) => [child.id, child]));
		} finally {
			loading = false;
			if (again) {
				again = false;
				load();
			}
		}
	};

	let loadedFor = '';
	$: if (chatIds.filter(Boolean).join(',') !== loadedFor) {
		loadedFor = chatIds.filter(Boolean).join(',');
		load();
	}

	const onEvent = (event: any) => {
		const type = event?.data?.type;
		if (event?.chat_id === parentChatId && ['chat:children', 'chat:active', 'chat:reload'].includes(type)) {
			load();
		} else if (type === 'chat:active' && chatIds.includes(event?.chat_id)) {
			load();
		}
	};

	// The clock, and the children's status while any runs (a queued one says nothing when it starts).
	let ticks = 0;
	const interval = setInterval(() => {
		if (!active) return; // nothing runs: no clock, no polling
		now = Date.now() / 1000;
		ticks += 1;
		if (!document.hidden && ticks % 3 === 0) load();
	}, 1000);

	onMount(() => $socket?.on('events', onEvent));
	onDestroy(() => {
		clearInterval(interval);
		$socket?.off('events', onEvent);
	});

	const summary = (counts: Record<string, number>) =>
		[
			['running', $i18n.t('running')],
			['queued', $i18n.t('queued')],
			['paused', $i18n.t('paused for a media job')],
			['waiting', $i18n.t('waiting for you')],
			['done', $i18n.t('done')],
			['failed', $i18n.t('failed')],
			['stopped', $i18n.t('stopped')]
		]
			.filter(([state]) => counts[state])
			.map(([state, label]) => `${counts[state]} ${label}`)
			.join(' · ');
</script>

<div class="subagent-group w-full min-w-0 my-1" data-subagents={calls.length}>
	{#if calls.length > 1}
		<div class="flex items-center gap-2 py-0.5 text-xs text-base-500 dark:text-base-400">
			<span class="font-medium text-base-600 dark:text-base-300"
				>{$i18n.t('{{COUNT}} sub-agents', { COUNT: calls.length })}</span
			>
			<span class="truncate tabular-nums">{summary(counts)}</span>
		</div>
	{/if}
	<div class="flex flex-col">
		{#each calls as { call, result }, index (call.call_id ?? call.id ?? index)}
			<SubagentThread
				{call}
				{result}
				child={children[chatIds[index]] ?? null}
				{now}
				{compactPreview}
				onState={(state) => (states = { ...states, [call.call_id ?? call.id ?? '']: state })}
			/>
		{/each}
	</div>
</div>
