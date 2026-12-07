// What is in the bins that are not a set's own (an "other" bin such as
// Overig / reserve), and which of it the sets still need, so the operator can
// move it by hand.
//
// planPicks matches the exact part and color: every piece goes to the first
// set in the profile's order that still needs it, so the lowest bag fills
// first. The same pieces are also listed as they are (`reserve`), each with
// the sets that still miss that part in any color, so the operator can judge a
// piece the machine may have read as the wrong color.
//
// Pieces without a part number (unidentified) can not be matched; they are
// only counted. Pieces the operator already marked as moved out of those bins
// (quantity_moved) are still in the bins' records, so they are taken off what
// is in the bins before anything is matched or listed.

export type PickSetPart = {
	part_num: string;
	color_id: string | number;
	part_name?: string | null;
	quantity_needed: number;
	quantity_found: number;
	// Moved out of the other bins by hand; already part of quantity_found.
	quantity_moved?: number;
};

export type PickSet = { id: string; parts: PickSetPart[] };

export type PickBinItem = {
	part_id?: string | null;
	color_id?: string | number | null;
	category_id?: string | null;
	count: number;
	brickognize_preview_url?: string | null;
};

export type Pick = {
	set_id: string;
	part_num: string;
	part_name: string | null;
	// The set's part color: what the set progress counts it under.
	set_color_id: string;
	// The color of the pieces in the bin (the set's own, or any for a part
	// any color will do).
	color_id: string;
	count: number;
	from_categories: string[];
	preview_url: string | null;
};

// A set that still misses a part a reserve piece is.
export type ReserveNeed = { set_id: string; set_color_id: string; missing: number };

export type ReservePiece = {
	part_num: string;
	part_name: string | null;
	// The color the machine read on the pieces.
	color_id: string;
	count: number;
	categories: string[];
	preview_url: string | null;
	needs: ReserveNeed[];
};

export type PickPlan = {
	picks: Pick[];
	// How many pieces of a set's part are waiting in other bins, by partKey().
	waiting: Map<string, number>;
	reserve: ReservePiece[];
	unidentified: { count: number; categories: string[] };
};

const ANY_COLOR = '-1';

export function partKey(setId: string, partNum: string, colorId: string | number): string {
	return `${setId}|${partNum}|${String(colorId)}`;
}

type Spare = {
	part_num: string;
	color_id: string;
	count: number;
	categories: Set<string>;
	preview_url: string | null;
};

export function planPicks(sets: PickSet[], items: PickBinItem[]): PickPlan {
	const setIds = new Set(sets.map((set) => set.id));
	const spares = new Map<string, Spare>();
	const unidentifiedCategories = new Set<string>();
	let unidentified = 0;

	for (const item of items) {
		if (item.count <= 0) continue;
		if (!item.part_id) {
			unidentified += item.count;
			if (item.category_id) unidentifiedCategories.add(item.category_id);
			continue;
		}
		if (item.category_id && setIds.has(item.category_id)) continue;
		const color_id = String(item.color_id ?? '');
		const key = `${item.part_id}|${color_id}`;
		const spare = spares.get(key) ?? {
			part_num: item.part_id,
			color_id,
			count: 0,
			categories: new Set<string>(),
			preview_url: item.brickognize_preview_url ?? null
		};
		spare.count += item.count;
		if (item.category_id) spare.categories.add(item.category_id);
		spares.set(key, spare);
	}

	const samePart = (partNum: string) =>
		[...spares.values()]
			.filter((spare) => spare.part_num === partNum && spare.count > 0)
			.sort((a, b) => b.count - a.count);
	const exactSpare = (part: PickSetPart) =>
		String(part.color_id) === ANY_COLOR
			? samePart(part.part_num)
			: [spares.get(`${part.part_num}|${String(part.color_id)}`)].filter(
					(spare): spare is Spare => spare !== undefined
				);

	// Take the pieces already moved into a bag off what the bins hold: the
	// set's own color first, then the same part in whatever color has most
	// (a piece moved from the reserve list that was read as another color).
	for (const set of sets) {
		for (const part of set.parts) {
			let moved = part.quantity_moved ?? 0;
			for (const spare of [...exactSpare(part), ...samePart(part.part_num)]) {
				if (moved <= 0) break;
				const taken = Math.min(moved, spare.count);
				spare.count -= taken;
				moved -= taken;
			}
		}
	}

	// What the bins hold now, before the picks take their share.
	const names = new Map<string, string>();
	for (const set of sets) {
		for (const part of set.parts) {
			if (part.part_name && !names.has(part.part_num)) names.set(part.part_num, part.part_name);
		}
	}
	const reserve: ReservePiece[] = [...spares.values()]
		.filter((spare) => spare.count > 0)
		.map((spare) => ({
			part_num: spare.part_num,
			part_name: names.get(spare.part_num) ?? null,
			color_id: spare.color_id,
			count: spare.count,
			categories: [...spare.categories],
			preview_url: spare.preview_url,
			needs: sets.flatMap((set) =>
				set.parts
					.filter(
						(part) => part.part_num === spare.part_num && part.quantity_found < part.quantity_needed
					)
					.map((part) => ({
						set_id: set.id,
						set_color_id: String(part.color_id),
						missing: part.quantity_needed - part.quantity_found
					}))
			)
		}))
		.sort(
			(a, b) =>
				Number(b.needs.length > 0) - Number(a.needs.length > 0) ||
				(a.part_name ?? a.part_num).localeCompare(b.part_name ?? b.part_num)
		);

	const picks: Pick[] = [];
	const waiting = new Map<string, number>();
	for (const set of sets) {
		for (const part of set.parts) {
			let missing = part.quantity_needed - part.quantity_found;
			if (missing <= 0) continue;
			for (const spare of exactSpare(part)) {
				if (missing <= 0) break;
				const count = Math.min(missing, spare.count);
				if (count <= 0) continue;
				spare.count -= count;
				missing -= count;
				picks.push({
					set_id: set.id,
					part_num: part.part_num,
					part_name: part.part_name ?? null,
					set_color_id: String(part.color_id),
					color_id: spare.color_id,
					count,
					from_categories: [...spare.categories],
					preview_url: spare.preview_url
				});
				const key = partKey(set.id, part.part_num, part.color_id);
				waiting.set(key, (waiting.get(key) ?? 0) + count);
			}
		}
	}

	return {
		picks,
		waiting,
		reserve,
		unidentified: { count: unidentified, categories: [...unidentifiedCategories] }
	};
}
