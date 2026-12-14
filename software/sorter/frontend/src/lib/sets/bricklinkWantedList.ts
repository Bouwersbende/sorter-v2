// The missing pieces of a set profile as a BrickLink Wanted List upload
// (BrickLink: Want > Upload > "BrickLink XML format"), so they can be bought.
//
// Part numbers and color IDs in the set progress are BrickLink's already. A
// part any color will do (color -1) is listed without a color. Each item's
// remarks say which bag (zakje) needs how many, so the pieces can be sorted
// into the bags when the order arrives.

export type WantedPart = {
	part_num: string;
	color_id: string | number;
	missing: number;
	sets: { id: string; missing: number }[];
};

// BrickLink cuts remarks off at 255 characters.
const REMARKS_MAX = 255;

function escapeXml(value: string): string {
	return value
		.replace(/&/g, '&amp;')
		.replace(/</g, '&lt;')
		.replace(/>/g, '&gt;')
		.replace(/"/g, '&quot;')
		.replace(/'/g, '&apos;');
}

export function wantedListRemarks(
	sets: { id: string; missing: number }[],
	setName: (id: string) => string
): string {
	const text = `Zakje: ${sets.map((set) => `${setName(set.id)} (${set.missing}x)`).join(', ')}`;
	return text.length > REMARKS_MAX ? `${text.slice(0, REMARKS_MAX - 3)}...` : text;
}

export function bricklinkWantedListXml(
	parts: WantedPart[],
	setName: (id: string) => string
): string {
	const items = parts
		.filter((part) => part.missing > 0)
		.map((part) => {
			const color = String(part.color_id);
			return [
				'<ITEM>',
				'<ITEMTYPE>P</ITEMTYPE>',
				`<ITEMID>${escapeXml(part.part_num)}</ITEMID>`,
				color === '-1' ? '' : `<COLOR>${escapeXml(color)}</COLOR>`,
				`<MINQTY>${part.missing}</MINQTY>`,
				`<REMARKS>${escapeXml(wantedListRemarks(part.sets, setName))}</REMARKS>`,
				'<NOTIFY>N</NOTIFY>',
				'</ITEM>'
			].join('');
		});
	return `<INVENTORY>\n${items.join('\n')}\n</INVENTORY>\n`;
}

// The machine's UI is served over plain http, where navigator.clipboard is not
// there; a selected textarea and execCommand('copy') still work there.
export async function copyText(text: string): Promise<boolean> {
	try {
		if (navigator.clipboard && window.isSecureContext) {
			await navigator.clipboard.writeText(text);
			return true;
		}
	} catch {
		// Fall through to the older way.
	}
	const area = document.createElement('textarea');
	area.value = text;
	area.setAttribute('readonly', '');
	area.style.position = 'fixed';
	area.style.opacity = '0';
	document.body.appendChild(area);
	area.select();
	let ok = false;
	try {
		ok = document.execCommand('copy');
	} catch {
		ok = false;
	}
	area.remove();
	return ok;
}
