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
				!(file?.type === 'image' && typeof file?.url === 'string' && file.url.startsWith('data:'))
		)
		.map((file) => ({ ...file, user: undefined, access_grants: undefined }));
}

/** Store a draft; a browser storage that is full keeps the text without the files, else nothing (as before). */
export function writeDraft(storage: Storage, key: string, draft: { files?: unknown[] } & Record<string, unknown>): boolean {
	for (const value of [draft, { ...draft, files: [] }]) {
		try {
			storage.setItem(key, JSON.stringify(value));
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
