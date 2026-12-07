<script lang="ts">
	import { onMount } from 'svelte';
	import { confirmDialog } from '$lib/confirm.svelte';
	import { getMachinesContext, getMachineContext } from '$lib/machines/context';
	import { getBackendHttpBase, machineHttpBaseUrlFromWsUrl } from '$lib/backend';
	import ChevronDown from '@lucide/svelte/icons/chevron-down';
	import ChevronRight from '@lucide/svelte/icons/chevron-right';
	import CheckCheck from '@lucide/svelte/icons/check-check';
	import Minus from '@lucide/svelte/icons/minus';
	import PackageCheck from '@lucide/svelte/icons/package-check';
	import Plus from '@lucide/svelte/icons/plus';
	import Printer from '@lucide/svelte/icons/printer';
	import ShoppingCart from '@lucide/svelte/icons/shopping-cart';
	import RotateCcw from '@lucide/svelte/icons/rotate-ccw';
	import Recycle from '@lucide/svelte/icons/recycle';
	import AppShell from '$lib/components/AppShell.svelte';
	import Alert from '$lib/components/ui/Alert.svelte';
	import Button from '$lib/components/ui/Button.svelte';
	import EmptyState from '$lib/components/ui/EmptyState.svelte';
	import PageHeader from '$lib/components/ui/PageHeader.svelte';
	import Panel from '$lib/components/ui/Panel.svelte';
	import PartTile from '$lib/components/ui/PartTile.svelte';
	import Badge from '$lib/components/ui/Badge.svelte';
	import SavedRuns from '$lib/components/sets/SavedRuns.svelte';
	import type { RunSummary } from '$lib/sets/savedRuns';
	import { partImageUrl } from '$lib/components/bins/pieces';
	import type { BinContents } from '$lib/components/bins/types';
	import { planPicks, partKey } from '$lib/sets/pickList';
	import { sortingProfileStore } from '$lib/stores/sortingProfile.svelte';
	import ProgressBar from '$lib/components/ui/ProgressBar.svelte';
	import Spinner from '$lib/components/ui/Spinner.svelte';
	import Stat from '$lib/components/ui/Stat.svelte';
	import Textarea from '$lib/components/ui/Textarea.svelte';
	import { bricklinkWantedListXml, copyText } from '$lib/sets/bricklinkWantedList';

	type SetPart = {
		part_num: string;
		color_id: string | number;
		part_name?: string | null;
		color_name?: string | null;
		quantity_needed: number;
		// Sorted plus counted by hand.
		quantity_found: number;
		// The machine's share, then the two hand counts: found anywhere, and
		// moved out of the other bins from the "Pieces to move" list.
		quantity_sorted?: number;
		quantity_by_hand?: number;
		quantity_moved?: number;
	};

	type HandSource = 'bins' | 'elsewhere';

	type SetProgress = {
		id: string;
		set_num: string;
		name: string;
		img_url: string | null;
		total_needed: number;
		total_found: number;
		pct: number;
		parts: SetPart[];
	};

	type ProgressData = {
		is_set_based: boolean;
		message?: string | null;
		progress: {
			// The saved run these counts belong to (see SavedRuns).
			active_save_id?: string | null;
			overall_needed: number;
			overall_found: number;
			overall_pct: number;
			sets: SetProgress[];
		} | null;
	};

	const manager = getMachinesContext();
	let activeBaseUrl = $state(currentBackendBaseUrl());

	type ColorInfo = { name: string; rgb?: string | null };

	let data = $state<ProgressData | null>(null);
	let bins = $state<BinContents[]>([]);
	let colors = $state<Map<string, ColorInfo>>(new Map());
	let categoryNames = $state<Record<string, string>>({});
	let error = $state<string | null>(null);
	let expanded_sets = $state<Set<string>>(new Set());
	// Sets that list their complete parts too, so a piece can be marked missing.
	let adding_sets = $state<Set<string>>(new Set());
	let resetting = $state(false);
	let emptyingOther = $state(false);
	// Bumped after a reset, so the saved runs list is read again.
	let runsRefresh = $state(0);
	let notice = $state<string | null>(null);
	// The part whose hand count is being saved, so its buttons wait for it.
	let counting = $state<string | null>(null);

	function currentBackendBaseUrl(): string {
		return (
			machineHttpBaseUrlFromWsUrl(
				manager.selectedMachine?.status === 'connected' ? manager.selectedMachine.url : null
			) ?? getBackendHttpBase()
		);
	}

	function toggleExpand(setId: string) {
		const next = new Set(expanded_sets);
		if (next.has(setId)) next.delete(setId);
		else next.add(setId);
		expanded_sets = next;
	}

	function toggleAdding(setId: string) {
		const next = new Set(adding_sets);
		if (next.has(setId)) next.delete(setId);
		else next.add(setId);
		adding_sets = next;
	}

	async function fetchProgress() {
		const base = currentBackendBaseUrl();
		try {
			const [res, contents] = await Promise.all([
				fetch(`${base}/api/set-progress`),
				fetch(`${base}/api/bins/contents`)
			]);
			if (!res.ok) throw new Error(`HTTP ${res.status}`);
			data = await res.json();
			bins = contents.ok ? ((await contents.json()).bins ?? []) : [];
			error = null;
		} catch (e) {
			error = e instanceof Error ? e.message : 'Failed to load';
		}
	}

	async function resetProgress() {
		if (resetting || !data?.is_set_based) return;
		if (
			!(await confirmDialog({
				title: 'Start a new run?',
				message:
					'Stop sorting first. The counts on this page are saved as a run you can load again under Saved runs. Then every count goes back to zero, the ones counted by hand too, and every bin is emptied. Bin assignments and piece history stay.',
				action: 'Save and reset',
				danger: true
			}))
		)
			return;
		resetting = true;
		try {
			const res = await fetch(`${currentBackendBaseUrl()}/api/set-progress/reset`, {
				method: 'POST'
			});
			if (!res.ok) {
				const detail = await res.json().catch(() => null);
				throw new Error(detail?.detail ?? `HTTP ${res.status}`);
			}
			data = await res.json();
			error = null;
			notice = data?.message ?? 'Set progress reset to zero.';
			runsRefresh += 1;
			void fetchProgress();
		} catch (e) {
			error = e instanceof Error ? e.message : 'Failed to reset set progress';
		} finally {
			resetting = false;
		}
	}

	type OtherBin = {
		layer_index: number;
		bin_index: number;
		category_ids: string[];
		piece_count: number;
	};

	// Empty the bins that are not a bag's own (Overig, Discard) when their
	// pieces go through the machine again: their records go, so the move lists
	// only show what lands in them from now on. Set progress stays.
	async function emptyOtherBins() {
		if (emptyingOther) return;
		const base = currentBackendBaseUrl();
		emptyingOther = true;
		try {
			const post = async (dryRun: boolean) => {
				const res = await fetch(
					`${base}/api/set-progress/empty-other-bins${dryRun ? '?dry_run=true' : ''}`,
					{ method: 'POST' }
				);
				const body = await res.json().catch(() => null);
				if (!res.ok) throw new Error(body?.detail ?? `HTTP ${res.status}`);
				return body;
			};
			const preview: OtherBin[] = (await post(true)).bins ?? [];
			const list = preview
				.map(
					(bin) =>
						`${bin.category_ids.map(categoryName).join(', ')} (layer ${bin.layer_index + 1}, bin ${bin.bin_index + 1}, ${bin.piece_count} pieces)`
				)
				.join('; ');
			if (
				!(await confirmDialog({
					title: 'Empty the other bins for a retry?',
					message: `This empties ${list}. Take the pieces out and run them through the machine again. The Sets page then only lists what lands in these bins from now on. Set progress stays as it is: pieces you marked moved stay found.`,
					action: 'Empty these bins'
				}))
			)
				return;
			const done = await post(false);
			if (done.progress) data = { is_set_based: true, progress: done.progress };
			error = null;
			notice = done.message ?? 'Emptied the other bins.';
			await fetchProgress();
		} catch (e) {
			error = e instanceof Error ? e.message : 'Emptying the other bins failed';
		} finally {
			emptyingOther = false;
		}
	}

	function handCount(part: SetPart): number {
		return (part.quantity_by_hand ?? 0) + (part.quantity_moved ?? 0);
	}

	// Count pieces of a set's part found by hand (delta > 0) or take them back
	// (delta < 0): the hand counts first, then what the machine sorted. The
	// backend keeps it between zero and what the set needs.
	async function countByHand(
		setId: string,
		partNum: string,
		colorId: string | number,
		delta: number,
		source: HandSource
	) {
		const key = partKey(setId, partNum, colorId);
		if (counting) return;
		counting = key;
		try {
			const res = await fetch(`${currentBackendBaseUrl()}/api/set-progress/by-hand`, {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({
					set_id: setId,
					part_num: partNum,
					color_id: String(colorId),
					delta,
					source
				})
			});
			if (!res.ok) {
				const detail = await res.json().catch(() => null);
				throw new Error(detail?.detail ?? `HTTP ${res.status}`);
			}
			data = await res.json();
			error = null;
		} catch (e) {
			error = e instanceof Error ? e.message : 'Failed to save the count';
		} finally {
			counting = null;
		}
	}

	// Names for what the progress payload only has as IDs: colors and the
	// profile's categories. Both are optional; the page shows IDs without them.
	async function fetchNames() {
		const base = currentBackendBaseUrl();
		try {
			const res = await fetch(`${base}/api/pieces/colors`);
			const results: { id: number; name: string; rgb?: string | null }[] = res.ok
				? ((await res.json()).results ?? [])
				: [];
			colors = new Map(results.map((c) => [String(c.id), { name: c.name, rgb: c.rgb }]));
		} catch {
			colors = new Map();
		}
		try {
			const profile = await sortingProfileStore.load(base);
			categoryNames = Object.fromEntries(
				Object.entries(profile.categories ?? {}).map(([id, category]) => [id, category.name ?? id])
			);
		} catch {
			categoryNames = {};
		}
	}

	onMount(() => {
		fetchProgress();
		void fetchNames();
		const interval = setInterval(fetchProgress, 3000);
		return () => clearInterval(interval);
	});

	$effect(() => {
		const nextBaseUrl = currentBackendBaseUrl();
		if (nextBaseUrl === activeBaseUrl) return;
		activeBaseUrl = nextBaseUrl;
		data = null;
		bins = [];
		error = null;
		notice = null;
		void fetchProgress();
		void fetchNames();
	});

	const progress = $derived(data?.progress);
	const is_set_based = $derived(data?.is_set_based ?? false);

	// The counts on the page as a saved run's summary, for the loaded run.
	const liveSummary = $derived<RunSummary | null>(
		progress
			? {
					found: progress.overall_found,
					needed: progress.overall_needed,
					sets: progress.sets.map((set) => ({
						id: set.id,
						set_num: set.set_num,
						name: set.name,
						found: set.total_found,
						needed: set.total_needed
					}))
				}
			: null
	);

	function runChanged(next: unknown, message: string) {
		data = next as ProgressData;
		error = null;
		notice = message;
		void fetchProgress();
	}

	const plan = $derived(
		planPicks(
			progress?.sets ?? [],
			bins.flatMap((bin) => bin.items)
		)
	);
	const setNames = $derived(
		new Map((progress?.sets ?? []).map((set) => [set.id, set.name || set.set_num]))
	);

	// Which sections are open; remembered per browser, so a closed one stays closed.
	type Section = 'move' | 'reserve' | 'missing';
	const OPEN_KEY = 'sorter.sets.open';
	const OPEN_DEFAULT: Record<Section, boolean> = { move: true, reserve: true, missing: false };
	let open = $state<Record<Section, boolean>>(loadOpen());

	function loadOpen(): Record<Section, boolean> {
		try {
			const raw = localStorage.getItem(OPEN_KEY);
			if (raw) return { ...OPEN_DEFAULT, ...JSON.parse(raw) };
		} catch {
			// No storage (a private window): every section starts as it does by default.
		}
		return { ...OPEN_DEFAULT };
	}

	function toggleSection(section: Section) {
		open = { ...open, [section]: !open[section] };
		try {
			localStorage.setItem(OPEN_KEY, JSON.stringify(open));
		} catch {
			// Not remembered; it still opens and closes.
		}
	}

	// Reserve pieces a bag can take: the rest stay in the reserve bin.
	const movable = $derived(plan.reserve.filter((piece) => piece.needs.length > 0));
	const movableCount = $derived(movable.reduce((sum, piece) => sum + piece.count, 0));

	const missingPieces = $derived(
		progress ? Math.max(progress.overall_needed - progress.overall_found, 0) : 0
	);

	// Every missing piece, one row per part and color across all bags, most first.
	type MissingRow = {
		part_num: string;
		color_id: string | number;
		part_name: string | null;
		color_name: string | null;
		missing: number;
		sets: { id: string; missing: number }[];
	};
	const missingRanking = $derived.by(() => {
		const rows = new Map<string, MissingRow>();
		for (const set of progress?.sets ?? []) {
			for (const part of set.parts) {
				const missing = part.quantity_needed - part.quantity_found;
				if (missing <= 0) continue;
				const key = `${part.part_num}|${part.color_id}`;
				const row = rows.get(key) ?? {
					part_num: part.part_num,
					color_id: part.color_id,
					part_name: part.part_name ?? null,
					color_name: part.color_name ?? null,
					missing: 0,
					sets: []
				};
				row.missing += missing;
				row.sets.push({ id: set.id, missing });
				rows.set(key, row);
			}
		}
		return [...rows.values()].sort(
			(a, b) =>
				b.missing - a.missing ||
				(a.part_name ?? a.part_num).localeCompare(b.part_name ?? b.part_num)
		);
	});

	// Color names the set parts carry (from the pieces this machine has
	// classified), for when the palette from Hive is not there.
	const partColorNames = $derived(
		new Map(
			(progress?.sets ?? []).flatMap((set) =>
				set.parts
					.filter((part) => part.color_name)
					.map((part) => [String(part.color_id), part.color_name as string] as const)
			)
		)
	);

	function colorOf(colorId: string | number, colorName?: string | null): ColorInfo {
		const id = String(colorId);
		if (id === '-1') return { name: 'Any color' };
		const known = colors.get(id);
		return known ?? { name: colorName ?? partColorNames.get(id) ?? `Color ${id}` };
	}

	// The missing pieces as a BrickLink Wanted List upload, copied to the
	// clipboard. Shown to copy by hand when the browser will not copy it.
	let wantedListXml = $state<string | null>(null);

	async function exportWantedList() {
		const xml = bricklinkWantedListXml(missingRanking, (id) => setNames.get(id) ?? id);
		const pieces = missingRanking.reduce((sum, row) => sum + row.missing, 0);
		if (await copyText(xml)) {
			wantedListXml = null;
			error = null;
			notice = `BrickLink wanted list copied: ${missingRanking.length} parts, ${pieces} pieces. On BrickLink go to Want > Upload, paste it, and pick or create a wanted list. Each part's remarks say which zakje it goes into.`;
		} else {
			wantedListXml = xml;
			notice = null;
		}
	}

	function categoryName(id: string): string {
		return categoryNames[id] ?? id;
	}

	function categoryList(ids: string[]): string {
		return ids.map(categoryName).join(', ') || 'another bin';
	}
</script>

{#snippet sectionToggle(section: Section)}
	<Button
		size="sm"
		variant="ghost"
		icon={open[section] ? ChevronDown : ChevronRight}
		onclick={() => toggleSection(section)}>{open[section] ? 'Hide' : 'Show'}</Button
	>
{/snippet}

<svelte:head><title>Sorter - Set progress</title></svelte:head>

<AppShell>
	<div class="mx-auto flex w-full max-w-[1500px] flex-col gap-(--gap-panels) px-4 py-6 sm:px-6">
		<PageHeader
			title="Set progress"
			description="How many of each set's parts have been found so far: sorted by the machine, plus what you counted by hand."
		>
			{#snippet actions()}
				<Button icon={Printer} href="/dashboard/sets/checklist">Checklist</Button>
				{#if is_set_based}
					<Button icon={Recycle} loading={emptyingOther} onclick={emptyOtherBins}
						>Empty other bins for a retry</Button
					>
					<Button icon={RotateCcw} variant="danger" loading={resetting} onclick={resetProgress}
						>New run</Button
					>
				{/if}
			{/snippet}
		</PageHeader>

		{#if error}<Alert tone="danger">{error}</Alert>{/if}
		{#if notice}<Alert tone="success">{notice}</Alert>{/if}

		{#if !is_set_based}
			<EmptyState title="The active sorting profile is not set-based">
				Assign a set-based profile to track progress.
			</EmptyState>
		{:else if progress}
			<SavedRuns
				baseUrl={activeBaseUrl}
				activeSaveId={progress.active_save_id ?? null}
				live={liveSummary}
				refreshKey={runsRefresh}
				onprogress={runChanged}
				onerror={(message) => (error = message)}
			/>

			<Panel flush title="Overall progress">
				<div
					class="grid grid-cols-1 divide-y divide-line border-t border-line sm:grid-cols-3 sm:divide-x sm:divide-y-0"
				>
					<Stat
						label="Pieces still missing"
						value={missingPieces}
						tone={missingPieces > 0 ? 'warning' : 'success'}
					/>
					<Stat
						label="Pieces found"
						value="{progress.overall_found} / {progress.overall_needed}"
						hint="{progress.overall_pct}%"
					/>
					<Stat label="Different parts missing" value={missingRanking.length} />
				</div>
				<div class="border-t border-line px-(--pad-panel) py-4">
					<ProgressBar value={progress.overall_pct} label="Overall progress" />
				</div>
			</Panel>

			<Panel
				flush
				title="Missing pieces"
				description="{missingPieces} pieces in {missingRanking.length} parts, the part missing most first, with the bags that miss it."
			>
				{#snippet actions()}
					{#if missingRanking.length > 0}
						<Button size="sm" icon={ShoppingCart} onclick={exportWantedList}
							>Copy BrickLink wanted list</Button
						>
					{/if}
					{@render sectionToggle('missing')}
				{/snippet}
				{#if wantedListXml}
					<div class="flex flex-col gap-2 px-(--pad-panel) pb-4">
						<Alert tone="warning">
							The browser would not copy the wanted list. Select all of it below, copy it, and paste
							it on BrickLink under Want > Upload.
						</Alert>
						<Textarea
							value={wantedListXml}
							rows={8}
							readonly
							class="font-mono text-xs"
							onfocus={(e) => e.currentTarget.select()}
						/>
						<span
							><Button size="sm" variant="ghost" onclick={() => (wantedListXml = null)}
								>Close</Button
							></span
						>
					</div>
				{/if}
				{#if open.missing}
					{#if missingRanking.length === 0}
						<p class="px-(--pad-panel) pb-4 text-sm text-ink-muted">Every bag is complete.</p>
					{:else}
						<div class="divide-y divide-line border-t border-line">
							{#each missingRanking as row (`${row.part_num}|${row.color_id}`)}
								<PartTile
									name={row.part_name || row.part_num}
									imgUrl={partImageUrl(row.part_num, row.color_id)}
									bricklinkId={row.part_num}
									color={colorOf(row.color_id, row.color_name)}
									quantity={row.missing}
								>
									{#each row.sets as set (set.id)}
										<Badge>{set.missing} for {setNames.get(set.id) ?? set.id}</Badge>
									{/each}
								</PartTile>
							{/each}
						</div>
					{/if}
				{/if}
			</Panel>

			<Panel
				flush
				title="Pieces to move into the bags"
				description="Parts the bags still need that are in another bin, in the right color. Each piece goes to the lowest bag that needs it. Mark a piece moved once it is in its bag."
			>
				{#snippet actions()}{@render sectionToggle('move')}{/snippet}
				{#if !open.move}
					<!-- Closed. -->
				{:else if plan.picks.length === 0}
					<p class="px-(--pad-panel) pb-4 text-sm text-ink-muted">
						None of the missing parts are in the other bins in the right color. Check the reserve
						bin below.
					</p>
				{:else}
					<div class="divide-y divide-line border-t border-line">
						{#each plan.picks as pick (`${pick.set_id}|${pick.part_num}|${pick.set_color_id}|${pick.color_id}`)}
							{@const busy = counting === partKey(pick.set_id, pick.part_num, pick.set_color_id)}
							<PartTile
								name={pick.part_name || pick.part_num}
								imgUrl={partImageUrl(pick.part_num, pick.color_id)}
								fallbackImgUrl={pick.preview_url}
								bricklinkId={pick.part_num}
								color={colorOf(pick.color_id)}
								quantity={pick.count}
							>
								<Badge tone="primary">Into {setNames.get(pick.set_id) ?? pick.set_id}</Badge>
								<Badge>From {categoryList(pick.from_categories)}</Badge>
								<Button
									size="sm"
									icon={PackageCheck}
									loading={busy}
									disabled={counting !== null && !busy}
									onclick={() =>
										countByHand(pick.set_id, pick.part_num, pick.set_color_id, 1, 'bins')}
									>Moved 1</Button
								>
								{#if pick.count > 1}
									<Button
										size="sm"
										disabled={counting !== null}
										onclick={() =>
											countByHand(
												pick.set_id,
												pick.part_num,
												pick.set_color_id,
												pick.count,
												'bins'
											)}>Moved all {pick.count}</Button
									>
								{/if}
							</PartTile>
						{/each}
					</div>
				{/if}
			</Panel>

			<Panel
				flush
				title="In the reserve bin"
				description="The {movableCount} pieces in the bins that are not a bag's own that a bag still misses, in any color, with those bags. The color is what the machine read, so check it against the bag's color before you move a piece."
			>
				{#snippet actions()}{@render sectionToggle('reserve')}{/snippet}
				{#if open.reserve}
					{#if plan.unidentified.count > 0}
						<div class="px-(--pad-panel) pb-3">
							<Alert tone="info">
								{plan.unidentified.count} unidentified {plan.unidentified.count === 1
									? 'piece is'
									: 'pieces are'} in
								{categoryList(plan.unidentified.categories)}. They have no part number, so check
								them against the missing parts of each bag below, starting with the lowest bag.
							</Alert>
						</div>
					{/if}
					{#if movable.length === 0}
						<p class="px-(--pad-panel) pb-4 text-sm text-ink-muted">
							None of the identified pieces in the other bins is a part a bag still misses.
						</p>
					{:else}
						<div class="divide-y divide-line border-t border-line">
							{#each movable as piece (`${piece.part_num}|${piece.color_id}`)}
								<PartTile
									name={piece.part_name || piece.part_num}
									imgUrl={partImageUrl(piece.part_num, piece.color_id)}
									fallbackImgUrl={piece.preview_url}
									bricklinkId={piece.part_num}
									color={piece.color_id === 'any_color'
										? { name: 'Color not read' }
										: colorOf(piece.color_id)}
									quantity={piece.count}
								>
									<Badge>In {categoryList(piece.categories)}</Badge>
									{#each piece.needs as need (`${need.set_id}|${need.set_color_id}`)}
										{@const key = partKey(need.set_id, piece.part_num, need.set_color_id)}
										<Button
											size="sm"
											icon={PackageCheck}
											loading={counting === key}
											disabled={counting !== null && counting !== key}
											onclick={() =>
												countByHand(need.set_id, piece.part_num, need.set_color_id, 1, 'bins')}
											>Moved 1 into {setNames.get(need.set_id) ?? need.set_id}: needs {need.missing}
											{colorOf(need.set_color_id).name}</Button
										>
									{/each}
								</PartTile>
							{/each}
						</div>
					{/if}
				{/if}
			</Panel>

			<div class="grid grid-cols-1 gap-(--gap-panels) md:grid-cols-2 xl:grid-cols-3">
				{#each progress.sets as set_progress (set_progress.id)}
					{@const is_expanded = expanded_sets.has(set_progress.id)}
					{@const is_adding = adding_sets.has(set_progress.id)}
					{@const missing_parts = set_progress.parts.filter(
						(p) => p.quantity_found < p.quantity_needed
					)}
					{@const listed_parts = set_progress.parts.filter(
						(p) => is_adding || p.quantity_found < p.quantity_needed || handCount(p) > 0
					)}
					<Panel flush class="h-full">
						<button
							type="button"
							aria-expanded={is_expanded}
							class="flex w-full items-start gap-3 px-(--pad-panel) py-4 text-left transition-colors hover:bg-hover"
							onclick={() => toggleExpand(set_progress.id)}
						>
							<span class="mt-0.5 shrink-0 text-ink-muted">
								{#if is_expanded}<ChevronDown size={16} />{:else}<ChevronRight size={16} />{/if}
							</span>
							<span class="min-w-0 flex-1">
								<span class="flex items-baseline justify-between gap-2">
									<span class="min-w-0">
										<span class="block truncate text-sm font-medium text-ink">
											{set_progress.name || set_progress.set_num}
										</span>
										{#if set_progress.name && set_progress.name !== set_progress.set_num}
											<span class="num block truncate text-xs text-ink-muted"
												>{set_progress.set_num}</span
											>
										{/if}
									</span>
									<span class="num shrink-0 text-xs text-ink-muted">
										{set_progress.total_found}/{set_progress.total_needed} ({set_progress.pct}%)
									</span>
								</span>
								<span class="mt-2 block">
									<ProgressBar
										value={Math.min(set_progress.pct, 100)}
										label="Progress of {set_progress.name || set_progress.set_num}"
										tone={set_progress.pct >= 100 ? 'success' : 'primary'}
									/>
								</span>
								<span
									class="mt-2 block text-sm {missing_parts.length > 0
										? 'text-ink-muted'
										: 'text-success-ink'}"
								>
									{missing_parts.length > 0
										? `${missing_parts.length} parts still missing`
										: 'Complete'}
								</span>
							</span>
						</button>

						{#if is_expanded}
							<div
								class="flex items-center justify-between gap-2 border-t border-line px-(--pad-panel) py-2"
							>
								<span class="text-xs text-ink-muted">
									{is_adding
										? 'Every part is listed. Press minus on a part to mark one piece missing.'
										: 'Missing parts and parts counted by hand.'}
								</span>
								<Button
									size="sm"
									variant={is_adding ? 'primary' : 'secondary'}
									icon={is_adding ? CheckCheck : Plus}
									onclick={() => toggleAdding(set_progress.id)}
									>{is_adding ? 'Done' : 'Add a missing piece'}</Button
								>
							</div>
						{/if}
						{#if is_expanded && listed_parts.length > 0}
							<div class="divide-y divide-line border-t border-line">
								{#each listed_parts as part (`${part.part_num}|${part.color_id}`)}
									{@const key = partKey(set_progress.id, part.part_num, part.color_id)}
									{@const waiting = plan.waiting.get(key) ?? 0}
									{@const by_hand = handCount(part)}
									{@const complete = part.quantity_found >= part.quantity_needed}
									{@const missing = part.quantity_needed - part.quantity_found}
									{@const name = part.part_name || part.part_num}
									<PartTile
										{name}
										imgUrl={partImageUrl(part.part_num, part.color_id)}
										bricklinkId={part.part_num}
										color={colorOf(part.color_id, part.color_name)}
										quantity={part.quantity_needed}
										found={part.quantity_found}
									>
										<span class="flex gap-1">
											<Button
												size="sm"
												icon={Minus}
												label="Mark one {name} missing"
												disabled={part.quantity_found === 0 || counting !== null}
												onclick={() =>
													countByHand(
														set_progress.id,
														part.part_num,
														part.color_id,
														-1,
														'elsewhere'
													)}
											/>
											<Button
												size="sm"
												icon={Plus}
												label="Count one {name} found by hand"
												loading={counting === key}
												disabled={complete || (counting !== null && counting !== key)}
												onclick={() =>
													countByHand(
														set_progress.id,
														part.part_num,
														part.color_id,
														1,
														'elsewhere'
													)}
											/>
											<Button
												size="sm"
												icon={CheckCheck}
												label="Mark every {name} found"
												disabled={complete || counting !== null}
												onclick={() =>
													countByHand(
														set_progress.id,
														part.part_num,
														part.color_id,
														missing,
														'elsewhere'
													)}
											/>
										</span>
										{#if waiting > 0}<Badge tone="primary">{waiting} in another bin</Badge>{/if}
										{#if by_hand > 0}<Badge>{by_hand} by hand</Badge>{/if}
									</PartTile>
								{/each}
							</div>
						{/if}
					</Panel>
				{/each}
			</div>
		{:else}
			<p class="flex items-center justify-center gap-2 py-12 text-sm text-ink-muted">
				<Spinner size={16} />
				Loading the set progress
			</p>
		{/if}
	</div>
</AppShell>
