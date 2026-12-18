/** fork (audit r6, Sol #1): what a saved draft of the input box keeps. Upstream dropped every image entry and any draft
 * of 5000 characters or more, so long text and attached images (also a message the input box got back from a reply
 * that ended first) vanished on a chat switch. A draft now keeps everything except files still uploading, files held
 * only in this browser (a File) and images held as raw data (a data: URL, megabytes): those cannot be stored. */
export function draftFiles(files: any[]): any[] {
	return (files ?? [])
		.filter(
			(file) =>
				!(file?.file instanceof File) &&
				file?.status !== 'uploading' &&
				// an image is kept only by reference: never as raw data, never without a usable url
				!(file?.type === 'image' && (typeof file?.url !== 'string' || !file.url || file.url.startsWith('data:')))
		)
		.map((file) => ({ ...file, user: undefined, access_grants: undefined }));
}

/** Largest draft stored (characters of its JSON): far above upstream's 5000-character text limit, yet small enough to
 * leave the tab's storage (about 5 MB) room for many chats' drafts and for its other users (models, OAuth markers). */
export const MAX_DRAFT_CHARS = 200_000;

/** Store a draft; one too big or a full storage keeps the text without the files, else nothing is kept (as before). */
export function writeDraft(storage: Storage, key: string, draft: { files?: unknown[] } & Record<string, unknown>): boolean {
	const tries = draft.files?.length ? [draft, { ...draft, files: [] }] : [draft];
	for (const value of tries) {
		const json = JSON.stringify(value);
		if (json.length > MAX_DRAFT_CHARS) continue;
		try {
			storage.setItem(key, json);
			return true;
		} catch {
			// full (quota): try smaller
		}
	}
	try {
		storage.removeItem(key);
	} catch {
		// nothing to do
	}
	return false;
}
