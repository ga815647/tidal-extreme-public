/* SPDX-License-Identifier: GPL-2.0 */
#ifndef __USBAUDIO_DMA_SEAM_H
#define __USBAUDIO_DMA_SEAM_H

#include <linux/refcount.h>
#include <linux/types.h>

struct snd_urb_ctx;
struct snd_usb_substream;

/* Published only after a sleeping owner has verified and pinned its mapping. */
struct snd_usb_dma_window {
	struct snd_usb_substream *subs;
	u64 generation;
	u64 start;
	unsigned int bytes;
	dma_addr_t dma;
	const u8 *alias;
	refcount_t references; /* Owner plus borrowed URBs. */
};

struct snd_usb_dma_source {
	u64 generation;
	u64 next;
	u64 end;
	struct snd_usb_dma_window *premap; /* Current premapped extent. */
	struct snd_usb_dma_window *premap_last;
	u64 premap_next;
	unsigned int latest;
	struct snd_usb_dma_window *windows[2];
};

struct snd_usb_dma_borrow {
	struct snd_usb_dma_window *window;
	u64 start;
	unsigned int max_bytes;
	void *original_buffer;
	dma_addr_t original_dma;
	unsigned int original_flags;
	bool installed;
	bool ever_borrowed; /* Synchronize giveback before final coherent-buffer free. */
};

int snd_usb_dma_reserve(struct snd_usb_substream *subs, struct snd_urb_ctx *ctx,
			unsigned int max_bytes, bool eligible);
int snd_usb_dma_install(struct snd_usb_substream *subs, struct snd_urb_ctx *ctx,
			unsigned int bytes);
void snd_usb_dma_release(struct snd_urb_ctx *ctx);
int snd_usb_dma_seam_selftest(void);
#ifdef NUC_DMA_BOUND_LAB
struct snd_pcm_substream;
struct snd_usb_endpoint;
int snd_usb_dma_lab_ioctl(struct snd_pcm_substream *as, unsigned int cmd, void *arg);
int snd_usb_dma_lab_allowed(struct snd_usb_substream *subs);
void snd_usb_dma_lab_issued(struct snd_usb_endpoint *ep, bool direct);
void snd_usb_pcm_source_submitted(struct snd_usb_endpoint *ep);
void snd_usb_dma_lab_claim(struct snd_usb_substream *subs, struct snd_urb_ctx *ctx);
void snd_usb_dma_lab_stop(struct snd_usb_substream *subs);
bool snd_usb_hs_profile(const struct snd_usb_endpoint *sync);
int snd_usb_hs_start(struct snd_usb_substream *subs, bool entering);
int snd_usb_hs_sync_stop(struct snd_usb_substream *subs);
bool snd_usb_hs_finish_stop(struct snd_usb_endpoint *ep);
void snd_usb_dma_lab_cleanup(struct snd_usb_substream *subs);
void snd_usb_pcm_source_disconnect(struct snd_usb_substream *subs);
void snd_usb_dma_lab_receipt(struct snd_urb_ctx *ctx, int submit_error);
void snd_usb_dma_lab_starved(struct snd_usb_endpoint *ep);
void snd_usb_dma_lab_error(struct snd_usb_substream *subs, int error);
#endif

#endif

