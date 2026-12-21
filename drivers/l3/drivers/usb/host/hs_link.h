/* SPDX-License-Identifier: GPL-2.0 */
#ifndef HS_LINK_H
#define HS_LINK_H
#include <linux/completion.h>
#include "hs_flow.h"

enum hs_request { HS_STATUS, HS_QUIESCE, HS_CLOSE };

/* Created in the ALSA bind transaction; windows stay referenced until
 * hs_linux_detach after both usb_kill_urb barriers. Only the HCD
 * accesses flow; ALSA pulls a copy through the same serialization lock.
 */
struct hs_link {
	struct usb_device *dev;
	struct urb *urb[HS_SLOTS];
	dma_addr_t *dma;
	u32 windows;
	u32 slot; /* Current binding only, independent of USB address. */
	struct xhci_ring *ring[HS_SLOTS]; /* HCD-private under xhci->lock. */
	u32 empty[HS_SLOTS];
	struct completion retired;
	struct hs_flow flow;
	u32 checks; /* ALSA watchdog, protected by subs->lock */
	bool reported, held, detached;
};

int hs_linux_open(struct hs_link *link, u64 gen, u32 rate, u64 bytes);
void hs_linux_snapshot(struct hs_link *link, struct hs_flow *copy, enum hs_request req);
void hs_linux_callback(struct hs_link *link, struct urb *urb);
bool hs_linux_detach(struct hs_link *link, u64 gen);

#endif
