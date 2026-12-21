/* SPDX-License-Identifier: GPL-2.0 */
/* Included once by xhci-ring.c, after the Linux ring helpers. Only a
 * successful ALSA bind opts in. The ordinary IRQ still owns the event ring.
 */
#include <asm/cpufeature.h>
#include <generated/utsrelease.h>
#include <linux/pci.h>
#include <linux/unaligned.h>
#include "hs_link.h"

static_assert(!__builtin_strcmp(UTS_RELEASE, "7.3.4-nuc-rt-cpucross"));
static_assert(IS_ENABLED(CONFIG_PREEMPT_RT) && CONFIG_HZ == 250 && HS_SLOTS == 2);

static struct xhci_hcd *hs_host;
static struct hs_link *hs_owner;
static atomic64_t hs_generation = ATOMIC64_INIT(0);

/* Only the registered controller may dereference the link, under its lock.
 * The class driver takes its stream lock first. Never call it from here.
 */
static struct hs_link *hs_get(struct xhci_hcd *xhci)
{
	lockdep_assert_held(&xhci->lock);
	return READ_ONCE(hs_host) == xhci ? hs_owner : NULL;
}

static int hs_index(struct hs_link *l, struct urb *urb)
{
	return l->urb[0] == urb ? 0 : l->urb[1] == urb ? 1 : -1;
}

/* The driver has already prepared IF1. Compare both raw configurations
 * (both have value 1) and the endpoints Linux actually enabled for alt 1.
 * The profile fixes PCM Type I, 2 channels, 4-byte subslots, 32 valid bits.
 */
static bool hs_profile(struct usb_device *dev)
{
	static const u8 profile[] = {
#include "d90se-descriptor.inc"
	};
	const u8 *cfg = profile + USB_DT_DEVICE_SIZE;
	struct usb_host_config *c = dev->actconfig;
	struct usb_interface *stream;
	struct usb_host_interface *as;
	struct pci_dev *pci;
	int i;

	static_assert(sizeof(profile) == USB_DT_DEVICE_SIZE + 291);
	if (boot_cpu_has(X86_FEATURE_HYPERVISOR) || !dev->bus->controller ||
	    dev->bus->controller != dev->bus->sysdev || !dev_is_pci(dev->bus->controller))
		return false;
	pci = to_pci_dev(dev->bus->controller);
	if (pci_domain_nr(pci->bus) || pci->bus->number || pci->devfn != PCI_DEVFN(0x14, 0) ||
	    pci->vendor != 0x8086 || pci->device != 0x4ded || pci->revision != 1 ||
	    pci->class != 0x0c0330 || pci_channel_offline(pci))
		return false;
	if (!dev->parent || dev->parent != dev->bus->root_hub || dev->level != 1 ||
	    dev->portnum != 5 || dev->speed != USB_SPEED_HIGH || !dev->authorized ||
	    READ_ONCE(dev->state) != USB_STATE_CONFIGURED || dev->reset_in_progress ||
	    memcmp(&dev->descriptor, profile, USB_DT_DEVICE_SIZE) ||
	    !c || !dev->config || !dev->rawdescriptors ||
	    (c != &dev->config[0] && c != &dev->config[1]) ||
	    c->desc.bConfigurationValue != 1 || c->desc.bNumInterfaces != 4)
		return false;
	for (i = 0; i < 2; i++)
		if (!dev->rawdescriptors[i] ||
		    le16_to_cpu(dev->config[i].desc.wTotalLength) != 291 ||
		    memcmp(dev->rawdescriptors[i], cfg, 291))
			return false;
	stream = usb_ifnum_to_if(dev, 1);
	if (!stream || !stream->authorized || stream->unregistering ||
	    stream->num_altsetting != 4)
		return false;
	as = READ_ONCE(stream->cur_altsetting);
	return as && as == usb_altnum_to_altsetting(stream, 1) &&
		!memcmp(&as->desc, cfg + 89, USB_DT_INTERFACE_SIZE) && as->endpoint &&
		READ_ONCE(dev->ep_out[1]) == &as->endpoint[0] &&
		READ_ONCE(dev->ep_in[1]) == &as->endpoint[1] &&
		!memcmp(&as->endpoint[0].desc, cfg + 120, USB_DT_ENDPOINT_SIZE) &&
		!memcmp(&as->endpoint[1].desc, cfg + 135, USB_DT_ENDPOINT_SIZE);
}

static u32 hs_ready(struct xhci_hcd *xhci, struct hs_link *l, u32 u)
{
	struct xhci_virt_device *vdev;
	struct xhci_virt_ep *ep;
	struct xhci_ep_ctx *ctx;
	u32 state;

	if (READ_ONCE(l->dev->slot_id) != l->slot || !xhci->devs ||
	    READ_ONCE(l->dev->state) != USB_STATE_CONFIGURED ||
	    !HCD_HW_ACCESSIBLE(xhci_to_hcd(xhci)) ||
	    xhci->xhc_state & (XHCI_STATE_DYING | XHCI_STATE_HALTED))
		return 0;
	vdev = xhci->devs[l->slot];
	if (!vdev || vdev->udev != l->dev || !vdev->rhub_port ||
	    vdev->rhub_port->link_inactive || !vdev->out_ctx)
		return 0;
	ep = &vdev->eps[u + 1];
	if (!ep->ring || ep->ring != l->ring[u] || ep->skip ||
	    ep->ep_state & (EP_STOP_CMD_PENDING | SET_DEQ_PENDING | EP_HALTED |
			    EP_CLEARING_TT | EP_DROP_PENDING))
		return 0;
	ctx = xhci_get_ep_ctx(xhci, vdev->out_ctx, u + 1);
	state = GET_EP_CTX_STATE(ctx);
	return state == EP_STATE_STOPPED || state == EP_STATE_RUNNING ? state : 0;
}

int hs_linux_open(struct hs_link *l, u64 gen, u32 rate, u64 bytes)
{
	struct usb_hcd *hcd;
	struct xhci_hcd *xhci;
	struct xhci_virt_device *vdev;
	u32 u;

	if (!l || !l->dev || !l->dev->bus || !l->urb[0] || !l->urb[1] ||
	    l->urb[0] == l->urb[1] || !l->dma || !l->windows ||
	    l->windows != 1 + (bytes > HS_WINDOW ?
			DIV_ROUND_UP_ULL(bytes - HS_WINDOW, HS_STEP) : 0))
		return -EINVAL;
	hcd = bus_to_hcd(l->dev->bus);
	if (strcmp(hcd->driver->description, "xhci-hcd") ||
	    !(hcd->driver->flags & HCD_BH) || !hs_profile(l->dev))
		return -ENODEV;
	xhci = hcd_to_xhci(hcd);
	guard(spinlock_irqsave)(&xhci->lock);
	l->slot = READ_ONCE(l->dev->slot_id);
	if (!l->slot || l->slot > xhci->max_slots || !xhci->devs ||
	    !xhci->devs[l->slot] || xhci->devs[l->slot]->udev != l->dev)
		return -ENODEV;
	vdev = xhci->devs[l->slot];
	for (u = 0; u < HS_SLOTS; u++) {
		struct xhci_ep_ctx *ctx;
		u32 info;

		l->ring[u] = vdev->eps[u + 1].ring;
		if (!hs_ready(xhci, l, u) || !list_empty(&l->ring[u]->td_list) ||
		    !list_empty(&vdev->eps[u + 1].cancelled_td_list))
			return -EBUSY;
		ctx = xhci_get_ep_ctx(xhci, vdev->out_ctx, u + 1);
		info = le32_to_cpu(ctx->ep_info2);
		if (CTX_TO_EP_INTERVAL(le32_to_cpu(ctx->ep_info)) != (u ? 3 : 0) ||
		    CTX_TO_EP_TYPE(info) != (u ? ISOC_IN_EP : ISOC_OUT_EP) ||
		    MAX_PACKET_DECODED(info) != (u ? 4 : 776))
			return -EPROTO;
	}
	if (!hs_enable(&l->flow, gen, rate, bytes))
		return -EINVAL;
	if (cmpxchg(&hs_host, NULL, xhci))
		return -EBUSY;
	if (gen <= atomic64_read(&hs_generation)) {
		WRITE_ONCE(hs_host, NULL);
		return -ESTALE;
	}
	atomic64_set(&hs_generation, gen);
	hs_owner = l;
	pr_info("nuc_l3_one arm gen=%llu slot=%u rate=%u bytes=%llu first=%u ttl=%llu\n",
		gen, l->slot, rate, bytes, hs_length(&l->flow), HS_TTL);
	return 0;
}
EXPORT_SYMBOL_GPL(hs_linux_open);

static void hs_report(struct hs_link *l)
{
	struct hs_flow *s = &l->flow;

	if (s->stopped && (s->error || s->unresolved) && !l->reported) {
		l->reported = true;
		pr_info("nuc_l3_one stop gen=%llu error=%d pending=%u unresolved=%u prefix=%u submitted=%u out=%u in=%u accepted=%u\n",
			s->gen, s->error, s->pending, s->unresolved, s->prefix, s->submitted,
			s->receipts[0], s->receipts[1], s->accepted);
	}
}

void hs_linux_snapshot(struct hs_link *l, struct hs_flow *copy, enum hs_request req)
{
	struct xhci_hcd *xhci = hcd_to_xhci(bus_to_hcd(l->dev->bus));

	guard(spinlock_irqsave)(&xhci->lock);
	if (req == HS_CLOSE)
		hs_close(&l->flow, ktime_get_ns());
	else if (req == HS_QUIESCE)
		hs_quiesce(&l->flow, ktime_get_ns());
	else
		hs_expire(&l->flow, ktime_get_ns());
	hs_report(l);
	*copy = l->flow;
}
EXPORT_SYMBOL_GPL(hs_linux_snapshot);

void hs_linux_callback(struct hs_link *l, struct urb *urb)
{
	struct xhci_hcd *xhci = hcd_to_xhci(bus_to_hcd(l->dev->bus));
	int u;

	guard(spinlock_irqsave)(&xhci->lock);
	u = hs_index(l, urb);
	if (WARN_ON_ONCE(u < 0 || hs_get(xhci) != l))
		return;
	if (urb->status || urb->iso_frame_desc[0].status ||
	    urb->actual_length != urb->transfer_buffer_length ||
	    urb->iso_frame_desc[0].actual_length != urb->transfer_buffer_length)
		hs_stop(&l->flow, -EIO);
	hs_callback_at(&l->flow, u, ktime_get_ns());
	hs_report(l);
	if (hs_drained(&l->flow))
		complete(&l->retired);
}
EXPORT_SYMBOL_GPL(hs_linux_callback);

bool hs_linux_detach(struct hs_link *l, u64 gen)
{
	struct xhci_hcd *xhci = hcd_to_xhci(bus_to_hcd(l->dev->bus));
	struct hs_flow *s = &l->flow;

	guard(spinlock_irqsave)(&xhci->lock);
	if (hs_get(xhci) != l || s->gen != gen || !hs_drained(s))
		return false;
	pr_info("nuc_l3_one detach gen=%llu slot=%u prefix=%u submitted=%u position=%u out=%u in=%u accepted=%u q=%u peak_out=%u peak_in=%u pending=%u gave=%u callbacks=%u empty_out=%u empty_in=%u error=%d\n",
		s->gen, l->slot, s->prefix, s->submitted, hs_position(s),
		s->receipts[0], s->receipts[1], s->accepted, s->q,
		s->peak[0], s->peak[1], s->pending, s->gave, s->callbacks,
		l->empty[0], l->empty[1], s->error);
	hs_owner = NULL;
	smp_store_release(&hs_host, NULL);
	return true;
}
EXPORT_SYMBOL_GPL(hs_linux_detach);

void xhci_hs_cancel(struct xhci_hcd *xhci, struct urb *urb)
{
	struct hs_link *l = hs_get(xhci);

	if (l && hs_index(l, urb) >= 0) {
		hs_close(&l->flow, ktime_get_ns());
		hs_report(l);
	}
}

void xhci_hs_give(struct xhci_hcd *xhci, struct urb *urb, int status)
{
	struct hs_link *l = hs_get(xhci);
	int u;

	if (!l || (u = hs_index(l, urb)) < 0)
		return;
	if (status)
		hs_stop(&l->flow, status);
	hs_give_at(&l->flow, u, ktime_get_ns());
	hs_report(l);
}

/* One native tracked TD per anchor. Advance the Linux dequeue on each
 * receipt and reuse its td only after Event Data matched the FIFO head.
 * The generic URB still describes its first transfer. All later DMA is
 * covered by the separately retained, prevalidated range leases.
 */
static int hs_publish(struct xhci_hcd *xhci, struct hs_link *l, int u, bool initial)
{
	struct hs_flow *s = &l->flow;
	struct urb *urb = l->urb[u];
	struct xhci_td *td = &((struct urb_priv *)urb->hcpriv)->td[0];
	struct xhci_virt_ep *ep;
	unsigned int epi = u ? 2 : 1;
	struct xhci_ring *r = l->ring[u];
	u32 n = u ? 4 : hs_length(s), left = n;
	u32 slot = hs_slot(s->prefix, l->windows);
	u32 state = hs_ready(xhci, l, u);
	u64 tag = hs_tag(s), before;
	dma_addr_t dma, addr;
	unsigned int count, cycle;
	int ret;

	if (s->stopped || slot >= l->windows || !n || urb->unlinked ||
	    !state || !list_empty(&r->td_list))
		return -ESHUTDOWN;
	ep = &xhci->devs[l->slot]->eps[epi];
	dma = u ? urb->transfer_dma : l->dma[slot] + (s->prefix - slot * HS_STEP);
	if (initial && (dma != urb->transfer_dma || n != urb->transfer_buffer_length ||
	    n != urb->iso_frame_desc[0].length || urb->iso_frame_desc[0].offset))
		return -EINVAL;
	count = count_trbs(dma, n) + 1;
	if (xhci_ring_expansion_needed(xhci, r, count))
		return -ENOSPC;
	ret = prepare_ring(xhci, r, state, count, GFP_ATOMIC);
	if (ret)
		return ret;
	if (initial) {
		ret = usb_hcd_link_urb_to_ep(bus_to_hcd(urb->dev->bus), urb);
		if (ret)
			return ret;
		td->urb = urb;
		INIT_LIST_HEAD(&td->cancelled_td_list);
	}
	td->start_trb = r->enqueue;
	td->start_seg = r->enq_seg;
	cycle = r->cycle_state;
	addr = dma;
	while (left) {
		u32 chunk = min_t(u32, left, TRB_BUFF_LEN_UP_TO_BOUNDARY(addr));
		u32 control = left == n ? TRB_TYPE(TRB_ISOC) | TRB_SIA | !cycle :
			TRB_TYPE(TRB_NORMAL) | r->cycle_state;

		/* One packet per TD, even across a 64 KiB DMA boundary. */
		u32 remaining = left > chunk && !ep->use_extended_tbc;

		queue_trb(xhci, r, true, lower_32_bits(addr), upper_32_bits(addr),
			  TRB_LEN(chunk) | TRB_TD_SIZE(remaining), control | TRB_CHAIN);
		left -= chunk;
		addr += chunk;
	}
	td->end_trb = r->enqueue;
	td->end_seg = r->enq_seg;
	queue_trb(xhci, r, false, lower_32_bits(tag), upper_32_bits(tag), 0,
		  TRB_TYPE(TRB_EVENT_DATA) | TRB_IOC | r->cycle_state);
	wmb();
	before = ktime_get_ns();
	if (!hs_post(s, u, n, before)) {
		/* Still software-owned. Follow stock partial isoc rollback. */
		td->end_trb = r->enqueue;
		td_to_noop(xhci, ep, td, true);
		r->enqueue = td->start_trb;
		r->enq_seg = td->start_seg;
		r->cycle_state = cycle;
		if (initial)
			usb_hcd_unlink_urb_from_ep(bus_to_hcd(urb->dev->bus), urb);
		return s->error ?: -ECANCELED;
	}
	list_add_tail(&td->td_list, &r->td_list);
	if (initial) {
		/* A running endpoint can consume before the doorbell. Hold
		 * both first cycles until both anchors have passed admission.
		 * There is no fallible operation between the two handoffs.
		 */
		struct xhci_td *out;

		xhci_to_hcd(xhci)->self.bandwidth_isoc_reqs++;
		if (!u)
			return 0;
		out = &((struct urb_priv *)l->urb[0]->hcpriv)->td[0];
		if (!hs_launch(s, before)) {
			hs_unresolved(s, -EPROTO);
			return 0; /* Both are now linked and owned by Linux. */
		}
		wmb();
		td->start_trb->generic.field[3] ^= cpu_to_le32(TRB_CYCLE);
		out->start_trb->generic.field[3] ^= cpu_to_le32(TRB_CYCLE);
		xhci_ring_ep_doorbell(xhci, l->slot, 2, 0);
		xhci_ring_ep_doorbell(xhci, l->slot, 1, 0);
	} else {
		wmb();
		td->start_trb->generic.field[3] ^= cpu_to_le32(TRB_CYCLE);
		xhci_ring_ep_doorbell(xhci, l->slot, epi, 0);
	}
	return 0;
}

bool xhci_hs_enqueue(struct xhci_hcd *xhci, struct urb *urb, int *ret)
{
	struct hs_link *l = hs_get(xhci);
	int u;

	if (!l || !hs_target(l->dev == urb->dev, xhci_get_endpoint_index(&urb->ep->desc) + 1))
		return false;
	u = hs_index(l, urb);
	if (u < 0 || l->flow.opened != u || !!u != !!usb_urb_dir_in(urb) ||
	    urb->ep != (u ? l->dev->ep_in[1] : l->dev->ep_out[1]) ||
	    urb->number_of_packets != 1 || urb->stream_id || urb->num_sgs ||
	    !(urb->transfer_flags & URB_NO_TRANSFER_DMA_MAP) ||
	    urb->interval != (u ? 8 : 1) || !urb->transfer_buffer ||
	    (u && (!hs_ready(xhci, l, 0) || l->urb[0]->unlinked ||
		   !l->urb[0]->hcpriv || !list_is_singular(&l->ring[0]->td_list)))) {
		*ret = -EINVAL;
	} else {
		if (!u)
			hs_start(&l->flow, ktime_get_ns());
		*ret = hs_publish(xhci, l, u, true);
	}
	if (*ret)
		hs_stop(&l->flow, *ret);
	hs_report(l);
	return true;
}

static bool hs_event(struct xhci_hcd *xhci, struct xhci_transfer_event *event)
{
	struct hs_link *l = hs_get(xhci);
	struct hs_flow *s;
	struct xhci_ring *r;
	struct xhci_td *td;
	struct urb *urb;
	enum hs_action action;
	u32 flags, dci, status, cc, n, u, sample = 0;
	u64 tag, seen;
	int ret;

	if (!l)
		return false;
	flags = le32_to_cpu(event->flags);
	dci = TRB_TO_EP_ID(flags);
	if (!hs_target(TRB_TO_SLOT_ID(flags) == l->slot, dci) ||
	    !xhci->devs || !xhci->devs[l->slot] || xhci->devs[l->slot]->udev != l->dev)
		return false;
	u = dci - 2;
	s = &l->flow;
	status = le32_to_cpu(event->transfer_len);
	cc = GET_COMP_CODE(status);
	if (!(flags & EVENT_DATA)) {
		/* Keep ordinary empty notifications and cancellation in Linux.
		 * An untagged success cannot retire one of our TDs.
		 */
		if (cc == COMP_RING_UNDERRUN || cc == COMP_RING_OVERRUN)
			l->empty[u]++;
		else {
			hs_unresolved(s, -EPROTO);
			hs_report(l);
		}
		return cc == COMP_SUCCESS || cc == COMP_SHORT_PACKET;
	}
	seen = ktime_get_ns();
	n = EVENT_TRB_LEN(status);
	tag = le64_to_cpu(event->buffer);
	r = xhci->devs[l->slot]->eps[dci - 1].ring;
	if (!r || r != l->ring[u] || !list_is_singular(&r->td_list))
		goto unknown;
	td = list_first_entry(&r->td_list, struct xhci_td, td_list);
	urb = td->urb;
	if (urb != l->urb[u] || !list_empty(&td->cancelled_td_list) ||
	    !hs_match(s, u, tag))
		goto unknown;
	if (u && cc == COMP_SUCCESS && n == 4) {
		dma_rmb();
		sample = get_unaligned_le32(urb->transfer_buffer);
	}
	/* xhci->lock still covers the match above. Nothing between match
	 * and retirement can reissue either slot or replace its owner.
	 */
	hs_expire(s, seen);
	action = hs_receive_matched(s, u, cc, n, sample, seen);
	if (action == HS_BAD) {
		hs_report(l);
		return true;
	}
	r->dequeue = td->end_trb;
	r->deq_seg = td->end_seg;
	inc_deq(xhci, r);
	list_del_init(&td->td_list);
	if (action == HS_MORE) {
		/* Refill only this direction, immediately. OUT always uses
		 * s->q and phase. No feedback-buffer access or wait on OUT.
		 */
		ret = hs_publish(xhci, l, u, false);
		if (!ret)
			return true;
		hs_stop(s, ret);
	}
	hs_report(l);
	/* Return the original linked URB once through the Linux BH. Its size
	 * describes the original request. ED lengths drive the PCM ledger.
	 */
	urb->iso_frame_desc[0].status = s->error;
	urb->actual_length = urb->iso_frame_desc[0].actual_length =
		s->error ? 0 : urb->transfer_buffer_length;
	xhci_td_cleanup(xhci, td, r, 0);
	return true;

unknown:
	hs_unresolved(s, -ESTALE);
	hs_report(l);
	return true;
}
