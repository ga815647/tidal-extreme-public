// SPDX-License-Identifier: GPL-2.0
#include <linux/errno.h>
#include <linux/overflow.h>
#include <linux/slab.h>
#include <linux/usb.h>
#include "usbaudio.h"
#include <sound/pcm.h>
#include "card.h"
#include "nuc_dma_seam.h"

static bool reserve_window(struct snd_usb_dma_source *source,
			   struct snd_usb_dma_window *window,
			   struct snd_urb_ctx *ctx, unsigned int max_bytes)
{
	u64 offset;

	if (!window || window->generation != source->generation ||
	    !window->alias || source->next < window->start)
		return false;
	offset = source->next - window->start;
	if (offset >= window->bytes || max_bytes > window->bytes - offset ||
	    !refcount_inc_not_zero(&window->references))
		return false;

	ctx->dma_borrow.start = source->next;
	ctx->dma_borrow.max_bytes = max_bytes;
	WRITE_ONCE(ctx->dma_borrow.ever_borrowed, true);
	WRITE_ONCE(ctx->dma_borrow.window, window);
	return true;
}

/* Caller holds subs->lock. No allocations, maps or user-memory access here. */
int snd_usb_dma_reserve(struct snd_usb_substream *subs, struct snd_urb_ctx *ctx,
			unsigned int max_bytes, bool eligible)
{
	struct snd_usb_dma_source *source = subs->dma_source;
	struct snd_usb_dma_window *window;
	int i;

	lockdep_assert_held(&subs->lock);
	if (!source)
		return 0; /* Ordinary coherent-buffer path. */
	if (!eligible)
		return -EOPNOTSUPP; /* An armed epoch never consumes the ALSA copy ring. */
	if (ctx->dma_borrow.window)
		return -EBUSY;
	if (!max_bytes || source->next > source->end ||
	    max_bytes > source->end - source->next)
		return -EOVERFLOW;

	if (source->premap) {
		/* Each install advances by at most the overlap, which is
		 * shorter than one step. At EOF premap_next is source->end.
		 */
		window = source->premap;
		if (source->next >= source->premap_next) {
			window++;
			source->premap = window;
			source->premap_next = window < source->premap_last ?
				window[1].start : source->end;
		}
		return reserve_window(source, window, ctx, max_bytes) ? 1 : -EAGAIN;
	}
	for (i = 0; i < ARRAY_SIZE(source->windows); i++) {
		window = source->windows[(source->latest + 2 - i) % 2];
		if (reserve_window(source, window, ctx, max_bytes))
			return 1;
	}
	return -EAGAIN;
}

int snd_usb_dma_install(struct snd_usb_substream *subs, struct snd_urb_ctx *ctx,
			unsigned int bytes)
{
	struct snd_usb_dma_borrow *borrow = &ctx->dma_borrow;
	struct snd_usb_dma_source *source = subs->dma_source;
	struct snd_usb_dma_window *window = borrow->window;
	struct urb *urb = ctx->urb;
	dma_addr_t dma;
	u64 offset;

	lockdep_assert_held(&subs->lock);
	if (!window || !source || window->generation != source->generation ||
	    borrow->start != source->next || borrow->installed ||
	    !bytes || bytes > borrow->max_bytes)
		return -EIO;
	offset = borrow->start - window->start;
	if (check_add_overflow(window->dma, (dma_addr_t)offset, &dma))
		return -EOVERFLOW;

	borrow->original_buffer = urb->transfer_buffer;
	borrow->original_dma = urb->transfer_dma;
	borrow->original_flags = urb->transfer_flags;
	urb->transfer_buffer = (void *)(window->alias + offset);
	urb->transfer_dma = dma;
	urb->transfer_flags |= URB_NO_TRANSFER_DMA_MAP;
	borrow->installed = true;
	source->next += bytes; /* Prepared cursor. HCD accepts or aborts this epoch. */
	return 0;
}

/* No ctx may be reused until its normal/error giveback has returned this borrow. */
void snd_usb_dma_release(struct snd_urb_ctx *ctx)
{
	struct snd_usb_dma_borrow *borrow = &ctx->dma_borrow;
	struct snd_usb_dma_window *window;

	if (!READ_ONCE(borrow->window))
		return;
	window = xchg(&borrow->window, NULL);
	if (!window)
		return;
	if (borrow->installed) {
		ctx->urb->transfer_buffer = borrow->original_buffer;
		ctx->urb->transfer_dma = borrow->original_dma;
		ctx->urb->transfer_flags = borrow->original_flags;
		borrow->installed = false;
	}
	refcount_dec(&window->references);
}

#ifdef NUC_DMA_SEAM_SELFTEST
int snd_usb_dma_seam_selftest(void)
{
	u8 ordinary[96], mapped[128];
	struct snd_usb_dma_source source = { .generation = 3, .next = 24, .end = 128 };
	struct snd_usb_dma_window window = {
		.generation = 3, .start = 8, .bytes = 112, .dma = 0x123400, .alias = mapped
	};
	struct snd_usb_substream *subs;
	struct snd_urb_ctx *ctx;
	struct urb *urb;
	int result = -ENOMEM;

	subs = kzalloc(sizeof(*subs), GFP_KERNEL);
	ctx = kzalloc(sizeof(*ctx), GFP_KERNEL);
	urb = usb_alloc_urb(4, GFP_KERNEL);
	if (!subs || !ctx || !urb)
		goto out;
	spin_lock_init(&subs->lock);
	ctx->urb = urb;
	urb->transfer_buffer = ordinary;
	urb->transfer_dma = 0x4000;
	urb->transfer_flags = URB_ISO_ASAP;
	refcount_set(&window.references, 1);
	source.windows[0] = &window;

	result = -EIO;
	scoped_guard(spinlock_irqsave, &subs->lock) {
		if (snd_usb_dma_reserve(subs, ctx, 48, true) != 0)
			break;
		subs->dma_source = &source;
		if (snd_usb_dma_reserve(subs, ctx, 48, false) != -EOPNOTSUPP ||
		    snd_usb_dma_reserve(subs, ctx, 106, true) != -EOVERFLOW)
			break;
		window.generation = 2;
		if (snd_usb_dma_reserve(subs, ctx, 48, true) != -EAGAIN)
			break;
		window.generation = 3;
		if (snd_usb_dma_reserve(subs, ctx, 48, true) != 1 ||
		    refcount_read(&window.references) != 2)
			break;
		/* Stop/submit failure before publishing payload. */
		snd_usb_dma_release(ctx);
		if (refcount_read(&window.references) != 1 || source.next != 24 ||
		    urb->transfer_buffer != ordinary || urb->transfer_dma != 0x4000)
			break;
		if (snd_usb_dma_reserve(subs, ctx, 48, true) != 1 ||
		    snd_usb_dma_install(subs, ctx, 32) ||
		    source.next != 56 || urb->transfer_buffer != mapped + 16 ||
		    urb->transfer_dma != 0x123410 ||
		    !(urb->transfer_flags & URB_NO_TRANSFER_DMA_MAP))
			break;
		/* Giveback after invalidating the source generation. */
		source.generation++;
		snd_usb_dma_release(ctx);
		snd_usb_dma_release(ctx);
		if (refcount_read(&window.references) != 1 || ctx->dma_borrow.window ||
		    urb->transfer_buffer != ordinary || urb->transfer_dma != 0x4000 ||
		    urb->transfer_flags != URB_ISO_ASAP)
			break;
		result = 0;
	}
	snd_usb_dma_release(ctx);
out:
	usb_free_urb(urb);
	kfree(ctx);
	kfree(subs);
	pr_info("nuc_dma_seam stock-driver helper selftest=%d\n", result);
	return result;
}
#endif

