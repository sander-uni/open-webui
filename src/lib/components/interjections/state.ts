// Fork addition (0.3.3, reworked 0.3.5): messages the user sends while an agent reply runs
// ("interjections"). The backend delivers them at the model's next step; this tracks them in the
// browser until they show up in the reply's output, or the reply ends without a next step (then
// they come back to the input box).
//
// 0.3.5 (review C3, C4, C7, C19): the server is the record. It keeps waiting messages through an
// ask_user/approval pause and keeps undelivered ones ("returned") until the browser takes them
// back, so a reload no longer loses them: syncInterjections reads them when a chat opens.
import { get, writable } from 'svelte/store';
import {
	ackReturnedInterjections,
	addInterjection,
	getChatInterjectionState,
	getInterjectionState,
	removeInterjection,
	REPEAT_DONE,
	UncertainSend,
	type InterjectionItem
} from '$lib/apis/interjections';

export type PendingInterjection = {
	id: string;
	chatId: string;
	messageId: string;
	text: string;
	files: any[];
	reason?: 'not_delivered' | 'withdrawn' | 'not_sent';
	/** the server keeps it until acknowledged */
	serverHeld?: boolean;
};

/** Waiting for the model's next step, per chat. */
export const pendingInterjections = writable<Record<string, PendingInterjection[]>>({});
/** Messages that came back because the reply ended first; the input box picks them up. */
export const returnedInterjections = writable<Record<string, PendingInterjection[]>>({});

/** Text of a temporary chat's file is sent along (it was never uploaded); bounded. */
const INLINE_TEXT_LIMIT = 1_000_000;

const inlineText = (f: any): string | undefined =>
	typeof f?.content === 'string'
		? f.content
		: typeof f?.file?.data?.content === 'string'
			? f.file.data.content
			: undefined;

/** The parts of an attached file the backend needs (never the whole upload record). */
const fileRef = (f: any) => ({
	type: f?.type,
	id: f?.id ?? null,
	name: f?.name ?? f?.file?.meta?.name ?? '',
	content_type: f?.content_type ?? f?.file?.meta?.content_type ?? '',
	...(f?.type === 'filesystem' ? { path: f?.path ?? f?.url ?? f?.id } : {}),
	...(f?.type === 'image' && typeof f?.url === 'string' && f.url.startsWith('data:') ? { url: f.url } : {}),
	// 0.3.5 (review C5): a temporary chat keeps a text file's content in the browser only;
	// fork on 0.13.5 (merge review): a web page's text sits in file.data.content
	...(f?.type === 'text' && inlineText(f) !== undefined
		? { content: (inlineText(f) ?? '').slice(0, INLINE_TEXT_LIMIT) }
		: {})
});

export const isDirectAttachment = (file: File) =>
	file.type.startsWith('image/') ||
	file.type.startsWith('text/') ||
	/\.(txt|md|markdown|rst|log|csv|tsv|json|jsonl|ya?ml|toml|ini|cfg|conf|env|xml|html?|css|scss|[cm]?js|tsx?|jsx|svelte|vue|py|pyi|ipynb|sh|bash|zsh|ps1|bat|c|h|cc|cpp|hpp|cs|java|kt|go|rs|rb|php|pl|lua|r|sql|swift|dart|scala|gradle|cmake|mk|glsl|hlsl|wgsl|obj|mtl|diff|patch)$/i.test(
		file.name
	) ||
	/^(dockerfile|makefile)$/i.test(file.name);

export const acceptsInterjections = async (chatId: string, messageId: string) => {
	if (!chatId || !messageId) return false;
	try {
		return (await getInterjectionState(localStorage.token, chatId, messageId)).accepting;
	} catch {
		return false;
	}
};

// The latest history seen per chat, so a new message can be reconciled at once (review C7).
const lastHistory: Record<string, any> = {};
// fork audit r6 (Sol): the latest history of the few chats seen last and of every chat with messages in flight;
// every other one is let go (a full history of each visited chat stayed in memory until a reload)
const LAST_HISTORY_KEEP = 3;
const rememberHistory = (chatId: string, history: any) => {
	delete lastHistory[chatId];
	lastHistory[chatId] = history; // newest last
	const ids = Object.keys(lastHistory);
	let extra = ids.length - LAST_HISTORY_KEEP;
	if (extra <= 0) return;
	const pending = get(pendingInterjections);
	const returned = get(returnedInterjections);
	for (const id of ids) {
		if (extra <= 0) break;
		if (id === chatId || pending[id]?.length || returned[id]?.length) continue;
		delete lastHistory[id];
		extra--;
	}
};

/**
 * Send a message to the running reply. Waits (up to two minutes) for attachments that are
 * still uploading. Returns false when the reply takes no message, so the caller can fall back
 * to Open WebUI's own queue (chats without tools). Throws a readable text when it could not be
 * sent (the caller keeps the message); `checked` skips the accepting check already made.
 */
export const sendInterjection = async (
	chatId: string,
	messageId: string,
	text: string,
	files: any[],
	checked = false,
	clientId?: string
): Promise<boolean> => {
	if (!chatId || !messageId) return false;
	if (!checked && !(await acceptsInterjections(chatId, messageId))) return false;
	const end = Date.now() + 120_000;
	while (files.some((f) => f?.status === 'uploading') && Date.now() < end) {
		await new Promise((r) => setTimeout(r, 300));
	}
	if (files.some((f) => ['uploading', 'error'].includes(f?.status))) {
		throw 'An attachment did not finish uploading. Remove it or try again.';
	}
	const usable = files.filter(
		(f) => f && (f.id || f.url || f.path || (f.type === 'text' && inlineText(f) !== undefined))
	);
	// merge review r12: a lost answer is asked about again a few times with the same id (the server knows a
	// repeat); still no answer -> UncertainSend for the caller (the message may have reached the reply)
	let id: string | null = null;
	for (let attempt = 0; ; attempt++) {
		try {
			id = await addInterjection(localStorage.token, chatId, messageId, text, usable.map(fileRef), clientId);
			break;
		} catch (e) {
			if (!(e instanceof UncertainSend) || !clientId || attempt >= 3) throw e;
			await new Promise((r) => setTimeout(r, 1000 * 2 ** attempt));
		}
	}
	if (id === REPEAT_DONE) return true;
	if (!id) return false;
	const shownId = id;
	const backHere = new Set((get(returnedInterjections)[chatId] ?? []).map((i) => i.id));
	pendingInterjections.update((all) =>
		// merge review r11: a repeated send names one already shown (r12: or taken back meanwhile)
		(all[chatId] ?? []).some((p) => p.id === shownId) || taken.has(shownId) || backHere.has(shownId)
			? all
			: { ...all, [chatId]: [...(all[chatId] ?? []), { id: shownId, chatId, messageId, text, files: usable }] }
	);
	// The reply may have delivered it or ended while the request was on its way (review C7).
	if (lastHistory[chatId]) trackInterjections(chatId, lastHistory[chatId]);
	return true;
};

export const withdrawInterjection = async (item: PendingInterjection) => {
	const removed = await removeInterjection(localStorage.token, item.chatId, item.messageId, item.id).catch(
		() => false
	);
	if (removed) {
		pendingInterjections.update((all) => ({
			...all,
			[item.chatId]: (all[item.chatId] ?? []).filter((p) => p.id !== item.id)
		}));
		addReturned(item.chatId, [{ ...item, reason: 'withdrawn' }]);
	} else if (lastHistory[item.chatId]) {
		// merge review (Gemini 013): delivered or the reply ended: settle it from the server's record
		syncInterjections(item.chatId, lastHistory[item.chatId]);
	}
	return removed;
};

/** merge review (Gemini 013): ids the input box already took back; never restored a second time. */
const taken = new Set<string>();
/** Tests only: start from a clean browser (ids are unique in real use). */
export const resetInterjectionMemory = () => {
	taken.clear();
	settleRetries.clear();
	for (const timer of settleTimers.values()) clearTimeout(timer);
	settleTimers.clear();
};
const remember = (id: string) => {
	taken.add(id);
	if (taken.size > 1000) taken.delete(taken.values().next().value as string);
};

/** Put messages back for the input box; each id once. */
const addReturned = (chatId: string, items: PendingInterjection[]) => {
	if (!items.length) return;
	returnedInterjections.update((all) => {
		const have = new Set((all[chatId] ?? []).map((i) => i.id));
		const fresh = items.filter((i) => !have.has(i.id) && !taken.has(i.id));
		return fresh.length ? { ...all, [chatId]: [...(all[chatId] ?? []), ...fresh] } : all;
	});
};

/** A message the browser could not send at all (it stays the user's; review C8). */
export const keepUnsent = (chatId: string, text: string, files: any[]) =>
	addReturned(chatId, [
		{ id: `unsent-${crypto.randomUUID()}`, chatId, messageId: '', text, files, reason: 'not_sent' }
	]);

/** Delivered ids of one reply, from its output items. */
const deliveredIds = (message: any): Set<string> => {
	const ids = new Set<string>();
	for (const item of message?.output ?? []) {
		for (const entry of item?.interjections ?? []) if (entry?.id) ids.add(entry.id);
	}
	return ids;
};

/** merge review r4: the server keeps only file references; make them records the input box can show
 * (an uploaded file's url is its id, as after an upload). */
const composerFile = (f: any) =>
	f?.type === 'filesystem'
		? f
		: {
				...f,
				url: f?.url ?? f?.id ?? '',
				status: 'uploaded',
				// a web page's or temporary chat's text: the record the input box and a new turn read
				...(f?.type === 'text' && typeof f?.content === 'string' && !f?.file
					? { file: { data: { content: f.content }, meta: { name: f.name ?? '' } }, context: f.context ?? 'full' }
					: {})
			};

const fromServer = (chatId: string, messageId: string, items: InterjectionItem[] = [], reason?: PendingInterjection['reason']) =>
	items.map((i) => ({
		id: i.id,
		chatId,
		messageId,
		text: i.text ?? '',
		files: (i.files ?? []).map(composerFile),
		...(reason ? { reason, serverHeld: true } : {})
	}));

const settleRetries = new Map<string, number>();
const settleTimers = new Map<string, ReturnType<typeof setTimeout>>();

/** The reply ended: get back what it did not deliver. The server's list is the record (it also
 * has messages from before a reload); the browser's own copy covers a server that lost it. */
const settle = async (chatId: string, messageId: string, local: PendingInterjection[]) => {
	let returned: PendingInterjection[] = [];
	let waiting = new Set<string>();
	let delivered = new Set<string>();
	let serverKnows = false;
	let failed = false;
	let serverTakes = false;
	try {
		const state = await getInterjectionState(localStorage.token, chatId, messageId);
		serverTakes = !!state.accepting;
		returned = fromServer(chatId, messageId, state.returned, 'not_delivered');
		// merge review r3: what the server still holds for its next step stays pending (r8: also a
		// stopped run's in-flight ones; the server lists nothing as pending once the run is over)
		waiting = new Set((state.pending ?? []).map((i) => i.id));
		// merge review r7: the server is the record; the browser's copy only when it does not know the reply
		delivered = new Set(state.delivered ?? []);
		serverKnows = !!state.known;
	} catch {
		// merge review r8: the server can't say now (it may still deliver them): they stay waiting and
		// are asked about again; the browser's copy comes back only when the server says it does not know
		waiting = new Set(local.map((i) => i.id));
		failed = true;
	}
	// merge review r10 (Gemini 017): one the input box took back meanwhile (Take back) is never shown again
	const backHere = new Set((get(returnedInterjections)[chatId] ?? []).map((i) => i.id));
	// merge review r11 (Gemini 018): or delivered meanwhile (the history shows it)
	const doneHere = deliveredIds(lastHistory[chatId]?.messages?.[messageId]);
	for (const id of doneHere) delivered.add(id);
	const still = local.filter(
		(i) => waiting.has(i.id) && !taken.has(i.id) && !backHere.has(i.id) && !doneHere.has(i.id)
	);
	const stillIds = new Set(still.map((i) => i.id));
	const localIds = new Set(local.map((i) => i.id));
	const key = `${chatId}:${messageId}`;
	// merge review r10 (Gemini 017): settled in place after the answer (a retry no longer hides them while it asks)
	pendingInterjections.update((all) => {
		const kept = (all[chatId] ?? []).filter((i) => !localIds.has(i.id) || stillIds.has(i.id));
		const have = new Set(kept.map((i) => i.id));
		return { ...all, [chatId]: [...kept, ...still.filter((i) => !have.has(i.id))] };
	});
	const replyRuns = lastHistory[chatId]?.messages?.[messageId]?.done !== true;
	// merge review r10 (Gemini 017): a reply both sides see running settles when the browser sees it end
	if (still.length && (failed || !serverTakes || !replyRuns)) {
		// merge review (Gemini 013): the browser saw the reply end before the server closed its run (Stop,
		// errors), or the server could not answer: ask again a little later instead of showing them waiting
		// for ever. merge review r8 (Sol r9 + Gemini 016): for as long as they wait (backoff up to 30 s), and
		// straight to the server's record (not only once the browser saw the reply end)
		const tries = settleRetries.get(key) ?? 0;
		if (!settleTimers.has(key)) {
			// merge review r7: one timer per reply, so the backoff really waits
			settleRetries.set(key, tries + 1);
			settleTimers.set(
				key,
				setTimeout(() => {
					settleTimers.delete(key);
					resettle(chatId, messageId);
				}, Math.min(30_000, 1000 * 2 ** tries))
			);
		}
	} else if (!still.length) settleRetries.delete(key);
	// merge review r4: the browser's own copy has the complete attachment records
	const own = new Map(local.map((i) => [i.id, i]));
	returned = returned.map((i) => (own.has(i.id) ? { ...i, files: own.get(i.id)!.files } : i));
	const have = new Set([...returned.map((i) => i.id), ...waiting, ...delivered]);
	addReturned(chatId, [
		...returned,
		...(serverKnows ? [] : local.filter((i) => !have.has(i.id))).map((i) => ({
			...i,
			reason: 'not_delivered' as const
		}))
	]);
};

/** merge review r9: ask the server again about the ones of one reply still shown as waiting. */
const resettle = (chatId: string, messageId: string) => {
	const shown = (get(pendingInterjections)[chatId] ?? []).filter((i) => i.messageId === messageId);
	if (!shown.length) return settleRetries.delete(`${chatId}:${messageId}`);
	const done = deliveredIds(lastHistory[chatId]?.messages?.[messageId]);
	if (done.size) {
		pendingInterjections.update((all) => ({
			...all,
			[chatId]: (all[chatId] ?? []).filter((i) => !done.has(i.id))
		}));
	}
	settle(
		chatId,
		messageId,
		shown.filter((i) => !done.has(i.id))
	);
};

/** Called whenever the chat history changes: settle what was delivered or came back. */
export const trackInterjections = (chatId: string, history: any) => {
	if (chatId && history) rememberHistory(chatId, history);
	const pending = get(pendingInterjections)[chatId];
	if (!pending?.length || !history?.messages) return;
	const keep: PendingInterjection[] = [];
	const ended = new Map<string, PendingInterjection[]>();
	const delivered = new Map<string, Set<string>>(); // one scan per reply (review C19)
	for (const item of pending) {
		const message = history.messages[item.messageId];
		if (!delivered.has(item.messageId)) delivered.set(item.messageId, deliveredIds(message));
		if (delivered.get(item.messageId)!.has(item.id)) continue;
		// merge review r3: a reply not in the history (still loading) has not ended
		if (message && message.done === true) {
			ended.set(item.messageId, [...(ended.get(item.messageId) ?? []), item]);
		} else keep.push(item);
	}
	if (keep.length === pending.length) return;
	pendingInterjections.update((all) => ({ ...all, [chatId]: keep }));
	for (const [messageId, items] of ended) settle(chatId, messageId, items);
};

/**
 * 0.3.5 (review C3): when a chat opens (also after a reload), read what the server still has for
 * its latest reply: messages waiting for the next step, and messages that came back.
 * fork on 0.13.5 (merge review): called by loadChat on every open, not once per session.
 */
export const syncInterjections = async (chatId: string, history: any) => {
	if (!chatId) return;
	if (history) rememberHistory(chatId, history); // merge review r9 (Gemini 016): retries read the latest
	// merge review r5: every reply of the chat, not only the one shown (a reload may show another branch)
	let state;
	try {
		state = await getChatInterjectionState(localStorage.token, chatId);
	} catch {
		return;
	}
	// merge review (Gemini 013): the server's list is the record: waiting messages it no longer holds
	// (taken back in another tab, delivered, or returned below) are not shown as waiting here
	// merge review r7: only what the server still holds for a next step is waiting (returned ones come back below)
	const onServer = new Set((state.pending ?? []).map((i) => i.id));
	// merge review r8: the browser's waiting ones the server no longer holds are settled by the reply's own
	// record (delivered, taken back, returned, or unknown to a restarted server), never just dropped
	// merge review r9 (Gemini 016): ones the server returns come back below (with this browser's own files)
	const serverReturned = new Set((state.returned ?? []).map((i) => i.id));
	const local = get(pendingInterjections)[chatId] ?? [];
	const gone = local.filter((i) => !onServer.has(i.id) && !serverReturned.has(i.id));
	const ownFiles = new Map(local.map((i) => [i.id, i.files]));
	// merge review r11 (Sol + Gemini 018): one taken back while the server answered is not shown as waiting again
	const backHere = new Set((get(returnedInterjections)[chatId] ?? []).map((i) => i.id));
	pendingInterjections.update((all) => {
		const mine = (all[chatId] ?? []).filter((i) => onServer.has(i.id));
		const have = new Set(mine.map((i) => i.id));
		const fresh = (state.pending ?? [])
			.filter((i) => !have.has(i.id) && !taken.has(i.id) && !backHere.has(i.id))
			.flatMap((i) => fromServer(chatId, i.message_id, [i]));
		return { ...all, [chatId]: [...mine, ...fresh] };
	});
	const latestHistory = lastHistory[chatId] ?? history; // merge review r11: a newer load may have replaced it
	if (state.pending?.length && latestHistory) trackInterjections(chatId, latestHistory);
	addReturned(
		chatId,
		(state.returned ?? [])
			.flatMap((i) => fromServer(chatId, i.message_id, [i], 'not_delivered'))
			.map((i) => (ownFiles.has(i.id) ? { ...i, files: ownFiles.get(i.id)! } : i))
	);
	const byReply = new Map<string, PendingInterjection[]>();
	for (const item of gone) byReply.set(item.messageId, [...(byReply.get(item.messageId) ?? []), item]);
	for (const [messageId, items] of byReply) settle(chatId, messageId, items);
};

/** fork audit r6 (Sol): messages put back into the input box stay held here (and on the server) until the owner
 * sends in that chat: the saved draft keeps no images and no long text, so a chat switch could lose them. */
const held: Record<string, PendingInterjection[]> = {};

/** The input box takes them; they stay held until something is sent in that chat. */
export const takeReturned = (chatId: string): PendingInterjection[] => {
	const items = get(returnedInterjections)[chatId] ?? [];
	if (!items.length) return items;
	for (const item of items) remember(item.id);
	returnedInterjections.update((all) => ({ ...all, [chatId]: [] }));
	const ids = new Set(items.map((i) => i.id));
	held[chatId] = [...(held[chatId] ?? []).filter((h) => !ids.has(h.id)), ...items];
	return items;
};

/** The owner sent in this chat: what was put back is theirs now; the server forgets the ones it kept. */
export const returnedSent = (chatId: string) => {
	const items = held[chatId] ?? [];
	if (!items.length) return;
	delete held[chatId];
	const byMessage = new Map<string, string[]>();
	for (const item of items) {
		if (item.serverHeld && item.messageId) {
			byMessage.set(item.messageId, [...(byMessage.get(item.messageId) ?? []), item.id]);
		}
	}
	for (const [messageId, ids] of byMessage) {
		ackReturnedInterjections(localStorage.token, chatId, messageId, ids).catch(() => {});
	}
};

/** The input box shows this chat again: offer what is still held (the input box skips what it already has). */
export const offerHeldAgain = (chatId: string) => {
	const items = (held[chatId] ?? []).map((i) => ({ ...i, reason: undefined })); // no second 'not delivered' notice
	if (!items.length) return;
	returnedInterjections.update((all) => {
		const have = new Set((all[chatId] ?? []).map((i) => i.id));
		const fresh = items.filter((i) => !have.has(i.id));
		return fresh.length ? { ...all, [chatId]: [...(all[chatId] ?? []), ...fresh] } : all;
	});
};
