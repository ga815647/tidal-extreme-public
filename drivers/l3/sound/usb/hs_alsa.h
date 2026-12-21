/* SPDX-License-Identifier: GPL-2.0 */
/* Private to the sealed D90SE PCM source owner in nuc_dma_lab.c. */
static void hs_update(struct nuc_bound_owner *owner, enum hs_request req)
{
	struct hs_flow copy;

	lockdep_assert_held(&owner->subs->lock);
	if (owner->link.held || owner->link.detached)
		return;
	hs_linux_snapshot(&owner->link, &copy, req);
	if (copy.gen != owner->source.generation) {
		owner->uncertain = true;
		if (!owner->error)
			owner->error = -ESTALE;
		audio_source_notify_locked(owner, false);
		return;
	}
	owner->submitted = copy.submitted;
	owner->completed_prefix = hs_position(&copy);
	owner->completed = owner->completed_prefix;
	if (copy.unresolved)
		owner->uncertain = true;
	if (hs_drained(&copy))
		owner->inflight = 0;
	if (!owner->error && copy.error)
		owner->error = copy.error;
	audio_source_notify_locked(owner, false);
}

/* No event is required to detect a stall. Tick granularity affects
 * notification only; the HCD tests expiry on each event and publication.
 */
static void hs_watch(struct work_struct *work)
{
	struct nuc_bound_owner *owner = container_of(to_delayed_work(work),
						     struct nuc_bound_owner, watch);

	guard(spinlock_irqsave)(&owner->subs->lock);
	if (owner->closed)
		return;
	owner->link.checks++;
	hs_update(owner, HS_STATUS);
	if (!owner->error && (owner->inflight || atomic_read(&owner->starting)))
		schedule_delayed_work(&owner->watch, 1);
}

/* The full span is private until bind commits. Validate and retain it here,
 * outside the stream lock, including unaligned (but whole-frame) seeks.
 */
static int hs_prepare_dma(struct nuc_bound_owner *owner)
{
	struct hs_link *l = &owner->link;
	u32 i, slots = owner->mapped_slots;
	u64 end = owner->source.end;

	if (!owner->physical || !owner->audio_source || owner->cap != 1 ||
	    !owner->source.premap || !slots || owner->window_bytes != HS_WINDOW ||
	    owner->step != HS_STEP || owner->bytes > U32_MAX ||
	    slots != 1 + (owner->bytes > HS_WINDOW ?
			DIV_ROUND_UP_ULL(owner->bytes - HS_WINDOW, HS_STEP) : 0))
		return -EINVAL;
	l->dma = kvcalloc(slots, sizeof(*l->dma), GFP_KERNEL_ACCOUNT);
	if (!l->dma)
		return -ENOMEM;
	for (i = 0; i < slots; i++) {
		struct snd_usb_dma_window *w = &owner->lease[i];
		u64 start = owner->start + (u64)i * HS_STEP;

		if (!owner->map[i].mapped || w->generation != owner->source.generation ||
		    !w->alias || w->dma != owner->map[i].iova || w->subs != owner->subs ||
		    w->start != start || w->bytes != min_t(u64, HS_WINDOW, end - start) ||
		    refcount_read(&w->references) != 1)
			return -ESTALE;
		l->dma[i] = w->dma;
		refcount_inc(&w->references);
		l->windows++;
	}
	return 0;
}

static void hs_put_dma(struct nuc_bound_owner *owner)
{
	struct hs_link *l = &owner->link;

	while (l->windows)
		refcount_dec(&owner->lease[--l->windows].references);
	kvfree(l->dma);
}

static int hs_attach(struct nuc_bound_owner *owner)
{
	struct hs_link *l = &owner->link;
	struct snd_usb_endpoint *ep = owner->endpoint;
	struct snd_usb_endpoint *sync = owner->subs->sync_endpoint;
	unsigned int i;
	int ret;

	lockdep_assert_held(&owner->subs->lock);
	if (!l->windows || l->windows != owner->mapped_slots || !ep->nurbs ||
	    !sync || sync != ep->sync_source || !snd_usb_hs_profile(sync) ||
	    sync->nurbs != 1 || !sync->syncbuf || ep->cur_rate != sync->cur_rate ||
	    ep->cur_audiofmt != sync->cur_audiofmt || ep->iface != 1 ||
	    ep->altsetting != 1 || ep->stride != 8 || ep->maxpacksize != 776 ||
	    ep->source_standard_packets != 1 || ep->source_batch_packets)
		return -EINVAL;
	l->dev = owner->subs->dev;
	for (i = 0; i < HS_SLOTS; i++) {
		struct snd_usb_endpoint *e = i ? sync : ep;
		struct snd_urb_ctx *ctx = &e->urb[0];
		struct urb *urb = ctx->urb;

		if (!urb || urb->context != ctx || ctx->hs || ctx->ep != e ||
		    ctx->index || ctx->dma_borrow.window || !urb->transfer_buffer ||
		    urb->interval != (i ? 8 : 1) || atomic_read(&urb->use_count) ||
		    atomic_read(&e->running) || atomic_read(&e->submitted_urbs) ||
		    e->active_mask || e->opened != 1 || e->need_setup || e->need_prepare)
			return -EBUSY;
		l->urb[i] = urb;
	}
	init_completion(&l->retired);
	INIT_DELAYED_WORK(&owner->watch, hs_watch);
	ret = hs_linux_open(l, owner->source.generation, ep->cur_rate, owner->bytes);
	if (ret)
		return ret;
	for (i = 0; i < HS_SLOTS; i++) {
		struct snd_urb_ctx *ctx = usb_get_urb(l->urb[i])->context;

		ctx->hs = l;
	}
	return 0;
}

/* Serialize unbind against the entire pair of initial endpoint starts,
 * including the IN loop after dma_issuing is already clear.
 */
int snd_usb_hs_start(struct snd_usb_substream *subs, bool entering)
{
	struct nuc_bound_owner *owner;

	guard(spinlock_irqsave)(&subs->lock);
	if (!subs->dma_source)
		return -ENODATA;
	owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
	if (entering) {
		if (owner->closed || owner->quiescing || owner->peak || owner->error ||
		    atomic_cmpxchg(&owner->starting, 0, 1))
			return -EBUSY;
		schedule_delayed_work(&owner->watch, 1);
	} else {
		atomic_set_release(&owner->starting, 0);
	}
	return 0;
}

/* Quarantine until reboot. Keep both driver modules
 * (snd-usb-audio imports xHCI), the card with its endpoints, and the USB
 * device. The still-bound owner pins the URBs, syncbuf and source mappings.
 * No callback, second HW_FREE or disconnect may undo this decision.
 */
static bool hs_hold(struct nuc_bound_owner *owner, const char *reason, int error)
{
	struct hs_link *l = &owner->link;

	lockdep_assert_held(&owner->subs->dma_cleanup_mutex);
	guard(spinlock_irqsave)(&owner->subs->lock);
	if (l->held)
		return false;
	l->held = true;
	owner->uncertain = true;
	if (!owner->error)
		owner->error = error ?: -EIO;
	audio_source_notify_locked(owner, false);
	__module_get(THIS_MODULE);
	get_device(&owner->subs->stream->chip->card->card_dev);
	usb_get_dev(l->dev);
	pr_err("nuc_l3_one hold gen=%llu reason=%s error=%d checks=%u\n",
	       owner->source.generation, reason, owner->error, l->checks);
	return false;
}

/* In the pinned NUC kernel, USB core drops use_count only after the
 * completion function returns. Read it solely to veto a blocking kill.
 * With admission closed, both issuers gone and no callback resubmission,
 * no new USB user can appear. Still execute every Linux release barrier.
 */
static bool hs_usb_idle(struct hs_link *l)
{
	unsigned int i;

	for (i = 0; i < HS_SLOTS; i++)
		if (atomic_read_acquire(&l->urb[i]->use_count))
			return false;
	return true;
}

/* Called by sync_stop and by cleanup (also on failed START, where no
 * sync_stop is guaranteed). Never wait under the ALSA or HCD spinlock.
 */
static bool hs_sync(struct nuc_bound_owner *owner)
{
	struct hs_link *l = &owner->link;
	struct hs_flow copy;
	u64 since, left;

	lockdep_assert_held(&owner->subs->dma_cleanup_mutex);
	if (l->held)
		return false;
	cancel_delayed_work_sync(&owner->watch);
	since = ktime_get_ns();
	for (;;) {
		bool issuing = atomic_read_acquire(&owner->starting) ||
			       atomic_read_acquire(&owner->endpoint->dma_issuing);

		if (ktime_get_ns() - since >= HS_TTL)
			return hs_hold(owner, "issuer", -ETIMEDOUT);
		if (!issuing)
			break;
		usleep_range(100, 200);
	}
	/* No new publications. Sleep outside both locks, only while an
	 * identified suffix or its callbacks still have time to finish.
	 */
	for (;;) {
		hs_linux_snapshot(l, &copy, HS_CLOSE);
		if (copy.gen != owner->source.generation)
			return hs_hold(owner, "generation", -ESTALE);
		/* A terminal receipt can drain the flow and report a transfer
		 * error together. Preserve it before any later release check.
		 */
		if (copy.error) {
			guard(spinlock_irqsave)(&owner->subs->lock);
			if (!owner->error)
				owner->error = copy.error;
		}
		if (hs_drained(&copy))
			break;
		left = hs_remaining(&copy, owner->source.generation, copy.observed_ns);
		if (!left)
			return hs_hold(owner, "receipts", copy.error);
		wait_for_completion_timeout(&l->retired, nsecs_to_jiffies(left) + 1);
	}
	/* hs_linux_callback precedes exit_clear and USB's own final put.
	 * Give both anchors a single interval for this last transition.
	 */
	since = ktime_get_ns();
	for (;;) {
		bool idle = hs_usb_idle(l);

		if (ktime_get_ns() - since >= HS_TTL)
			return hs_hold(owner, "usb", -ETIMEDOUT);
		if (idle)
			break;
		usleep_range(100, 200);
	}
	if (!snd_usb_hs_finish_stop(owner->subs->sync_endpoint) ||
	    !snd_usb_hs_finish_stop(owner->endpoint))
		return hs_hold(owner, "endpoint", -EBUSY);
	return true;
}

int snd_usb_hs_sync_stop(struct snd_usb_substream *subs)
{
	struct nuc_bound_owner *owner;

	guard(mutex)(&subs->dma_cleanup_mutex);
	scoped_guard(spinlock_irqsave, &subs->lock) {
		if (!subs->dma_source)
			return 0;
		owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
		if (!owner->closed)
			return -EBUSY;
	}
	return hs_sync(owner) ? 0 : -EBUSY;
}

static bool hs_release(struct nuc_bound_owner *owner)
{
	struct hs_link *l = &owner->link;
	unsigned int i;

	if (!hs_sync(owner))
		return false;
	/* All borrowed references must alias our one OUT. Check leases while
	 * both the original owner and the HCD still pin each mapping.
	 */
	for (i = 0; i < ARRAY_SIZE(owner->urbs); i++)
		if (owner->urbs[i] && (i || owner->urbs[i] != l->urb[0]))
			return hs_hold(owner, "borrow", -ESTALE);
	if (l->windows != owner->mapped_slots)
		return hs_hold(owner, "windows", -ESTALE);
	for (i = 0; i < l->windows; i++)
		if (!owner->map[i].mapped ||
		    owner->lease[i].generation != owner->source.generation ||
		    refcount_read(&owner->lease[i].references) != 2)
			return hs_hold(owner, "lease", -EBUSY);
	for (i = 0; i < HS_SLOTS; i++)
		usb_kill_urb(l->urb[i]);
	scoped_guard(spinlock_irqsave, &owner->subs->lock) {
		hs_update(owner, HS_CLOSE);
		l->detached = hs_linux_detach(l, owner->source.generation);
	}
	if (!l->detached)
		return hs_hold(owner, "detach", -ESTALE);
	for (i = 0; i < HS_SLOTS; i++) {
		struct snd_urb_ctx *ctx = l->urb[i]->context;

		ctx->hs = NULL;
		usb_free_urb(l->urb[i]);
	}
	hs_put_dma(owner);
	return true;
}
