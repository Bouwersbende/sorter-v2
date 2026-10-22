<script lang="ts">
	import Badge from '$lib/components/ui/Badge.svelte';
	import Panel from '$lib/components/ui/Panel.svelte';
	import type { BinInfo } from './types';

	let { assignedBin }: { assignedBin?: BinInfo | null } = $props();
</script>

<!-- The bottom bucket remains the fallback for pieces that cannot use a bin. -->
<Panel title="Discard bin">
	{#snippet actions()}<Badge>{assignedBin ? `Bin ${assignedBin.global_index + 1}` : 'Bucket'}</Badge>{/snippet}
	{#if assignedBin}
		<p class="text-sm text-ink-muted">
			Unrecognized pieces and categories without an available bin route to bin
			{assignedBin.global_index + 1}. Oversized pieces and pieces that cannot safely use a bin
			still fall into the bottom bucket.
		</p>
	{:else}
		<p class="text-sm text-ink-muted">
			Unrecognized pieces fall into the bottom bucket. Assign “Discard / unknown” to a physical
			bin to collect them there; oversized pieces still use the bottom bucket.
		</p>
	{/if}
</Panel>
