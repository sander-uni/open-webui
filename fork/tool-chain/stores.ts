// $app/stores for the standalone demo build (upstream 0.13.5 imports it in utils/page.ts)
import { readable } from 'svelte/store';

export const page = readable({ url: new URL('http://127.0.0.1/'), params: {}, route: { id: null }, data: {} });
export const navigating = readable(null);
export const updated = { subscribe: readable(false).subscribe, check: async () => false };
