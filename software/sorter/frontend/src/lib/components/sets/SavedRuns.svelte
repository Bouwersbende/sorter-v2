<!--
	The saved runs of set progress: one pass of sets through the machine each
	(a second box of 75355, say), kept as a file on the machine. The five most
	recently updated are listed with a one-sentence summary; "Show all" lists
	every one. Loading a run saves the one loaded now first, so switching never
	loses counts. The run loaded now is listed with its live counts.
-->
<script lang="ts">
	import { confirmDialog } from '$lib/confirm.svelte';
	import Ellipsis from '@lucide/svelte/icons/ellipsis';
	import FolderOpen from '@lucide/svelte/icons/folder-open';
	import Save from '@lucide/svelte/icons/save';
	import Download from '@lucide/svelte/icons/download';
	import Upload from '@lucide/svelte/icons/upload';
	import Pencil from '@lucide/svelte/icons/pencil';
	import Trash2 from '@lucide/svelte/icons/trash-2';
	import Badge from '$lib/components/ui/Badge.svelte';
	import Button from '$lib/components/ui/Button.svelte';
	import Field from '$lib/components/ui/Field.svelte';
	import Input from '$lib/components/ui/Input.svelte';
	import Menu from '$lib/components/ui/Menu.svelte';
	import Modal from '$lib/components/ui/Modal.svelte';
	import Panel from '$lib/components/ui/Panel.svelte';
	import Spinner from '$lib/components/ui/Spinner.svelte';
	import { runSummary, formatSavedAt, type RunSummary } from '$lib/sets/savedRuns';

	type SavedRun = {
		id: string;
		name: string;
		auto_named: boolean;
		created_at: number;
		updated_at: number;
		summary: RunSummary;
		loadable: boolean;
	};

	let {
		baseUrl,
		activeSaveId,
		live,
		refreshKey = 0,
		onprogress,
		onerror
	}: {
		baseUrl: string;
		// The run the counts on the page belong to; null before anything is counted.
		activeSaveId: string | null;
		// The counts on the page, for the loaded run's summary.
		live: RunSummary | null;
		// Bumped by the page after it changed the runs itself (a reset).
		refreshKey?: number;
		// A save or load changed the counts: the new set progress and what happened.
		onprogress: (data: unknown, message: string) => void;
		onerror: (message: string) => void;
	} = $props();

	const RECENT = 5;
	let runs = $state<SavedRun[] | null>(null);
	let showAll = $state(false);
	let busy = $state<string | null>(null);
	let fileInput: HTMLInputElement;
	// The name dialog: saving the counts, or renaming a run.
	let naming = $state<{ mode: 'save' } | { mode: 'rename'; run: SavedRun } | null>(null);
	let nameValue = $state('');
	let nameError = $state<string | undefined>(undefined);

	const shown = $derived(showAll ? (runs ?? []) : (runs ?? []).slice(0, RECENT));
	const activeRun = $derived(runs?.find((run) => run.id === activeSaveId) ?? null);

	async function request(path: string, init?: RequestInit): Promise<any> {
		const res = await fetch(`${baseUrl}${path}`, init);
		const body = await res.json().catch(() => null);
		if (!res.ok) throw new Error(body?.detail ?? `HTTP ${res.status}`);
		return body;
	}

	async function load() {
		try {
			runs = (await request('/api/set-progress/saves')).saves ?? [];
		} catch (e) {
			onerror(e instanceof Error ? e.message : 'Failed to load the saved runs');
		}
	}

	// Again whenever the machine, the loaded run or the page's own changes do.
	$effect(() => {
		void baseUrl;
		void activeSaveId;
		void refreshKey;
		void load();
	});

	function openSave() {
		naming = { mode: 'save' };
		nameValue = activeRun && !activeRun.auto_named ? activeRun.name : '';
		nameError = undefined;
	}

	function openRename(run: SavedRun) {
		naming = { mode: 'rename', run };
		nameValue = run.name;
		nameError = undefined;
	}

	async function submitName(event: SubmitEvent) {
		event.preventDefault();
		if (!naming) return;
		const name = nameValue.trim();
		if (!name) {
			nameError = 'Give the run a name.';
			return;
		}
		const current = naming;
		busy = current.mode === 'save' ? 'save' : current.run.id;
		try {
			if (current.mode === 'save') {
				const data = await request('/api/set-progress/saves', {
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({ name })
				});
				onprogress(data, data.message ?? `Saved as "${name}".`);
			} else {
				await request(`/api/set-progress/saves/${current.run.id}`, {
					method: 'PATCH',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({ name })
				});
			}
			naming = null;
			await load();
		} catch (e) {
			nameError = e instanceof Error ? e.message : 'Saving failed';
		} finally {
			busy = null;
		}
	}

	async function loadRun(run: SavedRun) {
		if (busy) return;
		busy = run.id;
		try {
			const data = await request(`/api/set-progress/saves/${run.id}/load`, { method: 'POST' });
			onprogress(data, data.message ?? `Loaded "${run.name}".`);
			await load();
		} catch (e) {
			onerror(e instanceof Error ? e.message : 'Loading the run failed');
		} finally {
			busy = null;
		}
	}

	// A save file from elsewhere (a copy downloaded from this or another
	// machine): added to the list, then loaded when the profile has its sets.
	async function importFile(event: Event) {
		const input = event.currentTarget as HTMLInputElement;
		const file = input.files?.[0];
		input.value = '';
		if (!file || busy) return;
		busy = 'import';
		try {
			const data = await request('/api/set-progress/saves/import', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: await file.text()
			});
			onprogress(data, data.message ?? `Imported ${file.name}.`);
			await load();
		} catch (e) {
			onerror(`${file.name}: ${e instanceof Error ? e.message : 'importing it failed'}`);
		} finally {
			busy = null;
		}
	}

	async function deleteRun(run: SavedRun) {
		if (
			!(await confirmDialog({
				title: `Delete "${run.name}"?`,
				message: `${runSummary(run.summary)} The save file is deleted from the machine and cannot be brought back.`,
				action: 'Delete run',
				danger: true
			}))
		)
			return;
		busy = run.id;
		try {
			await request(`/api/set-progress/saves/${run.id}`, { method: 'DELETE' });
			await load();
		} catch (e) {
			onerror(e instanceof Error ? e.message : 'Deleting the run failed');
		} finally {
			busy = null;
		}
	}
</script>

<Panel
	flush
	title="Saved runs"
	description="Each run is one box of sets through the machine, saved as a file on the machine. Load a run to see its missing pieces again; the counts on this page are saved first. Download a run's file to keep a copy, and import it to bring it back."
>
	{#snippet actions()}
		<input
			bind:this={fileInput}
			type="file"
			accept=".json,application/json"
			class="hidden"
			onchange={importFile}
		/>
		<Button
			size="sm"
			variant="ghost"
			icon={Upload}
			loading={busy === 'import'}
			disabled={busy !== null && busy !== 'import'}
			onclick={() => fileInput.click()}>Import file</Button
		>
		<Button size="sm" icon={Save} loading={busy === 'save'} onclick={openSave}
			>{activeRun && !activeRun.auto_named ? 'Save' : 'Save as…'}</Button
		>
	{/snippet}

	{#if runs === null}
		<p class="flex items-center gap-2 px-(--pad-panel) pb-4 text-sm text-ink-muted">
			<Spinner size={16} /> Loading the saved runs
		</p>
	{:else if runs.length === 0}
		<p class="px-(--pad-panel) pb-4 text-sm text-ink-muted">
			No saved runs yet. The first piece counted makes an auto-save; give it a name with Save as.
		</p>
	{:else}
		<div class="divide-y divide-line border-t border-line">
			{#each shown as run (run.id)}
				{@const active = run.id === activeSaveId}
				<div
					class="flex items-center gap-3 px-(--pad-panel) py-3 {active ? 'bg-primary-soft' : ''}"
				>
					<div class="min-w-0 flex-1">
						<div class="flex flex-wrap items-center gap-2">
							<span class="truncate text-sm font-medium text-ink">{run.name}</span>
							{#if active}<Badge tone="primary">Loaded now</Badge>{/if}
							<span class="num text-xs text-ink-muted"
								>{formatSavedAt(
									run.updated_at
								)}{#if formatSavedAt(run.created_at) !== formatSavedAt(run.updated_at)}
									· started {formatSavedAt(run.created_at)}{/if}</span
							>
						</div>
						<p class="truncate text-sm text-ink-muted">
							{runSummary(active && live ? live : run.summary)}
						</p>
					</div>
					{#if !active}
						<Button
							size="sm"
							icon={FolderOpen}
							loading={busy === run.id}
							disabled={!run.loadable || (busy !== null && busy !== run.id)}
							title={run.loadable
								? undefined
								: 'Its sets are not in the active sorting profile. Switch to that profile first.'}
							onclick={() => loadRun(run)}>Load</Button
						>
					{/if}
					<Menu
						label="Run {run.name}"
						items={[
							{ label: 'Rename', icon: Pencil, onselect: () => openRename(run) },
							{
								label: 'Download file',
								icon: Download,
								href: `${baseUrl}/api/set-progress/saves/${run.id}/file`
							},
							'separator',
							{
								label: 'Delete',
								icon: Trash2,
								danger: true,
								disabled: active,
								hint: active ? 'loaded now' : undefined,
								onselect: () => void deleteRun(run)
							}
						]}
					>
						{#snippet trigger(props)}
							<Button
								{...props}
								size="sm"
								variant="ghost"
								icon={Ellipsis}
								label="More for {run.name}"
							/>
						{/snippet}
					</Menu>
				</div>
			{/each}
		</div>
		{#if runs.length > RECENT}
			<div class="border-t border-line px-(--pad-panel) py-2">
				<Button size="sm" variant="ghost" onclick={() => (showAll = !showAll)}
					>{showAll ? `Show the ${RECENT} most recent` : `Show all ${runs.length} runs`}</Button
				>
			</div>
		{/if}
	{/if}
</Panel>

<Modal
	open={naming !== null}
	title={naming?.mode === 'rename' ? 'Rename the run' : 'Save the run'}
	size="sm"
	onclose={() => (naming = null)}
>
	<form id="saved-run-name" onsubmit={submitName} class="flex flex-col gap-3">
		<Field
			label="Name"
			for="saved-run-name-input"
			help={naming?.mode === 'save'
				? 'Say which box it is, for instance "75355 customer box 2". The run keeps being saved under this name.'
				: undefined}
			error={nameError}
		>
			<Input
				id="saved-run-name-input"
				bind:value={nameValue}
				invalid={nameError !== undefined}
				maxlength={120}
				autocomplete="off"
			/>
		</Field>
	</form>
	{#snippet footer()}
		<Button onclick={() => (naming = null)}>Cancel</Button>
		<Button variant="primary" type="submit" form="saved-run-name" loading={busy !== null}
			>{naming?.mode === 'rename' ? 'Rename' : 'Save'}</Button
		>
	{/snippet}
</Modal>
