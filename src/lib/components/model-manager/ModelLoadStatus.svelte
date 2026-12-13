<script lang="ts">
	// Fork addition, round 4: same manager presentation in picker and waiting reply.
	// It is mounted under every reply that has no text yet, for every model (cloud ones too),
	// so it draws nothing unless the manager has something to say about this model.
	import { toast } from 'svelte-sonner';
	import { settings, user } from '$lib/stores';
	import { getChatContext } from '$lib/components/chat/context';
	// fork on 0.13.5: the enclosing chat's models (side tabs keep their own copy)
	const { models } = getChatContext();
	import { cancelManagedLoad, loadManagedModel } from '$lib/apis/model-manager';
	import OperationPlan from './OperationPlan.svelte';
	import {
		knownManagedId,
		managedId,
		managerState,
		managerConnection,
		refreshManagerState
	} from './state';
	export let modelId = '';
	export let inline = false;
	export let messageId = ''; // fork (multi-chat slots): this reply's place in the line for a free slot
	let acting = false;
	$: model = ($models ?? []).find((m) => m.id === modelId) ?? { id: modelId };
	$: state = $managerState;
	$: id = managedId(model, state);
	// While the service can't be reached, only models it managed before get the notice.
	$: offlineId = $managerConnection === 'offline' ? knownManagedId(model) : null;
	$: view = id ? state?.ux?.models?.[id] : null;
	// modelmgr 0.12.0: a toolbox model has its own slot; the 5090's operation is not about it
	$: toolbox = view?.engine === 'toolbox';
	$: op = !toolbox && state?.ux?.operation?.outcome === 'running' ? state.ux.operation : null;
	$: admin = $user?.role === 'admin';
	$: error = view?.error;
	// 0.3.2: the input row only appears while the model is not ready (the stats next to the
	// model name cover a ready one); the under-reply card only while something is happening.
	$: show = !!id && !!view && (!!op || !!error || !!view.waiting || (!inline && !ready));
	$: ready =
		!!id &&
		(toolbox
			? state?.toolbox_slot?.phase === 'ready' && state?.toolbox_slot?.model === id
			: state?.phase === 'ready' && state?.model === id);
	$: gpuLoading = !toolbox && state?.phase === 'loading';
	$: legacy = !!id && !!state && !state.ux && !inline;
	// fork (multi-chat slots): this reply waits for a free slot on the loaded model (modelmgr 0.25.0)
	$: slotWait =
		inline && messageId && !offlineId
			? (state?.slot_wait ?? []).find((e) => e?.message === messageId && e?.kind !== 'task')
			: null;
	$: slotText = slotWait ? slotWaitText(slotWait.position, state?.slots ?? 0, state?.running ?? {}) : '';
	// fork (mixed sub-agents): a reply nobody typed waits for its model (it never switches models), or for a media job
	$: parked =
		inline && messageId && !offlineId && !slotWait
			? (state?.waits ?? []).find(
					(e) => e?.message === messageId && e?.kind !== 'task' && (e?.why === 'parked' || e?.why === 'media')
				)
			: null;
	// r2 Gemini #5: the other text model it waits for, as the model manager decides it (not ComfyUI, not itself)
	$: onGpu =
		[
			state?.phase === 'loading' ? state?.target : state?.phase === 'ready' ? state?.model : null,
			state?.switch_to,
			state?.pin_away
		].find((m) => !!m && m !== 'comfyui' && m !== id) ?? '';
	$: parkedText = !parked
		? ''
		: parked.why === 'media'
			? 'Waiting: a media job has the GPU. This reply starts by itself after it.'
			: `Waiting for ${model?.name ?? id}: ${onGpu || 'another model'} is on the GPU (chosen in another chat). This reply never switches models; it starts by itself when ${model?.name ?? id} is back or the GPU is free.`;
	$: visible = !!offlineId || show || legacy || !!slotWait || !!parked;
	const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;
	const slotWaitText = (position: number, slots: number, running: Record<string, number>) => {
		const parts = [
			running.chat ? plural(running.chat, 'chat') : '',
			running.subagent ? plural(running.subagent, 'sub-agent') : '',
			running.task ? plural(running.task, 'background task') : ''
		].filter(Boolean);
		const who = parts.length ? ` (${parts.join(', ')})` : '';
		const place = position <= 1 ? 'next in line' : `number ${position} in line`;
		return `Waiting for a free slot: ${slots ? `all ${plural(slots, 'slot')} busy` : 'all slots busy'}${who}. This reply is ${place} and starts by itself.`;
	};
	const act = async (fn: () => Promise<unknown>) => {
		if (acting) return;
		acting = true;
		try {
			await fn();
			refreshManagerState();
		} catch {
			toast.error('The action did not finish. Check the Model Manager status before trying again.');
		} finally {
			acting = false;
		}
	};
	const cancel = () => {
		if (window.confirm(state?.ux?.cancel_help ?? 'Cancel loading for everyone waiting for this model?')) {
			act(() => cancelManagedLoad(localStorage.token));
		}
	};
	// min-h-8: a usable touch target on iOS.
	const btn =
		'min-h-8 rounded-lg border border-base-200/70 px-2.5 py-1 text-xs disabled:opacity-50 dark:border-white/[0.08]';
	// Fork: the log is a debugging aid. Off (default): it only appears after a failure,
	// behind a closed toggle; Settings > Interface > "Show model loading details" opens it again.
	$: showDetails = $settings?.showModelLoadDetails ?? false;
	$: tech = showDetails || error ? [state?.detail, state?.log_tail].filter(Boolean).join('\n') : '';
	$: offlineHelp = admin
		? 'Check your connection, then open Admin Settings > Model Manager and check the launcher.'
		: 'Check your connection and try again in a minute. If this continues, ask the admin.';
</script>

<!-- The live region stays mounted (and unstyled while empty) so changes are announced. -->
{#if inline}
	<div
		class={visible
			? 'my-2 min-w-0 max-w-full break-words rounded-xl border border-base-200 p-3 text-xs text-base-600 dark:border-base-700 dark:text-base-300'
			: ''}
	>
		<div role="status" aria-live="polite" aria-atomic="true">
			{#if offlineId}
				<p>The model service is not reachable. Progress cannot be checked; an existing load may still be running.</p>
				<p>{offlineHelp}</p>
			{:else if slotWait}
				<p>{slotText}</p>
			{:else if parked}
				<p>{parkedText}</p>
			{:else if show && (!op || op.model !== id) && !error}
				<p class="font-medium">{view.primary}</p>
				<p>{admin ? (view.admin_why ?? view.why) : view.why}</p>
			{/if}
		</div>
		{#if !offlineId && show}
			{#if op || error}
				<OperationPlan operation={op} problem={error} {admin} technical={tech} technicalOpen={showDetails} showSteps={false} />
			{/if}
			{#if op || view.waiting}
				<p class="mt-1">{state?.ux?.waiting_action}</p>
				{#if !admin}<p>Only an admin can cancel shared preparation. You can stop waiting in this chat.</p>{/if}
			{/if}
			{#if admin && gpuLoading}
				<div class="mt-1 flex flex-wrap gap-2">
					<button type="button" class={btn} disabled={acting || !state?.ux?.actions?.can_cancel} on:click={cancel}
						>Cancel loading for everyone</button
					>
				</div>
			{/if}
		{/if}
		{#if offlineId}
			<button type="button" class="mt-1 {btn}" on:click={refreshManagerState}>Check again</button>
		{/if}
	</div>
{:else}
	{#snippet actions()}
		{#if show && admin && (gpuLoading || !ready)}
			<div class="flex shrink-0 flex-wrap gap-2">
				{#if gpuLoading}
					<button type="button" class={btn} disabled={acting || !state?.ux?.actions?.can_cancel} on:click={cancel}
						>Cancel loading for everyone</button
					>
				{/if}
				<!-- Not while this same model is already being prepared. Disabled when refused;
				     the reason is the status text. -->
				{#if !ready && op?.model !== id}
					<button
						type="button"
						class={btn}
						disabled={acting || !view.can_load}
						on:click={() => act(() => loadManagedModel(localStorage.token, id ?? ''))}
						>{error ? 'Retry preparation' : 'Prepare now'}</button
					>
				{/if}
			</div>
		{/if}
	{/snippet}
	<!-- fork, 0.12 layout: compact row inside the chat input. The parent sets @container, so
	     "narrow" means the input itself is narrow: a phone, or the Files panel taking width.
	     The height cap keeps a long plan from covering the input on a phone keyboard. -->
	<div
		class={visible
			? 'min-w-0 max-w-full max-h-[30dvh] overflow-y-auto overscroll-contain break-words pt-1.5 pb-0.5 text-left text-xs text-base-600 @2xl:max-h-[40dvh] dark:text-base-300'
			: ''}
	>
		<div class="flex flex-wrap items-start gap-x-3 gap-y-1">
			<div class="min-w-0 flex-1 basis-56" role="status" aria-live="polite" aria-atomic="true">
				{#if offlineId}
					<p class="font-medium">The model service is not reachable.</p>
					<p>Progress cannot be checked; an existing load may still be running. {offlineHelp}</p>
				{:else if show && (!op || op.model !== id) && !error}
					<p class="font-medium">{view.primary}</p>
				{/if}
			</div>
			{#if offlineId}
				<button type="button" class={btn} on:click={refreshManagerState}>Check again</button>
			{:else if !op && !error}
				{@render actions()}
			{/if}
		</div>
		{#if !offlineId && show}
			{#if op || error}
				<OperationPlan operation={op} problem={error} {admin} technical={tech} technicalOpen={showDetails} showSteps={false} />
			{/if}
			{#if op || view.waiting}
				<p class="mt-1">{state?.ux?.waiting_action}</p>
				{#if !admin}<p>Only an admin can cancel shared preparation. You can stop waiting in this chat.</p>{/if}
			{/if}
			{#if op || error}<div class="mt-1.5">{@render actions()}</div>{/if}
		{:else if !offlineId && legacy}
			<p>The model manager needs an update to show preparation steps. Ask the admin.</p>
		{/if}
	</div>
{/if}
