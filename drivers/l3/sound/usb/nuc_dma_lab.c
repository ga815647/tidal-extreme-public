// SPDX-License-Identifier: GPL-2.0
/* Finite sealed PCM on pinned original-page DMA mappings. */
#include <linux/dma-map-ops.h>
#include <linux/delay.h>
#include <linux/eventfd.h>
#include <linux/fcntl.h>
#include <linux/file.h>
#include <linux/fs.h>
#include <linux/highmem.h>
#include <linux/init.h>
#include <linux/iommu.h>
#include <linux/kstrtox.h>
#include <linux/mm.h>
#include <linux/module.h>
#include <linux/pagemap.h>
#include <linux/overflow.h>
#include <linux/pci.h>
#include <linux/refcount.h>
#include <linux/scatterlist.h>
#include <linux/sched/mm.h>
#include <linux/shmem_fs.h>
#include <linux/sizes.h>
#include <linux/spinlock.h>
#include <linux/usb.h>
#include <linux/usb/audio.h>
#include <linux/vmalloc.h>
#include <linux/workqueue.h>

#include <sound/pcm.h>
#include <asm/cpufeature.h>
#include "usbaudio.h"
#include "card.h"
#include "endpoint.h"
#include "dma_lab_private.h"
#include "hs_link.h"
#include "../core/nuc_pcm_source.h"

#define PAGE_CAP (SZ_64K / PAGE_SIZE + 1)
#define PREMAP_MAX_MIB 4096U

static bool dma_roll_d90se;
module_param(dma_roll_d90se, bool, 0400);
MODULE_PARM_DESC(dma_roll_d90se, "Enable the sealed PCM lab ioctl on D90SE");
static bool dma_roll_trace;
module_param(dma_roll_trace, bool, 0400);
MODULE_PARM_DESC(dma_roll_trace, "Record each D90SE DMA borrow and giveback");
static unsigned int source_pages_urb_cap;

static int set_source_pages_urb_cap(const char *value, const struct kernel_param *kp)
{
	unsigned int cap;
	int ret;

	ret = kstrtouint(value, 0, &cap);
	if (ret)
		return ret;
	if (cap > 6)
		return -EINVAL;
	*(unsigned int *)kp->arg = cap;
	return 0;
}

static const struct kernel_param_ops source_pages_urb_cap_ops = {
	.set = set_source_pages_urb_cap,
	.get = param_get_uint,
};

module_param_cb(source_pages_urb_cap, &source_pages_urb_cap_ops,
		&source_pages_urb_cap, 0444);
MODULE_PARM_DESC(source_pages_urb_cap,
		 "In-flight URB cap for bound PCM sources (1-6; 0 uses D90SE 6 / fixture 4)");

static unsigned int source_pages_premap_mib = PREMAP_MAX_MIB;
module_param(source_pages_premap_mib, uint, 0400);
MODULE_PARM_DESC(source_pages_premap_mib,
		 "Maximum PCM MiB per whole-track DMA bind (0 disables, max 4096)");
static bool source_pages_premap_fixture;
module_param(source_pages_premap_fixture, bool, 0400);
MODULE_PARM_DESC(source_pages_premap_fixture,
		 "Enable whole-track DMA premap on the allow-listed virtual PCM fixture");

#define REQUIRED_SEALS (F_SEAL_WRITE | F_SEAL_SHRINK | F_SEAL_GROW)

struct pcm_window {
	struct file *file;
	struct pci_dev *xhci;
	void *alias;
	struct iommu_domain *domain;
	dma_addr_t iova;
	bool mapped;
	bool trace;
	struct folio *folios[PAGE_CAP];
	struct sg_table sg;
	unsigned int pins;
	unsigned int segments;
	unsigned int first_offset;
};

static int window_release(struct pcm_window *window)
{
	int ret = 0;

	if (window->mapped) {
		dma_unmap_sgtable(&window->xhci->dev, &window->sg,
				 DMA_TO_DEVICE, 0);
		if (window->iova && iommu_iova_to_phys(window->domain, window->iova))
			ret = -EIO;
		else if (window->iova && window->trace)
			pr_info("nuc_bound iova_unmapped=1\n");
	}
	if (window->alias)
		vunmap(window->alias);
	if (window->xhci)
		pci_dev_put(window->xhci);
	if (window->segments)
		sg_free_table(&window->sg);
	if (window->pins)
		unpin_folios(window->folios, window->pins);
	if (window->file)
		fput(window->file);
	return ret;
}

static int check_source(struct file *file, u64 start, u64 length, unsigned int stride)
{
	struct inode *inode = file_inode(file);
	unsigned int seals;
	loff_t size;

	if (!(file->f_mode & FMODE_READ) || !shmem_file(file))
		return -EINVAL;

	/* memfd seals are monotonic. Observe size and seals under the same lock. */
	inode_lock_shared(inode);
	seals = READ_ONCE(SHMEM_I(inode)->seals);
	size = i_size_read(inode);
	inode_unlock_shared(inode);
	if ((seals & REQUIRED_SEALS) != REQUIRED_SEALS)
		return -EPERM;
	if (!length || !IS_ALIGNED(start | length, stride) || size < 0 ||
	    start > size || length > size - start)
		return -EINVAL;
	return 0;
}

static int build_sg(struct pcm_window *window, u64 start, unsigned int length,
		    pgoff_t offset_into_first)
{
	unsigned int expected_segments =
		DIV_ROUND_UP(offset_in_page(start) + length, PAGE_SIZE);
	struct scatterlist *sg;
	unsigned int rest = length;
	u64 expected = start;
	unsigned int i;
	int ret;

	ret = sg_alloc_table(&window->sg, expected_segments, GFP_KERNEL);
	if (ret)
		return ret;
	window->segments = expected_segments;
	sg = window->sg.sgl;

	for (i = 0; i < window->pins && rest; i++) {
		struct folio *folio = window->folios[i];
		pgoff_t within = i ? 0 : offset_into_first;
		size_t fsize = folio_size(folio);

		if (within >= fsize || folio_pos(folio) + within != expected)
			return -EIO;
		while (within < fsize && rest) {
			unsigned int page_offset = offset_in_page(within);
			unsigned int take = min_t(unsigned int, rest,
						  PAGE_SIZE - page_offset);

			if (!sg)
				return -EIO;
			sg_set_page(sg, folio_page(folio, within >> PAGE_SHIFT),
				    take, page_offset);
			sg = sg_next(sg);
			within += take;
			expected += take;
			rest -= take;
		}
	}
	return rest || sg ? -EIO : 0;
}

static int window_pin(struct pcm_window *window, struct file *source, u64 start,
		      unsigned int length)
{
	pgoff_t first;
	long pinned;

	window->file = get_file(source);
	pinned = memfd_pin_folios(window->file, start, start + length - 1,
				  window->folios, PAGE_CAP, &first);
	if (pinned <= 0)
		return pinned ?: -EIO;
	window->pins = pinned;
	window->first_offset = first;
	return build_sg(window, start, length, first);
}

/*
 * The ordinary-audio ABI may pin existing PCM folios. Do not populate sparse
 * or swapped source extents from the driver's asynchronous refill worker.
 */
static int window_pin_resident(struct pcm_window *window, struct file *source,
			       u64 start, unsigned int length)
{
	struct folio *refs[PAGE_CAP];
	pgoff_t page = start >> PAGE_SHIFT;
	pgoff_t end = (start + length - 1) >> PAGE_SHIFT;
	unsigned int held = 0;
	int ret = -ENODATA;

	while (page <= end) {
		struct folio *folio = filemap_get_folio(source->f_mapping, page++);

		if (IS_ERR(folio))
			goto done;
		refs[held++] = folio;
		if (!folio_test_uptodate(folio))
			goto done;
	}
	ret = window_pin(window, source, start, length);
done:
	while (held)
		folio_put(refs[--held]);
	return ret;
}

static int prove_iommu_identity(struct pcm_window *window, struct device *dev, unsigned int length, bool physical)
{
	struct pci_dev *pdev;
	struct scatterlist *sg;
	dma_addr_t base = 0, next = 0;
	unsigned int i, covered = 0;
	int ret;

	if (!dev_is_pci(dev))
		return -EOPNOTSUPP;
	pdev = to_pci_dev(dev);
	if (pdev->class != PCI_CLASS_SERIAL_USB_XHCI || !dev_is_dma_coherent(dev) ||
	    (physical ? pdev->vendor != PCI_VENDOR_ID_INTEL :
	     pdev->vendor != PCI_VENDOR_ID_REDHAT || pdev->device != 0x000d))
		return -EOPNOTSUPP;
	window->xhci = pci_dev_get(pdev);

	window->domain = iommu_get_domain_for_dev(dev);
	if (!window->domain || !iommu_is_dma_domain(window->domain))
		return -EOPNOTSUPP;
	ret = dma_map_sgtable(dev, &window->sg, DMA_TO_DEVICE, 0);
	if (ret)
		return ret;
	window->mapped = true;
	if (!window->sg.nents || sg_dma_is_swiotlb(window->sg.sgl))
		return -EOPNOTSUPP;

	for_each_sgtable_dma_sg(&window->sg, sg, i) {
		dma_addr_t addr = sg_dma_address(sg);
		unsigned int len = sg_dma_len(sg);

		if (!i)
			base = addr;
		if (!len || len > length - covered || (i && addr != next) ||
		    sg_dma_is_bus_address(sg) || sg_dma_is_swiotlb(sg) ||
		    check_add_overflow(addr, (dma_addr_t)len, &next))
			return -EOPNOTSUPP;
		covered += len;
	}
	if (covered != length)
		return -EIO;

	covered = 0;
	for_each_sgtable_sg(&window->sg, sg, i) {
		phys_addr_t expected = sg_phys(sg);

		if (iommu_iova_to_phys(window->domain, base + covered) != expected ||
		    iommu_iova_to_phys(window->domain, base + covered + sg->length - 1)
				!= expected + sg->length - 1)
			return -EOPNOTSUPP;
		covered += sg->length;
	}
	window->iova = base;
	if (window->trace)
		pr_info("sealed_pcm iommu proved length=%u orig=%u mapped=%u swiotlb=0\n",
			length, window->sg.orig_nents, window->sg.nents);
	return 0;
}

static int cpu_alias(struct pcm_window *window)
{
	struct page *pages[PAGE_CAP];
	struct scatterlist *sg;
	unsigned int i;

	for_each_sgtable_sg(&window->sg, sg, i)
		pages[i] = sg_page(sg);
	window->alias = vmap(pages, window->segments, VM_MAP, PAGE_KERNEL_RO);
	return window->alias ? 0 : -ENOMEM;
}


struct nuc_bound_owner {
	struct hs_link link;
	struct delayed_work watch;
	atomic_t starting;
	struct snd_usb_dma_source source;
	struct snd_usb_dma_window rolling_lease[2];
	struct pcm_window rolling_map[2];
	struct snd_usb_dma_window *lease;
	struct pcm_window *map;
	unsigned int mapped_slots;
	struct mm_struct *premap_mm;
	unsigned long premap_pages;
	struct work_struct refill;
	struct work_struct notify_work;
	struct eventfd_ctx *notify_ctx;
	unsigned int notify_seen;
	struct snd_usb_substream *subs;
	struct snd_usb_endpoint *endpoint;
	struct file *file;
	struct urb *urbs[MAX_URBS];
	u64 completed;
	u64 bytes;
	u64 start;
	u64 submitted;
	u64 completed_prefix;
	bool audio_source;
	bool uncertain;
	bool quiescing;
	bool refill_running;
	unsigned int window_bytes;
	unsigned int step;
	unsigned int cap;
	unsigned int inflight;
	unsigned int peak;
	int error;
	bool physical;
	bool trace;
	bool closed;
};

static int map_window(struct nuc_bound_owner *owner, unsigned int slot, u64 start)
{
	struct snd_usb_dma_window *lease = &owner->lease[slot];
	struct pcm_window *map = &owner->map[slot];
	unsigned int bytes = min_t(u64, owner->window_bytes, owner->source.end - start);
	int ret;

	map->trace = !owner->audio_source || owner->trace;
	ret = owner->audio_source ?
		window_pin_resident(map, owner->file, start, bytes) :
		window_pin(map, owner->file, start, bytes);
	if (!ret)
		ret = cpu_alias(map);
	if (!ret)
		ret = prove_iommu_identity(map, owner->subs->dev->bus->sysdev,
					   bytes, owner->physical);
	if (ret) {
		window_release(map);
		memset(map, 0, sizeof(*map));
		return ret;
	}
	lease->subs = owner->subs;
	lease->generation = owner->source.generation;
	lease->start = start;
	lease->bytes = bytes;
	lease->dma = map->iova;
	lease->alias = map->alias + offset_in_page(start);
	refcount_set(&lease->references, 1);
	return 0;
}

static void log_window(struct nuc_bound_owner *owner, unsigned int slot)
{
	struct snd_usb_dma_window *lease = &owner->lease[slot];

	if (!owner->audio_source || owner->trace)
		pr_info("nuc_roll window gen=%llu slot=%u source=%llu dma=%pad bytes=%u pins=%u\n",
			lease->generation, slot, lease->start, &lease->dma,
			lease->bytes, owner->map[slot].pins);
}

static void publish_window(struct nuc_bound_owner *owner, unsigned int slot)
{
	lockdep_assert_held(&owner->subs->lock);
	log_window(owner, slot);
	owner->source.windows[slot] = &owner->lease[slot];
	owner->source.latest = slot;
}

static int retire_window(struct nuc_bound_owner *owner, unsigned int slot, bool running)
{
	struct pcm_window *map = &owner->map[slot];
	struct snd_usb_dma_window *lease = &owner->lease[slot];
	unsigned int pins = map->pins;
	int ret;

	/* Detach under subs->lock and observe refcount==1 before calling. */
	ret = window_release(map);
	memset(map, 0, sizeof(*map));
	if (!owner->audio_source || owner->trace)
		pr_info("nuc_roll retire gen=%llu slot=%u source=%llu pins=%u/%u hold=0 running=%d rc=%d\n",
			lease->generation, slot, lease->start, pins, pins, running, ret);
	return ret;
}

static void release_premap(struct nuc_bound_owner *owner)
{
	unsigned int i;

	for (i = 0; i < owner->mapped_slots; i++)
		retire_window(owner, i, false);
	kvfree(owner->lease);
	kvfree(owner->map);
	owner->lease = owner->rolling_lease;
	owner->map = owner->rolling_map;
	owner->mapped_slots = ARRAY_SIZE(owner->rolling_map);
	account_locked_vm(owner->premap_mm, owner->premap_pages, false);
	mmdrop(owner->premap_mm);
	owner->premap_mm = NULL;
}

static int premap_source(struct nuc_bound_owner *owner)
{
	struct snd_usb_dma_source *source = &owner->source;
	struct mm_struct *mm = current->mm;
	unsigned long pages;
	unsigned int slots = 1;
	unsigned int i;
	int ret;

	if (owner->bytes > U32_MAX ||
	    owner->bytes > (u64)min(source_pages_premap_mib, PREMAP_MAX_MIB) * SZ_1M)
		return -E2BIG;

	/* Charge each source page once. Overlapping maps pin additional
	 * references to the same sealed data.
	 */
	if (!mm)
		return -EDQUOT;
	pages = DIV_ROUND_UP(owner->bytes + offset_in_page(owner->start), PAGE_SIZE);
	ret = account_locked_vm(mm, pages, true);
	if (ret)
		return -EDQUOT;
	mmgrab(mm);
	owner->premap_mm = mm;
	owner->premap_pages = pages;

	/* Start each extent one step after the previous one. The final extent
	 * must reach EOF and may be shorter than a full window.
	 */
	if (owner->bytes > owner->window_bytes)
		slots += DIV_ROUND_UP((unsigned int)owner->bytes - owner->window_bytes,
				      owner->step);
	owner->lease = kvcalloc(slots, sizeof(*owner->lease), GFP_KERNEL_ACCOUNT);
	owner->map = kvcalloc(slots, sizeof(*owner->map), GFP_KERNEL_ACCOUNT);
	owner->mapped_slots = 0;
	if (!owner->lease || !owner->map) {
		ret = -ENOMEM;
		goto failed;
	}
	for (i = 0; i < slots; i++) {
		ret = map_window(owner, i, owner->start + (u64)i * owner->step);
		if (ret)
			goto failed;
		owner->mapped_slots++;
		log_window(owner, i);
	}
	source->premap = owner->lease;
	source->premap_last = &owner->lease[slots - 1];
	source->premap_next = slots > 1 ? owner->lease[1].start : source->end;
	return 0;

failed:
	release_premap(owner);
	return ret;
}

static bool reusable(struct nuc_bound_owner *owner)
{
	struct snd_usb_dma_source *source = &owner->source;
	struct snd_usb_dma_window *next = source->windows[source->latest];
	struct snd_usb_dma_window *old = source->windows[source->latest ^ 1];

	lockdep_assert_held(&owner->subs->lock);
	return !owner->closed && !owner->quiescing && !owner->error && next && old &&
		source->next >= next->start && refcount_read(&old->references) == 1;
}

static void kick_refill(struct nuc_bound_owner *owner)
{
	if (!owner->source.premap && reusable(owner))
		queue_work(system_highpri_wq, &owner->refill);
}

static void refill_windows(struct work_struct *work)
{
	struct nuc_bound_owner *owner = container_of(work, struct nuc_bound_owner, refill);
	struct snd_usb_dma_source *source = &owner->source;
	struct snd_usb_substream *subs = owner->subs;

	for (;;) {
		struct snd_usb_dma_window *next;
		unsigned int slot;
		u64 start = 0;
		int ret;

		scoped_guard(spinlock_irqsave, &subs->lock) {
			if (!reusable(owner))
				return;
			owner->refill_running = true;
			next = source->windows[source->latest];
			slot = source->latest ^ 1;
			source->windows[slot] = NULL;
			if (next->start + next->bytes < source->end)
				start = next->start + owner->step;
		}

		ret = retire_window(owner, slot, true);
		if (!ret && start)
			ret = map_window(owner, slot, start);
		scoped_guard(spinlock_irqsave, &subs->lock) {
			if (ret)
				snd_usb_dma_lab_error(subs, ret);
			else if (start)
				publish_window(owner, slot);
			owner->refill_running = false;
		}
	}
}

static bool bind_ready(struct snd_pcm_substream *pcm, struct snd_usb_substream *subs,
		       bool physical, unsigned int overlap, bool audio_source)
{
	struct snd_pcm_runtime *runtime = pcm->runtime;
	struct snd_usb_endpoint *ep = subs->data_endpoint;
	const struct audioformat *fmt = subs->cur_audiofmt;
	unsigned int stride = physical ? 8 : 4;
	unsigned int i;

	if (!audio_source || !physical || !ep || !subs->sync_endpoint ||
	    !snd_usb_hs_profile(subs->sync_endpoint) || ep->source_standard_packets != 1 ||
	    ep->source_batch_packets || runtime->format != SNDRV_PCM_FORMAT_S32_LE ||
	    ep->cur_rate != runtime->rate || ep->cur_format != runtime->format ||
	    !snd_usb_d90se_source_rate(runtime->rate))
		return false;

	if (runtime->state != SNDRV_PCM_STATE_PREPARED || subs->running ||
	    runtime->channels != 2 ||
	    (runtime->access != SNDRV_PCM_ACCESS_RW_INTERLEAVED &&
	     (!audio_source || runtime->access != SNDRV_PCM_ACCESS_MMAP_INTERLEAVED)) ||
	    runtime->stop_threshold > runtime->buffer_size || !subs->lowlatency_playback ||
	    subs->fmt_type != UAC_FORMAT_TYPE_I || subs->tx_length_quirk ||
	    !fmt || fmt->dsd_dop || fmt->dsd_bitrev || !ep ||
	    ep->stride != stride || ep->fill_max ||
	    (physical && (ep->datainterval || !ep->sync_source || ep->ep_num != 1)) ||
	    snd_usb_endpoint_implicit_feedback_sink(ep))
		return false;

	if (audio_source &&
	    (min(ep->source_batch_bytes, subs->buffer_bytes) > overlap ||
	     min(ep->source_standard_packets * ep->curpacksize, subs->buffer_bytes) > overlap))
		return false;
	for (i = 0; i < ep->nurbs; i++)
		if (min(ep->urb[i].buffer_size, subs->buffer_bytes) > overlap)
			return false;
	return true;
}

static bool source_device(struct usb_device *udev, bool *physical)
{
	struct device *host = udev->bus->sysdev;
	struct pci_dev *pdev;

	if (!host || host != udev->bus->controller || !dev_is_pci(host))
		return false;
	pdev = to_pci_dev(host);
	*physical = dma_roll_d90se && !boot_cpu_has(X86_FEATURE_HYPERVISOR) &&
		!pci_domain_nr(pdev->bus) && !pdev->bus->number &&
		pdev->devfn == PCI_DEVFN(0x14, 0) && pdev->vendor == PCI_VENDOR_ID_INTEL &&
		pdev->device == 0x4ded && pdev->revision == 1 &&
		udev->parent == udev->bus->root_hub &&
		udev->portnum == 5 && udev->speed == USB_SPEED_HIGH &&
		le16_to_cpu(udev->descriptor.idVendor) == 0x152a &&
		le16_to_cpu(udev->descriptor.idProduct) == 0x8750 &&
		le16_to_cpu(udev->descriptor.bcdDevice) == 0x0188;
	return *physical;
}

bool snd_usb_hs_profile(const struct snd_usb_endpoint *sync)
{
	const struct audioformat *fmt = sync->cur_audiofmt;
	bool physical;

	return source_device(sync->chip->dev, &physical) &&
		source_pages_urb_cap == 1 && source_pages_premap_mib &&
		!source_pages_premap_fixture && !dma_roll_trace &&
		sync->type == SND_USB_ENDPOINT_TYPE_SYNC &&
		sync->iface == 1 && sync->altsetting == 1 &&
		sync->ep_num == 0x81 && usb_pipein(sync->pipe) &&
		sync->syncmaxsize == 4 && sync->syncinterval == 3 &&
		sync->cur_channels == 2 && sync->cur_format == SNDRV_PCM_FORMAT_S32_LE &&
		snd_usb_d90se_source_rate(sync->cur_rate) && fmt &&
		fmt->iface == 1 && fmt->altsetting == 1 && fmt->endpoint == 1 &&
		fmt->maxpacksize == 776 && !fmt->datainterval && !fmt->implicit_fb &&
		fmt->fmt_type == UAC_FORMAT_TYPE_I && fmt->fmt_bits == 32 && fmt->fmt_sz == 4 &&
		!fmt->dsd_raw && !fmt->dsd_dop && !fmt->dsd_bitrev;
}

static int check_audio_file(struct file *file, u64 start, u64 bytes)
{
	struct inode *inode = file_inode(file);
	loff_t pos = start;

	if (!S_ISREG(inode->i_mode) || inode->i_nlink ||
	    !uid_eq(file->f_cred->fsuid, current_fsuid()) ||
	    !uid_eq(inode->i_uid, current_fsuid()))
		return -EACCES;
	if (!(file->f_mode & FMODE_CAN_READ))
		return -EBADF;
	return rw_verify_area(READ, file, &pos, bytes);
}

enum nuc_source_notify_state {
	NUC_SOURCE_NOTIFY_FIRST = BIT(0),
	NUC_SOURCE_NOTIFY_COMPLETE = BIT(1),
	NUC_SOURCE_NOTIFY_FAULT = BIT(2),
};

static bool audio_source_uncertain(const struct nuc_bound_owner *owner)
{
	return owner->uncertain || (owner->closed && owner->inflight);
}

/* Caller has excluded uncertainty and errors. Match SOURCE_STATUS exactly,
 * including giveback that beat the issuer's submission accounting.
 */
static bool audio_source_complete(const struct nuc_bound_owner *owner)
{
	return !owner->inflight && owner->completed_prefix == owner->bytes &&
		owner->submitted <= owner->bytes;
}

static void audio_source_notify_work(struct work_struct *work)
{
	struct nuc_bound_owner *owner = container_of(work, struct nuc_bound_owner, notify_work);

	eventfd_signal(owner->notify_ctx);
}

static void audio_source_notify_locked(struct nuc_bound_owner *owner, bool disconnect)
{
	unsigned int state = 0;

	lockdep_assert_held(&owner->subs->lock);
	if (!owner->notify_ctx)
		return;
	if (disconnect || owner->error || audio_source_uncertain(owner)) {
		state = NUC_SOURCE_NOTIFY_FAULT;
	} else if (owner->completed_prefix) {
		state = NUC_SOURCE_NOTIFY_FIRST;
		if (audio_source_complete(owner))
			state |= NUC_SOURCE_NOTIFY_COMPLETE;
	}
	if (state & ~owner->notify_seen) {
		owner->notify_seen |= state;
		/* Never signal eventfd callbacks while holding the USB/PCM locks. */
		queue_work(system_highpri_wq, &owner->notify_work);
	}
}

#include "hs_alsa.h"

static int audio_source_notify_register(struct snd_usb_substream *subs, __s32 fd)
{
	struct nuc_bound_owner *owner;
	struct eventfd_ctx *ctx;
	bool physical;
	int ret = 0;

	if (!source_device(subs->dev, &physical))
		return -EOPNOTSUPP;
	ctx = eventfd_ctx_fdget(fd);
	if (IS_ERR(ctx))
		return PTR_ERR(ctx);
	scoped_guard(spinlock_irqsave, &subs->lock) {
		if (!subs->dma_source) {
			ret = -ENODATA;
			break;
		}
		owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
		if (!owner->audio_source)
			ret = -ENODATA;
		else if (owner->closed)
			ret = -EBADFD;
		else if (owner->notify_ctx)
			ret = -EBUSY;
		else {
			owner->notify_ctx = ctx;
			audio_source_notify_locked(owner, false);
		}
	}
	if (ret)
		eventfd_ctx_put(ctx);
	return ret;
}

static int bind_source(struct snd_pcm_substream *pcm, int fd, u64 start,
		       u64 bytes, bool audio_source)
{
	struct snd_usb_substream *subs = pcm->runtime->private_data;
	struct usb_device *udev = subs->dev;
	struct snd_usb_audio *chip = subs->stream->chip;
	struct nuc_bound_owner *owner;
	struct file *file;
	unsigned long flags;
	unsigned int window_bytes;
	bool physical;
	u64 epoch;
	int ret;

	if (fd < 0)
		return -EINVAL;
	if (!audio_source || !source_device(udev, &physical))
		return -EOPNOTSUPP;

	CLASS(snd_usb_lock, pm)(chip);
	if (pm.err)
		return pm.err;

	window_bytes = physical ? SZ_64K : SZ_16K;
	/* PCM buffer exclusion also blocks START and competing PREPARE. */
	snd_pcm_stream_lock_irqsave(pcm, flags);
	if (subs->dma_source)
		ret = -EBUSY;
	else if (!bind_ready(pcm, subs, physical, window_bytes / 4, audio_source))
		ret = -EBADFD;
	else
		ret = 0;
	epoch = subs->dma_lab_epoch;
	snd_pcm_stream_unlock_irqrestore(pcm, flags);
	if (ret)
		return ret;

	file = fget(fd);
	if (!file)
		return -EBADF;
	ret = check_source(file, start, bytes,
			   audio_source ? frames_to_bytes(pcm->runtime, 1) :
					  (physical ? 8 : 4));
	if (!ret && audio_source)
		ret = check_audio_file(file, start, bytes);
	if (ret) {
		fput(file);
		return ret;
	}
	owner = kzalloc(sizeof(*owner), GFP_KERNEL);
	if (!owner) {
		fput(file);
		return -ENOMEM;
	}

	owner->file = file;
	owner->lease = owner->rolling_lease;
	owner->map = owner->rolling_map;
	owner->mapped_slots = ARRAY_SIZE(owner->rolling_map);
	owner->subs = subs;
	owner->physical = physical;
	owner->audio_source = audio_source;
	owner->trace = dma_roll_trace || (!audio_source && !physical);
	owner->bytes = bytes;
	owner->start = start;
	owner->cap = audio_source ? source_pages_urb_cap : 0;
	if (!owner->cap)
		owner->cap = physical ? 6 : 4;
	owner->window_bytes = window_bytes;
	owner->step = window_bytes - window_bytes / 4;
	owner->source.next = start;
	owner->source.end = start + bytes;
	owner->source.generation = epoch + 1;
	INIT_WORK(&owner->refill, refill_windows);
	INIT_WORK(&owner->notify_work, audio_source_notify_work);
	/* This candidate never falls back to rolling or coherent data. */
	ret = premap_source(owner);
	if (!ret)
		ret = hs_prepare_dma(owner);
	if (ret)
		goto failed;

	snd_pcm_stream_lock_irqsave(pcm, flags);
	scoped_guard(spinlock, &subs->lock) {
		if (subs->dma_lab_epoch != epoch || subs->dma_source ||
		    !bind_ready(pcm, subs, physical, window_bytes / 4, audio_source) ||
		    atomic_read(&chip->shutdown)) {
			ret = -ESTALE;
			break;
		}
		owner->endpoint = subs->data_endpoint;
		ret = hs_attach(owner);
		if (ret)
			break;
		pr_info("nuc_source mode=premap gen=%llu source=%llu bytes=%llu windows=%u\n",
			owner->source.generation, start, bytes, owner->mapped_slots);
		subs->dma_lab_epoch = owner->source.generation;
		subs->dma_source = &owner->source;
		if (audio_source)
			WRITE_ONCE(owner->endpoint->dma_source_owner, subs);
		WRITE_ONCE(owner->endpoint->dma_bound, true);
	}
	snd_pcm_stream_unlock_irqrestore(pcm, flags);
	if (!ret)
		return 0;

failed:
	hs_put_dma(owner);
	if (owner->source.premap) {
		release_premap(owner);
	} else {
		window_release(&owner->map[0]);
		window_release(&owner->map[1]);
	}
	fput(file);
	kfree(owner);
	return ret;
}

static int bound_status(struct snd_usb_substream *subs)
{
	struct nuc_bound_owner *owner;

	guard(spinlock_irqsave)(&subs->lock);
	if (!subs->dma_source)
		return -EBADFD;
	owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
	if (owner->closed)
		return -ECANCELED;
	if (owner->error)
		return -EIO;
	if (owner->source.next != owner->source.end || owner->inflight)
		return -EAGAIN;
	return owner->completed == owner->bytes ? 0 : -EIO;
}

static int audio_source_control(struct snd_usb_substream *subs, unsigned int cmd,
			       struct nuc_pcm_source_status *status)
{
	struct nuc_bound_owner *owner;
	bool physical;

	if (!source_device(subs->dev, &physical))
		return -EOPNOTSUPP;
	guard(spinlock_irqsave)(&subs->lock);
	if (!subs->dma_source)
		return -ENODATA;
	owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
	if (!owner->audio_source)
		return -ENODATA;
	hs_update(owner, cmd == NUC_PCM_SOURCE_QUIESCE ? HS_QUIESCE : HS_STATUS);
	if (cmd == NUC_PCM_SOURCE_QUIESCE) {
		/* The same lock guards admission to prepare_bound_urb(). */
		owner->quiescing = true;
		return 0;
	}
	status->submitted_bytes = max(owner->submitted, owner->completed_prefix);
	status->completed_prefix_bytes = owner->completed_prefix;
	status->error = owner->error;
	if (audio_source_uncertain(owner)) {
		status->flags = NUC_PCM_SOURCE_UNCERTAIN;
	} else if (!owner->error && !owner->inflight) {
		if (audio_source_complete(owner))
			status->flags |= NUC_PCM_SOURCE_COMPLETE;
		/* A giveback can run before the issuer records submission.
		 * Any refill already started can still record a real error.
		 */
		if (owner->quiescing && !owner->refill_running &&
		    !atomic_read_acquire(&owner->starting) &&
		    !atomic_read_acquire(&owner->endpoint->dma_issuing) &&
		    owner->submitted == owner->completed_prefix)
			status->flags |= NUC_PCM_SOURCE_QUIESCED;
	}
	return 0;
}

int snd_usb_dma_lab_ioctl(struct snd_pcm_substream *pcm, unsigned int cmd, void *arg)
{
	if (cmd == NUC_PCM_SOURCE_STATUS || cmd == NUC_PCM_SOURCE_QUIESCE)
		return audio_source_control(pcm->runtime->private_data, cmd, arg);
	if (cmd == NUC_PCM_SOURCE_NOTIFY)
		return audio_source_notify_register(pcm->runtime->private_data, *(__s32 *)arg);
	if (cmd == NUC_PCM_SOURCE_BIND) {
		const struct nuc_pcm_source_bind *bind = arg;

		if (bind->flags)
			return -EINVAL;
		return bind_source(pcm, bind->source_fd, bind->offset_bytes,
				   bind->length_bytes, true);
	}
	if (cmd == NUC_DMA_LAB_BIND1) {
		const struct nuc_dma_lab_request *request = arg;

		if (request->version == 1 && request->reserved == 1 &&
		    request->memfd == -1 && !request->offset && !request->bytes)
			return bound_status(pcm->runtime->private_data);
		if (request->version != 1 || request->reserved)
			return -EINVAL;
		return bind_source(pcm, request->memfd, request->offset,
				   request->bytes, false);
	}
	return snd_pcm_lib_ioctl(pcm, cmd, arg);
}

void snd_usb_pcm_source_submitted(struct snd_usb_endpoint *ep)
{
	struct snd_usb_substream *subs = READ_ONCE(ep->dma_source_owner);
	struct nuc_bound_owner *owner;

	if (!subs)
		return;
	/* Cleanup waits for the issuer before detaching this owner. */
	guard(spinlock_irqsave)(&subs->lock);
	owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
	owner->submitted = owner->source.next - owner->start;
}

int snd_usb_dma_lab_allowed(struct snd_usb_substream *subs)
{
	struct snd_usb_dma_source *source = subs->dma_source;
	struct nuc_bound_owner *owner = container_of(source, struct nuc_bound_owner, source);

	lockdep_assert_held(&subs->lock);
	if (owner->peak || owner->closed || owner->quiescing || owner->error ||
	    source->next == source->end ||
	    owner->inflight >= owner->cap ||
	    atomic_cmpxchg(&owner->endpoint->dma_issuing, 0, 1))
		return -EAGAIN;
	return 0;
}

void snd_usb_dma_lab_issued(struct snd_usb_endpoint *ep, bool direct)
{
	if (direct)
		atomic_set_release(&ep->dma_issuing, 0);
}

void snd_usb_dma_lab_error(struct snd_usb_substream *subs, int error)
{
	struct nuc_bound_owner *owner = container_of(subs->dma_source,
						     struct nuc_bound_owner, source);

	lockdep_assert_held(&subs->lock);
	if (!owner->closed && !owner->error) {
		owner->error = error;
		audio_source_notify_locked(owner, false);
	}
}

void snd_usb_dma_lab_starved(struct snd_usb_endpoint *ep)
{
	struct snd_usb_substream *subs = READ_ONCE(ep->data_subs);
	struct nuc_bound_owner *owner;

	if (!subs)
		return;
	guard(spinlock_irqsave)(&subs->lock);
	if (!subs->dma_source)
		return;
	owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
	if (!owner->quiescing && !owner->inflight && owner->source.next != owner->source.end)
		snd_usb_dma_lab_error(subs, -EPIPE);
}

void snd_usb_dma_lab_claim(struct snd_usb_substream *subs, struct snd_urb_ctx *ctx)
{
	struct nuc_bound_owner *owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
	struct urb *urb = ctx->urb;

	lockdep_assert_held(&subs->lock);
	if (!owner->urbs[ctx->index])
		owner->urbs[ctx->index] = usb_get_urb(urb);
	owner->peak = max(owner->peak, ++owner->inflight);
	if (owner->trace)
		pr_info("nuc_roll prepare gen=%llu slot=%td source=%llu dma=%pad bytes=%u packets=%d hold=%u\n",
			owner->source.generation, ctx->dma_borrow.window - owner->lease,
			ctx->dma_borrow.start, &urb->transfer_dma, urb->transfer_buffer_length,
			urb->number_of_packets, owner->inflight);
	kick_refill(owner);
}

void snd_usb_dma_lab_receipt(struct snd_urb_ctx *ctx, int submit_error)
{
	struct snd_usb_dma_window *lease = READ_ONCE(ctx->dma_borrow.window);
	struct urb *urb = ctx->urb;
	struct snd_usb_substream *subs;
	struct nuc_bound_owner *owner;
	unsigned int i, good = 0, actual = 0;
	int status;

	if (!lease)
		return;
	subs = lease->subs;
	guard(spinlock_irqsave)(&subs->lock);
	owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
	status = submit_error ?: urb->status;
	if (!submit_error)
		for (i = 0; i < urb->number_of_packets; i++) {
			struct usb_iso_packet_descriptor *p = &urb->iso_frame_desc[i];

			actual += p->actual_length;
			good += p->status == 0 && p->actual_length == p->length;
		}
	if (!status && good == urb->number_of_packets && actual == urb->transfer_buffer_length) {
		owner->completed += actual;
		if (owner->audio_source &&
		    ctx->dma_borrow.start != owner->start + owner->completed_prefix) {
			owner->uncertain = true;
			snd_usb_dma_lab_error(subs, -EIO);
		} else if (owner->audio_source && !owner->uncertain) {
			owner->completed_prefix += actual;
		}
	} else {
		owner->uncertain = true;
		snd_usb_dma_lab_error(subs, status ?: -EREMOTEIO);
	}

	if (owner->trace)
		pr_info("nuc_roll giveback gen=%llu slot=%td source=%llu bytes=%u status=%d packets=%d good=%u actual=%u\n",
			lease->generation, lease - owner->lease, ctx->dma_borrow.start,
			urb->transfer_buffer_length, status, urb->number_of_packets, good, actual);
	owner->inflight--;
	snd_usb_dma_release(ctx);
	audio_source_notify_locked(owner, false);
	kick_refill(owner);
}

void snd_usb_dma_lab_stop(struct snd_usb_substream *subs)
{
	guard(spinlock_irqsave)(&subs->lock);
	if (subs->dma_source) {
		struct nuc_bound_owner *owner = container_of(subs->dma_source,
							     struct nuc_bound_owner, source);

		hs_update(owner, HS_CLOSE);
		owner->closed = true;
		audio_source_notify_locked(owner, false);
		subs->dma_lab_epoch++;
	}
}

static void cleanup_owner(struct snd_usb_substream *subs, bool audio_only)
{
	struct nuc_bound_owner *owner = NULL;
	unsigned int i;

	guard(mutex)(&subs->dma_cleanup_mutex);
	scoped_guard(spinlock_irqsave, &subs->lock) {
		if (subs->dma_source) {
			owner = container_of(subs->dma_source, struct nuc_bound_owner, source);
			if (audio_only && !owner->audio_source)
				return;
			if (owner->link.held)
				return;
			hs_update(owner, HS_CLOSE);
			owner->closed = true;
			audio_source_notify_locked(owner, audio_only);
			subs->dma_lab_epoch++;
		}
	}
	if (!owner)
		return;

	if (!hs_release(owner))
		return;
	for (i = 0; i < ARRAY_SIZE(owner->urbs); i++) {
		if (owner->urbs[i]) {
			/* Extra claim on the already synchronized OUT. */
			usb_free_urb(owner->urbs[i]);
			owner->urbs[i] = NULL;
		}
	}
	scoped_guard(spinlock_irqsave, &subs->lock) {
		WRITE_ONCE(owner->endpoint->dma_bound, false);
		WRITE_ONCE(owner->endpoint->dma_source_owner, NULL);
		subs->dma_source = NULL;
	}
	if (owner->source.premap) {
		release_premap(owner);
	} else {
		for (i = 0; i < owner->mapped_slots; i++)
			if (owner->map[i].mapped)
				retire_window(owner, i, false);
	}
	if (owner->notify_ctx) {
		flush_work(&owner->notify_work);
		eventfd_ctx_put(owner->notify_ctx);
	}
	if (!owner->audio_source || owner->trace)
		pr_info("nuc_roll done gen=%llu peak_hold=%u error=%d\n",
			owner->source.generation, owner->peak, owner->error);
	fput(owner->file);
	kfree(owner);
}

void snd_usb_dma_lab_cleanup(struct snd_usb_substream *subs)
{
	cleanup_owner(subs, false);
}

void snd_usb_pcm_source_disconnect(struct snd_usb_substream *subs)
{
	cleanup_owner(subs, true);
}
