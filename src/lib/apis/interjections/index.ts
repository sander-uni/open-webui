// Fork addition (0.3.3): client for /api/v1/interjections (backend/open_webui/routers/interjections.py).
import { WEBUI_API_BASE_URL } from '$lib/constants';

const url = (chatId: string, messageId: string, id = '') =>
	`${WEBUI_API_BASE_URL}/interjections/${encodeURIComponent(chatId)}/${encodeURIComponent(messageId)}${
		id ? `/${encodeURIComponent(id)}` : ''
	}`;

const headers = (token: string) => ({
	Accept: 'application/json',
	'Content-Type': 'application/json',
	authorization: `Bearer ${token}`
});

/** Whether this reply still takes messages for its next step. */
export type InterjectionItem = { id: string; text: string; files: any[] };
export type InterjectionState = {
	accepting: boolean;
	paused?: boolean;
	pending: InterjectionItem[];
	/** 0.3.5: not delivered (the reply ended first), kept until the browser acknowledges them */
	returned?: InterjectionItem[];
	/** fork on 0.13.5 (merge review r7): the server knows this reply's messages (else it restarted) */
	known?: boolean;
	/** fork on 0.13.5 (merge review r7): ids that reached the reply's saved output */
	delivered?: string[];
};

export const getInterjectionState = async (
	token: string,
	chatId: string,
	messageId: string
): Promise<InterjectionState> => {
	const res = await fetch(url(chatId, messageId), { headers: headers(token) });
	if (!res.ok) throw `HTTP ${res.status}`;
	return (await res.json()) as InterjectionState;
};

/** fork on 0.13.5 (merge review r5): waiting and returned messages of every reply of a chat. */
export type ChatInterjectionItem = InterjectionItem & { message_id: string };
export const getChatInterjectionState = async (
	token: string,
	chatId: string
): Promise<{ pending: ChatInterjectionItem[]; returned: ChatInterjectionItem[] }> => {
	const res = await fetch(`${WEBUI_API_BASE_URL}/interjections/${encodeURIComponent(chatId)}`, {
		headers: headers(token)
	});
	if (!res.ok) throw `HTTP ${res.status}`;
	return await res.json();
};

/** 0.3.5: these returned messages are back in the input box; the server forgets them. */
export const ackReturnedInterjections = async (
	token: string,
	chatId: string,
	messageId: string,
	ids: string[]
): Promise<void> => {
	await fetch(`${url(chatId, messageId)}/returned/ack`, {
		method: 'POST',
		headers: headers(token),
		body: JSON.stringify({ ids })
	});
};

/** fork on 0.13.5 (merge review r11): the server may have taken it (no answer, or a server error): send it
 * again later with the same client id, never give it back as unsent. */
export class UncertainSend extends Error {}
/** merge review r12: a repeated send of one already delivered or taken back: nothing more to do. */
export const REPEAT_DONE = 'repeat-done';

/** Returns the new id, or null when the reply takes no message (no tools, or already finishing).
 * merge review r11: clientId makes a repeated send return the same interjection. */
export const addInterjection = async (
	token: string,
	chatId: string,
	messageId: string,
	text: string,
	files: object[],
	clientId?: string
): Promise<string | null> => {
	// returns the id, null (not taken), or REPEAT_DONE
	let res: Response;
	try {
		res = await fetch(url(chatId, messageId), {
			method: 'POST',
			headers: headers(token),
			body: JSON.stringify({ text, files, ...(clientId ? { client_id: clientId } : {}) })
		});
	} catch (e) {
		throw new UncertainSend(`${e}`);
	}
	if (res.status === 409) return null;
	if (res.status >= 500) throw new UncertainSend(`HTTP ${res.status}`);
	let body: any;
	try {
		body = await res.json();
	} catch (e) {
		if (res.ok) throw new UncertainSend(`${e}`); // taken, but the answer was lost
		body = {};
	}
	if (!res.ok) throw body?.detail ?? `HTTP ${res.status}`;
	if (body?.status === 'done') return REPEAT_DONE;
	if (typeof body?.id !== 'string' || !body.id) throw new UncertainSend('no id in the answer');
	return body.id;
};

export const removeInterjection = async (
	token: string,
	chatId: string,
	messageId: string,
	id: string
): Promise<boolean> => {
	const res = await fetch(url(chatId, messageId, id), { method: 'DELETE', headers: headers(token) });
	return res.ok ? !!(await res.json()).removed : false;
};
