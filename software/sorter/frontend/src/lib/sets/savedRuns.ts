// What a saved run of set progress shows without its counts.

export type RunSummary = {
	found: number;
	needed: number;
	sets: { id: string; set_num: string; name: string; found: number; needed: number }[];
};

const count = new Intl.NumberFormat();

/** One sentence: which sets, how many pieces found and how many missing. */
export function runSummary(summary: RunSummary): string {
	const sets = summary.sets ?? [];
	const missing = Math.max(summary.needed - summary.found, 0);
	const which =
		sets.length === 1
			? sets[0].name && sets[0].name !== sets[0].set_num
				? `${sets[0].name} (${sets[0].set_num})`
				: sets[0].set_num
			: `${sets.length} bags`;
	const state = missing === 0 ? 'complete' : `${count.format(missing)} missing`;
	return `${which}: ${count.format(summary.found)} of ${count.format(summary.needed)} pieces found, ${state}.`;
}

/** A save's time, to the minute, in the browser's own way: "18 Nov 2026, 14:32". */
export function formatSavedAt(seconds: number): string {
	return new Date(seconds * 1000).toLocaleString(undefined, {
		day: 'numeric',
		month: 'short',
		year: 'numeric',
		hour: '2-digit',
		minute: '2-digit'
	});
}
