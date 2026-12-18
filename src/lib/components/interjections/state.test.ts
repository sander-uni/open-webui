// Fork 0.3.3: the browser side of interjections.
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import {
	keepUnsent,
	syncInterjections,
	isDirectAttachment,
	pendingInterjections,
	resetInterjectionMemory,
	returnedInterjections,
	sendInterjection,
	takeReturned,
	returnedSent,
	offerHeldAgain,
	trackInterjections,
	withdrawInterjection
} from './state';

const json = (body: unknown, status = 200) =>
	new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

beforeEach(() => {
	resetInterjectionMemory();
	pendingInterjections.set({});
	returnedInterjections.set({});
	(globalThis as any).localStorage = { token: 't' };
});

describe('sending', () => {
	it('falls back (false) when the reply takes no message, without posting', async () => {
		const fetch = vi.fn(async () => json({ accepting: false, pending: [] }));
		vi.stubGlobal('fetch', fetch);
		expect(await sendInterjection('c', 'm', 'hi', [])).toBe(false);
		expect(fetch).toHaveBeenCalledTimes(1);
	});

	it('posts text and file references, and tracks it as pending', async () => {
		const fetch = vi.fn(async (_url: string, init?: RequestInit) =>
			init?.method === 'POST' ? json({ id: 'i1' }) : json({ accepting: true, pending: [] })
		);
		vi.stubGlobal('fetch', fetch);
		const file = { type: 'file', id: 'f1', name: 'a.png', status: 'uploaded', content_type: 'image/png', file: { big: 'x'.repeat(100) } };
		expect(await sendInterjection('c', 'm', 'look', [file])).toBe(true);
		const body = JSON.parse(String(fetch.mock.calls[1][1]?.body));
		expect(body).toEqual({ text: 'look', files: [{ type: 'file', id: 'f1', name: 'a.png', content_type: 'image/png' }] });
		expect(get(pendingInterjections).c.map((p) => p.id)).toEqual(['i1']);
	});

	it('a lost answer is asked about again with the same id; the repeat is shown once', async () => {
		vi.useFakeTimers();
		let lose = 1;
		const fetch = vi.fn(async (_u: string, init?: RequestInit) => {
			if (init?.method !== 'POST') return json({ accepting: true, pending: [] });
			if (lose-- > 0) throw new TypeError('connection reset');
			return json({ id: 'i9', status: 'pending' });
		});
		vi.stubGlobal('fetch', fetch);
		const sent = sendInterjection('c', 'm', 'hi', [], true, 'q-1');
		await vi.advanceTimersByTimeAsync(1100);
		expect(await sent).toBe(true);
		expect(await sendInterjection('c', 'm', 'hi', [], true, 'q-1')).toBe(true); // the server named the same one
		expect(get(pendingInterjections).c.map((p) => p.id)).toEqual(['i9']);
		const bodies = fetch.mock.calls.map((c) => JSON.parse(String(c[1]?.body)));
		expect(bodies.every((b) => b.client_id === 'q-1')).toBe(true);
		vi.useRealTimers();
	});

	it('no answer after asking again is uncertain; a repeat of a delivered one is done (not shown)', async () => {
		const { UncertainSend } = await import('$lib/apis/interjections');
		vi.useFakeTimers();
		vi.stubGlobal('fetch', vi.fn(async () => { throw new TypeError('down'); }));
		const sent = sendInterjection('c', 'm', 'hi', [], true, 'q-2');
		const outcome = expect(sent).rejects.toBeInstanceOf(UncertainSend);
		await vi.advanceTimersByTimeAsync(8000);
		await outcome;
		vi.useRealTimers();
		vi.stubGlobal('fetch', vi.fn(async () => json({ id: null, status: 'done' })));
		expect(await sendInterjection('c', 'm', 'hi', [], true, 'q-2')).toBe(true);
		expect(get(pendingInterjections).c ?? []).toEqual([]);
	});

	it('a server error on post is uncertain; a refusal (4xx) is not', async () => {
		const { UncertainSend } = await import('$lib/apis/interjections');
		vi.stubGlobal('fetch', vi.fn(async () => json({ detail: 'down' }, 502)));
		await expect(sendInterjection('c', 'm', 'hi', [], true)).rejects.toBeInstanceOf(UncertainSend);
		vi.stubGlobal('fetch', vi.fn(async () => json({ detail: 'too many' }, 429)));
		await expect(sendInterjection('c', 'm', 'hi', [], true)).rejects.toBe('too many');
	});

	it('a 409 on post (the reply just finished) falls back', async () => {
		vi.stubGlobal('fetch', vi.fn(async (_u: string, init?: RequestInit) =>
			init?.method === 'POST' ? json({ detail: 'x' }, 409) : json({ accepting: true, pending: [] })));
		expect(await sendInterjection('c', 'm', 'hi', [])).toBe(false);
	});
});

describe('tracking', () => {
	const pending = (id: string) => ({ id, chatId: 'c', messageId: 'm', text: `t-${id}`, files: [] });

	it('drops what the reply shows as delivered; returns the rest when the reply is done', async () => {
		pendingInterjections.set({ c: [pending('a'), pending('b')] });
		const history = { messages: { m: { done: false, output: [{ interjections: [{ id: 'a' }] }] } } };
		trackInterjections('c', history);
		expect(get(pendingInterjections).c.map((p) => p.id)).toEqual(['b']);
		expect(takeReturned('c')).toEqual([]);
		history.messages.m.done = true;
		// the server lost its copy (restart; merge review r8: it says so, a failed request is asked again)
		vi.stubGlobal('fetch', vi.fn(async () => json({ accepting: false, known: false, pending: [], returned: [] })));
		trackInterjections('c', history);
		expect(get(pendingInterjections).c).toEqual([]);
		await vi.waitFor(() => expect(get(returnedInterjections).c?.length).toBe(1));
		const back = takeReturned('c');
		expect(back.map((p) => [p.id, p.reason])).toEqual([['b', 'not_delivered']]);
		expect(takeReturned('c')).toEqual([]);
	});

	it('a withdrawn message comes back as withdrawn', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ removed: true })));
		pendingInterjections.set({ c: [pending('a')] });
		expect(await withdrawInterjection(pending('a'))).toBe(true);
		expect(takeReturned('c').map((p) => p.reason)).toEqual(['withdrawn']);
	});
});

it('images and text files go to the model directly; other documents do not', () => {
	const f = (name: string, type = '') => new File(['x'], name, { type });
	expect(isDirectAttachment(f('shot.png', 'image/png'))).toBe(true);
	expect(isDirectAttachment(f('main.py'))).toBe(true);
	expect(isDirectAttachment(f('notes.md'))).toBe(true);
	expect(isDirectAttachment(f('report.pdf', 'application/pdf'))).toBe(false);
	expect(isDirectAttachment(f('book.docx'))).toBe(false);
});

// fork 0.3.5: review findings C3, C5, C7, C8, C10, C19
describe('0.3.5', () => {
	const pending = (id: string) => ({ id, chatId: 'c', messageId: 'm', text: `t-${id}`, files: [] });

	it('C3: after a reload the server\'s waiting and returned messages come back', async () => {
		const calls: string[] = [];
		vi.stubGlobal('fetch', vi.fn(async (u: string, init?: RequestInit) => {
			calls.push(`${init?.method ?? 'GET'} ${u}`);
			if (u.endsWith('/returned/ack')) return json({ acknowledged: 1 });
			// merge review r5: one request for the whole chat, items carry their reply's id
			return json({ pending: [{ id: 'p1', text: 'wait', files: [], message_id: 'm' }],
				returned: [{ id: 'r1', text: 'back', files: [], message_id: 'm' }] });
		}));
		const history = { currentId: 'm', messages: { m: { role: 'assistant', done: false, output: [] } } };
		await syncInterjections('c2', history);
		expect(get(pendingInterjections).c2.map((p) => p.id)).toEqual(['p1']);
		const back = takeReturned('c2');
		expect(back.map((p) => [p.id, p.reason, p.serverHeld])).toEqual([['r1', 'not_delivered', true]]);
		// fork audit r6 (Sol): the server keeps it until the owner sends in that chat
		await Promise.resolve();
		expect(calls.some((c) => c.endsWith('/returned/ack'))).toBe(false);
		returnedSent('c2');
		await vi.waitFor(() => expect(calls.some((c) => c.startsWith('POST') && c.endsWith('/m/returned/ack'))).toBe(true));
		await syncInterjections('c2', history); // fork on 0.13.5: read again on every open, no duplicates
		expect(calls.filter((c) => c.startsWith('GET')).length).toBe(2);
		expect(get(pendingInterjections).c2.map((p) => p.id)).toEqual(['p1']);
	});

	it('a message put back stays held until sent: offered again on return, never after a send (fork audit r6)', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ acknowledged: 1 })));
		returnedInterjections.set({ h1: [{ ...pending('x'), chatId: 'h1', text: 'long text', reason: 'not_delivered' }] });
		expect(takeReturned('h1').map((p) => p.id)).toEqual(['x']);
		expect(get(returnedInterjections).h1).toEqual([]);
		offerHeldAgain('h1'); // the owner switched chats and came back: the draft may have lost it
		const again = get(returnedInterjections).h1;
		expect(again.map((p) => [p.id, p.text, p.reason])).toEqual([['x', 'long text', undefined]]);
		takeReturned('h1');
		returnedSent('h1');
		offerHeldAgain('h1');
		expect(get(returnedInterjections).h1).toEqual([]);
	});

	it('C3: a reply that ended gets back what the server kept, each message once', async () => {
		vi.stubGlobal('fetch', vi.fn(async () =>
			json({ accepting: false, pending: [], returned: [{ id: 'b', text: 't-b', files: [] }] })));
		pendingInterjections.set({ c: [pending('b')] });
		trackInterjections('c', { messages: { m: { done: true, output: [] } } });
		await vi.waitFor(() => expect(get(returnedInterjections).c?.length).toBe(1));
		expect(takeReturned('c')[0].serverHeld).toBe(true);
	});

	it('C7: a message the reply delivered before the POST answered is settled at once', async () => {
		vi.stubGlobal('fetch', vi.fn(async (_u: string, init?: RequestInit) =>
			init?.method === 'POST' ? json({ id: 'x1' }) : json({ accepting: true, pending: [] })));
		trackInterjections('c3', { messages: { m: { done: false, output: [{ interjections: [{ id: 'x1' }] }] } } });
		expect(await sendInterjection('c3', 'm', 'hi', [])).toBe(true);
		expect(get(pendingInterjections).c3).toEqual([]);
	});

	it('C5: a temporary chat\'s text file is sent with its text', async () => {
		const fetch = vi.fn(async (_u: string, init?: RequestInit) =>
			init?.method === 'POST' ? json({ id: 'i' }) : json({ accepting: true, pending: [] }));
		vi.stubGlobal('fetch', fetch);
		const file = { type: 'text', id: 'tmp-uuid', name: 'note.txt', status: 'uploaded', content: 'hello' };
		await sendInterjection('c4', 'm', '', [file]);
		const body = JSON.parse(String(fetch.mock.calls[1][1]?.body));
		expect(body.files[0]).toMatchObject({ type: 'text', name: 'note.txt', content: 'hello' });
	});

	it('C10: a full queue is an error the caller shows, not a silent fallback', async () => {
		vi.stubGlobal('fetch', vi.fn(async (_u: string, init?: RequestInit) =>
			init?.method === 'POST' ? json({ detail: '20 messages are already waiting' }, 429) : json({ accepting: true, pending: [] })));
		await expect(sendInterjection('c', 'm', 'hi', [])).rejects.toContain('already waiting');
	});

	it('C8: a message that could not be sent comes back to the input as not sent', () => {
		keepUnsent('c5', 'draft', []);
		expect(takeReturned('c5').map((p) => [p.text, p.reason])).toEqual([['draft', 'not_sent']]);
	});

	it('C19: one scan of the reply however many messages wait', () => {
		let reads = 0;
		const output = Array.from({ length: 1000 }, () => ({ get interjections() { reads++; return []; } }));
		pendingInterjections.set({ c6: Array.from({ length: 20 }, (_, i) => ({ ...pending(`p${i}`), chatId: 'c6' })) });
		trackInterjections('c6', { messages: { m: { done: false, output } } });
		expect(reads).toBe(1000);
	});
});

describe('0.13.5 merge review', () => {
	const item = (id: string) => ({ id, chatId: 'c', messageId: 'm', text: `t-${id}`, files: [] });

	it('a reply missing from a history that is still loading has not ended', () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ accepting: true, pending: [] })));
		pendingInterjections.set({ c: [item('a')] });
		trackInterjections('c', { messages: {} });
		expect(get(pendingInterjections).c.map((p) => p.id)).toEqual(['a']);
		expect(get(returnedInterjections).c ?? []).toEqual([]);
	});

	it('what the server still holds for the next step stays pending, the rest comes back', async () => {
		vi.stubGlobal('fetch', vi.fn(async () =>
			json({ accepting: true, pending: [{ id: 'a', text: 't-a', files: [] }], returned: [] })));
		pendingInterjections.set({ c: [item('a'), item('b')] });
		trackInterjections('c', { messages: { m: { done: true, output: [] } } });
		await vi.waitFor(() => expect(get(returnedInterjections).c?.length).toBe(1));
		expect(get(returnedInterjections).c.map((p) => p.id)).toEqual(['b']);
		expect(get(pendingInterjections).c.map((p) => p.id)).toEqual(['a']);
	});

	it('web-page and temporary-chat text attachments carry their text', async () => {
		const fetch = vi.fn(async (_url: string, init?: RequestInit) =>
			init?.method === 'POST' ? json({ id: 'i9' }) : json({ accepting: true, pending: [] })
		);
		vi.stubGlobal('fetch', fetch);
		const web = { type: 'text', url: 'https://example.com', name: 'page', file: { data: { content: 'PAGE' } } };
		const temp = { type: 'text', name: 'notes.txt', content: 'NOTES' };
		expect(await sendInterjection('c', 'm', 'see', [web, temp], true)).toBe(true);
		const body = JSON.parse(String(fetch.mock.calls[0][1]?.body));
		expect(body.files.map((f: any) => f.content)).toEqual(['PAGE', 'NOTES']);
	});

	it('returned attachments are records the input box can show', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ accepting: false, pending: [],
			returned: [{ id: 'r', text: 'x', message_id: 'm', files: [{ type: 'image', id: 'f1', name: 'a.png', content_type: 'image/png' }] }] })));
		await syncInterjections('c9', { currentId: 'm', messages: { m: { role: 'assistant', done: true, output: [] } } });
		const [back] = takeReturned('c9');
		expect(back.files[0]).toMatchObject({ id: 'f1', url: 'f1', status: 'uploaded' });
	});

	it('a message this browser sent comes back with its own complete attachments', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ accepting: false, pending: [],
			returned: [{ id: 'a', text: 't-a', files: [{ type: 'image', id: 'f1' }] }] })));
		const full = { type: 'image', id: 'f1', url: 'f1', name: 'a.png', size: 9, status: 'uploaded' };
		pendingInterjections.set({ c: [{ ...item('a'), files: [full] }] });
		trackInterjections('c', { messages: { m: { done: true, output: [] } } });
		await vi.waitFor(() => expect(get(returnedInterjections).c?.length).toBe(1));
		expect(get(returnedInterjections).c[0].files[0]).toEqual(full);
	});

	it('after a reload, messages of another branch of the chat come back too', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ pending: [],
			returned: [{ id: 'old', text: 'from branch A', files: [], message_id: 'replyA' }] })));
		await syncInterjections('c8', { currentId: 'replyB', messages: { replyB: { role: 'assistant', done: true, output: [] } } });
		const [back] = takeReturned('c8');
		expect([back.id, back.messageId, back.serverHeld]).toEqual(['old', 'replyA', true]);
	});

	it('a message the input box took back is never restored a second time', async () => {
		vi.stubGlobal('fetch', vi.fn(async (u: string) =>
			u.endsWith('/returned/ack') ? json({ acknowledged: 1 })
				: json({ pending: [], returned: [{ id: 'once', text: 't', files: [], message_id: 'm' }] })));
		await syncInterjections('c7', null);
		expect(takeReturned('c7').map((i) => i.id)).toEqual(['once']);
		await syncInterjections('c7', null); // the ack had not landed yet: the server lists it again
		expect(get(returnedInterjections).c7 ?? []).toEqual([]);
	});

	it('opening a chat drops waiting messages the server no longer holds (taken back elsewhere)', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ accepting: true, known: true, delivered: [],
			pending: [{ id: 'keep', text: 'k', files: [], message_id: 'm' }], returned: [] })));
		pendingInterjections.set({ c6: [{ ...item('gone'), chatId: 'c6' }, { ...item('keep'), chatId: 'c6' }] });
		await syncInterjections('c6', null);
		await new Promise((r) => setTimeout(r, 20));
		expect(get(pendingInterjections).c6.map((p) => p.id)).toEqual(['keep']);
		expect(get(returnedInterjections).c6 ?? []).toEqual([]); // the server knows it: not restored
	});

	it('opening a chat after a server restart gives back the waiting ones it lost', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ accepting: false, known: false, pending: [], returned: [] })));
		pendingInterjections.set({ c8: [{ ...item('lost'), chatId: 'c8' }] });
		await syncInterjections('c8', null);
		await vi.waitFor(() => expect(get(returnedInterjections).c8?.map((p) => p.id)).toEqual(['lost']));
		expect(get(pendingInterjections).c8).toEqual([]);
	});

	it('a failed status request keeps them waiting and asks again (the server may still deliver them)', async () => {
		vi.useFakeTimers();
		let up = false;
		vi.stubGlobal('fetch', vi.fn(async () => {
			if (!up) throw new TypeError('network down');
			return json({ accepting: false, known: true, delivered: ['a'], pending: [], returned: [] });
		}));
		pendingInterjections.set({ c: [item('a')] });
		const history = { messages: { m: { done: true, output: [] } } };
		trackInterjections('c', history);
		await vi.waitFor(() => expect(get(pendingInterjections).c.map((p) => p.id)).toEqual(['a']));
		expect(get(returnedInterjections).c ?? []).toEqual([]); // not restored while the server can't say
		up = true; // back: it was delivered
		await vi.advanceTimersByTimeAsync(1100);
		await vi.waitFor(() => expect(get(pendingInterjections).c).toEqual([]));
		expect(get(returnedInterjections).c ?? []).toEqual([]);
		vi.useRealTimers();
	});

	it('a reply the browser saw end while the server still holds its messages is asked again', async () => {
		vi.useFakeTimers();
		let holds = true;
		vi.stubGlobal('fetch', vi.fn(async () => holds
			? json({ accepting: true, pending: [{ id: 'a', text: 't-a', files: [] }], returned: [] })
			: json({ accepting: false, pending: [], returned: [{ id: 'a', text: 't-a', files: [] }] })));
		pendingInterjections.set({ c: [item('a')] });
		const history = { messages: { m: { done: true, output: [] } } };
		trackInterjections('c', history);
		await vi.waitFor(() => expect(get(pendingInterjections).c.map((p) => p.id)).toEqual(['a']));
		holds = false; // the server closed the run
		await vi.advanceTimersByTimeAsync(1100);
		await vi.waitFor(() => expect(get(returnedInterjections).c?.map((p) => p.id)).toEqual(['a']));
		vi.useRealTimers();
	});

	it('a returned text attachment comes back with the record a new turn reads', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ pending: [],
			returned: [{ id: 'w', text: '', message_id: 'm', files: [{ type: 'text', name: 'page', content: 'PAGE' }] }] })));
		await syncInterjections('c5', null);
		const [back] = takeReturned('c5');
		expect(back.files[0]).toMatchObject({ file: { data: { content: 'PAGE' } }, context: 'full' });
	});

	it('when the server knows the reply, the browser restores only what the server returns', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ accepting: false, pending: [], returned: [],
			known: true, delivered: ['d'] })));
		pendingInterjections.set({ c: [item('d'), item('acked')] });
		trackInterjections('c', { messages: { m: { done: true, output: [] } } });
		await new Promise((r) => setTimeout(r, 20));
		expect(get(returnedInterjections).c ?? []).toEqual([]);
		expect(get(pendingInterjections).c ?? []).toEqual([]);
	});

	it('keeps asking for as long as the server cannot answer (no cut-off after a minute)', async () => {
		vi.useFakeTimers();
		let up = false;
		const fetch = vi.fn(async () => {
			if (!up) throw new TypeError('network down');
			return json({ accepting: false, known: false, pending: [], returned: [] });
		});
		vi.stubGlobal('fetch', fetch);
		pendingInterjections.set({ c: [item('a')] });
		trackInterjections('c', { messages: { m: { done: true, output: [] } } });
		await vi.advanceTimersByTimeAsync(5 * 60_000); // five minutes down
		expect(get(pendingInterjections).c.map((p) => p.id)).toEqual(['a']);
		const calls = fetch.mock.calls.length;
		expect(calls).toBeGreaterThan(8);
		up = true;
		await vi.advanceTimersByTimeAsync(31_000);
		await vi.waitFor(() => expect(get(returnedInterjections).c?.map((p) => p.id)).toEqual(['a']));
		vi.useRealTimers();
	});

	it('a retry from opening a chat settles even while the reply still shows as running', async () => {
		vi.useFakeTimers();
		let up = false;
		vi.stubGlobal('fetch', vi.fn(async (url: string) => {
			if (String(url).endsWith('/c9')) return json({ pending: [], returned: [] }); // the chat's list
			if (!up) throw new TypeError('blip');
			return json({ accepting: false, known: false, pending: [], returned: [] });
		}));
		pendingInterjections.set({ c9: [{ ...item('x'), chatId: 'c9' }] });
		await syncInterjections('c9', { messages: { m: { done: false, output: [] } } });
		await vi.advanceTimersByTimeAsync(10);
		expect(get(pendingInterjections).c9.map((p) => p.id)).toEqual(['x']);
		up = true;
		await vi.advanceTimersByTimeAsync(1100);
		await vi.waitFor(() => expect(get(returnedInterjections).c9?.map((p) => p.id)).toEqual(['x']));
		vi.useRealTimers();
	});

	it('opening a chat restores a returned one with this browser\'s own attachment records, asking once', async () => {
		const fetch = vi.fn(async () => json({ pending: [],
			returned: [{ id: 'r', text: 't-r', message_id: 'm', files: [{ type: 'file', id: 'f1', name: 'a.png' }] }] }));
		vi.stubGlobal('fetch', fetch);
		const own = { type: 'file', id: 'f1', name: 'a.png', url: 'f1', status: 'uploaded', file: { meta: { size: 3 } } };
		pendingInterjections.set({ c10: [{ ...item('r'), chatId: 'c10', files: [own] }] });
		await syncInterjections('c10', null);
		await new Promise((r) => setTimeout(r, 20));
		expect(fetch).toHaveBeenCalledTimes(1); // no second status request for it
		expect(takeReturned('c10')[0].files[0]).toEqual(own);
	});

	it('a reply both sides see running is not polled (it settles when the browser sees it end)', async () => {
		vi.useFakeTimers();
		const fetch = vi.fn(async (url: string) => String(url).endsWith('/c11')
			? json({ pending: [], returned: [] })
			: json({ accepting: true, known: true, delivered: [], pending: [{ id: 'y', text: 't-y', files: [] }], returned: [] }));
		vi.stubGlobal('fetch', fetch);
		pendingInterjections.set({ c11: [{ ...item('y'), chatId: 'c11' }] });
		await syncInterjections('c11', { messages: { m: { done: false, output: [] } } }); // its list was older
		await vi.advanceTimersByTimeAsync(10);
		expect(get(pendingInterjections).c11.map((p) => p.id)).toEqual(['y']);
		const calls = fetch.mock.calls.length;
		await vi.advanceTimersByTimeAsync(120_000);
		expect(fetch.mock.calls.length).toBe(calls);
		vi.useRealTimers();
	});

	it('one taken back while the server was asked is not shown as waiting again', async () => {
		let answer!: (r: Response) => void;
		vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((r) => (answer = r))));
		pendingInterjections.set({ c: [item('z')] });
		trackInterjections('c', { messages: { m: { done: true, output: [] } } });
		await new Promise((r) => setTimeout(r, 0));
		returnedInterjections.set({ c: [{ ...item('z'), reason: 'withdrawn' }] }); // Take back, meanwhile
		answer(json({ accepting: true, known: true, delivered: [], pending: [{ id: 'z', text: 't-z', files: [] }], returned: [] }));
		await new Promise((r) => setTimeout(r, 20));
		expect(get(pendingInterjections).c ?? []).toEqual([]);
	});

	it('a server that does not know the reply (restarted) still gets the browser copy back', async () => {
		vi.stubGlobal('fetch', vi.fn(async () => json({ accepting: false, pending: [], returned: [], known: false })));
		pendingInterjections.set({ c: [item('lost')] });
		trackInterjections('c', { messages: { m: { done: true, output: [] } } });
		await vi.waitFor(() => expect(get(returnedInterjections).c?.map((p) => p.id)).toEqual(['lost']));
	});
});
