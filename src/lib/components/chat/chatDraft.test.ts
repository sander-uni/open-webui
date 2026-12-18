import { describe, expect, it } from 'vitest';
import { MAX_DRAFT_CHARS, draftFiles, writeDraft } from './chatDraft';

function storage(limit = Infinity) {
	const data = new Map<string, string>();
	return {
		data,
		setItem(key: string, value: string) {
			if (value.length > limit) throw new DOMException('full', 'QuotaExceededError');
			data.set(key, value);
		},
		removeItem(key: string) {
			data.delete(key);
		},
		getItem(key: string) {
			return data.get(key) ?? null;
		}
	} as unknown as Storage & { data: Map<string, string> };
}

describe('chat drafts (fork audit r6)', () => {
	it('keeps uploaded files and images by reference, never raw data, local files or uploads in progress', () => {
		const files = [
			{ type: 'file', id: 'f1', url: 'f1', status: 'uploaded', user: { id: 'u' } },
			{ type: 'image', id: 'img1', url: 'img1', status: 'uploaded' }, // a returned message's picture
			{ type: 'image', url: 'data:image/png;base64,AAAA' },
			{ type: 'image', id: 'no-url' }, // no usable url: it would break the input box
			{ type: 'file', file: new File(['x'], 'x.txt'), status: 'uploading' },
			{ type: 'file', id: 'f2', url: '', status: 'uploading' }
		];
		expect(draftFiles(files).map((f) => f.id ?? f.url)).toEqual(['f1', 'img1']);
		expect(draftFiles(files)[0].user).toBeUndefined();
	});

	it('stores long text (no 5000-character cut-off)', () => {
		const s = storage();
		expect(writeDraft(s, 'k', { prompt: 'x'.repeat(20000), files: [] })).toBe(true);
		expect(JSON.parse(s.getItem('k')!).prompt).toHaveLength(20000);
	});

	it('caps a draft: one too big keeps its text without files, or nothing (other storage users keep room)', () => {
		const s = storage();
		const files = [{ id: 'f', url: 'f', name: 'n'.repeat(MAX_DRAFT_CHARS) }];
		expect(writeDraft(s, 'k', { prompt: 'short', files })).toBe(true);
		expect(JSON.parse(s.getItem('k')!).files).toEqual([]);
		expect(writeDraft(s, 'k', { prompt: 'z'.repeat(MAX_DRAFT_CHARS + 1), files: [] })).toBe(false);
		expect(s.getItem('k')).toBeNull();
	});

	it('a full storage keeps the text without files, and drops the draft only when even that does not fit', () => {
		const s = storage(200);
		const big = { id: 'f', url: 'f', name: 'n'.repeat(300) };
		expect(writeDraft(s, 'k', { prompt: 'hello', files: [big] })).toBe(true);
		expect(JSON.parse(s.getItem('k')!)).toEqual({ prompt: 'hello', files: [] });
		expect(writeDraft(s, 'k', { prompt: 'y'.repeat(500), files: [] })).toBe(false);
		expect(s.getItem('k')).toBeNull();
	});
});
